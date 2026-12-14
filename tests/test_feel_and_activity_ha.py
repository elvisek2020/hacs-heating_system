"""Buttons "I'm cold" / "I'm warm" and rooms heated by their use in Home Assistant.

FR-MODE-04 and FR-SCH-06.
"""

from __future__ import annotations

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import async_capture_events

from custom_components.hydronic_heating.const import (
    CONF_ACTIVITY_ENTITIES,
    CONF_SHADOW_MODE,
    EVENT_DECISION,
)

from .test_runtime import _room_id, _settle, _setup, _wait


async def _press(hass: HomeAssistant, entity_id: str) -> None:
    await hass.services.async_call("button", "press", {"entity_id": entity_id}, blocking=True)
    await _settle(hass)


async def test_cold_and_warm_buttons_move_the_target_for_a_while(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    hass.config.language = "cs"
    freezer.move_to("2026-01-15 11:00:00+00:00")  # 3:00 in the test time zone
    events = async_capture_events(hass, EVENT_DECISION)
    await _setup(hass, **{CONF_SHADOW_MODE: False})
    # Without a schedule the change lasts 12 h, until 15:00.
    assert hass.states.get("button.hh_obyvak_feel_cold") is not None
    await _press(hass, "button.hh_obyvak_feel_cold")
    await _press(hass, "button.hh_obyvak_feel_cold")
    state = hass.states.get("climate.hh_obyvak")
    assert state.state == "auto"
    assert state.attributes["temperature"] == 22.0
    assert state.attributes["temporary"] == "cold"
    assert state.attributes["temporary_offset"] == 1.0
    assert state.attributes["base_target"] == 21.0
    assert state.attributes["target_detail"] == "Komfort 21 °C + 1 °C (Je mi zima) do 15:00."
    logged = [e.data for e in events if e.data["kind"] == "temporary"]
    assert logged[0]["message"] == "Obývák: komfort 21 °C + 0,5 °C (Je mi zima) do 15:00."
    assert logged[0]["entity_id"] == "climate.hh_obyvak"

    for _ in range(2):
        await _press(hass, "button.hh_obyvak_feel_warm")
    state = hass.states.get("climate.hh_obyvak")
    assert state.attributes["temperature"] == 21.0
    assert state.attributes["temporary"] is None
    assert [e.data["event"] for e in events if e.data["kind"] == "temporary"][-1] == "ended"


async def test_unused_room_keeps_setback_until_a_light_goes_on(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    hass.config.language = "cs"
    freezer.move_to("2026-01-15 11:00:00+00:00")
    hass.states.async_set("light.obyvak", "off", {"friendly_name": "Světlo obývák"})
    events = async_capture_events(hass, EVENT_DECISION)
    entry = await _setup(hass, **{CONF_SHADOW_MODE: False})
    subentry = entry.subentries[_room_id(entry, "obyvak")]
    hass.config_entries.async_update_subentry(
        entry, subentry, data={**subentry.data, CONF_ACTIVITY_ENTITIES: ["light.obyvak"]}
    )
    await _settle(hass)
    await _wait(hass, freezer, 121 * 60)
    state = hass.states.get("climate.hh_obyvak")
    assert state.attributes["temperature"] == 19.0
    assert state.attributes["preset_mode"] == "eco"
    assert state.attributes["idle"] is True
    assert state.attributes["target_reason"] == "idle_room"
    assert state.attributes["target_detail"] == (
        "Útlum 19 °C: v místnosti 2 h žádná aktivita, komfort hned při aktivitě."
    )
    logged = [e.data["message"] for e in events if e.data["kind"] == "room_target"]
    assert logged[-1] == "Obývák: útlum 19 °C, v místnosti 2 h žádná aktivita."

    hass.states.async_set("light.obyvak", "on", {"friendly_name": "Světlo obývák"})
    await _settle(hass)
    state = hass.states.get("climate.hh_obyvak")
    assert state.attributes["temperature"] == 21.0
    assert state.attributes["active_signals"] == ["light.obyvak"]
    logged = [e.data["message"] for e in events if e.data["kind"] == "room_target"]
    assert logged[-1] == "Obývák: komfort 21 °C, v místnosti je aktivita (Světlo obývák)."
