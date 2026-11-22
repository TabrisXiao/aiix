"""Prompt collection helpers for internal instruction-chain assembly."""

from __future__ import annotations

from importlib import resources
from typing import Iterable


MODULE_PROMPT_PREFIX = "module:"


class PromptCollectionError(ValueError):
    """Raised when prompt collection input is invalid or missing."""


class PromptCollection:
    """Load named markdown instructions bundled with the backend.

    The prompt collection is an internal backend resource. Session config should
    reference prompts by stable names rather than embedding the full backend
    instruction text directly.
    """

    def __init__(self) -> None:
        # Prompts registered at composition by feature modules, keyed by their
        # `module:<module_id>/<path>` name. Bundled prompts never use that prefix.
        self._registered: dict[str, str] = {}

    def register_prompt(self, name: str, text: str) -> None:
        """Register one module-supplied prompt under a `module:` name."""

        normalized = self._normalize_module_name(name)
        content = str(text).strip()
        if not content:
            raise PromptCollectionError(f"Prompt instruction is empty: {normalized}")
        existing = self._registered.get(normalized)
        if existing is not None and existing != content:
            raise PromptCollectionError(f"Duplicate prompt instruction: {normalized}")
        self._registered[normalized] = content

    def list_prompt_names(self) -> list[str]:
        """Return recursive bundled prompt names in stable order."""

        prompt_root = resources.files("aiix.config.prompts")
        names: list[str] = []

        def collect(directory, prefix: tuple[str, ...] = ()) -> None:
            for resource in directory.iterdir():
                if resource.is_dir():
                    collect(resource, (*prefix, resource.name))
                elif resource.is_file() and resource.name.endswith(".md"):
                    names.append("/".join((*prefix, resource.name[:-3])))

        collect(prompt_root)
        return sorted(names)

    def load_prompt(self, name: str) -> str:
        """Load one bundled or module-registered markdown instruction by name."""

        if str(name).strip().startswith(MODULE_PROMPT_PREFIX):
            normalized = self._normalize_module_name(name)
            try:
                return self._registered[normalized]
            except KeyError:
                raise PromptCollectionError(
                    f"Unknown prompt instruction: {normalized}"
                ) from None
        normalized_name = self._normalize_name(name)
        resource = resources.files("aiix.config.prompts").joinpath(
            *normalized_name.split("/")[:-1],
            f"{normalized_name.split('/')[-1]}.md",
        )
        if not resource.is_file():
            raise PromptCollectionError(f"Unknown prompt instruction: {normalized_name}")
        with resource.open("r", encoding="utf-8") as handle:
            return handle.read().strip()

    def load_prompt_chain(self, names: Iterable[str]) -> list[str]:
        """Load multiple prompt instructions in the requested order."""

        return [self.load_prompt(name) for name in names]

    def assemble_prompt_chain(
        self,
        names: Iterable[str],
        user_system_prompt: str | None = None,
    ) -> str:
        """Join named instructions and optional user prompt into one system prompt.

        The returned string is what the current prototype sends to the model
        gateway as its `system_prompt` argument.
        """

        sections = self.load_prompt_chain(names)
        if user_system_prompt and user_system_prompt.strip():
            sections.append(user_system_prompt.strip())
        return "\n\n".join(section for section in sections if section.strip())

    def _normalize_module_name(self, name: str) -> str:
        text = str(name).strip()
        if not text.startswith(MODULE_PROMPT_PREFIX):
            raise PromptCollectionError(
                f"Module prompt names must start with '{MODULE_PROMPT_PREFIX}'."
            )
        return MODULE_PROMPT_PREFIX + self._normalize_name(
            text[len(MODULE_PROMPT_PREFIX) :]
        )

    def _normalize_name(self, name: str) -> str:
        """Validate and normalize a prompt instruction name."""

        normalized_name = str(name).strip().replace("\\", "/")
        if not normalized_name:
            raise PromptCollectionError("Prompt instruction name must not be empty.")
        parts = normalized_name.split("/")
        if any(
            not part
            or part in {".", ".."}
            or not all(character.isalnum() or character in {"_", "-"} for character in part)
            for part in parts
        ):
            raise PromptCollectionError(
                "Prompt instruction names must be safe '/'-separated names using "
                "only letters, numbers, '_' or '-'."
            )
        return "/".join(parts)
