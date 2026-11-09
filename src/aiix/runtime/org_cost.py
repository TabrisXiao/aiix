"""Query providers' organization cost reports with admin credentials.

Each provider's admin API reports billed organization spend in daily UTC buckets.
These figures cover the whole organization (every key, project, and user), not this
workspace or session; the per-session status-bar estimate is computed locally from
response usage instead (`usage_cost_plugin.py`). Today's bucket is still filling, so
a provider may lag behind recent calls.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Mapping
from urllib.parse import urlencode

from aiix.security.secret_store import SecretStore, load_secret_from_environment

OPENAI_ADMIN_SECRET_NAME = "openai_admin_api_key"
ANTHROPIC_ADMIN_SECRET_NAME = "claude_admin_api_key"

_OPENAI_COSTS_URL = "https://api.openai.com/v1/organization/costs"
_ANTHROPIC_COSTS_URL = "https://api.anthropic.com/v1/organizations/cost_report"
_ANTHROPIC_VERSION = "2023-06-01"
_REQUEST_TIMEOUT_SECONDS = 20.0
# Today is one bucket; pagination only splits its results, so a few pages suffice.
_MAX_PAGES = 10

# `fetch_json(url, headers)` returns the decoded body, or raises `OrgCostError`.
FetchJson = Callable[[str, Mapping[str, str]], object]


class OrgCostError(RuntimeError):
    """A provider cost query failed; the message never contains a credential."""


@dataclass(frozen=True, slots=True)
class ProviderDayCost:
    """One provider's organization spend for one UTC day."""

    provider: str
    status: str  # "ok", "missing_key", or "error"
    amount_usd: float | None = None
    message: str = ""


@dataclass(frozen=True, slots=True)
class OrgDayCost:
    """Every configured provider's organization spend for one UTC day."""

    date: str
    providers: tuple[ProviderDayCost, ...]


class OrgCostService:
    """Report today's organization spend from each provider's admin cost API."""

    def __init__(
        self,
        secret_store: SecretStore,
        *,
        fetch_json: FetchJson | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._secret_store = secret_store
        self._fetch_json = fetch_json or _urllib_fetch_json
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def today(self) -> OrgDayCost:
        """Return today's (UTC) spend; a provider failure never fails the others."""

        day_start = self._clock().astimezone(timezone.utc).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        return OrgDayCost(
            date=day_start.date().isoformat(),
            providers=(
                self._query(
                    "openai",
                    OPENAI_ADMIN_SECRET_NAME,
                    lambda key: self._openai_day(key, day_start),
                ),
                self._query(
                    "anthropic",
                    ANTHROPIC_ADMIN_SECRET_NAME,
                    lambda key: self._anthropic_day(key, day_start),
                ),
            ),
        )

    def _query(
        self,
        provider: str,
        secret_name: str,
        fetch_day: Callable[[str], float],
    ) -> ProviderDayCost:
        """Run one provider's query, folding absence and failure into its status."""

        load_secret_from_environment(self._secret_store, secret_name)
        key = self._secret_store.get_secret(secret_name)
        if not key:
            return ProviderDayCost(
                provider=provider,
                status="missing_key",
                message=f"Set the '{secret_name}' admin key to query organization cost.",
            )
        try:
            amount = fetch_day(key)
        except OrgCostError as exc:
            return ProviderDayCost(provider=provider, status="error", message=str(exc))
        return ProviderDayCost(provider=provider, status="ok", amount_usd=amount)

    def _openai_day(self, key: str, day_start: datetime) -> float:
        """Sum OpenAI's cost results for the bucket starting at *day_start*."""

        headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
        query: dict[str, object] = {
            "start_time": int(day_start.timestamp()),
            "end_time": int((day_start + timedelta(days=1)).timestamp()),
            "bucket_width": "1d",
            "limit": 1,
        }
        total = 0.0
        for body in self._pages(_OPENAI_COSTS_URL, query, headers):
            for result in _bucket_results(body):
                amount = result.get("amount")
                if not isinstance(amount, dict):
                    continue
                currency = str(amount.get("currency") or "usd").lower()
                if currency != "usd":
                    raise OrgCostError(f"OpenAI reported an unsupported currency: {currency}.")
                total += _number(amount.get("value"), "OpenAI cost value")
        return total

    def _anthropic_day(self, key: str, day_start: datetime) -> float:
        """Sum Anthropic's cost results for the bucket starting at *day_start*.

        Amounts are decimal strings in cents (``"123.45"`` is $1.23).
        """

        headers = {
            "x-api-key": key,
            "anthropic-version": _ANTHROPIC_VERSION,
            "Accept": "application/json",
        }
        query: dict[str, object] = {
            "starting_at": day_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "bucket_width": "1d",
            "limit": 1,
        }
        cents = 0.0
        for body in self._pages(_ANTHROPIC_COSTS_URL, query, headers):
            for result in _bucket_results(body):
                currency = str(result.get("currency") or "USD").upper()
                if currency != "USD":
                    raise OrgCostError(
                        f"Anthropic reported an unsupported currency: {currency}."
                    )
                cents += _number(result.get("amount"), "Anthropic cost amount")
        return cents / 100.0

    def _pages(
        self,
        url: str,
        query: dict[str, object],
        headers: Mapping[str, str],
    ):
        """Yield each decoded page, following `next_page` cursors."""

        page: str | None = None
        for _ in range(_MAX_PAGES):
            params = dict(query)
            if page:
                params["page"] = page
            body = self._fetch_json(f"{url}?{urlencode(params)}", headers)
            if not isinstance(body, dict):
                raise OrgCostError("Provider returned an unexpected cost report.")
            yield body
            page = body.get("next_page") if body.get("has_more") else None
            if not isinstance(page, str) or not page:
                return
        raise OrgCostError("Provider cost report had too many pages.")


def _bucket_results(body: dict) -> list[dict]:
    """Return every result item across a page's buckets."""

    results: list[dict] = []
    buckets = body.get("data")
    for bucket in buckets if isinstance(buckets, list) else []:
        items = bucket.get("results") if isinstance(bucket, dict) else None
        results.extend(item for item in items or [] if isinstance(item, dict))
    return results


def _number(value: object, label: str) -> float:
    """Parse one provider amount, which may be a number or a decimal string."""

    try:
        return float(value) if value is not None else 0.0
    except (TypeError, ValueError):
        raise OrgCostError(f"{label} is not a number.") from None


def _urllib_fetch_json(url: str, headers: Mapping[str, str]) -> object:
    """GET one fixed provider endpoint and decode its JSON body."""

    request = urllib.request.Request(url, headers=dict(headers), method="GET")
    try:
        with urllib.request.urlopen(request, timeout=_REQUEST_TIMEOUT_SECONDS) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code in {401, 403}:
            raise OrgCostError(
                f"Admin key was rejected (HTTP {exc.code}); a regular API key cannot "
                "read organization cost."
            ) from None
        raise OrgCostError(f"Cost API returned HTTP {exc.code}.") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise OrgCostError(f"Cost API request failed: {reason}.") from None
    except (json.JSONDecodeError, UnicodeError):
        raise OrgCostError("Cost API returned a body that is not JSON.") from None
