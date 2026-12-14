"""Controller: one deterministic control step from a Snapshot to a Plan."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

from .. import const as c
from .equithermal import OutdoorEngine, duty_limit, flow_setpoint
from .exercise import ExerciseScheduler
from .external_hold import ExternalHold
from .flow_check import FlowCheck
from .heat_source import NO_FLOW_MARGIN_S, Arbitration, BoilerSequencer, RoomDemand, arbitrate
from .model import (
    HOLD_REASONS,
    PRESENCE_SCHEDULE_REASONS,
    BoilerPhase,
    BoilerReason,
    BoilerStatus,
    Command,
    Decision,
    Plan,
    Problem,
    RoomConfig,
    RoomHvacMode,
    Snapshot,
    SystemConfig,
    SystemMode,
    SystemState,
    TargetReason,
    ValveConfig,
    ValvePhysical,
    ValveReason,
    ValveStatus,
    WindowState,
)
from .modes import ModeManager
from .presence import read_expected_return, read_presence
from .room import RoomContext, RoomController
from .safety import OutputTracker
from .season import HeatingSeason
from .valve import deenergized_open, observed_open, pwm_on_time
from .valve_check import FAILURES, OK, ValveCheck

BOILER_KEY = "boiler"
CIRCULATION_S = 10 * 60
# Without a flow sensor the water counts as hot after this long of firing (FR-SAFE-09).
VALVE_CHECK_WARMUP_S = 5 * 60
# Once hot, the water counts as hot down to `valve_check_hot` less this (FR-SAFE-09).
VALVE_CHECK_HOT_HYSTERESIS_K = 5.0
STORAGE_FORMAT = 1


class HydronicController:
    """Owns all control state; the runtime feeds snapshots and executes plans."""

    def __init__(self, system: SystemConfig, rooms: Iterable[RoomConfig]) -> None:
        """Create the controller from configuration."""
        self.cfg = system
        self.rooms: dict[str, RoomController] = {r.room_id: RoomController(r) for r in rooms}
        self.modes = ModeManager()
        self.outdoor = OutdoorEngine()
        self.season = HeatingSeason()
        self._season_logged: bool | None = None
        self.sequencer = BoilerSequencer()
        self.exercise = ExerciseScheduler()
        self.tracker = OutputTracker()
        self.started_at: datetime | None = None
        self.ready = False
        self.state = SystemState.STARTUP
        self.summer = False
        self.flow_setpoint: float | None = None
        self.duty: float | None = None
        self.arbitration = Arbitration(False, 0.0, 0, 0.0)
        self.heat_request = False
        self.window_block = False
        self._window_pending_since: datetime | None = None
        # FR-SCH-02: presence of the household (None = not configured or unknown).
        self.house_present: bool | None = None
        self.long_away = False
        self.expected_return: datetime | None = None
        self.fault_safe = False
        self.fault_reason: str | None = None
        self._fault_clear_since: datetime | None = None
        self.boiler_observed: bool | None = None
        self.boiler_available = False
        self.burner_running: bool | None = None
        # FR-SAFE-08: measured flow temperature and the check that the boiler heats.
        self.flow_temperature: float | None = None
        self.flow_check = FlowCheck()
        # FR-BOI-10: an entity of another integration holds the boiler off.
        self.external_hold = ExternalHold()
        self._held = False
        # FR-SAFE-09: pipe temperature checks of the valves, by valve entity.
        self.valve_checks: dict[str, ValveCheck] = {}
        # FR-WIN-07: the floor of each room (room ID -> floor ID), set by the runtime.
        self.floors: dict[str, str] = {}
        self._firing_since: datetime | None = None
        self._valve_water_hot = False
        self._valve_check_changes: list[tuple[RoomController, ValveConfig, str, str]] = []
        self.valve_desired: dict[str, bool] = {}
        self.exercising: set[str] = set()
        self.problems: dict[str, Problem] = {}
        self.blocked_by: list[str] = []
        self.last_step: datetime | None = None
        self.boiler_status = BoilerStatus(BoilerReason.STARTUP)
        self.valve_status: dict[str, ValveStatus] = {}
        self.decisions: list[Decision] = []
        self.last_revert: dict[str, Any] | None = None
        self._stop_immediate = False
        self._closing_until: datetime | None = None
        # FR-BOI-09: where the heat of the current run goes, for its minimum run and
        # overrun. Rooms that wanted heat at the last step heat was wanted, or all
        # rooms of a manual run (FR-MAN-06).
        self._wants_heat = False
        self._run_manual = False
        self._run_rooms: set[str] = set()
        self._heartbeat_at: datetime | None = None
        self._circulation_until: datetime | None = None

    # --- Configuration ----------------------------------------------------

    def reconfigure(self, system: SystemConfig, rooms: Iterable[RoomConfig]) -> None:
        """Apply new configuration and keep the runtime state of existing rooms."""
        old = self.rooms
        self.cfg = system
        self.rooms = {}
        for room_cfg in rooms:
            room = RoomController(room_cfg)
            if previous := old.get(room_cfg.room_id):
                room.carry_over(previous)
            self.rooms[room_cfg.room_id] = room
        if system.shadow_mode:
            self.tracker.reset()

    def watched_entities(self) -> set[str]:
        """Every entity whose state change should trigger a step."""
        cfg = self.cfg
        found: set[str] = {*cfg.heat_source.entities, *cfg.outdoor_sensors}
        for entity in (
            cfg.weather_entity,
            cfg.heat_source.feedback_entity,
            cfg.heat_source.flow_temp_entity,
            cfg.house_schedule_entity,
            cfg.house_presence_entity,
            cfg.long_away_entity,
            cfg.expected_return_entity,
            cfg.external_hold_entity,
        ):
            if entity:
                found.add(entity)
        for room in self.rooms.values():
            rc = room.cfg
            found.update(rc.sensors)
            found.update(rc.windows)
            found.update(v.entity_id for v in rc.valves)
            found.update(v.temp_entity for v in rc.valves if v.temp_entity)
            found.update(rc.activity_entities)
            for entity in (rc.schedule_entity, rc.presence_entity, rc.expected_return_entity):
                if entity:
                    found.add(entity)
        return found

    @property
    def valve_configs(self) -> list[tuple[RoomController, ValveConfig]]:
        """All valves with their room."""
        return [(room, v) for room in self.rooms.values() for v in room.cfg.valves]

    @property
    def _max_travel_s(self) -> float:
        return max((v.travel_time_s for _, v in self.valve_configs), default=0)

    @property
    def simulating(self) -> bool:
        """Outputs are not switched: shadow mode or startup (FR-SAFE-01, FR-SAFE-05)."""
        return self.cfg.shadow_mode or not self.ready

    # --- User actions -----------------------------------------------------

    def ventilate(
        self, room_ids: Iterable[str], now: datetime, minutes: float | None = None
    ) -> None:
        """Air rooms by hand; a running airing gets the time added (FR-WIN-07)."""
        seconds = minutes * 60 if minutes else self.cfg.vent_manual_s
        for room_id in room_ids:
            if room := self.rooms.get(room_id):
                room.start_ventilation(now, seconds)

    def stop_ventilation(self, room_ids: Iterable[str], now: datetime) -> None:
        """End airing by hand in rooms (FR-WIN-07)."""
        for room_id in room_ids:
            if room := self.rooms.get(room_id):
                room.stop_ventilation(now)

    def floor_rooms(self, room_id: str) -> list[str]:
        """Return the room and the others on its floor; the room alone without a floor."""
        floor = self.floors.get(room_id)
        if floor is None:
            return [room_id]
        return [other for other in self.rooms if self.floors.get(other) == floor]

    def _spread_airing(self, now: datetime) -> None:
        """Airing noticed in one room airs its whole floor: the draught goes through it."""
        if not self.cfg.vent_floor_auto:
            return
        for room_id, room in self.rooms.items():
            if room.vent_event != "started" or room_id not in self.floors:
                continue
            for other_id in self.floor_rooms(room_id):
                other = self.rooms[other_id]
                if other_id != room_id and not other.window_open:
                    other.start_ventilation(
                        now, room.cfg.vent_hold_s, source="floor", trigger=room.cfg.name
                    )

    def set_season_mode(self, mode: str, now: datetime) -> None:
        """Heating season: auto, on or off, chosen by the user (FR-EQ-03)."""
        self.season.set_mode(mode, now)

    def set_mode(self, mode: SystemMode, now: datetime) -> None:
        """Select a system mode (FR-MODE-01)."""
        if mode is not SystemMode.MANUAL and self.modes.mode is SystemMode.MANUAL:
            self.stop(now, policy_override=mode)
            return
        self.modes.set_mode(mode, now, self.cfg.manual_durations[0])

    def start_manual(self, minutes: int, now: datetime) -> None:
        """Start manual heating (FR-MAN-01)."""
        self.modes.start_manual(minutes, now, self.cfg.manual_restart_policy)

    def stop(self, now: datetime, policy_override: SystemMode | None = None) -> None:
        """Stop manual heating (FR-MAN-03)."""
        if self.modes.stop(now, self.cfg.stop_policy):
            if policy_override is not None:
                self.modes.set_mode(policy_override, now, self.cfg.manual_durations[0])
            self._stop_immediate = not self.cfg.stop_respects_min_on

    # --- Step -------------------------------------------------------------

    def step(self, snap: Snapshot) -> Plan:
        """Run one control step."""
        now = snap.now
        cfg = self.cfg
        if self.started_at is None:
            self.started_at = now
        self.modes.tick(now)
        self.outdoor.update(snap, cfg)
        presence_before = self.presence_state
        self._update_presence(snap)
        self._update_equithermal()
        self._update_ready(snap)

        mode = self.modes.mode
        manual = mode is SystemMode.MANUAL
        # FR-EQ-03: out of the heating season only auto and away stop heating.
        self.season.update(now, self.outdoor.current, cfg.heating_limit, cfg.timezone)
        self.summer = mode in (SystemMode.AUTO, SystemMode.AWAY) and not self.season.active
        heating_allowed = manual or (not self.summer and mode is not SystemMode.OFF)

        ctx = RoomContext(
            now=now,
            heating_allowed=heating_allowed,
            away=mode is SystemMode.AWAY,
            outdoor_now=self.outdoor.current,
            outdoor_damped=self.outdoor.damped,
            window_open_delay_s=cfg.window_open_delay_s,
            window_close_delay_s=cfg.window_close_delay_s,
            window_outdoor_condition=cfg.window_outdoor_condition,
            window_max_block_s=cfg.window_max_block_s,
            house_schedule_entity=cfg.house_schedule_entity,
            house_presence_entity=cfg.house_presence_entity,
            house_present=self.house_present,
            long_away=self.long_away and mode is SystemMode.AUTO,
            expected_return=self.expected_return,
            absence_preset=cfg.absence_preset,
            preheat_enabled=cfg.preheat_enabled,
            preheat_max_s=cfg.preheat_max_s,
            timezone=cfg.timezone,
            manual=manual,
            no_heat_reason=None if heating_allowed else ("summer" if self.summer else "off"),
        )
        preheating_before = {room_id: r.preheating for room_id, r in self.rooms.items()}
        reasons_before = {room_id: r.target_reason for room_id, r in self.rooms.items()}
        for room in self.rooms.values():
            room.update(snap, ctx)
        self._spread_airing(now)

        self._update_global_window(now)
        frost_request = self._frost_request(now)
        self.arbitration = arbitrate(
            [
                RoomDemand(
                    r.demand,
                    r.cfg.weight,
                    r.cfg.area_m2,
                    r.frost_active,
                    r.update_call(cfg.room_call_threshold, cfg.demand_hysteresis),
                )
                for r in self.rooms.values()
            ],
            cfg,
            # The hysteresis keeps a running boiler on; before it really runs (valves
            # still closing) the full threshold applies, so a vanished demand cancels.
            self.sequencer.boiler_on,
        )
        self.heat_request = self.arbitration.request or manual or frost_request
        # FR-BOI-10: the external hold stops manual heating too, frost overrides it.
        self.external_hold.update(now, snap.get(cfg.external_hold_entity), cfg)
        self._held = self.external_hold.holding and not frost_request
        # FR-MODE-03: frost and manual take priority over window block and summer.
        blocked = (
            (self.window_block or self.summer or mode is SystemMode.OFF)
            and not manual
            and not frost_request
        ) or self._held

        self._observe_boiler(snap)
        self._observe_valves(snap)
        fully_open = self._valves_in(now, {ValvePhysical.OPEN})
        flow_ok = cfg.has_bypass or len(fully_open) >= cfg.min_open_valves
        was_on = self.sequencer.boiler_on and not self.fault_safe
        self._update_fault(now)

        duty_run_s = self._duty_run_s(manual=manual)
        # Close the valves of rooms without demand before the boiler starts.
        self._closing_until = self._closing_ends(
            now, manual=manual, heating_allowed=heating_allowed
        )
        valves_ready = self._closing_until is None
        if self.fault_safe:
            self.sequencer.force_off(now)
        else:
            self.sequencer.step(
                now,
                cfg,
                request=self.heat_request,
                blocked=blocked,
                stop_immediate=self._stop_immediate,
                flow_ok=flow_ok,
                open_valves=self._valves_in(now, {ValvePhysical.OPEN, ValvePhysical.OPENING}),
                max_travel_s=self._max_travel_s,
                duty_run_s=duty_run_s,
                valves_ready=valves_ready,
            )
        self._stop_immediate = False
        self._wants_heat = self.heat_request and not blocked
        self._update_run(manual=manual)
        # FR-UI-25: water flows through open valves while the boiler fires or runs out.
        pumping = self.sequencer.phase in (BoilerPhase.FIRING, BoilerPhase.OVERRUN)
        for room in self.rooms.values():
            room.note_flow(pumping and not self.fault_safe, now)

        self.valve_desired = self._plan_valves(now, manual=manual, heating_allowed=heating_allowed)
        boiler_on = self.sequencer.boiler_on and not self.fault_safe

        self.state = self._system_state(mode)
        self.blocked_by = self._blocked_by(now, blocked, flow_ok)
        self._update_flow_check(snap, boiler_on)
        self._update_valve_checks(snap, boiler_on)
        self._collect_problems(now)
        previous = self.boiler_status if self.last_step is not None else None
        self.boiler_status = self._boiler_status(
            now,
            mode=mode,
            manual=manual,
            frost=frost_request,
            blocked=blocked,
            flow_ok=flow_ok,
            duty_run_s=duty_run_s,
        )
        self.decisions = self._boiler_decisions(previous, was_on=was_on, now_on=boiler_on)
        if previous is not None and self.ready:
            self.decisions += self._presence_decisions(presence_before, preheating_before)
            self.decisions += self._room_target_decisions(reasons_before)
            self.decisions += self._temporary_decisions()
            self.decisions += self._season_decisions()
            self.decisions += self._ventilation_decisions()
            self.decisions += self._valve_check_decisions()
        self._season_logged = self.season.active
        self._learn_heat_rates(now)
        for room in self.rooms.values():
            room.manual_vent_event = None  # logged above
            room.temp_events.clear()
        self.last_step = now

        plan = Plan(boiler_on=boiler_on, valves_open=dict(self.valve_desired))
        if not self.simulating:
            self.tracker.reverts.clear()
            plan.commands.extend(self._output_commands(snap, boiler_on))
            self._collect_reverts(now)
        if heartbeat := self._heartbeat(now):
            plan.commands.append(heartbeat)
        return plan

    # --- Step helpers -----------------------------------------------------

    def _update_valve_checks(self, snap: Snapshot, boiler_on: bool) -> None:
        """Valve position by the pipe temperature, while hot water flows (FR-SAFE-09)."""
        cfg = self.cfg
        now = snap.now
        firing = (
            boiler_on
            and not self.simulating
            and self.sequencer.phase is BoilerPhase.FIRING
            and self.burner_running is not False
        )
        self._firing_since = (self._firing_since or now) if firing else None
        hot_limit = cfg.valve_check_hot
        if cfg.heat_source.flow_temp_entity:
            # Water that swings around the limit (a house heated with 40 °C) must not
            # restart the check window: once hot it stays hot down to the limit less
            # the hysteresis, and an open valve passes once its pipe reaches that.
            low = cfg.valve_check_hot - VALVE_CHECK_HOT_HYSTERESIS_K
            limit = low if self._valve_water_hot else cfg.valve_check_hot
            hot = self.flow_temperature is not None and self.flow_temperature >= limit
            hot_limit = low
        else:
            # Without a flow sensor the water counts as hot after a while of firing.
            hot = (
                self._firing_since is not None
                and (now - self._firing_since).total_seconds() >= VALVE_CHECK_WARMUP_S
            )
        ready = firing and hot
        self._valve_water_hot = ready
        self._valve_check_changes = []
        for room, valve in self.valve_configs:
            check = self.valve_checks.setdefault(valve.entity_id, ValveCheck())
            if valve.temp_entity is None or cfg.valve_check_s <= 0:
                check.disable()
                continue
            reading = snap.get(valve.temp_entity)
            physical = room.valves[valve.entity_id].physical(valve, now)
            change = check.update(
                now,
                expected_open={ValvePhysical.OPEN: True, ValvePhysical.CLOSED: False}.get(physical),
                temperature=reading.value if reading.available else None,
                ready=ready,
                check_s=cfg.valve_check_s,
                rise=cfg.valve_check_rise,
                closed_rise=cfg.valve_check_closed_rise,
                hot=hot_limit,
            )
            if change is not None:
                self._valve_check_changes.append((room, valve, *change))
        known = {valve.entity_id for _, valve in self.valve_configs}
        for entity_id in set(self.valve_checks) - known:
            del self.valve_checks[entity_id]

    def _update_flow_check(self, snap: Snapshot, boiler_on: bool) -> None:
        """Measured flow temperature and the check that the boiler heats (FR-SAFE-08)."""
        cfg = self.cfg
        reading = snap.get(cfg.heat_source.flow_temp_entity)
        self.flow_temperature = reading.value if reading.available else None
        if cfg.heat_source.flow_temp_entity is None or cfg.flow_check_s <= 0:
            self.flow_check.disable()
            return
        # With a feedback entity only the time the burner really runs counts.
        running = (
            boiler_on
            and not self.simulating
            and self.sequencer.phase is BoilerPhase.FIRING
            and self.burner_running is not False
        )
        self.flow_check.update(
            snap.now,
            running=running,
            temperature=self.flow_temperature,
            check_s=cfg.flow_check_s,
            rise=cfg.flow_check_rise,
        )

    def _update_equithermal(self) -> None:
        """Heating curve and duty limit (FR-EQ-04, FR-EQ-05)."""
        outdoor = self.outdoor.effective
        if outdoor is None:
            self.flow_setpoint = self.duty = None
            return
        self.flow_setpoint = flow_setpoint(outdoor, self.cfg)
        self.duty = duty_limit(self.flow_setpoint, self.cfg)

    @property
    def duty_active(self) -> bool:
        """Return True when the duty limit restricts the boiler run time."""
        return self.cfg.duty_enabled and self.duty is not None and self.duty < 1.0

    def _duty_run_s(self, *, manual: bool) -> float | None:
        """Return the allowed run time per cycle; None in manual or without a curve."""
        if manual or not self.duty_active:
            return None
        return self.duty * self.cfg.boiler_cycle_period_s  # type: ignore[operator]

    @property
    def presence_state(self) -> str | None:
        """`home`, `absent`, `long_away`, or None without a presence entity (FR-SCH-02)."""
        if self.long_away:
            return "long_away"
        if self.house_present is None:
            return None
        return "home" if self.house_present else "absent"

    def _update_presence(self, snap: Snapshot) -> None:
        """Read the household presence; an unavailable entity keeps the last state."""
        cfg = self.cfg
        if not cfg.house_presence_entity:
            self.house_present = None
        elif (present := read_presence(snap.get(cfg.house_presence_entity))) is not None:
            self.house_present = present
        if not cfg.long_away_entity:
            self.long_away = False
        elif (away := read_presence(snap.get(cfg.long_away_entity))) is not None:
            self.long_away = away
        self.expected_return = (
            read_expected_return(snap.get(cfg.expected_return_entity), snap.now, cfg.timezone)
            if cfg.expected_return_entity
            else None
        )

    def _learn_heat_rates(self, now: datetime) -> None:
        """Measure heat-ups of rooms that heat normally (FR-SCH-03)."""
        for room in self.rooms.values():
            room.heat_rate.update(
                now,
                temperature=room.temperature,
                target=room.target,
                heating=room.demand > 0
                and not room.window_open
                and not self.window_block
                and not self.fault_safe,
                outdoor=self.outdoor.damped,
            )

    def _update_ready(self, snap: Snapshot) -> None:
        """FR-SAFE-01: wait for required entities, at most startup_grace."""
        if self.ready:
            return
        required = [*self.cfg.heat_source.entities, *(v.entity_id for _, v in self.valve_configs)]
        elapsed = (snap.now - self.started_at).total_seconds()  # type: ignore[operator]
        if all(snap.get(e).available for e in required) or elapsed >= self.cfg.startup_grace_s:
            self.ready = True
            self.tracker.reset()
            # Decisions made while inputs were still loading must not hold the
            # valves for the minimum state time; start the valve logic afresh.
            for room in self.rooms.values():
                room.valve_open_cmd = None
                room.valve_switched_at = None
                room.valve_forced = False

    def _update_global_window(self, now: datetime) -> None:
        """FR-WIN-04: global window threshold with delay."""
        cfg = self.cfg
        rooms = list(self.rooms.values())
        counting = sum(1 for r in rooms if r.window.counts_for_global)
        if cfg.global_window_mode == "ratio":
            condition = bool(rooms) and counting / len(rooms) >= cfg.global_window_ratio
        elif cfg.global_window_mode == "any":
            condition = counting >= 1
        else:
            condition = counting >= cfg.global_window_count
        if not condition:
            self._window_pending_since = None
            self.window_block = False
            return
        self._window_pending_since = self._window_pending_since or now
        if (now - self._window_pending_since).total_seconds() >= cfg.global_window_delay_s:
            self.window_block = True

    def _frost_request(self, now: datetime) -> bool:
        """Room frost protection and optional circulation run (FR-FROST-01, 02)."""
        cfg = self.cfg
        if (
            cfg.frost_outdoor_protection
            and self.outdoor.current is not None
            and self.outdoor.current < cfg.frost_outdoor_temp
            and self.sequencer.phase is BoilerPhase.IDLE
            and self.sequencer.off_since is not None
            and (now - self.sequencer.off_since).total_seconds() >= cfg.frost_idle_max_s
            and self._circulation_until is None
        ):
            self._circulation_until = now + timedelta(seconds=CIRCULATION_S)
        if self._circulation_until is not None and now >= self._circulation_until:
            self._circulation_until = None
        return any(r.frost_active for r in self.rooms.values()) or (
            self._circulation_until is not None
        )

    def _observe_boiler(self, snap: Snapshot) -> None:
        hs = self.cfg.heat_source
        entities = hs.entities
        self.boiler_available = bool(entities) and all(snap.get(e).available for e in entities)
        feedback = snap.get(hs.feedback_entity)
        self.burner_running = feedback.state == "on" if feedback.available else None
        if self.simulating:
            self.boiler_observed = self.sequencer.boiler_on
            return
        reading = snap.get(hs.state_entity)
        if not reading.available:
            self.boiler_observed = None
        elif hs.type == c.HEAT_SOURCE_SELECT:
            if reading.state == hs.select_on:
                self.boiler_observed = True
            elif reading.state == hs.select_off:
                self.boiler_observed = False
            else:
                self.boiler_observed = None
        elif hs.type == c.HEAT_SOURCE_SWITCH:
            self.boiler_observed = reading.state == "on"
        else:
            self.boiler_observed = None

    def _observe_valves(self, snap: Snapshot) -> None:
        """Track valve positions; while simulating, assume commands are executed."""
        now = snap.now
        for room, valve in self.valve_configs:
            if self.simulating:
                position = self.valve_desired.get(valve.entity_id)
            else:
                position = observed_open(valve, snap.get(valve.entity_id))
            room.valves[valve.entity_id].observe(position, now)

    def _valves_in(self, now: datetime, states: set[ValvePhysical]) -> set[str]:
        """Valves whose modelled physical position is one of `states`."""
        return {
            valve.entity_id
            for room, valve in self.valve_configs
            if room.valves[valve.entity_id].physical(valve, now) in states
        }

    def _update_fault(self, now: datetime) -> None:
        """Enter and leave fault_safe (FR-SAFE-02)."""
        if not self.ready:
            return
        reason = None
        if not self.boiler_available:
            reason = "boiler_unavailable"
        elif not self.simulating and self.tracker.failed(BOILER_KEY):
            reason = "boiler_command"
        elif self.sequencer.no_flow:
            reason = "no_flow"
        if reason is not None:
            self.fault_reason = reason
            self.fault_safe = True
            self._fault_clear_since = None
            self.sequencer.no_flow = False
            return
        if not self.fault_safe:
            return
        healthy = self.boiler_available and (
            self.boiler_observed in (None, False) or self.simulating
        )
        valves_ok = not any(self.tracker.failed(v.entity_id) for _, v in self.valve_configs)
        if healthy and (self.fault_reason != "no_flow" or valves_ok):
            self._fault_clear_since = self._fault_clear_since or now
            if (now - self._fault_clear_since).total_seconds() >= self.cfg.fault_recovery_s:
                self.fault_safe = False
                self.fault_reason = None
                self._fault_clear_since = None
                self.tracker.reset()
                self.tracker.state(BOILER_KEY).failed = False
        else:
            self._fault_clear_since = None

    def _idle_position(self, valve: ValveConfig) -> bool:
        policy = self.cfg.idle_valve_policy
        if policy == "open":
            return True
        if policy == "closed":
            return False
        return deenergized_open(valve)

    def _plan_valves(
        self, now: datetime, *, manual: bool, heating_allowed: bool
    ) -> dict[str, bool]:
        """Desired valve positions (FR-VAL-05, FR-VAL-07, FR-MAN-04, chapter 11.3)."""
        cfg = self.cfg
        plan: dict[str, bool] = {}
        status: dict[str, ValveStatus] = {}
        # A held boiler cannot start: no head draws current (FR-VAL-07, FR-BOI-10).
        boiler_idle = self.sequencer.phase is BoilerPhase.IDLE and (
            not self.heat_request or self._held
        )
        for room in self.rooms.values():
            forced, full = True, False
            want: bool | None
            reason = ValveReason.PWM
            if self.fault_safe:
                want, reason = None, ValveReason.FAULT_SAFE
            elif room.frost_active:
                want, reason = True, ValveReason.FROST
            elif boiler_idle:
                # Boiler off and no heat wanted: no head draws current (FR-VAL-07).
                want, reason = None, ValveReason.IDLE_POLICY
            elif room.window_open:
                want = False
                reason = (
                    ValveReason.WINDOW if room.window.effective_open else ValveReason.VENTILATION
                )
            elif manual:
                want = room.hvac_mode is not RoomHvacMode.OFF and (
                    cfg.manual_scope == "all_rooms" or room.demand > 0
                )
                reason = ValveReason.MANUAL if want else ValveReason.MANUAL_EXCLUDED
            elif not heating_allowed:
                want, reason = None, ValveReason.IDLE_POLICY
            elif room.hvac_mode is RoomHvacMode.OFF:
                want, reason = False, ValveReason.ROOM_OFF
            else:
                full = self._opens_for_run(room)
                want = full or room.pwm_want(now)
                forced = False
                if room.preheating:
                    reason = ValveReason.PREHEAT
                elif full:
                    reason = ValveReason.HEAT_CALL
            decided = room.decide_open(want, now, forced=forced)
            until = None
            if not forced:
                if decided != want and room.valve_switched_at is not None:
                    reason = ValveReason.MIN_STATE_HOLD
                    until = room.valve_switched_at + timedelta(seconds=room.cfg.min_state_s)
                elif not full:
                    until = self._pwm_switch_at(room, now)
            for valve in room.cfg.valves:
                plan[valve.entity_id] = self._idle_position(valve) if decided is None else decided
                status[valve.entity_id] = ValveStatus(reason, until)

        self._apply_exercise(now, plan, manual=manual)
        for entity_id in self.exercising:
            status[entity_id] = ValveStatus(
                ValveReason.EXERCISE, self.exercise.active.get(entity_id)
            )
        self._apply_run_tail(plan, status)
        if not cfg.has_bypass and self.sequencer.phase is not BoilerPhase.IDLE:
            before = {entity_id for entity_id, want in plan.items() if want}
            self._keep_min_open(now, plan)
            for entity_id, want in plan.items():
                if want and entity_id not in before:
                    status[entity_id] = ValveStatus(ValveReason.MIN_FLOW)
        if not self.ready:
            status = {entity_id: ValveStatus(ValveReason.STARTUP) for entity_id in plan}
        self.valve_status = status
        return plan

    def _update_run(self, *, manual: bool) -> None:
        """Remember where the heat of this run goes while heat is wanted (FR-BOI-09)."""
        seq = self.sequencer
        if seq.phase is BoilerPhase.IDLE:
            self._run_manual = False
            self._run_rooms = set()
        elif seq.phase is BoilerPhase.FIRING and self._wants_heat:
            self._run_manual = manual
            self._run_rooms = {
                room_id
                for room_id, room in self.rooms.items()
                if room.demand > 0 or room.frost_active
            }

    def _tail_rooms(self) -> set[str]:
        """Rooms whose valves stay open in the minimum run and the overrun (FR-BOI-09).

        After manual heating all rooms (FR-MAN-06, by `manual_scope`), else the rooms
        that wanted heat at the end of the run. Without that knowledge (restart in
        the overrun) the rooms whose valves were open when the boiler stopped.
        """
        if self._run_manual and self.cfg.manual_scope == "all_rooms":
            return set(self.rooms)
        if self._run_rooms or self._run_manual:
            return set(self._run_rooms)
        open_at_stop = self.sequencer.overrun_valves
        return {
            room_id
            for room_id, room in self.rooms.items()
            if any(valve.entity_id in open_at_stop for valve in room.cfg.valves)
        }

    def _tail_phase(self) -> tuple[ValveReason, datetime | None] | None:
        """Return the minimum run without heat wanted or the overrun, else None."""
        seq = self.sequencer
        if self.fault_safe:
            return None
        if seq.phase is BoilerPhase.FIRING and not self._wants_heat:
            return ValveReason.MIN_RUN, seq.min_on_until(self.cfg)
        if seq.phase is BoilerPhase.OVERRUN and seq.overrun_since is not None:
            return ValveReason.OVERRUN, seq.overrun_since + timedelta(
                seconds=self.cfg.boiler_overrun_s
            )
        return None

    def _apply_run_tail(self, plan: dict[str, bool], status: dict[str, ValveStatus]) -> None:
        """Keep the valves of the run open while the boiler runs out (FR-BOI-09).

        The heat of the minimum run and of the overrun goes where the run heated:
        after manual heating to all rooms, else to the rooms that wanted heat. Rooms
        with an open window or airing and rooms switched off stay closed.
        """
        tail = self._tail_phase()
        if tail is None:
            return
        reason, until = tail
        rooms = self._tail_rooms()
        for room_id, room in self.rooms.items():
            if room_id not in rooms or room.window_open or room.hvac_mode is RoomHvacMode.OFF:
                continue
            for valve in room.cfg.valves:
                if valve.entity_id in plan and not plan[valve.entity_id]:
                    plan[valve.entity_id] = True
                    status[valve.entity_id] = ValveStatus(reason, until)

    def heated_rooms(self) -> list[str]:
        """Names of the rooms with an open valve by the plan, in room order."""
        return [
            room.cfg.name
            for room in self.rooms.values()
            if any(self.valve_desired.get(valve.entity_id) for valve in room.cfg.valves)
        ]

    def _flow_params(self) -> dict[str, Any]:
        """Where the water of the boiler goes, for the texts (FR-BOI-09)."""
        heated = self.heated_rooms()
        return {
            "heated": tuple(heated),
            "heated_all": len(self.rooms) > 1 and len(heated) == len(self.rooms),
        }

    def _room_wants_heat(self, room: RoomController, now: datetime, *, manual: bool) -> bool:
        """Whether the room's valves stay open once the boiler runs (without hold times)."""
        if room.frost_active:
            return True
        if room.window_open or room.hvac_mode is RoomHvacMode.OFF:
            return False
        if manual:
            return self.cfg.manual_scope == "all_rooms" or room.demand > 0
        return self._opens_for_run(room) or room.pwm_want(now)

    def _opens_for_run(self, room: RoomController) -> bool:
        """Whether the room's valve stays open for the whole run (FR-VAL-05).

        A room with demand at the boiler's threshold (lowered by the hysteresis while
        the boiler runs) skips the closed part of its PWM period. The boiler fires on
        the weighted demand, so such a room exists while it fires for it and the boiler
        never heats into closed valves only. Rooms below follow the PWM period.
        """
        cfg = self.cfg
        hysteresis = cfg.demand_hysteresis if self.sequencer.boiler_on else 0
        return room.demand > 0 and room.demand >= cfg.demand_threshold - hysteresis

    def _closing_ends(
        self, now: datetime, *, manual: bool, heating_allowed: bool
    ) -> datetime | None:
        """When valves of rooms without demand are closed (None = nothing to wait for).

        Valves that close right now count; on the step the boiler leaves idle the
        valves that are about to close count too, they have not been commanded yet.
        """
        ends: list[datetime] = []
        for room, valve in self.valve_configs:
            state = room.valves[valve.entity_id]
            physical = state.physical(valve, now)
            if physical is ValvePhysical.CLOSING and (end := state.transition_ends_at(valve)):
                ends.append(end)
        if (
            self.sequencer.phase is BoilerPhase.IDLE
            and self.heat_request
            and heating_allowed
            and not self.fault_safe
            and not self._held
        ):
            for room, valve in self.valve_configs:
                physical = room.valves[valve.entity_id].physical(valve, now)
                if physical in (ValvePhysical.OPEN, ValvePhysical.OPENING) and not (
                    self._room_wants_heat(room, now, manual=manual)
                ):
                    ends.append(now + timedelta(seconds=valve.close_time_s))
        return max(ends) if ends else None

    @staticmethod
    def _pwm_switch_at(room: RoomController, now: datetime) -> datetime | None:
        """Next PWM switching time at the current demand (None = no switching)."""
        period = room.cfg.pwm_period_s
        on_time = pwm_on_time(room.demand, period, room.cfg.min_state_s)
        if on_time <= 0 or on_time >= period:
            return None
        phase = now.timestamp() % period
        left = on_time - phase if phase < on_time else period - phase
        return now + timedelta(seconds=left)

    def _apply_exercise(self, now: datetime, plan: dict[str, bool], *, manual: bool) -> None:
        idle_boiler = self.sequencer.phase is BoilerPhase.IDLE and not manual
        candidates = [
            (
                valve,
                room.valves[valve.entity_id],
                idle_boiler
                and not self.fault_safe
                and room.demand == 0
                and not room.frost_active
                and not room.window_open,
            )
            for room, valve in self.valve_configs
        ]
        self.exercising = self.exercise.step(now, self.cfg, candidates)
        for entity_id in self.exercising:
            plan[entity_id] = not plan[entity_id]

    def _keep_min_open(self, now: datetime, plan: dict[str, bool]) -> None:
        """Never let the number of open valves drop below min_open_valves (chapter 11.3)."""
        needed = self.cfg.min_open_valves - sum(1 for want in plan.values() if want)
        if needed <= 0:
            return

        def rank(item: tuple[RoomController, ValveConfig]) -> tuple[int, int, float]:
            room, valve = item
            physical = room.valves[valve.entity_id].physical(valve, now)
            already_open = physical in (ValvePhysical.OPEN, ValvePhysical.OPENING)
            gap = (
                room.temperature - room.target
                if room.temperature is not None and room.target is not None
                else float("inf")
            )
            return (int(room.window_open), int(not already_open), gap)

        for _room, valve in sorted(self.valve_configs, key=rank):
            if needed <= 0:
                break
            if not plan[valve.entity_id]:
                plan[valve.entity_id] = True
                needed -= 1

    def _system_state(self, mode: SystemMode) -> SystemState:
        if not self.ready:
            return SystemState.STARTUP
        if self.fault_safe:
            return SystemState.FAULT_SAFE
        if mode is SystemMode.MANUAL:
            return SystemState.MANUAL
        if self.summer:
            return SystemState.SUMMER
        if mode is SystemMode.OFF:
            return SystemState.OFF
        if mode is SystemMode.AWAY or (mode is SystemMode.AUTO and self.long_away):
            return SystemState.AWAY
        return SystemState.AUTO

    def _blocked_by(self, now: datetime, blocked: bool, flow_ok: bool) -> list[str]:
        reasons = []
        if self.fault_safe:
            reasons.append("fault_safe")
        if self.heat_request and blocked:
            if self.window_block:
                reasons.append("window_block")
            if self.summer:
                reasons.append("summer")
            if self._held:
                reasons.append("external_hold")
        if self.sequencer.phase is BoilerPhase.PRE_OPEN:
            if not flow_ok:
                reasons.append("waiting_for_valves")
            elif self.sequencer.duty_holding(now):
                reasons.append("duty_limit")
            elif not self.sequencer.can_start(now, self.cfg):
                reasons.append("anti_cycling")
        return reasons

    def _boiler_status(
        self,
        now: datetime,
        *,
        mode: SystemMode,
        manual: bool,
        frost: bool,
        blocked: bool,
        flow_ok: bool,
        duty_run_s: float | None,
    ) -> BoilerStatus:
        """Why the boiler is on or off and until when a time rule holds it (FR-SAFE-07)."""
        cfg = self.cfg
        seq = self.sequencer
        if not self.ready:
            until = self.started_at + timedelta(seconds=cfg.startup_grace_s)  # type: ignore[operator]
            return BoilerStatus(
                BoilerReason.STARTUP, until, f"startup_grace = {cfg.startup_grace_s:.0f} s"
            )
        if self.fault_safe:
            params = {"fault": self.fault_reason or ""}
            if self._fault_clear_since is not None:
                until = self._fault_clear_since + timedelta(seconds=cfg.fault_recovery_s)
                rule = f"fault_recovery_time = {cfg.fault_recovery_s:.0f} s"
                return BoilerStatus(BoilerReason.FAULT_RECOVERY, until, rule, params)
            return BoilerStatus(BoilerReason.FAULT_SAFE, params=params)
        wants_heat = self.heat_request and not blocked
        if seq.boiler_on:
            if not wants_heat:
                minutes = round(cfg.boiler_min_on_s / 60)
                return BoilerStatus(
                    BoilerReason.MIN_ON_HOLD,
                    seq.min_on_until(cfg),
                    f"boiler_min_on = {minutes} min",
                    {
                        "minutes": minutes,
                        **self._flow_params(),
                        **(self._hold_params() if self._held else self._wanted_params()),
                    },
                )
            params: dict[str, Any] = {
                "rooms": self.arbitration.calling,
                "demand": self.arbitration.weighted,
            }
            if manual:
                reason = BoilerReason.FIRING_MANUAL
                params["manual_until"] = self.modes.manual_ends_at
                params.update(self._flow_params())
            elif frost:
                reason = BoilerReason.FIRING_FROST
            else:
                reason = BoilerReason.FIRING_DEMAND
            if duty_run_s is None or seq.on_since is None:
                return BoilerStatus(reason, params=params)
            # FR-EQ-05: the duty limit ends this run at a known time.
            run_s = max(duty_run_s, cfg.boiler_min_on_s)
            params["duty"] = round((self.duty or 0) * 100)
            params["cycle_min"] = round(cfg.boiler_cycle_period_s / 60)
            rule = f"duty_limit = {params['duty']} % / {params['cycle_min']} min"
            return BoilerStatus(reason, seq.on_since + timedelta(seconds=run_s), rule, params)
        if seq.phase is BoilerPhase.PRE_OPEN:
            return self._pre_open_status(now, flow_ok)
        if seq.phase is BoilerPhase.OVERRUN and seq.overrun_since is not None:
            until = seq.overrun_since + timedelta(seconds=cfg.boiler_overrun_s)
            return BoilerStatus(
                BoilerReason.OVERRUN,
                until,
                f"boiler_overrun = {cfg.boiler_overrun_s:.0f} s",
                {
                    "seconds": round(cfg.boiler_overrun_s),
                    "valves": len(seq.overrun_valves),
                    **self._flow_params(),
                },
            )
        if self._held and self.heat_request:
            return BoilerStatus(
                BoilerReason.EXTERNAL_HOLD,
                self.external_hold.until,
                f"external_hold_entity = {cfg.external_hold_entity}",
                self._hold_params(),
            )
        if mode is SystemMode.OFF:
            return BoilerStatus(BoilerReason.OFF)
        if self.summer:
            return BoilerStatus(BoilerReason.SUMMER)
        if self.window_block:
            return BoilerStatus(BoilerReason.WINDOW_BLOCK)
        return BoilerStatus(BoilerReason.IDLE, params=self._wanted_params())

    def _hold_params(self) -> dict[str, Any]:
        """Return the entity and the times of the external hold for the texts (FR-BOI-10)."""
        hold = self.external_hold
        return {
            "hold_entity": self.cfg.external_hold_entity,
            "hold_state": hold.state,
            "hold_starts": hold.starts,
            "hold_ends": hold.ends,
            "hold_limit": hold.limit_at,
        }

    def _wanted_params(self) -> dict[str, Any]:
        """Rooms that call, though not enough for the boiler (FR-ARB-01, FR-ARB-02).

        The texts name them instead of saying that nobody wants heat; empty when the
        boiler is asked to heat or no room calls.
        """
        callers = tuple(room.cfg.name for room in self.rooms.values() if room.calls_boiler)
        if self.heat_request or not callers:
            return {}
        return {
            "callers": callers,
            "calling": self.arbitration.calling,
            "needed": self.cfg.min_rooms_calling,
            "demand": self.arbitration.weighted,
            "threshold": self.arbitration.threshold,
        }

    def _pre_open_status(self, now: datetime, flow_ok: bool) -> BoilerStatus:
        """Heat is wanted but the boiler waits: valves, duty limit or anti-cycling."""
        cfg = self.cfg
        seq = self.sequencer
        if not flow_ok:
            travel_s = self._max_travel_s
            travel_end = seq.pre_open_since + timedelta(seconds=travel_s)  # type: ignore[operator]
            params = {
                "open": len(self._valves_in(now, {ValvePhysical.OPEN})),
                "needed": cfg.min_open_valves,
                "seconds": round(travel_s),
            }
            if now < travel_end:
                return BoilerStatus(
                    BoilerReason.PRE_OPEN, travel_end, f"valve_open_time = {travel_s:.0f} s", params
                )
            return BoilerStatus(
                BoilerReason.NO_FLOW_HOLD,
                travel_end + timedelta(seconds=NO_FLOW_MARGIN_S),
                f"min_open_valves = {cfg.min_open_valves}",
                params,
            )
        status = self._start_hold_status(now)
        # Valves still closing: report it when it is the rule that ends last.
        if self._closing_until is not None and (
            status.until is None or self._closing_until > status.until
        ):
            return BoilerStatus(
                BoilerReason.PRE_CLOSE,
                self._closing_until,
                f"valve_close_time = {self._max_travel_s:.0f} s",
            )
        return status

    def _start_hold_status(self, now: datetime) -> BoilerStatus:
        """Duty limit, start limit or minimum pause that delays the start."""
        cfg = self.cfg
        seq = self.sequencer
        if seq.duty_holding(now):
            cycle = round(cfg.boiler_cycle_period_s / 60)
            return BoilerStatus(
                BoilerReason.DUTY_HOLD,
                seq.duty_hold_until,
                f"boiler_cycle_period = {cycle} min",
                {"cycle_min": cycle},
            )
        min_off = seq.min_off_until(cfg)
        starts = seq.max_starts_until(now, cfg)
        if starts is not None and starts > now and (min_off is None or starts >= min_off):
            return BoilerStatus(
                BoilerReason.MAX_STARTS_HOLD,
                starts,
                f"boiler_max_starts = {cfg.boiler_max_starts}/h",
                {"count": cfg.boiler_max_starts},
            )
        if min_off is not None and min_off > now:
            minutes = round(cfg.boiler_min_off_s / 60)
            return BoilerStatus(
                BoilerReason.MIN_OFF_HOLD,
                min_off,
                f"boiler_min_off = {minutes} min",
                {"minutes": minutes},
            )
        return BoilerStatus(BoilerReason.PRE_OPEN)

    def _boiler_decisions(
        self, previous: BoilerStatus | None, *, was_on: bool, now_on: bool
    ) -> list[Decision]:
        """Decisions worth a logbook entry: command changes and new time rules."""
        status = self.boiler_status
        if previous is None or not self.ready:
            return []
        decisions: list[Decision] = []
        if now_on and not was_on:
            decisions.append(Decision("boiler_on", status))
        elif was_on and not now_on:
            cause = self._off_cause(previous)
            extra: dict[str, Any] = {}
            if cause in ("min_on_done", "no_demand"):
                extra = self._wanted_params()
            elif cause == "external_hold":
                extra = self._hold_params()
            decisions.append(Decision("boiler_off", status, {"cause": cause, **extra}))
        elif (
            previous.reason in (BoilerReason.PRE_CLOSE, BoilerReason.PRE_OPEN)
            and status.reason is BoilerReason.IDLE
        ):
            # The demand vanished while the valves were moving: no start, no count.
            decisions.append(Decision("start_cancelled", status, {"waited": previous.reason.value}))
        if status.reason in HOLD_REASONS and (
            status.reason is not previous.reason or status.until != previous.until
        ):
            decisions.append(Decision("hold", status))
        return decisions

    def _presence_decisions(
        self, presence_before: str | None, preheating_before: dict[str, bool]
    ) -> list[Decision]:
        """Logbook entries for a presence change and for each preheat that starts."""
        decisions: list[Decision] = []
        state = self.presence_state
        if state is not None and presence_before is not None and state != presence_before:
            decisions.append(
                Decision(
                    "presence",
                    self.boiler_status,
                    {
                        "state": state,
                        "preset": self.cfg.absence_preset,
                        "expected_return": self.expected_return,
                    },
                )
            )
        for room_id, room in self.rooms.items():
            if room.preheating and not preheating_before.get(room_id, False):
                decisions.append(
                    Decision(
                        "preheat",
                        self.boiler_status,
                        {
                            "room": room.cfg.name,
                            "room_id": room_id,
                            "preheat_until": room.preheat_until,
                            "source": room.preheat_source,
                            "comfort": room.cfg.comfort_temp,
                            "rate": room.heat_rate.rate(self.outdoor.damped),
                        },
                    )
                )
        return decisions

    def _season_decisions(self) -> list[Decision]:
        """Log the start or end of the heating season (automatic or by hand)."""
        season = self.season
        if self._season_logged is None or season.active == self._season_logged:
            return []
        return [
            Decision(
                "season",
                self.boiler_status,
                {
                    "active": season.active,
                    "mode": season.mode,
                    "mean": season.mean_4h,
                    "limit": self.cfg.heating_limit,
                    "days": season.days_above,
                },
            )
        ]

    def _valve_check_decisions(self) -> list[Decision]:
        """Log a valve that fails its pipe check, and when it works again (FR-SAFE-09)."""
        return [
            Decision(
                "valve_check",
                self.boiler_status,
                {
                    "room": room.cfg.name,
                    "room_id": room.cfg.room_id,
                    "entity_id": valve.entity_id,
                    "result": new,
                    "rise": self.valve_checks[valve.entity_id].rise,
                    "minutes": self.cfg.valve_check_s / 60,
                },
            )
            for room, valve, previous, new in self._valve_check_changes
            if new in FAILURES or (previous in FAILURES and new == OK)
        ]

    def _ventilation_decisions(self) -> list[Decision]:
        """Log airing: noticed by a fast drop (FR-WIN-06) and by hand or floor (FR-WIN-07)."""
        decisions = [
            Decision(
                "ventilation",
                self.boiler_status,
                {
                    "room": room.cfg.name,
                    "room_id": room_id,
                    "event": room.vent_event,
                    "drop": room.vent.drop,
                    "pause_until": room.vent_pause_until,
                },
            )
            for room_id, room in self.rooms.items()
            if room.vent_event is not None
        ]
        decisions += [
            Decision(
                "ventilation",
                self.boiler_status,
                {
                    "room": room.cfg.name,
                    "room_id": room_id,
                    "event": f"{room.vent_source or 'manual'}_{room.manual_vent_event}",
                    "vent_until": room.manual_vent_until,
                    "trigger": room.vent_trigger,
                },
            )
            for room_id, room in self.rooms.items()
            if room.manual_vent_event is not None
        ]
        return decisions

    def _room_target_decisions(self, reasons_before: dict[str, TargetReason]) -> list[Decision]:
        """Log rooms whose target changed because of presence or the schedule."""
        decisions: list[Decision] = []
        for room_id, room in self.rooms.items():
            before = reasons_before.get(room_id)
            reason = room.target_reason
            # Only changes between presence and schedule reasons; a manual stop,
            # a window or a permanent change explain themselves elsewhere.
            if (
                before is None
                or reason is before
                or before not in PRESENCE_SCHEDULE_REASONS
                or reason not in PRESENCE_SCHEDULE_REASONS
            ):
                continue
            decisions.append(
                Decision(
                    "room_target",
                    self.boiler_status,
                    {
                        "room": room.cfg.name,
                        "room_id": room_id,
                        "reason": reason.value,
                        "previous": before.value,
                        "target": room.target,
                        "preset": room.effective_preset.value,
                        "target_until": room.target_until,
                        "presence_entity": room.presence_entity,
                        "schedule_entity": room.schedule_entity,
                        "activity": room.active_signals[0] if room.active_signals else None,
                        "idle_s": room.cfg.activity_idle_s,
                    },
                )
            )
        return decisions

    def _temporary_decisions(self) -> list[Decision]:
        """Log a temporary change of a room and its end (FR-MODE-04)."""
        decisions: list[Decision] = []
        for room_id, room in self.rooms.items():
            if not room.temp_events:
                continue
            event = room.temp_events[-1]  # several presses between steps log once
            decisions.append(
                Decision(
                    "temporary",
                    self.boiler_status,
                    {
                        "room": room.cfg.name,
                        "room_id": room_id,
                        "event": "ended" if event == "ended" and not room.temporary else "set",
                        "source": room.temp_source,
                        "offset": room.temp_offset,
                        "base": room.base_target,
                        "target": room.target,
                        "preset": room.effective_preset.value,
                        "base_preset": room.temp_base or room.auto_preset.value,
                        "temporary_until": room.temp_until,
                    },
                )
            )
        return decisions

    def _off_cause(self, previous: BoilerStatus) -> str:
        """Why the boiler was switched off, in more detail than the sequencer knows."""
        cause = self.sequencer.off_cause or "no_demand"
        if self.fault_safe:
            return f"fault:{self.fault_reason or ''}"
        if cause != "no_demand":
            return cause
        if self._held:
            return "external_hold"
        if previous.reason is BoilerReason.MIN_ON_HOLD:
            return "min_on_done"
        if self.modes.mode is SystemMode.OFF:
            return "mode_off"
        if self.summer:
            return "summer"
        if self.window_block:
            return "window_block"
        return "no_demand"

    def _collect_reverts(self, now: datetime) -> None:
        """Record outputs switched outside the controller and set back (FR-BOI-04)."""
        boiler_entity = self.cfg.heat_source.state_entity
        for key, observed, desired in self.tracker.reverts:
            entity_id = boiler_entity if key == BOILER_KEY else key
            if entity_id is None:
                continue
            params: dict[str, Any] = {
                "entity_id": entity_id,
                "output": "boiler" if key == BOILER_KEY else "valve",
                "observed": observed,
                "desired": desired,
            }
            if key != BOILER_KEY and (valve := self.valve_status.get(key)) is not None:
                params["valve_reason"] = valve.reason.value
                params["valve_until"] = valve.until
            self.decisions.append(Decision("reverted", self.boiler_status, params))
            # For valves True means open, for the boiler True means on.
            self.last_revert = {
                "entity_id": entity_id,
                "output": params["output"],
                "found": observed,
                "set_to": desired,
                "at": now.isoformat(),
            }
        self.tracker.reverts.clear()

    def _collect_problems(self, now: datetime) -> None:
        """Active problems for notifications and the notify service (FR-SAFE-04)."""
        problems: dict[str, Problem] = {}
        if self.fault_safe:
            problems["fault_safe"] = Problem(
                "fault_safe", "fault_safe", {"reason": self.fault_reason or ""}
            )
        if self.flow_check.failed:
            problems["no_heat"] = Problem(
                "no_heat",
                "no_heat",
                {
                    "minutes": f"{self.cfg.flow_check_s / 60:g}",
                    "rise": f"{self.cfg.flow_check_rise:g}",
                },
            )
        if self.external_hold.state == "expired":
            problems["external_hold_long"] = Problem(
                "external_hold_long",
                "external_hold_long",
                {
                    "entity": self.cfg.external_hold_entity or "",
                    "minutes": f"{self.cfg.external_hold_max_s / 60:g}",
                },
            )
        if self.ready:
            for room in self.rooms.values():
                name = {"room": room.cfg.name}
                if room.sensor_failure_reported(now):
                    key = f"sensor_failure_{room.cfg.slug}"
                    problems[key] = Problem(key, "sensor_failure", name)
                if room.window.long_block:
                    key = f"window_long_{room.cfg.slug}"
                    problems[key] = Problem(key, "window_long", name)
                if room.not_reached:
                    key = f"not_reached_{room.cfg.slug}"
                    problems[key] = Problem(key, "not_reached", name)
            for room, valve in self.valve_configs:
                check = self.valve_checks.get(valve.entity_id)
                if check is not None and check.failed:
                    key = f"valve_{check.result}_{valve.entity_id}"
                    problems[key] = Problem(
                        key,
                        f"valve_{check.result}",
                        {"room": room.cfg.name, "entity": valve.entity_id},
                    )
                if self.tracker.failed(valve.entity_id):
                    key = f"valve_command_{valve.entity_id}"
                    problems[key] = Problem(
                        key, "valve_command", {"room": room.cfg.name, "entity": valve.entity_id}
                    )
        self.problems = problems

    def _output_commands(self, snap: Snapshot, boiler_on: bool) -> list[Command]:
        """Commands needed to reach the plan, with verification (FR-VAL-04, FR-BOI-04)."""
        cfg = self.cfg
        now = snap.now
        commands: list[Command] = []
        for _room, valve in self.valve_configs:
            reading = snap.get(valve.entity_id)
            desired = self.valve_desired[valve.entity_id]
            if self.tracker.evaluate(
                valve.entity_id,
                now,
                desired=desired,
                observed=observed_open(valve, reading),
                available=reading.available,
                verifiable=True,
                verify_timeout_s=cfg.verify_timeout_s,
                retries=cfg.command_retries,
                keep_alive_s=cfg.keep_alive_s,
            ):
                commands.append(self._valve_command(valve, desired))

        if self.fault_safe:
            # FR-SAFE-02: keep repeating "off".
            commands.extend(self._boiler_commands(on=False))
            return commands
        if self.tracker.evaluate(
            BOILER_KEY,
            now,
            desired=boiler_on,
            observed=self.boiler_observed,
            available=self.boiler_available,
            verifiable=cfg.heat_source.verifiable,
            verify_timeout_s=cfg.verify_timeout_s,
            retries=cfg.command_retries,
            keep_alive_s=cfg.keep_alive_s,
        ):
            commands.extend(self._boiler_commands(on=boiler_on))
        return commands

    @staticmethod
    def _valve_command(valve: ValveConfig, want_open: bool) -> Command:
        if valve.is_valve_domain:
            return Command(valve.entity_id, "open" if want_open else "close")
        energized = not want_open if valve.normally_open else want_open
        return Command(valve.entity_id, "turn_on" if energized else "turn_off")

    def _boiler_commands(self, *, on: bool) -> list[Command]:
        hs = self.cfg.heat_source
        if hs.type == c.HEAT_SOURCE_SELECT and hs.select_entity:
            option = hs.select_on if on else hs.select_off
            return [Command(hs.select_entity, "select", option)]
        if hs.type == c.HEAT_SOURCE_ACTIONS:
            target = hs.on_entity if on else hs.off_entity
            return [Command(target, "run")] if target else []
        if hs.entity:
            return [Command(hs.entity, "turn_on" if on else "turn_off")]
        return []

    def _heartbeat(self, now: datetime) -> Command | None:
        """FR-SAFE-03: toggle the heartbeat output for a hardware watchdog."""
        entity = self.cfg.heartbeat_entity
        if not entity:
            return None
        due = (
            self._heartbeat_at is None
            or (now - self._heartbeat_at).total_seconds() >= self.cfg.heartbeat_interval_s
        )
        if not due:
            return None
        self._heartbeat_at = now
        return Command(entity, "toggle")

    # --- Status for entities ----------------------------------------------

    def room_valve_check(self, room: RoomController) -> tuple[str | None, float | None]:
        """Pipe check of a room (worst valve first) and its pipe temperature (FR-SAFE-09).

        None when no valve of the room has a pipe sensor.
        """
        checks = [
            check
            for valve in room.cfg.valves
            if valve.temp_entity and (check := self.valve_checks.get(valve.entity_id))
        ]
        if not checks:
            return None, None
        results = [check.result for check in checks]
        order = (*FAILURES, "unknown", OK)
        result = next((r for r in order if r in results), "unknown")
        return result, checks[0].temperature

    def window_rooms(self) -> int:
        """Return the number of rooms with an open window or airing (FR-WIN-06)."""
        return sum(
            1
            for r in self.rooms.values()
            if r.window.state is not WindowState.CLOSED or r.vent.active
        )

    def would_command(self) -> dict[str, Any]:
        """Return the outputs the controller wants, shown in shadow mode (FR-SAFE-05)."""
        return {
            "boiler": "on" if self.sequencer.boiler_on and not self.fault_safe else "off",
            "valves": {
                entity: "open" if want else "closed" for entity, want in self.valve_desired.items()
            },
        }

    # --- Persistence ------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        """Serialize everything that must survive a restart (NFR-11)."""
        return {
            "format": STORAGE_FORMAT,
            "modes": self.modes.to_dict(),
            "outdoor": self.outdoor.to_dict(),
            "season": self.season.to_dict(),
            "boiler": self.sequencer.to_dict(),
            "exercise": self.exercise.to_dict(),
            "rooms": {room_id: room.to_dict() for room_id, room in self.rooms.items()},
        }

    def restore(self, data: dict[str, Any] | None, now: datetime) -> None:
        """Restore the state saved by `to_dict`."""
        data = data or {}
        modes = dict(data.get("modes", {}))
        season = dict(data.get("season", {}))
        if not season:
            # Before 0.9: summer was a system mode and a flag of the outdoor engine.
            season = {"active": not data.get("outdoor", {}).get("summer", False)}
            if modes.get("mode") == "summer":
                season.update(mode="off", active=False)
        for key in ("mode", "mode_before_manual"):
            if modes.get(key) == "summer":
                modes[key] = SystemMode.AUTO.value
        self.modes.restore(modes)
        self.season.restore(season)
        self.outdoor.restore(data.get("outdoor", {}))
        self.sequencer.restore(data.get("boiler", {}), now)
        self.exercise.restore(data.get("exercise", {}))
        for room_id, room_data in data.get("rooms", {}).items():
            if room_id in self.rooms:
                self.rooms[room_id].restore(room_data)
