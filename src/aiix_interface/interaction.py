"""Frontend-neutral contracts for requesting one user interaction.

The backend and shared interface protocol describe an interaction; each frontend
decides how to present it.  The TUI uses an inline option picker while the CLI
renders the same choices as numbered lines.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class InteractionOption:
    """One selectable answer in a user interaction."""

    value: str
    label: str
    requires_direction: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-safe interface representation."""

        return {
            "value": self.value,
            "label": self.label,
            "requires_direction": self.requires_direction,
        }


@dataclass(frozen=True, slots=True)
class UserInteraction:
    """A question with ordered options and an optional free-form follow-up."""

    interaction_id: str
    prompt: str
    options: tuple[InteractionOption, ...]
    default: str | None = None
    direction_prompt: str = "Your direction:"

    def __post_init__(self) -> None:
        """Reject ambiguous or unusable interaction contracts."""

        if not self.interaction_id.strip():
            raise ValueError("An interaction id is required.")
        if not self.prompt.strip():
            raise ValueError("An interaction prompt is required.")
        if not self.options:
            raise ValueError("At least one interaction option is required.")
        values = [option.value for option in self.options]
        if any(not value.strip() for value in values) or len(set(values)) != len(values):
            raise ValueError("Interaction option values must be non-empty and unique.")
        if self.default is not None and self.default not in values:
            raise ValueError("The default must name one of the interaction options.")

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-safe interface representation."""

        return {
            "id": self.interaction_id,
            "prompt": self.prompt,
            "options": [option.to_dict() for option in self.options],
            "default": self.default,
            "direction_prompt": self.direction_prompt,
        }

    @classmethod
    def from_dict(cls, value: object) -> "UserInteraction":
        """Parse one interface response contract with strict useful defaults."""

        if not isinstance(value, dict):
            raise ValueError("The interaction contract must be an object.")
        raw_options = value.get("options")
        if not isinstance(raw_options, list):
            raise ValueError("The interaction options must be a list.")
        options: list[InteractionOption] = []
        for raw_option in raw_options:
            if not isinstance(raw_option, dict):
                raise ValueError("Each interaction option must be an object.")
            option_value = str(raw_option.get("value") or "").strip()
            label = str(raw_option.get("label") or option_value).strip()
            options.append(
                InteractionOption(
                    value=option_value,
                    label=label,
                    requires_direction=bool(raw_option.get("requires_direction")),
                )
            )
        raw_default = value.get("default")
        default = str(raw_default).strip() if raw_default is not None else None
        return cls(
            interaction_id=str(value.get("id") or "").strip(),
            prompt=str(value.get("prompt") or "").strip(),
            options=tuple(options),
            default=default or None,
            direction_prompt=str(value.get("direction_prompt") or "Your direction:").strip(),
        )

    def option_for_number(self, value: str) -> InteractionOption | None:
        """Resolve a one-based numeric answer, returning None when it is invalid."""

        stripped = value.strip()
        if not stripped.isdecimal():
            return None
        index = int(stripped) - 1
        if not 0 <= index < len(self.options):
            return None
        return self.options[index]

    def option_for_value(self, value: str) -> InteractionOption | None:
        """Resolve a stable value or visible label case-insensitively."""

        normalized = value.strip().casefold()
        return next(
            (
                option
                for option in self.options
                if normalized in {option.value.casefold(), option.label.casefold()}
            ),
            None,
        )

    def numbered_lines(self, highlighted: int = 0) -> tuple[str, ...]:
        """Render the compact numbered presentation shared by terminal frontends."""

        return tuple(
            f"{'->' if index == highlighted else '  '} {index + 1}. {option.label}"
            for index, option in enumerate(self.options)
        )


def confirmation_interaction(
    interaction_id: str,
    prompt: str,
    *,
    include_other: bool,
    candidates: Iterable[str] = ("approve", "reject"),
) -> UserInteraction:
    """Build the canonical approval interaction used by commands and tools."""

    normalized = tuple(
        dict.fromkeys(
            candidate.strip().lower()
            for candidate in candidates
            if candidate.strip() and candidate.strip().lower() != "other"
        )
    )
    options = [
        InteractionOption(candidate, "deny" if candidate == "reject" else candidate)
        for candidate in normalized
    ]
    if include_other:
        options.append(InteractionOption("other", "others", requires_direction=True))
    default = "reject" if "reject" in normalized else normalized[0] if normalized else None
    return UserInteraction(
        interaction_id=interaction_id,
        prompt=prompt,
        options=tuple(options),
        default=default,
    )
