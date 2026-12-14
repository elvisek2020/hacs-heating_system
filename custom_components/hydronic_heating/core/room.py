"""Room controller: temperature, target, demand, windows and valve PWM.

Chapter 11.1 (demand), 11.4 (windows), FR-MODE-02 (presets and override),
FR-MODE-04 (temporary changes, "I'm cold"), FR-SCH-02 (presence), FR-SCH-03
(preheating) and FR-SCH-06 (rooms heated by their use).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .aggregation import aggregate, is_valid
from .model import (
    EntityReading,
    Preset,
    RoomConfig,
    RoomHvacMode,
    Snapshot,
    TargetReason,
    ValvePhysical,
    WindowState,
)
from .presence import (
    BOILER_START_S,
    PREHEAT_TOLERANCE,
    HeatRate,
    read_expected_return,
    read_next_event,
    read_presence,
)
from .valve import ValveState, pwm_open
from .ventilation import VentDetector

FROST_HYSTERESIS_K = 2.0
# FR-FROST-03: frost protection starts after two samples below frost_temp or this time.
FROST_CONFIRM_S = 60
# FR-ROOM-08: a jump of a sensor counts once another sample confirms it or after this.
SPIKE_CONFIRM_S = 60
# After airing by hand the cooled room is not taken for a new airing (FR-WIN-07).
VENT_QUIET_S = 10 * 60
# FR-UI-25: water flows through the room while the pump runs and a valve is not shut.
FLOWING = frozenset({"open", "opening", "closing", "mixed"})
NOT_REACHED_DEFICIT_K = 1.5
NOT_REACHED_AFTER_S = 3 * 3600
SENSOR_FAILURE_REPORT_S = 5 * 60
UTC_ZONE = ZoneInfo("UTC")
# FR-MODE-04: "I'm cold" and "I'm warm" move the target by a step up to a limit; a
# temporary change without a known next change of the schedule lasts this long.
TEMP_STEP_K = 0.5
TEMP_OFFSET_MAX_K = 2.0
TEMP_MAX_S = 12 * 3600
TARGET_MIN = 5.0
TARGET_MAX = 30.0
# FR-SCH-06: states of a signal that mean nobody uses the room.
INACTIVE_STATES = frozenset({"off", "idle", "standby", "closed", "not_home", "none", ""})


@dataclass(frozen=True, slots=True)
class RoomContext:
    """System-level inputs a room needs for one step."""

    now: datetime
    heating_allowed: bool
    away: bool
    outdoor_now: float | None
    outdoor_damped: float | None
    window_open_delay_s: float
    window_close_delay_s: float
    window_outdoor_condition: bool
    window_max_block_s: float
    # FR-SCH-01: schedule of the whole house, used by rooms without their own.
    house_schedule_entity: str | None = None
    house_presence_entity: str | None = None
    house_present: bool | None = None
    long_away: bool = False
    expected_return: datetime | None = None
    absence_preset: str = "eco"
    preheat_enabled: bool = False
    preheat_max_s: float = 4 * 3600
    timezone: ZoneInfo = UTC_ZONE
    manual: bool = False
    # Why heating is not allowed: "summer" or "off" (None = allowed).
    no_heat_reason: str | None = None

    @property
    def house_absent(self) -> bool:
        """Nobody is home (short or long absence)."""
        return self.house_present is False or self.long_away


@dataclass(slots=True)
class WindowMachine:
    """Window state machine of one room (chapter 11.4)."""

    state: WindowState = WindowState.CLOSED
    since: datetime | None = None
    blocked_since: datetime | None = None
    condition_ok: bool = True
    long_block: bool = False

    @property
    def effective_open(self) -> bool:
        """Heating of the room is blocked."""
        return self.state in (WindowState.BLOCKED, WindowState.PENDING_CLOSE)

    @property
    def counts_for_global(self) -> bool:
        """The room counts towards the global window threshold (FR-WIN-04)."""
        return self.state is WindowState.BLOCKED or (
            self.state is WindowState.PENDING_OPEN and self.condition_ok
        )

    def _enter(self, state: WindowState, now: datetime) -> None:
        self.state = state
        self.since = now

    def update(self, raw_open: bool, condition_ok: bool, ctx: RoomContext) -> None:
        """Advance the state machine."""
        now = ctx.now
        self.condition_ok = condition_ok
        elapsed = (now - self.since).total_seconds() if self.since else 0.0
        if self.state is WindowState.CLOSED:
            if raw_open:
                self._enter(WindowState.PENDING_OPEN, now)
        elif self.state is WindowState.PENDING_OPEN:
            if not raw_open:
                self._enter(WindowState.CLOSED, now)
            elif elapsed >= ctx.window_open_delay_s and condition_ok:
                self._enter(WindowState.BLOCKED, now)
                self.blocked_since = now
        elif self.state is WindowState.BLOCKED:
            if not raw_open:
                self._enter(WindowState.PENDING_CLOSE, now)
        elif self.state is WindowState.PENDING_CLOSE:
            if raw_open:
                self._enter(WindowState.BLOCKED, now)
            elif elapsed >= ctx.window_close_delay_s:
                self._enter(WindowState.CLOSED, now)
                self.blocked_since = None
        # FR-WIN-05: report a long block; the room then only keeps frost protection.
        self.long_block = (
            self.blocked_since is not None
            and self.effective_open
            and (now - self.blocked_since).total_seconds() >= ctx.window_max_block_s
        )


@dataclass(slots=True)
class _Spike:
    """A jump of one sensor waiting for its confirmation (FR-ROOM-08)."""

    value: float
    reported: datetime | None
    since: datetime


class RoomController:
    """State and decisions of one room."""

    def __init__(self, cfg: RoomConfig) -> None:
        """Initialize with defaults; persistent state is restored separately."""
        self.cfg = cfg
        # User state (persisted)
        self.hvac_mode = RoomHvacMode.AUTO
        self.preset = Preset.COMFORT
        self.manual_target: float | None = None
        self.override_since: datetime | None = None
        self.last_valid_temp: float | None = None
        self.last_valid_at: datetime | None = None
        # Derived state
        self.temperature: float | None = None
        self.valid_sources: tuple[str, ...] = ()
        self.invalid_sources: tuple[str, ...] = ()
        # FR-ROOM-07: sensors that dropped out shortly and count with their last value.
        self.held_sources: tuple[str, ...] = ()
        self._sensor_last: dict[str, EntityReading] = {}
        self._sensor_down: dict[str, datetime] = {}
        # FR-ROOM-08: sensors whose jump waits for a confirmation, and until when
        # airing detection waits for a jumped sensor to settle (FR-WIN-06).
        self.filtered_sources: tuple[str, ...] = ()
        self._spikes: dict[str, _Spike] = {}
        self.settle_until: datetime | None = None
        # Time of the newest sample behind the temperature; FR-FROST-03 counts samples.
        self.sample_at: datetime | None = None
        self._frost_below: datetime | None = None
        self._frost_samples: set[datetime] = set()
        self.sensor_failure = False
        self.sensor_failure_since: datetime | None = None
        self.fallback_active = False
        self.frost_active = False
        self.calling = False
        # The room calls the boiler (FR-ARB-02), with hysteresis; see `update_call`.
        self.calls_boiler = False
        self.demand = 0.0
        self.target: float | None = None
        self.schedule_entity: str | None = None
        self.schedule_on: bool | None = None
        self.schedule_next: datetime | None = None
        self.present: bool | None = None
        self.expected_return: datetime | None = None
        # Preset whose temperature the room uses in auto (shown on the climate).
        self.auto_preset = Preset.COMFORT
        # Preheating (FR-SCH-03): learned rate, latched target time, next start.
        self.heat_rate = HeatRate()
        self.preheat_until: datetime | None = None
        self.preheat_source: str | None = None
        self.preheat_planned: datetime | None = None
        # When the planned preheat should reach comfort (the scheme shows it).
        self.preheat_planned_for: datetime | None = None
        # Why the room has its target, which presence entity it follows and until when.
        self.target_reason = TargetReason.COMFORT
        self.target_until: datetime | None = None
        self.presence_entity: str | None = None
        self.presence_source = "none"
        self.window = WindowMachine()
        self.vent = VentDetector()
        self.vent_event: str | None = None
        # FR-WIN-07: airing switched on by hand (or for the whole floor) until a time.
        self.manual_vent_until: datetime | None = None
        self.vent_source: str | None = None  # manual or floor
        self.vent_trigger: str | None = None  # the room whose airing spread to the floor
        self.manual_vent_event: str | None = None  # started, extended or ended
        self.vent_quiet_until: datetime | None = None
        self.valves: dict[str, ValveState] = {v.entity_id: ValveState() for v in cfg.valves}
        self.valve_open_cmd: bool | None = None
        self.valve_switched_at: datetime | None = None
        self.valve_forced = False
        self.heating_since: datetime | None = None
        self.not_reached = False
        # FR-UI-25: water flows through the room now, and when it last flowed.
        self.flowing = False
        self.flow_seen: datetime | None = None
        # FR-MODE-04: a change in auto until the next change of the schedule or of the
        # target: an offset ("I'm cold/warm"), a target or a preset. The base preset
        # and the end are latched on the next step; `temp_events` go to the logbook.
        self.temp_offset = 0.0
        self.temp_target: float | None = None
        self.temp_preset: Preset | None = None
        self.temp_source: str | None = None  # cold, warm, target or preset
        self.temp_until: datetime | None = None
        self.temp_base: str | None = None
        self.temp_events: list[str] = []
        self.base_target: float | None = None  # the target of auto without the change
        # FR-SCH-06: when a signal last showed the room in use, which ones do now.
        self.last_activity: datetime | None = None
        self.active_signals: tuple[str, ...] = ()
        self.idle = False

    def carry_over(self, previous: RoomController) -> None:
        """Keep the runtime state of the room across a change of its settings (NFR-13).

        The reason of the target stays too: a fresh default would look like a change
        and log the schedule or presence of the room again. The state of the sensor
        filter stays, so a change of settings does not let a jump through.
        """
        self.restore(previous.to_dict())
        for name in (
            "frost_active",
            "calling",
            "calls_boiler",
            "window",
            "vent",
            "vent_quiet_until",
            "valve_open_cmd",
            "valve_switched_at",
            "valve_forced",
            "heating_since",
            "preheat_until",
            "preheat_source",
            "target_reason",
            "target_until",
            "settle_until",
            "_sensor_last",
            "_sensor_down",
            "_spikes",
            "_frost_below",
            "_frost_samples",
            "flowing",
            "temp_events",
            "active_signals",
            "idle",
            "base_target",
        ):
            setattr(self, name, getattr(previous, name))

    # --- User actions (FR-MODE-02) ----------------------------------------

    def set_hvac_mode(self, mode: RoomHvacMode, now: datetime) -> None:
        """Set the HVAC mode; `auto` returns the room to its schedule."""
        self.hvac_mode = mode
        self.clear_temporary()
        if mode is RoomHvacMode.HEAT:
            self.override_since = self.override_since or now
        else:
            self.override_since = None

    def set_preset(self, preset: Preset, now: datetime) -> None:
        """Choose a preset; in `auto` until the next change of the schedule (FR-MODE-04).

        In manual mode (heat) and from off it is a permanent override.
        """
        self.mark_activity(now)
        if self.hvac_mode is RoomHvacMode.AUTO:
            if preset is Preset.NONE:
                self.set_target(self.target or self.cfg.comfort_temp, now)
                return
            self.temp_offset, self.temp_target, self.temp_preset = 0.0, None, preset
            self._start_temporary("preset")
            return
        if preset is Preset.NONE and self.manual_target is None:
            self.manual_target = self.target or self.cfg.comfort_temp
        self.preset = preset
        if self.hvac_mode is not RoomHvacMode.HEAT:
            self.set_hvac_mode(RoomHvacMode.HEAT, now)

    def set_target(self, temperature: float, now: datetime) -> None:
        """Set a target; in `auto` until the next change of the schedule (FR-MODE-04).

        In manual mode (heat) and from off it is a permanent override.
        """
        self.mark_activity(now)
        if self.hvac_mode is RoomHvacMode.AUTO:
            self.temp_offset, self.temp_preset, self.temp_target = 0.0, None, temperature
            self._start_temporary("target")
            return
        self.manual_target = temperature
        self.preset = Preset.NONE
        if self.hvac_mode is not RoomHvacMode.HEAT:
            self.set_hvac_mode(RoomHvacMode.HEAT, now)

    def bump(self, step: float, now: datetime) -> None:
        """Press "I'm cold" (+) or "I'm warm" (-): move the target by a step (FR-MODE-04).

        In auto the offset adds up to a limit and lasts until the next change of the
        schedule; a temporary target or preset moves instead. In manual mode the
        manual target moves; a room that is off stays off.
        """
        self.mark_activity(now)
        if self.hvac_mode is RoomHvacMode.OFF:
            return
        if self.hvac_mode is RoomHvacMode.HEAT:
            current = (
                self.manual_target
                if self.preset is Preset.NONE and self.manual_target is not None
                else self.cfg.temp_for(self.preset)
            )
            self.manual_target = _clamp(current + step, TARGET_MIN, TARGET_MAX)
            self.preset = Preset.NONE
            return
        if self.temp_target is not None or self.temp_preset is not None:
            current = (
                self.temp_target
                if self.temp_target is not None
                else self.cfg.temp_for(self.temp_preset)  # type: ignore[arg-type]
            )
            self.temp_target = _clamp(current + step, TARGET_MIN, TARGET_MAX)
            self.temp_preset = None
            self._start_temporary("target")
            return
        offset = round(_clamp(self.temp_offset + step, -TEMP_OFFSET_MAX_K, TEMP_OFFSET_MAX_K), 1)
        if offset == 0:
            self.clear_temporary(ended=True)
            return
        self.temp_offset = offset
        self._start_temporary("cold" if offset > 0 else "warm")

    def mark_activity(self, now: datetime) -> None:
        """Someone uses the room: a signal or a change by hand (FR-SCH-06)."""
        self.last_activity = now

    @property
    def temporary(self) -> bool:
        """A temporary change in auto is active (FR-MODE-04)."""
        return self.temp_source is not None

    def _start_temporary(self, source: str) -> None:
        if not self.temporary:
            # The base preset and the end follow from the next step.
            self.temp_until = self.temp_base = None
        self.temp_source = source
        self.temp_events.append("set")

    def clear_temporary(self, *, ended: bool = False) -> None:
        """Back to the schedule; `ended` logs it (the time or the target changed)."""
        if self.temporary and ended:
            self.temp_events.append("ended")
        self.temp_offset = 0.0
        self.temp_target = self.temp_preset = self.temp_source = None
        self.temp_until = self.temp_base = None

    def sensor_failure_reported(self, now: datetime) -> bool:
        """Return True when all sensors failed long enough to report it.

        Sensors that load slowly after a restart do not cause a notification.
        """
        return (
            self.sensor_failure_since is not None
            and (now - self.sensor_failure_since).total_seconds() >= SENSOR_FAILURE_REPORT_S
        )

    @property
    def override_active(self) -> bool:
        """The schedule is not followed because of a manual change."""
        return self.hvac_mode is RoomHvacMode.HEAT

    @property
    def effective_preset(self) -> Preset:
        """Preset shown on the climate entity."""
        if self.hvac_mode is RoomHvacMode.HEAT:
            return self.preset
        return self.auto_preset

    @property
    def manual_vent(self) -> bool:
        """Airing switched on by hand or for the whole floor (FR-WIN-07)."""
        return self.manual_vent_until is not None

    @property
    def window_open(self) -> bool:
        """An open window by its contact, airing by hand or noticed by a fast drop."""
        return self.window.effective_open or self.manual_vent or self.vent.active

    @property
    def window_state(self) -> str:
        """State of the window machine; `open_manual` or `open_detected` while airing."""
        if self.window.effective_open:
            return self.window.state.value
        if self.manual_vent:
            return "open_manual"
        if self.vent.active:
            return "open_detected"
        return self.window.state.value

    def start_ventilation(
        self, now: datetime, seconds: float, *, source: str = "manual", trigger: str | None = None
    ) -> None:
        """Air the room until now + seconds; a running airing gets the time added."""
        if self.manual_vent_until is not None and self.manual_vent_until > now:
            self.manual_vent_until += timedelta(seconds=seconds)
            self.manual_vent_event = "extended"
            return
        self.manual_vent_until = now + timedelta(seconds=seconds)
        self.vent_source, self.vent_trigger = source, trigger
        self.manual_vent_event = "started"

    def stop_ventilation(self, now: datetime) -> None:
        """End the airing; the cooled room is not taken for a new airing for a while."""
        if self.manual_vent_until is None:
            return
        self.manual_vent_until = None
        self.vent_quiet_until = now + timedelta(seconds=VENT_QUIET_S)
        self.manual_vent_event = "ended"

    @property
    def vent_pause_until(self) -> datetime | None:
        """Earliest end of the airing pause; later only while the room keeps cooling."""
        if self.vent.since is None:
            return None
        return self.vent.since + timedelta(seconds=self.cfg.vent_hold_s)

    @property
    def preheating(self) -> bool:
        """The room heats to comfort ahead of a schedule change or a return."""
        return self.preheat_until is not None

    # --- Inputs -----------------------------------------------------------

    def _held_readings(self, snap: Snapshot) -> dict[str, EntityReading]:
        """Return the readings where a sensor that just dropped out keeps its last value.

        A short drop-out (a Thread sensor for 16 s) or a value out of the valid range
        must not switch the room to a backup sensor with another offset. The held
        value keeps the time of its last report, so the stale timeout still applies.
        A jump of a sensor waits for its confirmation (FR-ROOM-08).
        """
        cfg = self.cfg
        now = snap.now
        readings = dict(snap.entities)
        held: list[str] = []
        filtered: list[str] = []
        for entity_id in cfg.sensors:
            reading = readings.get(entity_id)
            if reading is not None and is_valid(
                reading, now, cfg.sensor_min, cfg.sensor_max, cfg.stale_timeout_s
            ):
                self._sensor_down.pop(entity_id, None)
                use = self._spike_gate(entity_id, reading, now)
                if use is reading:
                    self._sensor_last[entity_id] = reading
                else:
                    readings[entity_id] = use
                    filtered.append(entity_id)
                continue
            self._spikes.pop(entity_id, None)
            down = self._sensor_down.setdefault(entity_id, now)
            last = self._sensor_last.get(entity_id)
            if last is not None and (now - down).total_seconds() < cfg.sensor_grace_s:
                readings[entity_id] = last
                held.append(entity_id)
        self.held_sources = tuple(held)
        self.filtered_sources = tuple(filtered)
        return readings

    def _spike_gate(self, entity_id: str, reading: EntityReading, now: datetime) -> EntityReading:
        """Return the reading to use; a jump waits for its confirmation (FR-ROOM-08).

        A Matter sensor sends 0.0 or a value with an offset after a reconnect. A
        value further than `sensor_spike` from the last accepted one counts once
        another sample close to it confirms it, or after SPIKE_CONFIRM_S; until then
        the last accepted reading stays. Either way airing detection waits one
        window, the offset of a jumped sensor settles back like a fast drop.
        """
        limit = self.cfg.sensor_spike_k
        last = self._sensor_last.get(entity_id)
        value = reading.value
        if (
            limit <= 0
            or value is None
            or last is None
            or last.value is None
            or abs(value - last.value) <= limit
        ):
            self._spikes.pop(entity_id, None)
            return reading
        self.settle_until = now + timedelta(seconds=self.cfg.vent_window_s)
        spike = self._spikes.get(entity_id)
        if spike is not None and abs(value - spike.value) <= limit:
            newer = (
                reading.last_reported is not None
                and spike.reported is not None
                and reading.last_reported > spike.reported
            )
            if newer or (now - spike.since).total_seconds() >= SPIKE_CONFIRM_S:
                del self._spikes[entity_id]
                return reading
            return last
        self._spikes[entity_id] = _Spike(value, reading.last_reported, now)
        return last

    def _read_temperature(self, snap: Snapshot) -> None:
        cfg = self.cfg
        readings = self._held_readings(snap)
        agg = aggregate(
            cfg.sensors,
            readings,
            snap.now,
            method=cfg.aggregation,
            minimum=cfg.sensor_min,
            maximum=cfg.sensor_max,
            stale_timeout_s=cfg.stale_timeout_s,
        )
        self.valid_sources, self.invalid_sources = agg.valid, agg.invalid
        self.held_sources = tuple(s for s in self.held_sources if s in agg.valid)
        reported = [
            reading.last_reported
            for entity_id in agg.valid
            if (reading := readings.get(entity_id)) is not None and reading.last_reported
        ]
        self.sample_at = max(reported, default=None)
        if agg.value is not None:
            self.temperature = agg.value
            self.last_valid_temp, self.last_valid_at = agg.value, snap.now
            self.sensor_failure = self.fallback_active = False
            self.sensor_failure_since = None
            return
        # FR-ROOM-05: last known value for fallback_hold, then the configured fallback.
        self.sensor_failure = self.fallback_active = True
        self.sensor_failure_since = self.sensor_failure_since or snap.now
        within_hold = (
            self.last_valid_at is not None
            and (snap.now - self.last_valid_at).total_seconds() <= cfg.fallback_hold_s
        )
        if within_hold or cfg.sensor_fallback == "last_known":
            self.temperature = self.last_valid_temp
        else:
            self.temperature = None

    @staticmethod
    def _bool_state(reading: EntityReading, true_states: set[str]) -> bool | None:
        if not reading.available:
            return None
        return reading.state in true_states

    def _read_windows(self, snap: Snapshot) -> bool:
        open_state = "off" if self.cfg.window_invert else "on"
        return any(snap.get(e).state == open_state for e in self.cfg.windows)

    def _read_presence(self, snap: Snapshot) -> bool | None:
        return read_presence(snap.get(self.cfg.presence_entity))

    # --- Step -------------------------------------------------------------

    def target_temp(self, ctx: RoomContext) -> float | None:
        """Return the target temperature without preheating, None when not heating.

        Priority: system away > permanent manual change > temporary change >
        long absence > absence > schedule > use of the room (FR-SCH-02, FR-MODE-04,
        FR-SCH-06).
        """
        cfg = self.cfg
        self.auto_preset = Preset.COMFORT
        self.idle = False
        self.base_target = None
        if self.hvac_mode is RoomHvacMode.OFF or not ctx.heating_allowed:
            self.clear_temporary(ended=True)
            return None
        if ctx.away:
            self.clear_temporary(ended=True)
            self.auto_preset = Preset.AWAY
            return cfg.away_temp
        if self.hvac_mode is RoomHvacMode.HEAT:
            if self.preset is Preset.NONE:
                return self.manual_target if self.manual_target is not None else cfg.comfort_temp
            return cfg.temp_for(self.preset)
        self.base_target = self._auto_target(ctx)
        return self._apply_temporary(ctx, self.base_target)

    def _auto_target(self, ctx: RoomContext) -> float:
        cfg = self.cfg
        if ctx.long_away:
            self.auto_preset = Preset.AWAY
            return cfg.away_temp
        if self.present is False or ctx.house_present is False:
            self.auto_preset = Preset(ctx.absence_preset)
            return cfg.temp_for(self.auto_preset)
        if self.schedule_on is False:
            self.auto_preset = Preset.ECO
            return cfg.eco_temp
        if self._idle_now(ctx):
            self.idle = True
            self.auto_preset = Preset.ECO
            return cfg.eco_temp
        return cfg.comfort_temp

    def _apply_temporary(self, ctx: RoomContext, base: float) -> float:
        """Apply the temporary change to auto, until the schedule or the target changes."""
        if not self.temporary:
            return base
        base_preset = self.auto_preset.value
        if self.temp_base is None:
            self.temp_base = base_preset
            following = self.schedule_next
            self.temp_until = (
                following
                if following is not None and following > ctx.now
                else ctx.now + timedelta(seconds=TEMP_MAX_S)
            )
        elif base_preset != self.temp_base or (
            self.temp_until is not None and ctx.now >= self.temp_until
        ):
            self.clear_temporary(ended=True)
            return base
        if self.temp_preset is not None:
            self.auto_preset = self.temp_preset
            return self.cfg.temp_for(self.temp_preset)
        if self.temp_target is not None:
            self.auto_preset = Preset.NONE
            return self.temp_target
        return base + self.temp_offset

    # --- Use of the room (FR-SCH-06) ---------------------------------------------

    def _read_activity(self, snap: Snapshot, now: datetime) -> None:
        """Note the use of the room: a light on, media playing, an open door.

        Without a record yet the room counts as used now, so a restart does not
        set it back at once. An unavailable signal is no activity.
        """
        signals = self.cfg.activity_entities
        self.active_signals = tuple(e for e in signals if _signal_active(snap.get(e)))
        if self.active_signals or (signals and self.last_activity is None):
            self.last_activity = now

    def _idle_now(self, ctx: RoomContext) -> bool:
        cfg = self.cfg
        if not cfg.activity_entities or self.last_activity is None:
            return False
        if not self._in_activity_window(ctx):
            return False
        return (ctx.now - self.last_activity).total_seconds() >= cfg.activity_idle_s

    def _in_activity_window(self, ctx: RoomContext) -> bool:
        """Whether the use is judged now: the time window and workdays, if set."""
        cfg = self.cfg
        local = ctx.now.astimezone(ctx.timezone)
        if cfg.activity_workdays and local.weekday() >= 5:
            return False
        start, end = cfg.activity_from, cfg.activity_to
        if start is None and end is None:
            return True
        now_t = local.time()
        start = start or time(0)
        if end is None or end == start:
            return now_t >= start
        if start < end:
            return start <= now_t < end
        return now_t >= start or now_t < end  # over midnight

    # --- Preheating (FR-SCH-03) ----------------------------------------------

    def preheat_lead_s(self, outdoor: float | None, temperature: float, max_s: float) -> float:
        """Time needed to reach comfort: valve travel, boiler start and the heat-up."""
        dead_s = max((v.open_time_s for v in self.cfg.valves), default=0) + BOILER_START_S
        deficit = max(0.0, self.cfg.comfort_temp - temperature)
        return min(max_s, dead_s + deficit / self.heat_rate.rate(outdoor) * 3600)

    def return_at(self, ctx: RoomContext) -> datetime | None:
        """Return the room's expected return: own with own presence, else the household's."""
        return self.expected_return if self.cfg.presence_entity else ctx.expected_return

    def _comfort_at(self, when: datetime, ctx: RoomContext) -> bool:
        """Whether the room will want comfort at `when` (schedule and presence)."""
        if self.schedule_entity and self.schedule_on is not None:
            following = self.schedule_next
            if self.schedule_on and following is not None and following <= when:
                return False
            if not self.schedule_on and (following is None or following > when):
                return False
        back = self.return_at(ctx)
        if self.present is False:
            return back is not None and back <= when
        if ctx.house_absent:
            return back is not None and back <= when
        return True

    def _update_preheat(self, ctx: RoomContext, base: float | None) -> None:
        """Start heating to comfort early enough for the next comfort period."""
        now = ctx.now
        self.preheat_planned = self.preheat_planned_for = None
        if (
            not ctx.preheat_enabled
            or ctx.away
            or base is None
            or self.hvac_mode is not RoomHvacMode.AUTO
            or base >= self.cfg.comfort_temp
            or self.temperature is None
            or self.window_open
        ):
            self.preheat_until = self.preheat_source = None
            return
        candidates: list[tuple[datetime, str]] = []
        if self.schedule_on is False and self.schedule_next is not None:
            candidates.append((self.schedule_next, "schedule"))
        back = self.return_at(ctx)
        if (self.present is False or ctx.house_absent) and back is not None:
            candidates.append((back, "return"))
        valid = [(t, src) for t, src in candidates if t > now and self._comfort_at(t, ctx)]
        if not valid:
            self.preheat_until = self.preheat_source = None
            return
        when, source = min(valid)
        if (
            self.preheat_until is not None
            and now < self.preheat_until
            and abs(when - self.preheat_until) <= PREHEAT_TOLERANCE
        ):
            return  # keep a running preheat; the shrinking lead must not stop it
        lead = self.preheat_lead_s(ctx.outdoor_damped, self.temperature, ctx.preheat_max_s)
        start = when - timedelta(seconds=lead)
        if now >= start:
            self.preheat_until, self.preheat_source = when, source
        else:
            self.preheat_until = self.preheat_source = None
            self.preheat_planned, self.preheat_planned_for = start, when

    def update(self, snap: Snapshot, ctx: RoomContext) -> None:
        """Read inputs and compute target and demand."""
        self._read_temperature(snap)
        # The room's own schedule wins over the schedule of the house.
        self.schedule_entity = self.cfg.schedule_entity or ctx.house_schedule_entity
        if self.schedule_entity:
            reading = snap.get(self.schedule_entity)
            self.schedule_on = self._bool_state(reading, {"on"})
            self.schedule_next = read_next_event(reading, ctx.timezone)
        else:
            self.schedule_on = self.schedule_next = None
        self._read_activity(snap, ctx.now)
        self.present = self._read_presence(snap) if self.cfg.presence_entity else None
        self.expected_return = (
            read_expected_return(snap.get(self.cfg.expected_return_entity), ctx.now, ctx.timezone)
            if self.cfg.expected_return_entity
            else None
        )
        condition_ok = (
            not ctx.window_outdoor_condition
            or ctx.outdoor_now is None
            or self.temperature is None
            or ctx.outdoor_now < self.temperature
        )
        self.window.update(self._read_windows(snap), condition_ok, ctx)
        # FR-WIN-07: airing by hand ends at its time.
        if self.manual_vent_until is not None and ctx.now >= self.manual_vent_until:
            self.stop_ventilation(ctx.now)
        # FR-WIN-06: airing noticed by a fast drop, also without window contacts. Not
        # during airing by hand, nor shortly after it while the room warms up again.
        cfg = self.cfg
        quiet = self.vent_quiet_until is not None and ctx.now < self.vent_quiet_until
        settling = self.settle_until is not None and ctx.now < self.settle_until
        self.vent_event = self.vent.update(
            ctx.now,
            None if self.sensor_failure else self.temperature,
            tuple(self.valid_sources),
            enabled=cfg.vent_detect
            and ctx.heating_allowed
            and not self.window.effective_open
            and not self.manual_vent
            and not quiet,
            drop_k=cfg.vent_drop_k,
            window_s=cfg.vent_window_s,
            hold_s=cfg.vent_hold_s,
            max_s=cfg.vent_max_s,
            settling=settling,
        )
        base = self.target_temp(ctx)
        self._update_preheat(ctx, base)
        if self.preheating:
            self.auto_preset = Preset.COMFORT
        self.target = self.cfg.comfort_temp if self.preheating else base
        self.demand = self._compute_demand(ctx)
        self._track_not_reached(ctx.now)
        self._explain_target(ctx)

    def _explain_target(self, ctx: RoomContext) -> None:
        """Reason of the target, in the priority the controller applies it."""
        if self.cfg.presence_entity:
            self.presence_entity, self.presence_source = self.cfg.presence_entity, "room"
        elif ctx.house_presence_entity:
            self.presence_entity, self.presence_source = ctx.house_presence_entity, "house"
        else:
            self.presence_entity, self.presence_source = None, "none"
        reason, until = self._target_reason(ctx)
        self.target_reason, self.target_until = reason, until

    def _target_reason(self, ctx: RoomContext) -> tuple[TargetReason, datetime | None]:
        if self.frost_active:
            return TargetReason.FROST, None
        if self.window.effective_open:
            return TargetReason.WINDOW, None
        if self.manual_vent:
            return TargetReason.VENTILATION, self.manual_vent_until
        if self.vent.active:
            return TargetReason.VENTILATION, self.vent_pause_until
        if ctx.manual:
            return TargetReason.MANUAL, None
        if self.hvac_mode is RoomHvacMode.OFF:
            return TargetReason.ROOM_OFF, None
        if not ctx.heating_allowed:
            return (
                TargetReason.SUMMER if ctx.no_heat_reason == "summer" else TargetReason.SYSTEM_OFF
            ), None
        if ctx.away:
            return TargetReason.SYSTEM_AWAY, None
        if self.hvac_mode is RoomHvacMode.HEAT:
            return TargetReason.OVERRIDE, None
        if self.preheating:
            return TargetReason.PREHEAT, self.preheat_until
        if self.temporary:
            return TargetReason.TEMPORARY, self.temp_until
        if ctx.long_away:
            return TargetReason.LONG_AWAY, self.return_at(ctx)
        if self.present is False or ctx.house_present is False:
            return TargetReason.ABSENT, self.return_at(ctx)
        if self.schedule_on is False:
            return TargetReason.SCHEDULE_ECO, self.schedule_next
        if self.idle:
            return TargetReason.IDLE_ROOM, None
        if self.schedule_on:
            return TargetReason.SCHEDULE_COMFORT, self.schedule_next
        return TargetReason.COMFORT, None

    def _confirm_frost(self, now: datetime) -> None:
        """Start frost protection after two samples below or a while (FR-FROST-03).

        A single wrong sample (a sensor sends 0.0 after a reconnect) is no frost.
        """
        self._frost_below = self._frost_below or now
        self._frost_samples.add(self.sample_at or now)
        if (
            len(self._frost_samples) >= 2
            or (now - self._frost_below).total_seconds() >= FROST_CONFIRM_S
        ):
            self.frost_active = True

    def _compute_demand(self, ctx: RoomContext) -> float:
        cfg = self.cfg
        t = self.temperature
        # 1) Frost protection first, it overrides windows and modes (FR-FROST-01).
        if t is not None:
            if t < cfg.frost_temp:
                self._confirm_frost(ctx.now)
            else:
                self._frost_below = None
                self._frost_samples = set()
                if t > cfg.frost_temp + FROST_HYSTERESIS_K:
                    self.frost_active = False
        if self.frost_active:
            return 100.0
        # 2) No heating into an open window, not even on sensor failure.
        if self.window_open:
            return 0.0
        target = self.target
        if target is None:
            self.calling = False
            return 0.0
        # 3) All sensors failed (FR-ROOM-05).
        if t is None:
            return 100.0 if cfg.sensor_fallback == "valve_open" else cfg.fallback_demand
        if cfg.algorithm == "hysteresis":
            if t < target - cfg.cold_tolerance:
                self.calling = True
            elif t > target + cfg.hot_tolerance:
                self.calling = False
            return 100.0 if self.calling else 0.0
        t_out = ctx.outdoor_damped if ctx.outdoor_damped is not None else target
        power = cfg.tpi_coef_int * (target - t) + cfg.tpi_coef_ext * (target - t_out)
        return round(max(0.0, min(100.0, power * 100.0)), 1)

    def update_call(self, threshold: float, hysteresis: float) -> bool:
        """Whether the room calls the boiler (FR-ARB-02).

        The room starts calling at the threshold and stops below the threshold less
        the hysteresis. A sensor that flickers by 1/16 K near the threshold would
        otherwise toggle the number of calling rooms every minute, cancel the start
        in pre_close again and again and switch the valve heads with it.
        """
        if self.demand >= threshold:
            self.calls_boiler = True
        elif self.demand <= 0 or self.demand < threshold - hysteresis:
            self.calls_boiler = False
        return self.calls_boiler

    def _track_not_reached(self, now: datetime) -> None:
        """Deviation > 1.5 K after 3 h of heating (FR-SAFE-04)."""
        deficit = (
            self.target - self.temperature
            if self.target is not None and self.temperature is not None
            else None
        )
        if self.demand > 0 and deficit is not None and deficit > NOT_REACHED_DEFICIT_K:
            self.heating_since = self.heating_since or now
            self.not_reached = (now - self.heating_since).total_seconds() >= NOT_REACHED_AFTER_S
        else:
            self.heating_since = None
            self.not_reached = False

    # --- Valves -----------------------------------------------------------

    def decide_open(self, want: bool | None, now: datetime, *, forced: bool) -> bool | None:
        """Apply the minimum valve state time to a room-level decision (FR-VAL-05).

        Only PWM decisions wait for the minimum state time. Forced decisions
        (window, frost, manual, modes) and the return from them apply at once.
        """
        current = self.valve_open_cmd
        if (
            want is None
            or current is None
            or forced
            or self.valve_forced
            or want == current
            or self.valve_switched_at is None
            or (now - self.valve_switched_at).total_seconds() >= self.cfg.min_state_s
        ):
            if want != current:
                self.valve_switched_at = now
            self.valve_open_cmd = want
            self.valve_forced = forced
            return want
        return current

    def pwm_want(self, now: datetime) -> bool:
        """Open or closed according to the demand and the PWM period."""
        return pwm_open(now, self.demand, self.cfg.pwm_period_s, self.cfg.min_state_s)

    def note_flow(self, pump: bool, now: datetime) -> None:
        """Remember when water flowed through the room; the scheme fades it (FR-UI-25)."""
        self.flowing = pump and self.valve_summary(now) in FLOWING
        if self.flowing:
            self.flow_seen = now

    @property
    def last_flow(self) -> datetime | None:
        """End of the last flow; None while water flows, so the time changes only then."""
        return None if self.flowing else self.flow_seen

    def valves_moving(self, now: datetime) -> tuple[datetime, datetime] | None:
        """Start and end of the valves' travel while they move (FR-UI-25), else None."""
        spans = []
        for valve in self.cfg.valves:
            state = self.valves[valve.entity_id]
            moving = state.physical(valve, now) in (ValvePhysical.OPENING, ValvePhysical.CLOSING)
            if moving and state.changed_at and (ends := state.transition_ends_at(valve)):
                spans.append((state.changed_at, ends))
        if not spans:
            return None
        return min(start for start, _ in spans), max(end for _, end in spans)

    def valve_summary(self, now: datetime) -> str:
        """Summary state of all valves of the room."""
        states = {self.valves[v.entity_id].physical(v, now) for v in self.cfg.valves}
        if len(states) == 1:
            return next(iter(states)).value
        if states <= {ValvePhysical.OPEN, ValvePhysical.OPENING}:
            return ValvePhysical.OPENING.value
        if states <= {ValvePhysical.CLOSED, ValvePhysical.CLOSING}:
            return ValvePhysical.CLOSING.value
        return "mixed"

    # --- Persistence ------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        """Serialize user state and valve positions."""
        return {
            "hvac_mode": self.hvac_mode.value,
            "preset": self.preset.value,
            "manual_target": self.manual_target,
            "override_since": self.override_since.isoformat() if self.override_since else None,
            "last_valid_temp": self.last_valid_temp,
            "last_valid_at": self.last_valid_at.isoformat() if self.last_valid_at else None,
            "valves": {key: state.to_dict() for key, state in self.valves.items()},
            "heat_rate": self.heat_rate.to_dict(),
            "manual_vent_until": self.manual_vent_until.isoformat()
            if self.manual_vent_until
            else None,
            "vent_source": self.vent_source,
            "vent_trigger": self.vent_trigger,
            "flow_seen": self.flow_seen.isoformat() if self.flow_seen else None,
            "temporary": {
                "source": self.temp_source,
                "offset": self.temp_offset,
                "target": self.temp_target,
                "preset": self.temp_preset.value if self.temp_preset else None,
                "until": self.temp_until.isoformat() if self.temp_until else None,
                "base": self.temp_base,
            }
            if self.temporary
            else None,
            "last_activity": self.last_activity.isoformat() if self.last_activity else None,
        }

    def restore(self, data: dict[str, Any]) -> None:
        """Restore user state and valve positions."""
        self.hvac_mode = RoomHvacMode(data.get("hvac_mode", RoomHvacMode.AUTO))
        self.preset = Preset(data.get("preset", Preset.COMFORT))
        self.manual_target = data.get("manual_target")
        if since := data.get("override_since"):
            self.override_since = datetime.fromisoformat(since)
        self.last_valid_temp = data.get("last_valid_temp")
        if at := data.get("last_valid_at"):
            self.last_valid_at = datetime.fromisoformat(at)
        for key, valve in data.get("valves", {}).items():
            if key in self.valves:
                self.valves[key] = ValveState.from_dict(valve)
        self.heat_rate.restore(data.get("heat_rate"))
        if until := data.get("manual_vent_until"):
            self.manual_vent_until = datetime.fromisoformat(until)
            self.vent_source = data.get("vent_source") or "manual"
            self.vent_trigger = data.get("vent_trigger")
        if seen := data.get("flow_seen"):
            self.flow_seen = datetime.fromisoformat(seen)
        if temporary := data.get("temporary"):
            self.temp_source = temporary.get("source")
            self.temp_offset = float(temporary.get("offset") or 0.0)
            self.temp_target = temporary.get("target")
            preset = temporary.get("preset")
            self.temp_preset = Preset(preset) if preset else None
            until = temporary.get("until")
            self.temp_until = datetime.fromisoformat(until) if until else None
            self.temp_base = temporary.get("base")
        if active := data.get("last_activity"):
            self.last_activity = datetime.fromisoformat(active)


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _signal_active(reading: EntityReading) -> bool:
    """Return whether a signal shows use: not off, idle, closed or unavailable (FR-SCH-06)."""
    return reading.available and (reading.state or "").lower() not in INACTIVE_STATES
