"""Rooms heated by their use: signals of activity (FR-SCH-06)."""

from __future__ import annotations

from datetime import timedelta

from custom_components.hydronic_heating import const as c
from custom_components.hydronic_heating.core.controller import HydronicController
from custom_components.hydronic_heating.core.model import Preset, TargetReason
from custom_components.hydronic_heating.core.room import TEMP_STEP_K

from .helpers import House, controller, room

LIGHT = "light.kuchyne"
SONOS = "media_player.kuchyne"
FRIDGE = "binary_sensor.lednicka"
SCHEDULE = "schedule.dum"


def _kitchen(**room_options) -> tuple[HydronicController, House]:
    """Return the kitchen of 14. 12.: comfort by the house schedule, nobody in it."""
    kitchen = room(
        "kuchyne",
        **{c.CONF_ACTIVITY_ENTITIES: [LIGHT, SONOS, FRIDGE], **room_options},
    )
    ctrl = controller(kitchen, **{c.CONF_HOUSE_SCHEDULE_ENTITY: SCHEDULE})
    house = House(ctrl, temperatures={"kuchyne": 17.8})
    house.set(SCHEDULE, "on")
    house.set(LIGHT, "off")
    house.set(SONOS, "idle")
    house.set(FRIDGE, "off")
    house.step()
    return ctrl, house


def _logged(ctrl: HydronicController) -> list[dict]:
    return [d.params for d in ctrl.decisions if d.kind == "room_target"]


def test_room_without_activity_falls_back_to_setback() -> None:
    ctrl, house = _kitchen()
    kitchen = ctrl.rooms["id_kuchyne"]
    # Without a record the room counts as used at the start, for the idle time.
    assert kitchen.target == 21.0
    house.run(119 * 60)
    assert kitchen.target == 21.0
    logged: list[dict] = []
    for _ in range(4):
        house.run(30)
        logged += _logged(ctrl)
    assert kitchen.target == 19.0
    assert kitchen.idle
    assert kitchen.effective_preset is Preset.ECO
    assert kitchen.target_reason is TargetReason.IDLE_ROOM
    assert [(p["previous"], p["reason"]) for p in logged] == [("schedule_comfort", "idle_room")]
    assert logged[0]["idle_s"] == 7200


def test_activity_brings_comfort_at_once_and_holds_it() -> None:
    ctrl, house = _kitchen()
    kitchen = ctrl.rooms["id_kuchyne"]
    house.run(3 * 3600)
    assert kitchen.idle
    house.set(LIGHT, "on")
    house.step()
    assert kitchen.target == 21.0
    assert kitchen.target_reason is TargetReason.SCHEDULE_COMFORT
    logged = _logged(ctrl)
    assert (logged[0]["previous"], logged[0]["activity"]) == ("idle_room", LIGHT)
    house.set(LIGHT, "off")
    house.run(119 * 60)
    assert kitchen.target == 21.0  # comfort lasts the idle time after the last use
    house.run(2 * 60)
    assert kitchen.target == 19.0


def test_media_and_doors_count_but_idle_or_unavailable_do_not() -> None:
    ctrl, house = _kitchen()
    kitchen = ctrl.rooms["id_kuchyne"]
    house.run(3 * 3600)
    for entity, state in ((SONOS, "idle"), (SONOS, "unavailable"), (LIGHT, "unavailable")):
        house.set(entity, state)
        house.step()
        assert kitchen.idle, (entity, state)
    house.set(SONOS, "playing")
    house.step()
    assert not kitchen.idle
    house.set(SONOS, "idle")
    house.run(3 * 3600)
    house.set(FRIDGE, "on")  # the fridge door
    house.step()
    assert not kitchen.idle


def test_outside_the_window_or_on_a_weekend_nothing_changes() -> None:
    # T0 is Thursday 11:00 UTC, 12:00 in Prague.
    ctrl, house = _kitchen(**{c.CONF_ACTIVITY_FROM: "08:00:00", c.CONF_ACTIVITY_TO: "12:00:00"})
    house.run(3 * 3600)
    assert not ctrl.rooms["id_kuchyne"].idle  # 15:00, after the window
    ctrl, house = _kitchen(**{c.CONF_ACTIVITY_WORKDAYS: True})
    house.now += timedelta(days=2)  # Saturday
    house.run(3 * 3600)
    assert not ctrl.rooms["id_kuchyne"].idle
    ctrl, house = _kitchen(**{c.CONF_ACTIVITY_FROM: "22:00:00", c.CONF_ACTIVITY_TO: "16:00:00"})
    house.run(3 * 3600)
    assert ctrl.rooms["id_kuchyne"].idle  # over midnight, 15:00 is inside


def test_without_signals_nothing_changes_and_the_schedule_wins() -> None:
    ctrl = controller(room("kuchyne"), **{c.CONF_HOUSE_SCHEDULE_ENTITY: SCHEDULE})
    house = House(ctrl, temperatures={"kuchyne": 17.8})
    house.set(SCHEDULE, "on")
    house.run(4 * 3600)
    assert ctrl.rooms["id_kuchyne"].target == 21.0
    ctrl, house = _kitchen()
    house.set(SCHEDULE, "off")
    house.run(3 * 3600)
    kitchen = ctrl.rooms["id_kuchyne"]
    assert kitchen.target_reason is TargetReason.SCHEDULE_ECO
    assert not kitchen.idle


def test_cold_button_is_activity_and_its_step_counts_from_comfort() -> None:
    ctrl, house = _kitchen()
    kitchen = ctrl.rooms["id_kuchyne"]
    house.run(3 * 3600)
    assert kitchen.idle
    kitchen.bump(TEMP_STEP_K, house.now)
    house.step()
    assert kitchen.target == 21.5
    assert kitchen.temp_base == "comfort"


def test_last_activity_survives_a_restart() -> None:
    ctrl, house = _kitchen()
    house.run(3 * 3600)
    restored = controller(
        room("kuchyne", **{c.CONF_ACTIVITY_ENTITIES: [LIGHT]}),
        **{c.CONF_HOUSE_SCHEDULE_ENTITY: SCHEDULE},
    )
    restored.restore(ctrl.to_dict(), house.now)
    assert restored.rooms["id_kuchyne"].last_activity == ctrl.rooms["id_kuchyne"].last_activity
