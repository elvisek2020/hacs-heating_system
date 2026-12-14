"""Temporary changes in auto and "I'm cold" / "I'm warm" (FR-MODE-04)."""

from __future__ import annotations

from datetime import timedelta

from custom_components.hydronic_heating import const as c
from custom_components.hydronic_heating.core.controller import HydronicController
from custom_components.hydronic_heating.core.model import Preset, RoomHvacMode, TargetReason
from custom_components.hydronic_heating.core.room import TEMP_MAX_S, TEMP_STEP_K

from .helpers import House, controller, room

SCHEDULE = "schedule.dum"


def _house(**options) -> tuple[HydronicController, House]:
    """Return a room on the house schedule with comfort until 20:30."""
    ctrl = controller(room("obyvak"), **{c.CONF_HOUSE_SCHEDULE_ENTITY: SCHEDULE, **options})
    house = House(ctrl, temperatures={"obyvak": 20.0})
    house.set(SCHEDULE, "on", next_event=_evening(house))
    house.step()
    return ctrl, house


def _evening(house: House):
    return house.now.replace(hour=20, minute=30, second=0)


def _logged(ctrl: HydronicController) -> list[dict]:
    return [d.params for d in ctrl.decisions if d.kind == "temporary"]


def test_cold_moves_the_target_by_steps_up_to_the_limit() -> None:
    """The case of 14. 12.: comfort 21 °C, "I'm cold" twice, the room stays in auto."""
    ctrl, house = _house()
    obyvak = ctrl.rooms["id_obyvak"]
    assert obyvak.target == 21.0
    obyvak.bump(TEMP_STEP_K, house.now)
    house.step()
    assert obyvak.target == 21.5
    assert obyvak.hvac_mode is RoomHvacMode.AUTO
    assert not obyvak.override_active
    assert obyvak.target_reason is TargetReason.TEMPORARY
    assert obyvak.target_until == _evening(house)
    logged = _logged(ctrl)
    assert logged[0] | {"temporary_until": None} == {
        "room": "Obyvak",
        "room_id": "id_obyvak",
        "event": "set",
        "source": "cold",
        "offset": 0.5,
        "base": 21.0,
        "target": 21.5,
        "preset": "comfort",
        "base_preset": "comfort",
        "temporary_until": None,
    }
    obyvak.bump(TEMP_STEP_K, house.now)
    house.step()
    assert obyvak.target == 22.0
    for _ in range(10):
        obyvak.bump(TEMP_STEP_K, house.now)
    house.step()
    assert obyvak.target == 23.0  # at most 2 °C above comfort
    assert obyvak.temp_until == _evening(house)  # the end stays from the first press


def test_change_ends_at_the_next_change_of_the_schedule() -> None:
    ctrl, house = _house()
    obyvak = ctrl.rooms["id_obyvak"]
    obyvak.bump(-TEMP_STEP_K, house.now)
    house.step()
    assert obyvak.target == 20.5
    assert obyvak.temp_source == "warm"
    house.now = _evening(house)
    house.set(SCHEDULE, "off", next_event=_evening(house) + timedelta(hours=9))
    house.step()
    assert not obyvak.temporary
    assert obyvak.target == 19.0
    assert obyvak.target_reason is TargetReason.SCHEDULE_ECO
    assert [p["event"] for p in _logged(ctrl)] == ["ended"]


def test_change_ends_when_the_target_of_auto_changes() -> None:
    """Nobody is home any more: the base turns to setback and the change ends."""
    family = "group.rodina"
    ctrl, house = _house(**{c.CONF_HOUSE_PRESENCE_ENTITY: family})
    house.set(family, "home")
    house.step()
    obyvak = ctrl.rooms["id_obyvak"]
    obyvak.set_target(22.5, house.now)
    house.step()
    assert obyvak.target == 22.5
    house.set(family, "not_home")
    house.run(30)
    assert not obyvak.temporary
    assert obyvak.target == 19.0


def test_opposite_press_returns_to_the_schedule() -> None:
    ctrl, house = _house()
    obyvak = ctrl.rooms["id_obyvak"]
    obyvak.bump(TEMP_STEP_K, house.now)
    house.step()
    obyvak.bump(-TEMP_STEP_K, house.now)
    house.step()
    assert not obyvak.temporary
    assert obyvak.target == 21.0
    assert obyvak.target_reason is TargetReason.SCHEDULE_COMFORT


def test_temporary_target_and_preset_and_buttons_on_them() -> None:
    ctrl, house = _house()
    obyvak = ctrl.rooms["id_obyvak"]
    obyvak.set_preset(Preset.ECO, house.now)
    house.step()
    assert obyvak.target == 19.0
    assert obyvak.effective_preset is Preset.ECO
    assert obyvak.hvac_mode is RoomHvacMode.AUTO
    obyvak.bump(TEMP_STEP_K, house.now)  # the preset turns into a temporary target
    house.step()
    assert obyvak.target == 19.5
    assert obyvak.effective_preset is Preset.NONE
    assert obyvak.temp_until == _evening(house)


def test_without_a_schedule_the_change_lasts_twelve_hours() -> None:
    ctrl = controller(room("obyvak"))
    house = House(ctrl, temperatures={"obyvak": 20.0})
    house.step()
    obyvak = ctrl.rooms["id_obyvak"]
    obyvak.bump(TEMP_STEP_K, house.now)
    house.step()
    assert obyvak.temp_until == house.now + timedelta(seconds=TEMP_MAX_S)
    house.now += timedelta(seconds=TEMP_MAX_S)
    house.step()
    assert not obyvak.temporary


def test_manual_mode_moves_its_own_target_and_off_ignores_the_buttons() -> None:
    ctrl, house = _house()
    obyvak = ctrl.rooms["id_obyvak"]
    obyvak.set_hvac_mode(RoomHvacMode.HEAT, house.now)
    obyvak.bump(-TEMP_STEP_K, house.now)
    house.step()
    assert obyvak.target == 20.5
    assert obyvak.override_active and not obyvak.temporary
    obyvak.set_hvac_mode(RoomHvacMode.OFF, house.now)
    obyvak.bump(TEMP_STEP_K, house.now)
    house.step()
    assert obyvak.target is None and not obyvak.temporary


def test_change_survives_a_restart() -> None:
    ctrl, house = _house()
    ctrl.rooms["id_obyvak"].bump(TEMP_STEP_K, house.now)
    house.step()
    restored = controller(room("obyvak"), **{c.CONF_HOUSE_SCHEDULE_ENTITY: SCHEDULE})
    restored.restore(ctrl.to_dict(), house.now)
    room_ = restored.rooms["id_obyvak"]
    assert (room_.temp_source, room_.temp_offset, room_.temp_until) == (
        "cold",
        0.5,
        _evening(house),
    )
