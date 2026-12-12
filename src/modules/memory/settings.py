"""Settings for the memory classes (`core.modules.memory.settings`).

Each class can be turned on or off and has its own queue capacity. These are
workspace-level values, not session data and not part of the memory file, so a
memory file stays portable between workspaces with different settings. The
session-level `enable_memory` switch stays the master switch for one session.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from modules.memory.records import (
    BEHAVIOR,
    CONVERSATION,
    EXPERIENCE,
    KEY_INFO,
    MEMORY_CLASSES,
    TERMS,
    SYSTEM,
)

DEFAULT_CAPACITIES: dict[str, int] = {
    CONVERSATION: 20,
    EXPERIENCE: 50,
    KEY_INFO: 50,
    TERMS: 100,
    SYSTEM: 30,
    BEHAVIOR: 30,
}


@dataclass(slots=True, frozen=True)
class MemoryClassSettings:
    """Hold the switch and queue capacity of one memory class."""

    enabled: bool = True
    capacity: int = 50


@dataclass(slots=True, frozen=True)
class MemorySettings:
    """Hold the settings of every memory class."""

    classes: dict[str, MemoryClassSettings] = field(
        default_factory=lambda: {
            name: MemoryClassSettings(capacity=DEFAULT_CAPACITIES[name])
            for name in MEMORY_CLASSES
        }
    )

    def enabled(self, memory_class: str) -> bool:
        """Return whether one memory class registers and recalls."""

        settings = self.classes.get(memory_class)
        return settings is not None and settings.enabled

    def capacity(self, memory_class: str) -> int:
        """Return the queue capacity of one memory class."""

        settings = self.classes.get(memory_class)
        return settings.capacity if settings is not None else 0

    @classmethod
    def from_dict(cls, payload: dict[str, Any] | None) -> "MemorySettings":
        """Build settings from the `core.modules.memory.settings` section; invalid values fall back."""

        source = payload if isinstance(payload, dict) else {}
        classes: dict[str, MemoryClassSettings] = {}
        for name in MEMORY_CLASSES:
            section = source.get(name)
            section = section if isinstance(section, dict) else {}
            enabled = section.get("enabled", True)
            try:
                capacity = int(section.get("capacity", DEFAULT_CAPACITIES[name]))
            except (TypeError, ValueError):
                capacity = DEFAULT_CAPACITIES[name]
            classes[name] = MemoryClassSettings(
                enabled=enabled if isinstance(enabled, bool) else True,
                capacity=max(capacity, 1),
            )
        return cls(classes=classes)
