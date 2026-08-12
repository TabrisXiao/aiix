"""Usage-cost estimation helpers for model-backed runs."""

from __future__ import annotations

import json
from dataclasses import dataclass
from importlib import resources
from typing import Any, Protocol


@dataclass(slots=True)
class UsageSnapshot:
    """Describe normalized token usage and estimated spend for one model call."""

    provider: str
    model: str
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    total_tokens: int
    estimated_cost_usd: float
    pricing_source: str

    def to_dict(self) -> dict[str, Any]:
        """Convert the snapshot into a plain serializable dictionary."""

        return {
            "provider": self.provider,
            "model": self.model,
            "input_tokens": self.input_tokens,
            "cached_input_tokens": self.cached_input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
            "estimated_cost_usd": round(self.estimated_cost_usd, 8),
            "pricing_source": self.pricing_source,
        }


class UsageCostPlugin(Protocol):
    """Define the interface used to estimate usage cost from API responses."""

    def build_usage_snapshot(self, model: str, usage: object) -> UsageSnapshot | None:
        """Build one normalized usage snapshot from provider-specific usage data."""


@dataclass(frozen=True, slots=True)
class OpenAIModelPricing:
    """Hold the token prices for one OpenAI text model."""

    input_per_million: float
    cached_input_per_million: float
    output_per_million: float


class OpenAIUsageCostPlugin:
    """Estimate per-call OpenAI cost from response usage and a local price table."""

    def __init__(self, pricing_table: dict[str, OpenAIModelPricing] | None = None) -> None:
        """Store the pricing table used for estimation.

        The pricing data is bundled locally so the runtime can estimate cost
        without a network dependency during each request. It should be updated
        when the project's supported models or official rates change.
        """

        self._pricing_table = pricing_table or self._load_default_pricing_table()

    def build_usage_snapshot(self, model: str, usage: object) -> UsageSnapshot | None:
        """Convert one OpenAI usage object into a cost estimate."""

        pricing = self._resolve_pricing(model)
        if pricing is None or usage is None:
            return None

        input_tokens = self._coerce_usage_value(
            self._first_usage_field(usage, "prompt_tokens", "input_tokens")
        )
        output_tokens = self._coerce_usage_value(
            self._first_usage_field(usage, "completion_tokens", "output_tokens")
        )
        total_tokens = self._coerce_usage_value(self._read_usage_field(usage, "total_tokens"))
        prompt_details = self._first_usage_field(
            usage,
            "prompt_tokens_details",
            "input_tokens_details",
        )
        cached_input_tokens = self._coerce_usage_value(
            self._read_usage_field(prompt_details, "cached_tokens")
        )

        non_cached_input_tokens = max(input_tokens - cached_input_tokens, 0)
        estimated_cost_usd = (
            (non_cached_input_tokens / 1_000_000) * pricing.input_per_million
            + (cached_input_tokens / 1_000_000) * pricing.cached_input_per_million
            + (output_tokens / 1_000_000) * pricing.output_per_million
        )

        return UsageSnapshot(
            provider="openai",
            model=model,
            input_tokens=input_tokens,
            cached_input_tokens=cached_input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
            estimated_cost_usd=estimated_cost_usd,
            pricing_source="bundled_openai_pricing",
        )

    def _resolve_pricing(self, model: str) -> OpenAIModelPricing | None:
        """Find the best bundled pricing match for one model name."""

        normalized_model = model.strip()
        if not normalized_model:
            return None
        if normalized_model in self._pricing_table:
            return self._pricing_table[normalized_model]

        for known_model, pricing in sorted(
            self._pricing_table.items(),
            key=lambda item: len(item[0]),
            reverse=True,
        ):
            if normalized_model.startswith(f"{known_model}-"):
                return pricing
        return None

    def _load_default_pricing_table(self) -> dict[str, OpenAIModelPricing]:
        """Load the bundled OpenAI pricing table used by the prototype."""

        resource = resources.files("aiix.config").joinpath("openai_pricing.json")
        with resource.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)

        models = payload.get("models", {})
        pricing_table: dict[str, OpenAIModelPricing] = {}
        for model_name, pricing_payload in models.items():
            if not isinstance(model_name, str) or not isinstance(pricing_payload, dict):
                continue
            pricing_table[model_name] = OpenAIModelPricing(
                input_per_million=float(pricing_payload["input_per_million"]),
                cached_input_per_million=float(pricing_payload["cached_input_per_million"]),
                output_per_million=float(pricing_payload["output_per_million"]),
            )
        return pricing_table

    def _coerce_usage_value(self, value: object) -> int:
        """Convert one provider usage field into a safe non-negative integer."""

        try:
            resolved_value = int(value) if value is not None else 0
        except (TypeError, ValueError):
            return 0
        return max(resolved_value, 0)

    def _read_usage_field(self, payload: object, field_name: str) -> object:
        """Read one usage field from either an object or a dictionary."""

        if payload is None:
            return None
        if isinstance(payload, dict):
            return payload.get(field_name)
        return getattr(payload, field_name, None)

    def _first_usage_field(self, payload: object, *field_names: str) -> object:
        """Return the first present field across OpenAI API usage shapes."""

        for field_name in field_names:
            value = self._read_usage_field(payload, field_name)
            if value is not None:
                return value
        return None


@dataclass(frozen=True, slots=True)
class AnthropicModelPricing:
    """Hold standard token prices for one Anthropic model."""

    input_per_million: float
    cache_write_per_million: float
    cached_input_per_million: float
    output_per_million: float


class AnthropicUsageCostPlugin:
    """Normalize Anthropic usage and estimate standard Messages API cost."""

    def __init__(
        self,
        pricing_table: dict[str, AnthropicModelPricing] | None = None,
    ) -> None:
        self._pricing_table = pricing_table or self._load_default_pricing_table()

    def build_usage_snapshot(self, model: str, usage: object) -> UsageSnapshot | None:
        """Convert Anthropic usage fields into the shared usage snapshot."""

        pricing = self._pricing_table.get(model.strip())
        if pricing is None or usage is None:
            return None

        input_tokens = _coerce_non_negative_int(_read_field(usage, "input_tokens"))
        cache_write_tokens = _coerce_non_negative_int(
            _read_field(usage, "cache_creation_input_tokens")
        )
        cached_input_tokens = _coerce_non_negative_int(
            _read_field(usage, "cache_read_input_tokens")
        )
        output_tokens = _coerce_non_negative_int(_read_field(usage, "output_tokens"))
        total_input_tokens = input_tokens + cache_write_tokens + cached_input_tokens
        estimated_cost_usd = (
            (input_tokens / 1_000_000) * pricing.input_per_million
            + (cache_write_tokens / 1_000_000) * pricing.cache_write_per_million
            + (cached_input_tokens / 1_000_000) * pricing.cached_input_per_million
            + (output_tokens / 1_000_000) * pricing.output_per_million
        )

        return UsageSnapshot(
            provider="anthropic",
            model=model,
            input_tokens=total_input_tokens,
            cached_input_tokens=cached_input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_input_tokens + output_tokens,
            estimated_cost_usd=estimated_cost_usd,
            pricing_source="bundled_anthropic_pricing",
        )

    def _load_default_pricing_table(self) -> dict[str, AnthropicModelPricing]:
        """Load the bundled Anthropic pricing table."""

        resource = resources.files("aiix.config").joinpath("anthropic_pricing.json")
        with resource.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)

        pricing_table: dict[str, AnthropicModelPricing] = {}
        for model_name, pricing_payload in payload.get("models", {}).items():
            if not isinstance(model_name, str) or not isinstance(pricing_payload, dict):
                continue
            pricing_table[model_name] = AnthropicModelPricing(
                input_per_million=float(pricing_payload["input_per_million"]),
                cache_write_per_million=float(
                    pricing_payload["cache_write_per_million"]
                ),
                cached_input_per_million=float(
                    pricing_payload["cached_input_per_million"]
                ),
                output_per_million=float(pricing_payload["output_per_million"]),
            )
        return pricing_table


def _coerce_non_negative_int(value: object) -> int:
    """Convert a provider usage value into a safe integer."""

    try:
        resolved = int(value) if value is not None else 0
    except (TypeError, ValueError):
        return 0
    return max(resolved, 0)


def _read_field(payload: object, field_name: str) -> object:
    """Read a field from either an SDK object or a dictionary."""

    if payload is None:
        return None
    if isinstance(payload, dict):
        return payload.get(field_name)
    return getattr(payload, field_name, None)
