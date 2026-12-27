"""Tests for EvChargerController.

The controller reads the live toggle + amps entity state on every
evaluate.  Tests use a stateful ``FakeHass`` whose
``hass.services.async_call`` actually flips the simulated switch state
and updates the amps value, matching real HA semantics.
"""

from datetime import datetime, timezone

import pytest
from unittest.mock import AsyncMock, MagicMock, call, patch

from homeassistant.exceptions import HomeAssistantError

from custom_components.beem_ai.ev_charger_controller import (
    EMERGENCY_SHRINK_W,
    MAX_CHARGE_AMPS,
    MAX_CONSUMPTION_W,
    MIN_CHARGE_AMPS,
    PENDING_START_GRACE_S,
    REGULATE_INTERVAL_S,
    START_HEADROOM_W,
    STATUS_NO_DEMAND_SUSTAIN_S,
    STOP_RETRY_S,
    SUSTAIN_SECONDS,
    FULL_POWER_AMPS,
    EvMode,
    StartMode,
    WATTS_PER_AMP,
    EvChargerController,
)

TARGET_SOC = 95.0
SOC_HYSTERESIS = 5.0
SOC_START_THRESHOLD = TARGET_SOC
SOC_STOP_THRESHOLD = TARGET_SOC - SOC_HYSTERESIS

DEFAULT_START_METER_W = -2000.0
DEFAULT_START_BATTERY_W = 0.0

SWITCH_ID = "switch.ev_charger"
AMPS_ID = "number.ev_charger_amps"
STATUS_ID = "sensor.ev_charger_status"


class FakeHass:
    """Stateful HA stub for the EV charger controller."""

    def __init__(self, user_amps: int = 32) -> None:
        self._switch_state = "off"
        self._switch_last_changed = datetime.now(timezone.utc)
        self._amps: int | None = user_amps
        self._status: str | None = None
        self.services = MagicMock()
        self.services.async_call = AsyncMock(side_effect=self._service_call)
        self.states = MagicMock()
        self.states.get = MagicMock(side_effect=self._states_get)

    async def _service_call(self, domain, service, data):
        entity_id = data.get("entity_id")
        if (
            domain == "homeassistant"
            and service in ("turn_on", "turn_off")
            and entity_id == SWITCH_ID
        ):
            new = "on" if service == "turn_on" else "off"
            if new != self._switch_state:
                self._switch_state = new
                self._switch_last_changed = datetime.now(timezone.utc)
        elif domain == "number" and service == "set_value" and entity_id == AMPS_ID:
            self._amps = int(data["value"])
        # homeassistant.update_entity and other services are no-ops here.

    def _states_get(self, entity_id):
        if entity_id == SWITCH_ID:
            obj = MagicMock()
            obj.state = self._switch_state
            obj.last_changed = self._switch_last_changed
            return obj
        if entity_id == AMPS_ID:
            if self._amps is None:
                return None
            obj = MagicMock()
            obj.state = str(self._amps)
            return obj
        if entity_id == STATUS_ID:
            if self._status is None:
                return None
            obj = MagicMock()
            obj.state = self._status
            return obj
        return None

    def set_switch(self, state: str) -> None:
        self._switch_state = state
        self._switch_last_changed = datetime.now(timezone.utc)

    def set_amps(self, amps: int | None) -> None:
        self._amps = amps

    def set_status(self, status: str | None) -> None:
        self._status = status


def _make_controller(user_amps: int = 32, with_status: bool = False):
    hass = FakeHass(user_amps=user_amps)
    ctrl = EvChargerController(
        hass=hass,
        toggle_entity_id=SWITCH_ID,
        power_entity_id=AMPS_ID,
        status_entity_id=STATUS_ID if with_status else None,
    )
    return ctrl, hass


async def _eval(
    ctrl,
    soc=TARGET_SOC,
    meter_power_w=DEFAULT_START_METER_W,
    battery_power_w=DEFAULT_START_BATTERY_W,
    solar_power_w=4000.0,
    consumption_w=1000.0,
    water_heater_heating=True,
    target_soc=TARGET_SOC,
    soc_hysteresis=SOC_HYSTERESIS,
    mode="Auto",
    offpeak=False,
):
    await ctrl.evaluate(
        soc,
        meter_power_w=meter_power_w,
        battery_power_w=battery_power_w,
        solar_power_w=solar_power_w,
        consumption_w=consumption_w,
        water_heater_heating=water_heater_heating,
        target_soc=target_soc,
        soc_hysteresis=soc_hysteresis,
        mode=mode,
        offpeak=offpeak,
    )


async def _start_charging(
    ctrl, hass,
    meter_power_w=DEFAULT_START_METER_W,
    battery_power_w=DEFAULT_START_BATTERY_W,
    t0=1000.0,
):
    """Drive controller into CHARGING via Auto-start sustain."""
    with patch("time.monotonic", return_value=t0):
        await _eval(ctrl, meter_power_w=meter_power_w,
                    battery_power_w=battery_power_w)
    with patch("time.monotonic", return_value=t0 + SUSTAIN_SECONDS):
        await _eval(ctrl, meter_power_w=meter_power_w,
                    battery_power_w=battery_power_w)
    assert ctrl.is_charging is True
    hass.services.async_call.reset_mock()
    return t0 + SUSTAIN_SECONDS


# ------------------------------------------------------------------
# Initial state
# ------------------------------------------------------------------


def test_initial_state():
    ctrl, _ = _make_controller()
    assert ctrl.is_charging is False
    # 32 A from FakeHass → clamped to MAX
    assert ctrl.current_amps == MAX_CHARGE_AMPS


# ------------------------------------------------------------------
# IDLE → CHARGING transitions
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_transition_when_water_heater_not_heating():
    ctrl, hass = _make_controller()
    with patch("time.monotonic", return_value=1000.0):
        await _eval(ctrl, water_heater_heating=False)
    with patch("time.monotonic", return_value=1000.0 + SUSTAIN_SECONDS):
        await _eval(ctrl, water_heater_heating=False)
    assert ctrl.is_charging is False
    hass.services.async_call.assert_not_called()


@pytest.mark.asyncio
async def test_no_transition_below_soc_threshold():
    ctrl, hass = _make_controller()
    await _eval(ctrl, soc=90.0)
    assert ctrl.is_charging is False
    hass.services.async_call.assert_not_called()


@pytest.mark.asyncio
async def test_no_transition_below_headroom_threshold():
    """Start requires headroom_w ≥ START_HEADROOM_W (1380 W)."""
    ctrl, hass = _make_controller()
    with patch("time.monotonic", return_value=1000.0):
        await _eval(ctrl, meter_power_w=-1000, battery_power_w=0)
    with patch("time.monotonic", return_value=1000.0 + SUSTAIN_SECONDS):
        await _eval(ctrl, meter_power_w=-1000, battery_power_w=0)
    assert ctrl.is_charging is False
    hass.services.async_call.assert_not_called()


@pytest.mark.asyncio
async def test_starts_at_lower_soc_when_battery_absorbing_all_solar():
    ctrl, hass = _make_controller()
    with patch("time.monotonic", return_value=1000.0):
        await _eval(ctrl, soc=76.0,
                    meter_power_w=0.0, battery_power_w=2000.0,
                    target_soc=75.0)
    with patch("time.monotonic", return_value=1000.0 + SUSTAIN_SECONDS):
        await _eval(ctrl, soc=76.0,
                    meter_power_w=0.0, battery_power_w=2000.0,
                    target_soc=75.0)
    assert ctrl.is_charging is True


@pytest.mark.asyncio
async def test_no_transition_before_sustain_period():
    ctrl, hass = _make_controller()

    with patch("time.monotonic", return_value=1000.0):
        await _eval(ctrl)
    assert ctrl.is_charging is False

    with patch("time.monotonic", return_value=1010.0):
        await _eval(ctrl)
    assert ctrl.is_charging is False
    hass.services.async_call.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("switch,status", [
    ("unavailable", "Ready"),  # 3/11 from 10:33, car unplugged
    ("off", "Disconnected"),
])
async def test_no_solar_start_without_a_car(switch, status):
    """3/11: unplugged, solar headroom — a start (set_value + turn_on)
    every ~2.5 min, each given up 120 s later.  No car, no start; the
    sustain delay runs from the plug-in."""
    ctrl, hass = _make_controller(with_status=True)
    hass.set_switch(switch)
    hass.set_status("Waiting for car demand")
    with patch("time.monotonic", return_value=999.0):
        await _eval(ctrl)  # sustain timer armed, then the car leaves
    hass.set_status(status)
    t = 1000.0
    for dt in (0, SUSTAIN_SECONDS, SUSTAIN_SECONDS + PENDING_START_GRACE_S + 1):
        with patch("time.monotonic", return_value=t + dt):
            await _eval(ctrl)
    hass.services.async_call.assert_not_called()

    t += SUSTAIN_SECONDS + PENDING_START_GRACE_S + 2
    hass.set_switch("off")
    hass.set_status("Waiting for car demand")  # plugged in
    with patch("time.monotonic", return_value=t):
        await _eval(ctrl)
    hass.services.async_call.assert_not_called()
    with patch("time.monotonic", return_value=t + SUSTAIN_SECONDS):
        await _eval(ctrl)
    assert ctrl.is_charging is True


@pytest.mark.asyncio
async def test_always_starts_at_min_amps():
    ctrl, hass = _make_controller()

    with patch("time.monotonic", return_value=1000.0):
        await _eval(ctrl, meter_power_w=-3000)
    with patch("time.monotonic", return_value=1000.0 + SUSTAIN_SECONDS):
        await _eval(ctrl, meter_power_w=-3000)

    assert ctrl.is_charging is True
    assert ctrl._start_mode == StartMode.AUTO
    assert ctrl.current_amps == MIN_CHARGE_AMPS

    calls = hass.services.async_call.call_args_list
    assert calls[0] == call(
        "number", "set_value",
        {"entity_id": AMPS_ID, "value": MIN_CHARGE_AMPS},
    )
    assert calls[1] == call(
        "homeassistant", "turn_on", {"entity_id": SWITCH_ID},
    )


@pytest.mark.asyncio
async def test_start_amps_always_min_even_with_high_headroom():
    ctrl, hass = _make_controller()

    with patch("time.monotonic", return_value=1000.0):
        await _eval(ctrl, meter_power_w=-9000)
    with patch("time.monotonic", return_value=1000.0 + SUSTAIN_SECONDS):
        await _eval(ctrl, meter_power_w=-9000)

    assert ctrl.is_charging is True
    assert ctrl.current_amps == MIN_CHARGE_AMPS


@pytest.mark.asyncio
async def test_sustain_timer_resets_when_headroom_drops():
    ctrl, _ = _make_controller()

    with patch("time.monotonic", return_value=1000.0):
        await _eval(ctrl)  # default headroom 2000 W
    assert ctrl._export_sustained_since is not None

    with patch("time.monotonic", return_value=1015.0):
        await _eval(ctrl, meter_power_w=-200, battery_power_w=0)
    assert ctrl._export_sustained_since is None


@pytest.mark.asyncio
async def test_oscillating_headroom_does_not_reset_within_grace():
    ctrl, _ = _make_controller()

    with patch("time.monotonic", return_value=1000.0):
        await _eval(ctrl)
    assert ctrl._export_sustained_since == 1000.0

    with patch("time.monotonic", return_value=1005.0):
        await _eval(ctrl, meter_power_w=-200, battery_power_w=0)
    assert ctrl._export_sustained_since == 1000.0

    with patch("time.monotonic", return_value=1010.0):
        await _eval(ctrl)
    assert ctrl._export_sustained_since == 1000.0

    with patch("time.monotonic", return_value=1030.0):
        await _eval(ctrl)
    assert ctrl.is_charging is True


@pytest.mark.asyncio
async def test_sustain_timer_resets_when_water_heater_stops():
    ctrl, _ = _make_controller()

    with patch("time.monotonic", return_value=1000.0):
        await _eval(ctrl)
    assert ctrl._export_sustained_since is not None

    with patch("time.monotonic", return_value=1015.0):
        await _eval(ctrl, water_heater_heating=False)
    assert ctrl._export_sustained_since is None


# ------------------------------------------------------------------
# CHARGING: headroom-based amp regulation
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_regulate_ramps_up_by_1a():
    ctrl, hass = _make_controller()
    t = await _start_charging(ctrl, hass)
    assert ctrl.current_amps == MIN_CHARGE_AMPS

    with patch("time.monotonic", return_value=t + REGULATE_INTERVAL_S):
        await _eval(ctrl, meter_power_w=-2000, battery_power_w=0)

    assert ctrl.current_amps == 7
    hass.services.async_call.assert_called_once_with(
        "number", "set_value",
        {"entity_id": AMPS_ID, "value": 7},
    )


@pytest.mark.asyncio
async def test_regulate_ramps_to_target_over_cycles():
    ctrl, hass = _make_controller()
    t = await _start_charging(ctrl, hass)
    assert ctrl.current_amps == MIN_CHARGE_AMPS

    with patch("time.monotonic", return_value=t + REGULATE_INTERVAL_S):
        await _eval(ctrl, meter_power_w=-2000, battery_power_w=0)
    assert ctrl.current_amps == 7

    with patch("time.monotonic", return_value=t + 2 * REGULATE_INTERVAL_S):
        await _eval(ctrl, meter_power_w=-1770, battery_power_w=0)
    assert ctrl.current_amps == 8


@pytest.mark.asyncio
async def test_regulate_ramp_throttled():
    ctrl, hass = _make_controller()
    t = await _start_charging(ctrl, hass)
    assert ctrl.current_amps == MIN_CHARGE_AMPS

    with patch("time.monotonic", return_value=t + 5):
        await _eval(ctrl, meter_power_w=-200, battery_power_w=0)

    assert ctrl.current_amps == MIN_CHARGE_AMPS  # throttled (below fast-ramp)
    hass.services.async_call.assert_not_called()


@pytest.mark.asyncio
async def test_regulate_decrease_by_1a():
    ctrl, hass = _make_controller()
    t = await _start_charging(ctrl, hass)
    hass.set_amps(14)
    ctrl._last_regulate_time = t

    with patch("time.monotonic", return_value=t + REGULATE_INTERVAL_S):
        await _eval(ctrl, meter_power_w=+300, battery_power_w=0)

    assert ctrl.current_amps == 13


@pytest.mark.asyncio
async def test_regulate_emergency_shrink_bypasses_throttle():
    ctrl, hass = _make_controller()
    t = await _start_charging(ctrl, hass)
    hass.set_amps(14)
    ctrl._last_regulate_time = t
    hass.services.async_call.reset_mock()

    assert -600 <= -EMERGENCY_SHRINK_W
    with patch("time.monotonic", return_value=t + 2):
        await _eval(ctrl, meter_power_w=+600, battery_power_w=0)

    assert ctrl.current_amps == 13
    hass.services.async_call.assert_called_once_with(
        "number", "set_value",
        {"entity_id": AMPS_ID, "value": 13},
    )


@pytest.mark.asyncio
async def test_regulate_clamped_at_min():
    ctrl, hass = _make_controller()
    t = await _start_charging(ctrl, hass)

    with patch("time.monotonic", return_value=t + REGULATE_INTERVAL_S):
        await _eval(ctrl, meter_power_w=-100, battery_power_w=0)

    assert ctrl.current_amps == MIN_CHARGE_AMPS
    assert ctrl.is_charging is True


@pytest.mark.asyncio
async def test_regulate_clamped_at_max():
    ctrl, hass = _make_controller()
    t = await _start_charging(ctrl, hass)
    hass.set_amps(MAX_CHARGE_AMPS - 1)
    ctrl._last_regulate_time = t

    with patch("time.monotonic", return_value=t + REGULATE_INTERVAL_S):
        await _eval(ctrl, meter_power_w=-5000, battery_power_w=0,
                    consumption_w=500)

    assert ctrl.current_amps == MAX_CHARGE_AMPS


# ------------------------------------------------------------------
# Overload protection: consumption >= 7kW
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_overload_reduces_to_target_in_one_step():
    """Mild overload (600W over target) → reduce by ceil(600/230)=3A
    in a single tick, not -1A."""
    ctrl, hass = _make_controller()
    t = await _start_charging(ctrl, hass)
    hass.set_amps(14)
    hass.services.async_call.reset_mock()

    with patch("time.monotonic", return_value=t + 2):
        await _eval(ctrl, consumption_w=7500)

    # excess = 7500 - 6900 = 600W → 3A drop → 14 - 3 = 11A
    assert ctrl.current_amps == 11
    assert ctrl.is_charging is True
    hass.services.async_call.assert_called_once_with(
        "number", "set_value",
        {"entity_id": AMPS_ID, "value": 11},
    )


@pytest.mark.asyncio
async def test_overload_stops_if_already_at_minimum():
    ctrl, hass = _make_controller(user_amps=32)
    t = await _start_charging(ctrl, hass)
    # After auto-start, amps are at MIN already.  Saved_amps == 32.
    assert ctrl.current_amps == MIN_CHARGE_AMPS
    hass.services.async_call.reset_mock()

    with patch("time.monotonic", return_value=t + 2):
        await _eval(ctrl, consumption_w=8000)

    assert ctrl.is_charging is False
    assert ctrl.current_amps == MIN_CHARGE_AMPS  # not while it may run
    with patch("time.monotonic", return_value=t + 7):
        await _eval(ctrl, consumption_w=8000)  # the pause shows
    assert ctrl.current_amps == 32  # restored


@pytest.mark.asyncio
async def test_overload_stops_when_required_reduction_below_min():
    """Severe overload (9000W, excess 2500W ≈ 11A) from 14A would put
    us at 3A — below MIN_CHARGE_AMPS — so we stop instead."""
    ctrl, hass = _make_controller()
    t = await _start_charging(ctrl, hass)
    hass.set_amps(14)
    hass.services.async_call.reset_mock()

    with patch("time.monotonic", return_value=t + 2):
        await _eval(ctrl, consumption_w=9000)

    assert ctrl.is_charging is False


# ------------------------------------------------------------------
# CHARGING continues when water heater stops
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_continues_charging_when_water_heater_stops():
    ctrl, hass = _make_controller()
    await _start_charging(ctrl, hass)

    await _eval(ctrl, soc=92.0, water_heater_heating=False)

    assert ctrl.is_charging is True


@pytest.mark.asyncio
async def test_regulates_amps_when_water_heater_stops():
    ctrl, hass = _make_controller()
    t = await _start_charging(ctrl, hass)
    assert ctrl.current_amps == MIN_CHARGE_AMPS

    with patch("time.monotonic", return_value=t + REGULATE_INTERVAL_S):
        await _eval(ctrl, soc=92.0,
                    meter_power_w=-2000, battery_power_w=0,
                    water_heater_heating=False)

    assert ctrl.current_amps == 7


# ------------------------------------------------------------------
# CHARGING → IDLE transitions
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stays_charging_at_exact_threshold():
    ctrl, hass = _make_controller()
    await _start_charging(ctrl, hass)

    await _eval(ctrl, soc=SOC_STOP_THRESHOLD)
    assert ctrl.is_charging is True


@pytest.mark.asyncio
async def test_stops_when_soc_drops_below_threshold():
    """Stop fires only when pinned at 6A AND battery discharging AND low SoC."""
    ctrl, hass = _make_controller(user_amps=32)
    await _start_charging(ctrl, hass)
    assert ctrl.current_amps == MIN_CHARGE_AMPS

    await _eval(ctrl, soc=SOC_STOP_THRESHOLD - 1,
                meter_power_w=0, battery_power_w=-1500)

    assert ctrl.is_charging is False
    calls = hass.services.async_call.call_args_list
    assert calls[0] == call(
        "homeassistant", "turn_off", {"entity_id": SWITCH_ID}
    )
    # calls[1] is the post-turn_off update_entity refresh.  The user's
    # amps follow once the pause shows, on the next (idle) tick.
    await _eval(ctrl, soc=SOC_STOP_THRESHOLD - 1,
                meter_power_w=0, battery_power_w=-1500)
    calls = hass.services.async_call.call_args_list
    assert calls[2] == call(
        "number", "set_value",
        {"entity_id": AMPS_ID, "value": 32},
    )
    assert ctrl.current_amps == 32


@pytest.mark.asyncio
async def test_does_not_stop_when_not_at_min_amps():
    """Below stop SoC with battery draining, but amps > 6A — keep going."""
    ctrl, hass = _make_controller()
    await _start_charging(ctrl, hass)
    hass.set_amps(12)

    await _eval(ctrl, soc=SOC_STOP_THRESHOLD - 1,
                meter_power_w=0, battery_power_w=-1500)
    assert ctrl.is_charging is True


@pytest.mark.asyncio
async def test_stays_charging_above_stop_threshold():
    ctrl, hass = _make_controller()
    await _start_charging(ctrl, hass)

    await _eval(ctrl, soc=91.0)
    assert ctrl.is_charging is True


# ------------------------------------------------------------------
# reconfigure / edge cases
# ------------------------------------------------------------------


def test_reconfigure_updates_entity_ids():
    ctrl, _ = _make_controller()
    ctrl.reconfigure("switch.new_charger", "number.new_amps")
    assert ctrl._toggle_entity_id == "switch.new_charger"
    assert ctrl._power_entity_id == "number.new_amps"


@pytest.mark.asyncio
async def test_soc_exactly_at_start_threshold_triggers():
    ctrl, _ = _make_controller()

    with patch("time.monotonic", return_value=1000.0):
        await _eval(ctrl, soc=SOC_START_THRESHOLD)
    with patch("time.monotonic", return_value=1000.0 + SUSTAIN_SECONDS):
        await _eval(ctrl, soc=SOC_START_THRESHOLD)

    assert ctrl.is_charging is True


@pytest.mark.asyncio
async def test_stops_below_stop_threshold():
    ctrl, hass = _make_controller()
    await _start_charging(ctrl, hass)

    await _eval(ctrl, soc=85.0, meter_power_w=0, battery_power_w=-1500)
    assert ctrl.is_charging is False


# ------------------------------------------------------------------
# Phantom-surplus regression tests
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_phantom_ramp_from_misreported_consumption():
    ctrl, hass = _make_controller()
    t = await _start_charging(ctrl, hass)
    hass.set_amps(30)
    ctrl._last_regulate_time = t

    with patch("time.monotonic", return_value=t + REGULATE_INTERVAL_S):
        await _eval(ctrl, meter_power_w=+100, battery_power_w=0,
                    solar_power_w=711, consumption_w=507)

    assert ctrl.current_amps <= 30


@pytest.mark.asyncio
async def test_phantom_ramp_shrinks_on_import():
    ctrl, hass = _make_controller()
    t = await _start_charging(ctrl, hass)
    hass.set_amps(30)
    ctrl._last_regulate_time = t

    with patch("time.monotonic", return_value=t + 2):
        await _eval(ctrl, meter_power_w=+2000, battery_power_w=0,
                    solar_power_w=700, consumption_w=500)

    assert ctrl.current_amps == 29


# ------------------------------------------------------------------
# Save / restore user amps
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_saves_user_amps_on_start():
    ctrl, hass = _make_controller(user_amps=32)
    assert ctrl._saved_amps is None
    await _start_charging(ctrl, hass)
    assert ctrl._saved_amps == 32


@pytest.mark.asyncio
async def test_restores_user_amps_on_stop():
    ctrl, hass = _make_controller(user_amps=25)
    await _start_charging(ctrl, hass)
    assert ctrl._saved_amps == 25

    hass.services.async_call.reset_mock()
    await _eval(ctrl, soc=SOC_STOP_THRESHOLD - 1,
                meter_power_w=0, battery_power_w=-1500)

    assert ctrl.is_charging is False
    assert ctrl._saved_amps is None
    # Owed, not written yet: the pause may not have landed.
    assert ctrl.current_amps == MIN_CHARGE_AMPS
    await _eval(ctrl, soc=SOC_STOP_THRESHOLD - 1,
                meter_power_w=0, battery_power_w=-1500)  # off: idle tick
    assert ctrl.current_amps == 25

    calls = hass.services.async_call.call_args_list
    # calls[0]=turn_off, calls[1]=update_entity refresh, calls[2]=restore amps.
    assert calls[2] == call(
        "number", "set_value",
        {"entity_id": AMPS_ID, "value": 25},
    )


@pytest.mark.asyncio
async def test_no_restore_if_entity_unavailable():
    """Amps entity returns None → we never captured _saved_amps → no
    restore is attempted on stop, just a turn_off."""
    ctrl, hass = _make_controller()
    hass.set_amps(None)

    await _start_charging(ctrl, hass)
    assert ctrl._saved_amps is None

    hass.services.async_call.reset_mock()
    await _eval(ctrl, soc=SOC_STOP_THRESHOLD - 1,
                meter_power_w=0, battery_power_w=-1500)

    assert ctrl.is_charging is False
    # turn_off + post-turn_off update_entity refresh, no amps restore.
    calls = hass.services.async_call.call_args_list
    assert calls == [
        call("homeassistant", "turn_off", {"entity_id": SWITCH_ID}),
        call("homeassistant", "update_entity", {"entity_id": SWITCH_ID}),
    ]


# ------------------------------------------------------------------
# Manual mode: start_manual() / stop()
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_manual_start_enters_charging():
    ctrl, hass = _make_controller(user_amps=20)
    await ctrl.start_manual()

    assert ctrl.is_charging is True
    assert ctrl._start_mode == StartMode.MANUAL
    assert ctrl.current_amps == MIN_CHARGE_AMPS
    assert ctrl._saved_amps == 20
    calls = hass.services.async_call.call_args_list
    assert calls[0] == call(
        "number", "set_value",
        {"entity_id": AMPS_ID, "value": MIN_CHARGE_AMPS},
    )
    assert calls[1] == call(
        "homeassistant", "turn_on", {"entity_id": SWITCH_ID},
    )


@pytest.mark.asyncio
async def test_manual_start_noop_if_already_charging():
    ctrl, hass = _make_controller()
    await _start_charging(ctrl, hass)
    hass.services.async_call.reset_mock()

    await ctrl.start_manual()
    hass.services.async_call.assert_not_called()
    assert ctrl._start_mode == StartMode.AUTO


@pytest.mark.asyncio
async def test_manual_stop():
    ctrl, hass = _make_controller(user_amps=20)
    await ctrl.start_manual()
    hass.services.async_call.reset_mock()

    await ctrl.stop()

    assert ctrl.is_charging is False
    assert ctrl._start_mode is None
    assert ctrl.current_amps == 20


@pytest.mark.asyncio
async def test_stop_noop_if_idle():
    ctrl, hass = _make_controller()
    await ctrl.stop()

    assert ctrl.is_charging is False
    hass.services.async_call.assert_not_called()


@pytest.mark.asyncio
async def test_manual_mode_overload_stops():
    """Manual mode: overload ≥ 7 kW is a hard stop (safety override)."""
    ctrl, hass = _make_controller()
    await ctrl.start_manual()
    hass.services.async_call.reset_mock()

    with patch("time.monotonic", return_value=2000.0):
        await _eval(ctrl, consumption_w=8000, mode="Manual")

    assert ctrl.is_charging is False


@pytest.mark.asyncio
async def test_auto_mode_overload_throttles_when_reduction_feasible():
    """In Auto mode, overload trims amps to bring consumption below
    the 6900W target — only stopping when that would fall under 6A.
    Here cons=7500 from amps=14 → drop 3A → 11A, still charging."""
    ctrl, hass = _make_controller()
    await _start_charging(ctrl, hass)
    hass.set_amps(14)
    hass.services.async_call.reset_mock()

    with patch("time.monotonic", return_value=2000.0):
        await _eval(ctrl, consumption_w=7500)

    assert ctrl.is_charging is True
    assert ctrl.current_amps == 11
    hass.services.async_call.assert_called_once_with(
        "number", "set_value",
        {"entity_id": AMPS_ID, "value": 11},
    )


@pytest.mark.asyncio
async def test_auto_mode_sets_start_mode():
    ctrl, hass = _make_controller()
    await _start_charging(ctrl, hass)
    assert ctrl._start_mode == StartMode.AUTO


@pytest.mark.asyncio
async def test_auto_stop_clears_start_mode():
    ctrl, hass = _make_controller()
    await _start_charging(ctrl, hass)

    await _eval(ctrl, soc=SOC_STOP_THRESHOLD - 1,
                meter_power_w=0, battery_power_w=-1500)

    assert ctrl.is_charging is False
    assert ctrl._start_mode is None


# ------------------------------------------------------------------
# Water heater prerequisite: None = no WH configured → OK to start
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_starts_without_water_heater():
    ctrl, hass = _make_controller()

    with patch("time.monotonic", return_value=1000.0):
        await _eval(ctrl, water_heater_heating=None)
    with patch("time.monotonic", return_value=1000.0 + SUSTAIN_SECONDS):
        await _eval(ctrl, water_heater_heating=None)

    assert ctrl.is_charging is True
    assert ctrl._start_mode == StartMode.AUTO


@pytest.mark.asyncio
async def test_no_start_when_water_heater_off():
    ctrl, hass = _make_controller()

    with patch("time.monotonic", return_value=1000.0):
        await _eval(ctrl, water_heater_heating=False)
    with patch("time.monotonic", return_value=1000.0 + SUSTAIN_SECONDS):
        await _eval(ctrl, water_heater_heating=False)

    assert ctrl.is_charging is False


# ==================================================================
# External toggles / session-adoption
# ==================================================================


@pytest.mark.asyncio
async def test_externally_turned_on_adopts_manual_session():
    """Switch turned on externally → next evaluate adopts MANUAL session.

    Replaces the old resync_state test — the new design picks up the
    physical state automatically on the next evaluate.
    """
    ctrl, hass = _make_controller(user_amps=16)
    hass.set_switch("on")

    # First evaluate after external turn-on: adopts MANUAL session
    await _eval(ctrl, soc=92.0, meter_power_w=0, battery_power_w=0)
    assert ctrl.is_charging is True
    assert ctrl._start_mode == StartMode.MANUAL
    assert ctrl.current_amps == 16  # whatever the wallbox was at


@pytest.mark.asyncio
async def test_externally_turned_on_then_soc_drop_stops_auto():
    """Switch on externally + then evaluate in Auto with SoC drop → stops.

    The adopted session defaults to MANUAL (so SoC-floor doesn't fire in
    Auto without re-checking).  But if the user explicitly passes Auto
    mode and conditions are met, the SoC stop still uses pinned-at-min
    semantics.  This test verifies the externally-adopted session behaves
    correctly under MANUAL semantics: SoC drop alone doesn't stop it.
    """
    ctrl, hass = _make_controller(user_amps=10)
    hass.set_switch("on")

    # Default mode is Auto; the controller adopts MANUAL bookkeeping but
    # the *mode* (passed to evaluate) is Auto, so Auto-stop logic still
    # applies.  Pinned at MIN_CHARGE_AMPS (we'll force amps to 6).
    hass.set_amps(MIN_CHARGE_AMPS)

    await _eval(ctrl, soc=SOC_STOP_THRESHOLD - 1,
                meter_power_w=0, battery_power_w=-1500)

    assert ctrl.is_charging is False


@pytest.mark.asyncio
async def test_externally_turned_off_clears_session():
    """Switch turned off externally → controller clears session bookkeeping."""
    ctrl, hass = _make_controller()
    t = await _start_charging(ctrl, hass)
    assert ctrl._start_mode is not None
    # Explicit clock: on a host booted < ~2 min ago the real monotonic
    # clock still sits inside the pending-start grace of the t=1000
    # start, and the off reading was taken for the Wallbox lagging.
    with patch("time.monotonic", return_value=t + 1):
        await _eval(ctrl, soc=92.0)  # the entity confirms the start

    hass.set_switch("off")
    with patch("time.monotonic", return_value=t + 2):
        await _eval(ctrl, soc=92.0)

    assert ctrl.is_charging is False
    assert ctrl._start_mode is None
    assert ctrl._saved_amps is None


# ==================================================================
# Mode control: Disabled / Auto / Manual
# ==================================================================


@pytest.mark.asyncio
async def test_handle_mode_change_disabled_stops_when_charging():
    ctrl, hass = _make_controller()
    await _start_charging(ctrl, hass)

    await ctrl.handle_mode_change("Disabled")

    assert ctrl.is_charging is False
    hass.services.async_call.assert_any_call(
        "homeassistant", "turn_off", {"entity_id": SWITCH_ID},
    )


@pytest.mark.asyncio
async def test_handle_mode_change_disabled_noop_when_idle():
    ctrl, hass = _make_controller()
    await ctrl.handle_mode_change("Disabled")
    assert ctrl.is_charging is False
    hass.services.async_call.assert_not_called()


@pytest.mark.asyncio
async def test_handle_mode_change_manual_starts_at_min_when_idle():
    ctrl, hass = _make_controller()

    with patch("time.monotonic", return_value=1000.0):
        await ctrl.handle_mode_change("Manual")

    assert ctrl.is_charging is True
    assert ctrl._start_mode == StartMode.MANUAL
    assert ctrl.current_amps == MIN_CHARGE_AMPS
    calls = hass.services.async_call.call_args_list
    assert calls[0] == call(
        "number", "set_value",
        {"entity_id": AMPS_ID, "value": MIN_CHARGE_AMPS},
    )
    assert calls[1] == call(
        "homeassistant", "turn_on", {"entity_id": SWITCH_ID},
    )


@pytest.mark.asyncio
async def test_handle_mode_change_manual_noop_when_already_charging():
    ctrl, hass = _make_controller()
    await _start_charging(ctrl, hass)

    await ctrl.handle_mode_change("Manual")

    assert ctrl.is_charging is True
    for c in hass.services.async_call.call_args_list:
        assert c != call(
            "homeassistant", "turn_on", {"entity_id": SWITCH_ID},
        )


@pytest.mark.asyncio
async def test_evaluate_disabled_mode_stops_charging():
    ctrl, hass = _make_controller()
    t = await _start_charging(ctrl, hass)

    with patch("time.monotonic", return_value=t + 10):
        await _eval(ctrl, mode="Disabled")

    assert ctrl.is_charging is False


@pytest.mark.asyncio
async def test_evaluate_disabled_mode_idle_noop():
    ctrl, hass = _make_controller()

    with patch("time.monotonic", return_value=1000.0):
        await _eval(ctrl, mode="Disabled")
    with patch("time.monotonic", return_value=1000.0 + SUSTAIN_SECONDS):
        await _eval(ctrl, mode="Disabled")

    assert ctrl.is_charging is False
    hass.services.async_call.assert_not_called()


@pytest.mark.asyncio
async def test_manual_mode_ignores_soc_stop():
    """Manual mode: SoC below stop + pinned at 6A → KEEPS charging."""
    ctrl, hass = _make_controller()

    with patch("time.monotonic", return_value=1000.0):
        await ctrl.handle_mode_change("Manual")
    assert ctrl.is_charging is True
    assert ctrl.current_amps == MIN_CHARGE_AMPS
    hass.services.async_call.reset_mock()

    with patch("time.monotonic", return_value=2000.0):
        await _eval(
            ctrl,
            soc=SOC_STOP_THRESHOLD - 1,
            battery_power_w=-500,
            meter_power_w=0,
            mode="Manual",
        )

    assert ctrl.is_charging is True
    for c in hass.services.async_call.call_args_list:
        assert c != call(
            "homeassistant", "turn_off", {"entity_id": SWITCH_ID},
        )


@pytest.mark.asyncio
async def test_disabled_force_off_even_when_session_stale():
    """Disabled must turn off the switch even if controller has no
    in-memory session (e.g. fresh after options reload)."""
    ctrl, hass = _make_controller()
    hass.set_switch("on")
    assert ctrl._start_mode is None

    await ctrl.handle_mode_change("Disabled")

    hass.services.async_call.assert_any_call(
        "homeassistant", "turn_off", {"entity_id": SWITCH_ID},
    )
    assert ctrl.is_charging is False


@pytest.mark.asyncio
async def test_evaluate_disabled_force_off_when_session_stale():
    """evaluate(mode=Disabled) turns off even with no in-memory session."""
    ctrl, hass = _make_controller()
    hass.set_switch("on")

    with patch("time.monotonic", return_value=1000.0):
        await _eval(ctrl, mode="Disabled")

    hass.services.async_call.assert_any_call(
        "homeassistant", "turn_off", {"entity_id": SWITCH_ID},
    )


# ==================================================================
# Closed-loop SoC bias (Auto)
# ==================================================================


@pytest.mark.asyncio
async def test_auto_soc_bias_above_target_grows():
    ctrl, hass = _make_controller()
    t = await _start_charging(ctrl, hass)
    assert ctrl.current_amps == MIN_CHARGE_AMPS

    with patch("time.monotonic", return_value=t + REGULATE_INTERVAL_S):
        await _eval(ctrl, soc=TARGET_SOC + 2.0,
                    meter_power_w=0, battery_power_w=0)
    assert ctrl.current_amps == 7


@pytest.mark.asyncio
async def test_auto_soc_bias_below_target_shrinks():
    ctrl, hass = _make_controller()
    t = await _start_charging(ctrl, hass)
    hass.set_amps(12)
    ctrl._last_regulate_time = t

    with patch("time.monotonic", return_value=t + REGULATE_INTERVAL_S):
        await _eval(ctrl, soc=TARGET_SOC - 2.0,
                    meter_power_w=0, battery_power_w=0)
    assert ctrl.current_amps == 11


@pytest.mark.asyncio
async def test_auto_soc_bias_within_deadband_holds():
    ctrl, hass = _make_controller()
    t = await _start_charging(ctrl, hass)
    hass.set_amps(10)
    ctrl._last_regulate_time = t

    with patch("time.monotonic", return_value=t + REGULATE_INTERVAL_S):
        await _eval(ctrl, soc=TARGET_SOC,
                    meter_power_w=0, battery_power_w=0)
    assert ctrl.current_amps == 10


@pytest.mark.asyncio
async def test_manual_mode_no_soc_bias():
    ctrl, hass = _make_controller()

    with patch("time.monotonic", return_value=1000.0):
        await ctrl.handle_mode_change("Manual")
    hass.set_amps(10)
    ctrl._last_regulate_time = 1000.0
    hass.services.async_call.reset_mock()

    with patch("time.monotonic", return_value=1000.0 + REGULATE_INTERVAL_S):
        await _eval(ctrl, soc=TARGET_SOC + 5.0,
                    meter_power_w=0, battery_power_w=0,
                    mode="Manual")
    assert ctrl.current_amps == 10


@pytest.mark.asyncio
async def test_manual_mode_overload_hard_stops():
    ctrl, hass = _make_controller()

    with patch("time.monotonic", return_value=1000.0):
        await ctrl.handle_mode_change("Manual")
    hass.services.async_call.reset_mock()

    with patch("time.monotonic", return_value=2000.0):
        await _eval(
            ctrl,
            consumption_w=MAX_CONSUMPTION_W + 100,
            mode="Manual",
        )

    assert ctrl.is_charging is False
    hass.services.async_call.assert_any_call(
        "homeassistant", "turn_off", {"entity_id": SWITCH_ID},
    )


# ------------------------------------------------------------------
# Pending-start grace (Wallbox cloud flakiness)
# ------------------------------------------------------------------


def _flaky_hass_factory():
    """FakeHass where homeassistant.turn_on raises HomeAssistantError but
    the switch entity stays off (simulates the Wallbox-cloud failure
    mode where the HTTP call errors client-side but the entity is
    *not* updated)."""

    hass = FakeHass(user_amps=32)
    original = hass._service_call

    async def flaky(domain, service, data):
        if (
            domain == "homeassistant"
            and service == "turn_on"
            and data.get("entity_id") == SWITCH_ID
        ):
            raise HomeAssistantError("Error communicating with Wallbox API")
        await original(domain, service, data)

    hass.services.async_call = AsyncMock(side_effect=flaky)
    return hass


@pytest.mark.asyncio
async def test_turn_on_error_does_not_reset_session_within_grace():
    """When turn_on raises and the entity stays off, the controller
    must hold session state and not loop through sustain-arm again."""
    ctrl, _ = _make_controller()
    ctrl._hass = _flaky_hass_factory()

    with patch("time.monotonic", return_value=1000.0):
        await _eval(ctrl)
    with patch("time.monotonic", return_value=1000.0 + SUSTAIN_SECONDS):
        await _eval(ctrl)

    assert ctrl._pending_start_since == 1000.0 + SUSTAIN_SECONDS
    assert ctrl._start_mode == StartMode.AUTO
    assert ctrl.is_charging is False

    with patch("time.monotonic", return_value=1000.0 + SUSTAIN_SECONDS + 5):
        await _eval(ctrl)

    assert ctrl._start_mode == StartMode.AUTO
    assert ctrl._pending_start_since == 1000.0 + SUSTAIN_SECONDS
    assert ctrl._export_sustained_since is None


@pytest.mark.asyncio
async def test_pending_start_clears_when_entity_eventually_confirms():
    """When the Wallbox entity finally reports `on` after a flaky
    turn_on, the controller should confirm and proceed to charging."""
    ctrl, _ = _make_controller()
    hass = _flaky_hass_factory()
    ctrl._hass = hass

    with patch("time.monotonic", return_value=1000.0):
        await _eval(ctrl)
    with patch("time.monotonic", return_value=1000.0 + SUSTAIN_SECONDS):
        await _eval(ctrl)
    assert ctrl._pending_start_since is not None

    hass.set_switch("on")
    with patch("time.monotonic", return_value=1000.0 + SUSTAIN_SECONDS + 20):
        await _eval(ctrl)

    assert ctrl._pending_start_since is None
    assert ctrl.is_charging is True
    assert ctrl._start_mode == StartMode.AUTO


@pytest.mark.asyncio
async def test_pending_start_gives_up_after_grace_window():
    """After PENDING_START_GRACE_S without entity confirmation, the
    controller resets state and re-evaluates from idle."""
    ctrl, _ = _make_controller()
    ctrl._hass = _flaky_hass_factory()

    with patch("time.monotonic", return_value=1000.0):
        await _eval(ctrl)
    with patch("time.monotonic", return_value=1000.0 + SUSTAIN_SECONDS):
        await _eval(ctrl)
    pending_t0 = ctrl._pending_start_since

    with patch("time.monotonic",
               return_value=pending_t0 + PENDING_START_GRACE_S + 1):
        await _eval(ctrl, meter_power_w=0, battery_power_w=0)

    assert ctrl._pending_start_since is None
    assert ctrl._start_mode is None


@pytest.mark.asyncio
async def test_update_entity_called_during_pending():
    """While pending, controller should periodically nudge HA to repoll."""
    ctrl, _ = _make_controller()
    hass = _flaky_hass_factory()
    ctrl._hass = hass

    with patch("time.monotonic", return_value=1000.0):
        await _eval(ctrl)
    with patch("time.monotonic", return_value=1000.0 + SUSTAIN_SECONDS):
        await _eval(ctrl)
    initial_refreshes = sum(
        1 for c in hass.services.async_call.call_args_list
        if c.args[:2] == ("homeassistant", "update_entity")
    )

    with patch("time.monotonic", return_value=1000.0 + SUSTAIN_SECONDS + 5):
        await _eval(ctrl)
    mid_refreshes = sum(
        1 for c in hass.services.async_call.call_args_list
        if c.args[:2] == ("homeassistant", "update_entity")
    )
    assert mid_refreshes == initial_refreshes

    with patch("time.monotonic", return_value=1000.0 + SUSTAIN_SECONDS + 25):
        await _eval(ctrl)
    late_refreshes = sum(
        1 for c in hass.services.async_call.call_args_list
        if c.args[:2] == ("homeassistant", "update_entity")
    )
    assert late_refreshes == initial_refreshes + 1


@pytest.mark.asyncio
async def test_set_amps_swallows_homeassistant_error():
    """set_value failures must not propagate — controller continues."""
    ctrl, _ = _make_controller()
    hass = FakeHass(user_amps=32)

    async def raise_on_set(domain, service, data):
        if domain == "number" and service == "set_value":
            raise HomeAssistantError("amps service failed")

    hass.services.async_call = AsyncMock(side_effect=raise_on_set)
    ctrl._hass = hass

    await ctrl._set_amps(10)


# ==================================================================
# Wallbox status entity — stop when car not drawing
# ==================================================================


@pytest.mark.asyncio
async def test_status_no_demand_sustained_stops_charging():
    """status='waiting for car demand' for the full sustain → stop."""
    ctrl, hass = _make_controller(with_status=True)
    t = await _start_charging(ctrl, hass)
    hass.set_status("Waiting for car demand")

    with patch("time.monotonic", return_value=t + 1):
        await _eval(ctrl)
    assert ctrl.is_charging is True  # armed, not yet stopped

    with patch("time.monotonic",
               return_value=t + 1 + STATUS_NO_DEMAND_SUSTAIN_S):
        await _eval(ctrl)

    assert ctrl.is_charging is False
    hass.services.async_call.assert_any_call(
        "homeassistant", "turn_off", {"entity_id": SWITCH_ID},
    )


@pytest.mark.asyncio
async def test_status_no_demand_resets_arm_when_car_resumes():
    """If status flips back before sustain elapses, don't stop."""
    ctrl, hass = _make_controller(with_status=True)
    t = await _start_charging(ctrl, hass)
    hass.set_status("Waiting for car demand")

    with patch("time.monotonic", return_value=t + 1):
        await _eval(ctrl)
    assert ctrl._no_demand_since is not None

    hass.set_status("Charging")
    with patch("time.monotonic",
               return_value=t + 1 + STATUS_NO_DEMAND_SUSTAIN_S + 10):
        await _eval(ctrl)

    assert ctrl.is_charging is True
    assert ctrl._no_demand_since is None


@pytest.mark.asyncio
async def test_status_other_state_does_not_stop():
    """Active states like 'Charging' must never trigger the stop."""
    ctrl, hass = _make_controller(with_status=True)
    t = await _start_charging(ctrl, hass)
    hass.set_status("Charging")

    with patch("time.monotonic",
               return_value=t + STATUS_NO_DEMAND_SUSTAIN_S + 30):
        await _eval(ctrl)

    assert ctrl.is_charging is True
    assert ctrl._no_demand_since is None


@pytest.mark.asyncio
async def test_status_unknown_does_not_stop():
    """Unknown / unavailable status must not trigger the stop."""
    ctrl, hass = _make_controller(with_status=True)
    t = await _start_charging(ctrl, hass)
    hass.set_status("unknown")

    with patch("time.monotonic",
               return_value=t + STATUS_NO_DEMAND_SUSTAIN_S + 30):
        await _eval(ctrl)

    assert ctrl.is_charging is True


@pytest.mark.asyncio
async def test_status_match_is_case_insensitive():
    """Wallbox capitalization shouldn't matter."""
    ctrl, hass = _make_controller(with_status=True)
    t = await _start_charging(ctrl, hass)
    hass.set_status("WAITING FOR CAR DEMAND")

    with patch("time.monotonic", return_value=t + 1):
        await _eval(ctrl)
    with patch("time.monotonic",
               return_value=t + 1 + STATUS_NO_DEMAND_SUSTAIN_S):
        await _eval(ctrl)

    assert ctrl.is_charging is False


@pytest.mark.asyncio
async def test_no_status_entity_skips_check():
    """Without a status entity configured, the branch is a no-op."""
    ctrl, hass = _make_controller(with_status=False)
    t = await _start_charging(ctrl, hass)
    # Even if some other entity has 'waiting for car demand', controller
    # doesn't read it.
    with patch("time.monotonic",
               return_value=t + STATUS_NO_DEMAND_SUSTAIN_S + 30):
        await _eval(ctrl)

    assert ctrl.is_charging is True


# ---------------------------------------------------------------------
# Force Charge mode: start now at 32A, then never touch the amperage
# ---------------------------------------------------------------------

FORCE = "Force Charge"


def _set_amps_calls(hass):
    """Every number.set_value call the controller issued."""
    return [
        c for c in hass.services.async_call.call_args_list
        if c.args[:2] == ("number", "set_value")
    ]


async def _force_start(ctrl, hass, user_amps_after: int | None = None):
    """Select Force at t=1000 and forget the start's own calls.

    ``user_amps_after`` simulates the user changing the current from
    the Wallbox app once the session is running.
    """
    with patch("time.monotonic", return_value=1000.0):
        await ctrl.handle_mode_change(FORCE)
    assert ctrl.current_amps == FULL_POWER_AMPS
    if user_amps_after is not None:
        hass.set_amps(user_amps_after)
    hass.services.async_call.reset_mock()


def test_ev_modes_match_enum():
    """EV_MODES and EvMode must stay in sync — a typo would silently
    degrade Force Charge to Auto via _mode_from_str's fallback."""
    from custom_components.beem_ai.const import EV_MODES

    assert {m.value for m in EvMode} == set(EV_MODES)


@pytest.mark.asyncio
async def test_force_starts_at_full_power():
    """Selecting Force while idle sets 32A, then turns on."""
    ctrl, hass = _make_controller(user_amps=20)

    with patch("time.monotonic", return_value=1000.0):
        await ctrl.handle_mode_change(FORCE)

    assert ctrl.is_charging is True
    assert ctrl._start_mode == StartMode.FORCE
    assert ctrl.current_amps == FULL_POWER_AMPS == 32
    assert ctrl._saved_amps is None
    calls = [c.args[:2] for c in hass.services.async_call.call_args_list]
    assert calls.index(("number", "set_value")) < calls.index(
        ("homeassistant", "turn_on")
    )


@pytest.mark.asyncio
async def test_force_start_already_at_full_power_writes_nothing():
    ctrl, hass = _make_controller(user_amps=32)

    with patch("time.monotonic", return_value=1000.0):
        await ctrl.handle_mode_change(FORCE)

    assert ctrl.is_charging is True
    assert _set_amps_calls(hass) == []


@pytest.mark.asyncio
async def test_force_on_running_session_raises_to_full_power():
    """Force selected over a live Auto session (6A) goes to 32A."""
    ctrl, hass = _make_controller(user_amps=32)
    await _start_charging(ctrl, hass)
    assert ctrl.current_amps == MIN_CHARGE_AMPS

    await ctrl.handle_mode_change(FORCE)

    assert ctrl._start_mode == StartMode.FORCE
    assert ctrl.current_amps == FULL_POWER_AMPS


@pytest.mark.asyncio
async def test_force_starts_below_target_soc():
    """Force ignores the SoC gate entirely (the user's 30%-car case)."""
    ctrl, hass = _make_controller(user_amps=16)
    await _force_start(ctrl, hass)

    with patch("time.monotonic", return_value=1005.0):
        await _eval(ctrl, soc=30.0, mode=FORCE)

    assert ctrl.is_charging is True
    assert ctrl.current_amps == FULL_POWER_AMPS
    assert _set_amps_calls(hass) == []


@pytest.mark.asyncio
async def test_force_holds_user_amps_with_large_headroom():
    """Big export would ramp up in Auto — Force holds whatever the
    user set in the Wallbox app after the start."""
    ctrl, hass = _make_controller(user_amps=16)
    await _force_start(ctrl, hass, user_amps_after=16)

    with patch("time.monotonic", return_value=1000.0 + REGULATE_INTERVAL_S * 5):
        await _eval(ctrl, meter_power_w=-6000.0, mode=FORCE)

    assert ctrl.current_amps == 16
    assert _set_amps_calls(hass) == []


@pytest.mark.asyncio
async def test_force_holds_amps_on_heavy_import():
    """Emergency shrink must not leak past the Force short-circuit."""
    ctrl, hass = _make_controller(user_amps=16)
    await _force_start(ctrl, hass, user_amps_after=16)

    with patch("time.monotonic", return_value=1005.0):
        await _eval(
            ctrl,
            meter_power_w=EMERGENCY_SHRINK_W + 1000.0,
            battery_power_w=0.0,
            mode=FORCE,
        )

    assert ctrl.is_charging is True
    assert ctrl.current_amps == 16
    assert _set_amps_calls(hass) == []


@pytest.mark.asyncio
async def test_force_ignores_no_demand_status():
    """A slow-to-wake car must not be cut off 60s after a Force start."""
    ctrl, hass = _make_controller(user_amps=16, with_status=True)
    await _force_start(ctrl, hass)

    hass.set_status("Waiting for car demand")
    for t in (1005.0, 1005.0 + STATUS_NO_DEMAND_SUSTAIN_S + 30):
        with patch("time.monotonic", return_value=t):
            await _eval(ctrl, mode=FORCE)

    assert ctrl.is_charging is True
    assert _set_amps_calls(hass) == []


@pytest.mark.asyncio
async def test_force_keeps_charging_on_overload():
    """Force accepts going over the 7kW household limit — no stop, no trim."""
    ctrl, hass = _make_controller(user_amps=32)
    await _force_start(ctrl, hass)

    for t in (1005.0, 1005.0 + REGULATE_INTERVAL_S * 3):
        with patch("time.monotonic", return_value=t):
            await _eval(ctrl, consumption_w=MAX_CONSUMPTION_W + 2000, mode=FORCE)

    assert ctrl.is_charging is True
    assert ctrl.current_amps == 32
    assert _set_amps_calls(hass) == []


@pytest.mark.asyncio
async def test_force_then_disabled_restores_nothing():
    """Leaving Force must not write an amperage back over the user's."""
    ctrl, hass = _make_controller(user_amps=16)
    # User changes the current from the Wallbox app.
    await _force_start(ctrl, hass, user_amps_after=24)

    await ctrl.handle_mode_change("Disabled")

    assert ctrl.is_charging is False
    assert hass._amps == 24
    assert _set_amps_calls(hass) == []


@pytest.mark.asyncio
async def test_auto_session_switched_to_force_drops_saved_amps():
    """Entering Force from a live Auto session forgets saved amps, so a
    later stop leaves whatever the user set in the Wallbox app."""
    ctrl, hass = _make_controller(user_amps=32)
    await _start_charging(ctrl, hass)
    assert ctrl._saved_amps == 32

    await ctrl.handle_mode_change(FORCE)
    assert ctrl._saved_amps is None
    assert ctrl._start_mode == StartMode.FORCE

    hass.set_amps(24)
    await ctrl.stop()

    assert ctrl.is_charging is False
    assert hass._amps == 24


@pytest.mark.asyncio
async def test_force_idle_after_external_off_does_not_restart():
    """Force is one-shot: an externally stopped session stays stopped."""
    ctrl, hass = _make_controller(user_amps=16)
    await _force_start(ctrl, hass)
    hass.set_switch("off")
    ctrl._pending_start_since = None

    with patch("time.monotonic", return_value=2000.0):
        await _eval(ctrl, mode=FORCE)

    assert ctrl.is_charging is False
    assert hass.services.async_call.call_args_list == []


@pytest.mark.asyncio
async def test_force_adopted_session_keeps_user_amps():
    """A charge found running in Force (HA restart, a resume from the
    Wallbox app) is adopted as-is — no jump to 32A."""
    ctrl, hass = _make_controller(user_amps=16)
    hass.set_switch("on")

    with patch("time.monotonic", return_value=1000.0):
        await _eval(ctrl, mode=FORCE)

    assert ctrl._start_mode == StartMode.FORCE
    assert ctrl.current_amps == 16
    assert _set_amps_calls(hass) == []


@pytest.mark.asyncio
async def test_pending_start_survives_options_reload():
    """Selecting a mode writes config entry options, which re-enters
    _setup_ev_charger.  The pending-start window must survive it,
    otherwise a slow Wallbox turn_on is abandoned and never retried."""
    from custom_components.beem_ai.coordinator import BeemAICoordinator
    from custom_components.beem_ai.const import (
        OPT_EV_CHARGER_POWER,
        OPT_EV_CHARGER_STATUS,
        OPT_EV_CHARGER_TOGGLE,
    )

    coord = object.__new__(BeemAICoordinator)
    coord.hass = FakeHass()
    coord._ev_charger = None
    options = {
        OPT_EV_CHARGER_TOGGLE: SWITCH_ID,
        OPT_EV_CHARGER_POWER: AMPS_ID,
        OPT_EV_CHARGER_STATUS: "",
    }
    coord._setup_ev_charger(options)
    ctrl = coord._ev_charger
    assert ctrl is not None

    with patch("time.monotonic", return_value=1000.0):
        await ctrl.handle_mode_change(FORCE)
    ctrl._hass.set_switch("off")  # Wallbox hasn't caught up yet
    assert ctrl._pending_start_since is not None

    coord._setup_ev_charger(options)

    assert coord._ev_charger is ctrl
    assert ctrl._pending_start_since is not None
    assert ctrl._start_mode == StartMode.FORCE


@pytest.mark.asyncio
async def test_setup_ev_charger_reconfigures_on_entity_change():
    """Changed entity IDs still reconfigure (and clear the session)."""
    from custom_components.beem_ai.coordinator import BeemAICoordinator
    from custom_components.beem_ai.const import (
        OPT_EV_CHARGER_POWER,
        OPT_EV_CHARGER_STATUS,
        OPT_EV_CHARGER_TOGGLE,
    )

    coord = object.__new__(BeemAICoordinator)
    coord.hass = FakeHass()
    coord._ev_charger = None
    coord._setup_ev_charger({
        OPT_EV_CHARGER_TOGGLE: SWITCH_ID,
        OPT_EV_CHARGER_POWER: AMPS_ID,
        OPT_EV_CHARGER_STATUS: "",
    })
    ctrl = coord._ev_charger
    ctrl._start_mode = StartMode.FORCE

    coord._setup_ev_charger({
        OPT_EV_CHARGER_TOGGLE: "switch.other_charger",
        OPT_EV_CHARGER_POWER: AMPS_ID,
        OPT_EV_CHARGER_STATUS: "",
    })

    assert coord._ev_charger is ctrl
    assert ctrl._toggle_entity_id == "switch.other_charger"
    assert ctrl._start_mode is None


# ---------------------------------------------------------------------
# Wallbox schedule (Auto): a charge the Wallbox's own schedule starts is
# raised to 32A once, then left alone exactly like Force Charge
# ---------------------------------------------------------------------

RESUME_ID = "button.ev_charger_resume_schedule"

# A night tick: no sun, the whole house (car included) on the grid,
# battery well under the EV floor — everything Auto would act on.
NIGHT = dict(
    soc=30.0,
    meter_power_w=MAX_CONSUMPTION_W + 2000.0,
    battery_power_w=0.0,
    solar_power_w=0.0,
    consumption_w=MAX_CONSUMPTION_W + 2000.0,
)
# A quiet night tick: importing, but under every stop rule — a piloted
# session survives it (only the amps move).
QUIET_NIGHT = dict(
    soc=80.0,
    meter_power_w=2500.0,
    battery_power_w=0.0,
    solar_power_w=0.0,
    consumption_w=2500.0,
)


def _schedule_controller(user_amps=10, resume=False):
    """Controller with a status entity, the charger plugged in and
    waiting for its schedule.  ``user_amps=10`` stands for whatever a
    previous solar session left on the Wallbox."""
    ctrl, hass = _make_controller(user_amps=user_amps, with_status=True)
    if resume:
        ctrl.resume_schedule_entity_id = RESUME_ID
    hass.set_status("Scheduled")
    return ctrl, hass


async def _schedule_fires(ctrl, hass, t=1000.0):
    """One idle tick in 'Scheduled', then the Wallbox starts by itself."""
    with patch("time.monotonic", return_value=t):
        await _eval(ctrl, **NIGHT)
    hass.set_switch("on")
    hass.set_status("Charging")
    with patch("time.monotonic", return_value=t + 5):
        await _eval(ctrl, **NIGHT)


def _press_calls(hass):
    return [
        c for c in hass.services.async_call.call_args_list
        if c.args[:2] == ("button", "press")
    ]


def _service_names(hass):
    return [c.args[:2] for c in hass.services.async_call.call_args_list]


@pytest.mark.asyncio
async def test_schedule_start_is_raised_to_full_power():
    ctrl, hass = _schedule_controller(user_amps=10)

    await _schedule_fires(ctrl, hass)

    assert ctrl.is_charging is True
    assert ctrl._start_mode == StartMode.SCHEDULE
    assert ctrl.current_amps == FULL_POWER_AMPS == 32
    assert ctrl._saved_amps is None
    assert _service_names(hass) == [("number", "set_value")]


@pytest.mark.asyncio
async def test_schedule_session_is_hands_off_through_the_night():
    """SoC floor, 7 kW overload, emergency shrink, a car that is slow
    to draw: none of them touch a scheduled charge."""
    ctrl, hass = _schedule_controller()
    await _schedule_fires(ctrl, hass)
    hass.services.async_call.reset_mock()

    hass.set_status("Waiting for car demand")
    for t in (1010.0, 1100.0, 1200.0, 1000.0 + STATUS_NO_DEMAND_SUSTAIN_S * 5):
        with patch("time.monotonic", return_value=t):
            await _eval(ctrl, **NIGHT)

    assert ctrl.is_charging is True
    assert ctrl.current_amps == 32
    assert hass.services.async_call.call_args_list == []
    assert ctrl.is_hands_off("Auto") is True


@pytest.mark.asyncio
async def test_schedule_session_keeps_the_users_amps_after_the_start():
    """32A is set once; lowering it from the Wallbox app sticks."""
    ctrl, hass = _schedule_controller()
    await _schedule_fires(ctrl, hass)
    hass.set_amps(16)
    hass.services.async_call.reset_mock()

    with patch("time.monotonic", return_value=1200.0):
        await _eval(ctrl, meter_power_w=-6000.0)

    assert ctrl.current_amps == 16
    assert hass.services.async_call.call_args_list == []


@pytest.mark.asyncio
async def test_schedule_session_ends_with_the_wallbox():
    """The window closes: the Wallbox stops itself and goes back to
    Scheduled.  Nothing is written back."""
    ctrl, hass = _schedule_controller()
    await _schedule_fires(ctrl, hass)
    hass.services.async_call.reset_mock()

    hass.set_switch("off")
    hass.set_status("Scheduled")
    with patch("time.monotonic", return_value=5000.0):
        await _eval(ctrl, **NIGHT)

    assert ctrl._start_mode is None
    assert ctrl.current_amps == 32
    assert hass.services.async_call.call_args_list == []


# The Wallbox off for now: its load management queued the charge, or its
# cloud dropped out (switch and status unavailable).
BREAKS = [
    ("off", "Waiting in queue by Power Boost"),
    ("unavailable", "unavailable"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("switch, status", BREAKS)
async def test_schedule_session_survives_a_break(switch, status):
    """2/11 22:32: Power Boost queued the scheduled charge for 90 s (the
    heater on, ~9.6 kW).  Seen as over, its return was taken for a user's
    resume: trimmed to 6A, stopped, and left paused all night."""
    ctrl, hass = _schedule_controller()
    await _schedule_fires(ctrl, hass)
    hass.services.async_call.reset_mock()

    hass.set_switch(switch)
    hass.set_status(status)
    for t in (1100.0, 1105.0, 1190.0):
        with patch("time.monotonic", return_value=t):
            await _eval(ctrl, **NIGHT)
    # Unseen, the car may still draw: the heater keeps its place.
    assert ctrl.is_hands_off("Auto") is (switch == "unavailable")
    hass.set_switch("on")
    hass.set_status("Charging")
    with patch("time.monotonic", return_value=1195.0):
        await _eval(ctrl, **NIGHT)

    assert ctrl._start_mode == StartMode.SCHEDULE
    assert ctrl.current_amps == 32
    assert ctrl.is_hands_off("Auto") is True
    assert hass.services.async_call.call_args_list == []


@pytest.mark.asyncio
@pytest.mark.parametrize("switch, status", BREAKS)
async def test_schedule_start_seen_after_a_break_is_the_schedule(
    switch, status,
):
    ctrl, hass = _schedule_controller()
    with patch("time.monotonic", return_value=1000.0):
        await _eval(ctrl, **NIGHT)  # idle in Scheduled
    hass.set_switch(switch)
    hass.set_status(status)
    with patch("time.monotonic", return_value=1005.0):
        await _eval(ctrl, **NIGHT)
    hass.set_switch("on")
    hass.set_status("Charging")
    with patch("time.monotonic", return_value=1010.0):
        await _eval(ctrl, **NIGHT)

    assert ctrl._start_mode == StartMode.SCHEDULE


@pytest.mark.asyncio
async def test_unplugged_car_ends_the_session():
    """3/11 07:39: unplugged, the switch went unavailable but the status
    read Ready — over, not a break."""
    ctrl, hass = _schedule_controller()
    await _schedule_fires(ctrl, hass)

    hass.set_switch("unavailable")
    hass.set_status("Ready")
    with patch("time.monotonic", return_value=1100.0):
        await _eval(ctrl, **NIGHT)

    assert ctrl._start_mode is None


@pytest.mark.asyncio
@pytest.mark.parametrize("unplugged", ["Ready", "Disconnected"])
@pytest.mark.parametrize("offpeak, expected", [
    (True, StartMode.SCHEDULE),
    (False, StartMode.MANUAL),  # daytime: piloted, 7 kW trim kept
])
async def test_plugged_in_inside_the_window_is_the_schedule(
    unplugged, offpeak, expected,
):
    """27/12 00:38: Ready → Charging, no "Scheduled" between."""
    ctrl, hass = _schedule_controller(user_amps=32)
    hass.set_switch("unavailable")
    hass.set_status(unplugged)
    with patch("time.monotonic", return_value=1000.0):
        await _eval(ctrl, offpeak=offpeak, **NIGHT)
    hass.set_switch("on")
    hass.set_status("Charging")
    with patch("time.monotonic", return_value=1005.0):
        await _eval(ctrl, offpeak=offpeak, **NIGHT)

    assert ctrl._start_mode == expected
    assert (ctrl.current_amps == 32) is offpeak
    assert ctrl.is_hands_off("Auto") is offpeak


@pytest.mark.asyncio
async def test_resume_after_a_pause_is_still_piloted():
    """A resume from 'Paused' (the user, from the Wallbox app) is not
    the schedule: Auto keeps piloting it."""
    ctrl, hass = _schedule_controller(user_amps=32)
    hass.set_status("Paused")
    with patch("time.monotonic", return_value=1000.0):
        await _eval(ctrl, **NIGHT)
    hass.set_switch("on")
    hass.set_status("Charging")
    with patch("time.monotonic", return_value=1005.0):
        await _eval(ctrl, **NIGHT)

    assert ctrl._start_mode == StartMode.MANUAL
    assert ctrl.current_amps < 32  # overload trim
    assert ctrl.is_hands_off("Auto") is False


@pytest.mark.asyncio
async def test_own_solar_start_from_scheduled_is_piloted():
    """BeemAI starting a solar session while the Wallbox waits for its
    schedule is our session, not the schedule's."""
    ctrl, hass = _schedule_controller(user_amps=32)

    t = await _start_charging(ctrl, hass)
    hass.set_status("Charging")
    with patch("time.monotonic", return_value=t + 1):
        await _eval(ctrl)

    assert ctrl._start_mode == StartMode.AUTO
    assert ctrl.current_amps < FULL_POWER_AMPS
    assert ctrl._saved_amps == 32


@pytest.mark.asyncio
async def test_schedule_detection_needs_the_status_entity():
    ctrl, hass = _make_controller(user_amps=10, with_status=False)
    with patch("time.monotonic", return_value=1000.0):
        await _eval(ctrl, **QUIET_NIGHT)
    hass.set_switch("on")
    with patch("time.monotonic", return_value=1005.0):
        await _eval(ctrl, **QUIET_NIGHT)

    assert ctrl._start_mode == StartMode.MANUAL
    assert ctrl.current_amps < 10  # piloted down, not raised


@pytest.mark.asyncio
async def test_schedule_start_in_manual_mode_is_piloted():
    """Only Auto defers to the schedule."""
    ctrl, hass = _schedule_controller()
    with patch("time.monotonic", return_value=1000.0):
        await _eval(ctrl, mode="Manual", **QUIET_NIGHT)
    hass.set_switch("on")
    hass.set_status("Charging")
    with patch("time.monotonic", return_value=1005.0):
        await _eval(ctrl, mode="Manual", **QUIET_NIGHT)

    assert ctrl._start_mode == StartMode.MANUAL
    assert ctrl.current_amps < 10


@pytest.mark.asyncio
async def test_schedule_session_switched_to_manual_is_piloted():
    """Manual takes the session over: its overload stop applies."""
    ctrl, hass = _schedule_controller()
    await _schedule_fires(ctrl, hass)

    with patch("time.monotonic", return_value=1100.0):
        await _eval(ctrl, mode="Manual", **NIGHT)

    assert ctrl.is_charging is False


@pytest.mark.asyncio
async def test_schedule_session_disabled_stops_it():
    ctrl, hass = _schedule_controller()
    await _schedule_fires(ctrl, hass)

    await ctrl.handle_mode_change("Disabled")

    assert ctrl.is_charging is False
    assert ctrl.current_amps == 32  # nothing saved, nothing restored


# ---- Handing the charger back to its schedule ------------------------


async def _solar_session_hits_soc_floor(ctrl, hass, mode="Auto"):
    """A piloted session pinned at 6A whose battery drops under the
    floor — the Auto SoC stop."""
    t = await _start_charging(ctrl, hass)
    hass.set_status("Charging")
    with patch("time.monotonic", return_value=t + 1):
        await _eval(ctrl, soc=SOC_STOP_THRESHOLD - 1, mode=mode,
                    meter_power_w=0.0)
    return t + 1


@pytest.mark.asyncio
async def test_auto_stop_hands_back_to_schedule():
    ctrl, hass = _schedule_controller(user_amps=32, resume=True)

    t = await _solar_session_hits_soc_floor(ctrl, hass)

    assert ctrl.is_charging is False
    # Pause first; the user's amps and the schedule once the pause shows.
    assert _press_calls(hass) == []
    assert hass._amps == MIN_CHARGE_AMPS
    with patch("time.monotonic", return_value=t + 5):
        await _eval(ctrl, **NIGHT)
    assert hass._amps == 32
    assert _press_calls(hass) == [
        call("button", "press", {"entity_id": RESUME_ID}),
    ]
    with patch("time.monotonic", return_value=t + 10):
        await _eval(ctrl, **NIGHT)
    assert len(_press_calls(hass)) == 1  # once per stop


@pytest.mark.asyncio
async def test_hand_back_waits_for_a_late_pause():
    """2/11 22:35: "Resume schedule" pressed with the pause was lost —
    the pause showed 11 s later and the Wallbox stayed paused all night,
    the schedule window open.  Pressed once the pause shows, the
    schedule takes the charge back, at full power."""
    ctrl, hass = _schedule_controller(user_amps=32, resume=True)
    t = await _start_charging(ctrl, hass)
    hass.set_status("Charging")
    _wallbox_keeps_it_on(hass)
    with patch("time.monotonic", return_value=t + 5):
        await _eval(ctrl, soc=SOC_STOP_THRESHOLD - 1, meter_power_w=0.0)
    with patch("time.monotonic", return_value=t + 10):  # still reads on
        await _eval(ctrl, **QUIET_NIGHT)
    assert _press_calls(hass) == []

    hass.set_switch("off")
    hass.set_status("Paused")
    with patch("time.monotonic", return_value=t + 15):
        await _eval(ctrl, **QUIET_NIGHT)
    assert len(_press_calls(hass)) == 1

    hass.set_switch("on")  # the open window picks it up at once
    hass.set_status("Charging")
    with patch("time.monotonic", return_value=t + 20):
        await _eval(ctrl, **NIGHT)
    assert ctrl._start_mode == StartMode.SCHEDULE
    assert ctrl.current_amps == 32
    assert ctrl.is_hands_off("Auto") is True


@pytest.mark.asyncio
async def test_no_button_configured_presses_nothing():
    ctrl, hass = _schedule_controller(user_amps=32, resume=False)

    await _solar_session_hits_soc_floor(ctrl, hass)

    assert ctrl.is_charging is False
    assert _press_calls(hass) == []


@pytest.mark.asyncio
async def test_resume_schedule_failure_is_tolerated():
    ctrl, hass = _schedule_controller(user_amps=32, resume=True)
    real_call = hass._service_call

    async def flaky(domain, service, data):
        if domain == "button":
            raise HomeAssistantError("Error communicating with Wallbox API")
        await real_call(domain, service, data)

    hass.services.async_call.side_effect = flaky

    t = await _solar_session_hits_soc_floor(ctrl, hass)
    with patch("time.monotonic", return_value=t + 5):
        await _eval(ctrl, **NIGHT)  # the press, on the first idle tick

    assert ctrl.is_charging is False


@pytest.mark.asyncio
async def test_manual_stop_does_not_hand_back():
    ctrl, hass = _schedule_controller(user_amps=32, resume=True)
    with patch("time.monotonic", return_value=1000.0):
        await ctrl.handle_mode_change("Manual")
    hass.set_status("Charging")

    with patch("time.monotonic", return_value=1005.0):
        await _eval(ctrl, mode="Manual",
                    consumption_w=MAX_CONSUMPTION_W + 500)

    assert ctrl.is_charging is False
    assert _press_calls(hass) == []


@pytest.mark.asyncio
async def test_user_stops_do_not_hand_back():
    """Disabled and the master switch mean off — not 'off until the
    schedule says otherwise'."""
    for stop in ("Disabled", "master"):
        ctrl, hass = _schedule_controller(user_amps=32, resume=True)
        await _start_charging(ctrl, hass)

        if stop == "Disabled":
            await ctrl.handle_mode_change("Disabled")
        else:
            await ctrl.stop()

        assert ctrl.is_charging is False
        assert _press_calls(hass) == [], stop


@pytest.mark.asyncio
async def test_selecting_auto_hands_an_idle_charger_back():
    """Disabled paused the charger, which took it off its schedule."""
    ctrl, hass = _schedule_controller(resume=True)
    hass.set_status("Paused")

    await ctrl.handle_mode_change("Auto")

    assert _press_calls(hass) == [
        call("button", "press", {"entity_id": RESUME_ID}),
    ]


@pytest.mark.asyncio
async def test_selecting_auto_leaves_a_running_charge_alone():
    """Resuming the schedule outside its window would stop the charge."""
    ctrl, hass = _schedule_controller(resume=True)
    with patch("time.monotonic", return_value=1000.0):
        await ctrl.handle_mode_change("Manual")

    await ctrl.handle_mode_change("Auto")

    assert ctrl.is_charging is True
    assert _press_calls(hass) == []


@pytest.mark.asyncio
async def test_hand_back_inside_the_window_is_the_schedule():
    """Resuming the schedule while its window is open restarts the
    charge from 'Paused' — that is the schedule, not a user resume, so
    it is honoured at 32A rather than piloted (and stopped) again."""
    ctrl, hass = _schedule_controller(user_amps=32, resume=True)
    t = await _solar_session_hits_soc_floor(ctrl, hass)
    hass.set_amps(10)  # say the session left a lower current

    hass.set_status("Paused")  # our pause landed
    with patch("time.monotonic", return_value=t + 5):
        await _eval(ctrl, **NIGHT)
    hass.set_switch("on")  # the schedule picks it up
    hass.set_status("Charging")
    with patch("time.monotonic", return_value=t + 10):
        await _eval(ctrl, **NIGHT)

    assert ctrl._start_mode == StartMode.SCHEDULE
    assert ctrl.current_amps == 32
    assert ctrl._handed_back is False


@pytest.mark.asyncio
async def test_switch_still_on_after_our_pause_is_not_the_schedule():
    """The Wallbox cloud can report 'on' for a few ticks after a pause
    (or the pause failed).  Without an idle tick in between, that must
    not turn into a 32A hands-off session."""
    ctrl, hass = _schedule_controller(user_amps=32, resume=True)
    t = await _solar_session_hits_soc_floor(ctrl, hass)
    hass.set_switch("on")  # stale / failed pause
    hass.services.async_call.reset_mock()

    with patch("time.monotonic", return_value=t + 5):
        await _eval(ctrl, **NIGHT)

    assert ctrl._start_mode != StartMode.SCHEDULE
    assert call(
        "number", "set_value", {"entity_id": AMPS_ID, "value": 32},
    ) not in hass.services.async_call.call_args_list


@pytest.mark.asyncio
async def test_own_start_clears_the_hand_back():
    ctrl, hass = _schedule_controller(user_amps=32, resume=True)
    hass.set_status("Paused")
    await ctrl.handle_mode_change("Auto")
    assert ctrl._handed_back is True

    await _start_charging(ctrl, hass)

    assert ctrl._handed_back is False
    assert ctrl._start_mode == StartMode.AUTO


@pytest.mark.asyncio
async def test_setup_ev_charger_assigns_resume_button_without_reset():
    """The button is plain configuration: changing it must not clear a
    live session the way an entity change does."""
    from custom_components.beem_ai.coordinator import BeemAICoordinator
    from custom_components.beem_ai.const import (
        OPT_EV_CHARGER_POWER,
        OPT_EV_CHARGER_RESUME_SCHEDULE,
        OPT_EV_CHARGER_TOGGLE,
    )

    coord = object.__new__(BeemAICoordinator)
    coord.hass = FakeHass()
    coord._ev_charger = None
    options = {
        OPT_EV_CHARGER_TOGGLE: SWITCH_ID,
        OPT_EV_CHARGER_POWER: AMPS_ID,
        OPT_EV_CHARGER_RESUME_SCHEDULE: RESUME_ID,
    }
    coord._setup_ev_charger(options)
    ctrl = coord._ev_charger
    assert ctrl.resume_schedule_entity_id == RESUME_ID
    ctrl._start_mode = StartMode.SCHEDULE

    coord._setup_ev_charger(dict(options, **{OPT_EV_CHARGER_RESUME_SCHEDULE: ""}))

    assert coord._ev_charger is ctrl
    assert ctrl.resume_schedule_entity_id is None
    assert ctrl._start_mode == StartMode.SCHEDULE


# ---- Follow Wallbox Schedule switch off: the previous Auto behaviour --


@pytest.mark.asyncio
async def test_not_following_schedule_pilots_a_scheduled_start():
    ctrl, hass = _schedule_controller(user_amps=10, resume=True)
    ctrl.follow_schedule = False

    with patch("time.monotonic", return_value=1000.0):
        await _eval(ctrl, **QUIET_NIGHT)
    hass.set_switch("on")
    hass.set_status("Charging")
    with patch("time.monotonic", return_value=1005.0):
        await _eval(ctrl, **QUIET_NIGHT)

    assert ctrl._start_mode == StartMode.MANUAL
    assert ctrl.current_amps < 10  # piloted down, never raised to 32
    assert ctrl.is_hands_off("Auto") is False


@pytest.mark.asyncio
async def test_not_following_schedule_never_presses_resume():
    ctrl, hass = _schedule_controller(user_amps=32, resume=True)
    ctrl.follow_schedule = False

    t = await _solar_session_hits_soc_floor(ctrl, hass)
    assert ctrl.is_charging is False
    hass.set_status("Paused")
    with patch("time.monotonic", return_value=t + 5):
        await _eval(ctrl, **NIGHT)
    await ctrl.handle_mode_change("Auto")
    await ctrl.resume_schedule_if_idle()

    assert _press_calls(hass) == []
    assert ctrl._handed_back is False


@pytest.mark.asyncio
async def test_turning_follow_off_mid_session_hands_it_to_auto_rules():
    """Judged live: the next tick pilots the scheduled charge again —
    here the 7 kW rule trims it."""
    ctrl, hass = _schedule_controller()
    await _schedule_fires(ctrl, hass)
    assert ctrl.current_amps == 32

    ctrl.follow_schedule = False
    with patch("time.monotonic", return_value=1100.0):
        await _eval(ctrl, **dict(NIGHT, soc=80.0,
                                 consumption_w=MAX_CONSUMPTION_W + 500.0))

    assert ctrl.is_hands_off("Auto") is False
    assert ctrl.current_amps < 32

    ctrl.follow_schedule = True
    assert ctrl.is_hands_off("Auto") is True


@pytest.mark.asyncio
async def test_resume_schedule_if_idle():
    ctrl, hass = _schedule_controller(resume=True)
    hass.set_status("Paused")

    await ctrl.resume_schedule_if_idle()
    assert len(_press_calls(hass)) == 1

    hass.set_switch("on")
    await ctrl.resume_schedule_if_idle()
    assert len(_press_calls(hass)) == 1  # never while charging


# ---- A stop the Wallbox doesn't take (27/10) --------------------------


def _wallbox_keeps_it_on(hass):
    """The 27/10 Wallbox: our pause never shows (the API answered 403);
    the switch reads on at every tick."""
    real_call = hass._service_call

    async def call_(domain, service, data):
        if (domain, service) == ("homeassistant", "turn_off"):
            return
        await real_call(domain, service, data)

    hass.services.async_call.side_effect = call_


@pytest.mark.asyncio
async def test_idle_car_kept_on_by_the_wallbox_is_not_stopped_every_minute():
    """27/10 10:24–10:44: a solar start, the car not drawing, the Wallbox
    still on after each no-demand stop.  BeemAI stopped it and adopted
    it again once a minute, at the 32A it had just restored — and at
    10:44 the car drew those 32A into the 7 kW limit."""
    ctrl, hass = _schedule_controller(user_amps=32, resume=True)
    t = await _start_charging(ctrl, hass)
    hass.set_status("Waiting for car demand")
    _wallbox_keeps_it_on(hass)

    ticks = 19 * 60 // 5
    for i in range(1, ticks):
        with patch("time.monotonic", return_value=t + 5 * i):
            await _eval(ctrl)

    assert _service_names(hass).count(("homeassistant", "turn_off")) == 1
    assert _press_calls(hass) == []  # owed until the pause shows
    assert ctrl.is_charging is True
    assert ctrl.current_amps == MIN_CHARGE_AMPS

    # The car wakes up while the house is busy: it starts at 6A, piloted.
    hass.set_status("Charging")
    with patch("time.monotonic", return_value=t + 5 * ticks):
        await _eval(ctrl, meter_power_w=1500.0, consumption_w=4500.0)
    assert ctrl.current_amps == MIN_CHARGE_AMPS
    assert ctrl.is_hands_off("Auto") is False


@pytest.mark.asyncio
async def test_pause_shown_late_costs_nothing():
    """27/10 12:41: the switch still read on 5 s after our stop, then off
    — the pause had landed late.  The tick in between holds the charger
    at 6A, never at the 32A the stop restored; once it's off the user's
    32A are back, and the night's start is still the schedule's."""
    ctrl, hass = _schedule_controller(user_amps=32, resume=True)
    t = await _start_charging(ctrl, hass)
    hass.set_status("Charging")
    _wallbox_keeps_it_on(hass)
    with patch("time.monotonic", return_value=t + 5):
        await _eval(ctrl, meter_power_w=1000.0,
                    consumption_w=MAX_CONSUMPTION_W + 500.0)  # stop at 6A
    assert ("homeassistant", "turn_off") in _service_names(hass)

    with patch("time.monotonic", return_value=t + 10):
        await _eval(ctrl, **QUIET_NIGHT)
    assert ctrl.current_amps == MIN_CHARGE_AMPS
    assert ctrl.is_hands_off("Auto") is False
    # Neither the stop nor the tick after it raised a charger still on.
    assert call(
        "number", "set_value", {"entity_id": AMPS_ID, "value": 32},
    ) not in hass.services.async_call.call_args_list

    hass.set_switch("off")
    hass.set_status("Scheduled")
    with patch("time.monotonic", return_value=t + 15):
        await _eval(ctrl, **QUIET_NIGHT)
    assert hass._amps == 32
    assert ctrl._held_since is None

    hass.set_switch("on")  # the night window opens
    hass.set_status("Charging")
    with patch("time.monotonic", return_value=t + 20):
        await _eval(ctrl, **QUIET_NIGHT)
    assert ctrl._start_mode == StartMode.SCHEDULE


@pytest.mark.asyncio
async def test_held_session_retries_its_auto_stops_late():
    """A held car that draws still gets the SoC floor — once per
    STOP_RETRY_S, not once a tick."""
    ctrl, hass = _schedule_controller(user_amps=32, resume=True)
    t = await _start_charging(ctrl, hass)
    hass.set_status("Waiting for car demand")
    _wallbox_keeps_it_on(hass)
    for dt in (5, 5 + STATUS_NO_DEMAND_SUSTAIN_S, 10 + STATUS_NO_DEMAND_SUSTAIN_S):
        with patch("time.monotonic", return_value=t + dt):
            await _eval(ctrl)
    assert ctrl._held_since is not None
    held_at = ctrl._held_since
    hass.set_status("Charging")
    hass.services.async_call.reset_mock()

    low = dict(soc=SOC_STOP_THRESHOLD - 1, meter_power_w=0.0)
    with patch("time.monotonic", return_value=held_at + STOP_RETRY_S - 5):
        await _eval(ctrl, **low)
    assert ("homeassistant", "turn_off") not in _service_names(hass)

    with patch("time.monotonic", return_value=held_at + STOP_RETRY_S):
        await _eval(ctrl, **low)
    assert _service_names(hass).count(("homeassistant", "turn_off")) == 1


@pytest.mark.asyncio
async def test_no_demand_arm_does_not_outlive_its_session():
    """27/10 10:25: our solar start was stopped on its first tick —
    'sustained 30302s' — on an arm left over from the night."""
    ctrl, hass = _make_controller(with_status=True)
    t = await _start_charging(ctrl, hass)
    hass.set_status("Waiting for car demand")
    with patch("time.monotonic", return_value=t + 5):
        await _eval(ctrl)
    assert ctrl._no_demand_since is not None

    hass.set_switch("off")  # the session ends on the Wallbox side
    with patch("time.monotonic", return_value=t + 600):
        await _eval(ctrl)

    await _start_charging(ctrl, hass, t0=t + 30000)  # asserts it runs
    assert ctrl._no_demand_since == t + 30000 + SUSTAIN_SECONDS
