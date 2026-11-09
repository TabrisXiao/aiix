"""Shared text projection of `info.cost.report` for the CLI and TUI."""

from __future__ import annotations

from typing import Any, Mapping

# Secret items holding provider organization admin keys. They match the backend's
# names in `aiix.runtime.org_cost`; the frontend seeds them from the OS vault before
# asking for a report, since only the selected model's key is seeded at startup.
ADMIN_COST_SECRET_NAMES = ("openai_admin_api_key", "claude_admin_api_key")

_PROVIDER_LABELS = {"openai": "OpenAI", "anthropic": "Anthropic"}


def format_cost_report(data: Mapping[str, Any]) -> list[str]:
    """Return display lines (without a prefix) for one cost report payload."""

    date = str(data.get("date") or "today")
    providers = data.get("providers")
    items = [item for item in providers or () if isinstance(item, Mapping)]
    lines = [f"organization spend for {date} (UTC, billed so far):"]
    total = 0.0
    reported = 0
    for item in items:
        provider = str(item.get("provider") or "provider")
        label = _PROVIDER_LABELS.get(provider, provider)
        status = str(item.get("status") or "")
        amount = item.get("amount_usd")
        if status == "ok" and isinstance(amount, (int, float)):
            total += float(amount)
            reported += 1
            lines.append(f"  {label}: ${amount:,.2f}")
        elif status == "missing_key":
            lines.append(f"  {label}: not configured. {item.get('message') or ''}".rstrip())
        else:
            lines.append(f"  {label}: unavailable. {item.get('message') or ''}".rstrip())
    if reported > 1:
        lines.append(f"  Total: ${total:,.2f}")
    return lines
