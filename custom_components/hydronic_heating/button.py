"""Manual heating, stop, and "I'm cold" / "I'm warm" of a room (FR-MAN-01, FR-MODE-04)."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .core.model import RoomConfig
from .core.room import TEMP_STEP_K
from .entity import HydronicEntity
from .runtime import HydronicConfigEntry, HydronicHeatingRuntime

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HydronicConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add one button per manual duration, a stop button and two per room."""
    runtime = entry.runtime_data
    buttons: list[ButtonEntity] = [
        ManualButton(runtime, minutes) for minutes in runtime.controller.cfg.manual_durations
    ]
    buttons.append(StopButton(runtime))
    async_add_entities(buttons)
    for room in runtime.rooms:
        async_add_entities(
            [
                FeelButton(runtime, room, "feel_cold", TEMP_STEP_K),
                FeelButton(runtime, room, "feel_warm", -TEMP_STEP_K),
            ],
            config_subentry_id=room.room_id,
        )


class ManualButton(HydronicEntity, ButtonEntity):
    """Start manual heating for a fixed time (`button.hh_manual_<minutes>`)."""

    def __init__(self, runtime: HydronicHeatingRuntime, minutes: int) -> None:
        """Initialize."""
        super().__init__(runtime, "button", f"manual_{minutes}")
        self._attr_translation_key = "manual"
        self._attr_translation_placeholders = {"minutes": str(minutes)}
        self.minutes = minutes

    async def async_press(self) -> None:
        """Start or prolong manual heating."""
        self.runtime.start_manual(self.minutes)


class StopButton(HydronicEntity, ButtonEntity):
    """Stop manual heating (`button.hh_stop`)."""

    def __init__(self, runtime: HydronicHeatingRuntime) -> None:
        """Initialize."""
        super().__init__(runtime, "button", "stop")

    async def async_press(self) -> None:
        """Stop manual heating."""
        self.runtime.stop_manual()


class FeelButton(HydronicEntity, ButtonEntity):
    """Press "I'm cold" or "I'm warm": the room's target moves by a step for a while.

    `button.hh_<room>_feel_cold` and `_feel_warm` (FR-MODE-04).
    """

    def __init__(
        self, runtime: HydronicHeatingRuntime, room: RoomConfig, key: str, step: float
    ) -> None:
        """Initialize."""
        super().__init__(runtime, "button", key, room)
        self.step = step

    async def async_press(self) -> None:
        """Move the target of the room."""
        assert self.room_id is not None
        self.runtime.bump_room(self.room_id, self.step)
