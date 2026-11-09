"""Verify `/cost.today`: provider admin cost queries, the package route, and rendering.

No network: the provider HTTP call is replaced by a recording fake.
"""

from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from aiix_interface import InMemorySecretStore as VaultStore  # noqa: E402
from aiix_interface import InterfaceConfig  # noqa: E402
from aiix_interface.cost_report import format_cost_report  # noqa: E402
from aiix.orchestration.ports import InterfaceEndpoint  # noqa: E402
from aiix.runtime.org_cost import (  # noqa: E402
    ANTHROPIC_ADMIN_SECRET_NAME,
    OPENAI_ADMIN_SECRET_NAME,
    OrgCostError,
    OrgCostService,
)
from aiix.security.secret_store import InMemorySecretStore  # noqa: E402
from inproc_harness import InProcApp  # noqa: E402

NOW = datetime(2026, 11, 7, 15, 30, tzinfo=timezone.utc)
DAY_START = int(datetime(2026, 11, 7, tzinfo=timezone.utc).timestamp())


class FakeProviders:
    """Answer both providers' cost endpoints and record every request."""

    def __init__(self, *, fail_anthropic: str | None = None) -> None:
        self.requests: list[tuple[str, dict[str, list[str]], dict[str, str]]] = []
        self.fail_anthropic = fail_anthropic

    def __call__(self, url: str, headers) -> object:
        parts = urlsplit(url)
        query = parse_qs(parts.query)
        self.requests.append((parts.netloc + parts.path, query, dict(headers)))
        if parts.netloc == "api.openai.com":
            # Two pages: pagination must be followed and both pages summed.
            if "page" not in query:
                return {
                    "object": "page",
                    "data": [
                        {
                            "start_time": DAY_START,
                            "results": [{"amount": {"value": 1.25, "currency": "usd"}}],
                        }
                    ],
                    "has_more": True,
                    "next_page": "page_2",
                }
            return {
                "object": "page",
                "data": [
                    {
                        "start_time": DAY_START,
                        "results": [{"amount": {"value": 0.5, "currency": "usd"}}],
                    }
                ],
                "has_more": False,
                "next_page": None,
            }
        if self.fail_anthropic:
            raise OrgCostError(self.fail_anthropic)
        # Anthropic reports cents as decimal strings.
        return {
            "data": [
                {
                    "starting_at": "2026-11-07T00:00:00Z",
                    "results": [
                        {"amount": "123.45", "currency": "USD"},
                        {"amount": "76.55", "currency": "USD"},
                    ],
                }
            ],
            "has_more": False,
            "next_page": None,
        }


def check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def test_service() -> None:
    store = InMemorySecretStore()
    store.set_secret(OPENAI_ADMIN_SECRET_NAME, "sk-admin-openai-secret")
    store.set_secret(ANTHROPIC_ADMIN_SECRET_NAME, "sk-ant-admin-secret")
    fake = FakeProviders()
    day = OrgCostService(store, fetch_json=fake, clock=lambda: NOW).today()

    check(day.date == "2026-11-07", f"date: {day.date}")
    by_provider = {item.provider: item for item in day.providers}
    check(by_provider["openai"].status == "ok", f"openai: {by_provider['openai']}")
    check(abs(by_provider["openai"].amount_usd - 1.75) < 1e-9, "openai pages not summed")
    check(abs(by_provider["anthropic"].amount_usd - 2.0) < 1e-9, "anthropic cents not converted")

    openai_calls = [r for r in fake.requests if r[0].startswith("api.openai.com")]
    check(len(openai_calls) == 2, "openai pagination not followed")
    _, first_query, first_headers = openai_calls[0]
    check(first_query["start_time"] == [str(DAY_START)], f"openai window: {first_query}")
    check(first_query["end_time"] == [str(DAY_START + 86400)], f"openai end: {first_query}")
    check(openai_calls[1][1]["page"] == ["page_2"], "openai cursor not passed")
    check(first_headers["Authorization"] == "Bearer sk-admin-openai-secret", "openai auth")

    anthropic_calls = [r for r in fake.requests if r[0].startswith("api.anthropic.com")]
    _, a_query, a_headers = anthropic_calls[0]
    check(a_query["starting_at"] == ["2026-11-07T00:00:00Z"], f"anthropic window: {a_query}")
    check(a_headers["x-api-key"] == "sk-ant-admin-secret", "anthropic auth")
    check("anthropic-version" in a_headers, "anthropic version header")
    print("provider queries, pagination, and units: ok")

    # Missing keys and failures are per-provider and never echo a credential.
    partial = InMemorySecretStore()
    partial.set_secret(ANTHROPIC_ADMIN_SECRET_NAME, "sk-ant-admin-secret")
    saved_env = {name: os.environ.pop(name, None) for name in ("OPENAI_ADMIN_KEY",)}
    try:
        day = OrgCostService(
            partial,
            fetch_json=FakeProviders(fail_anthropic="Cost API returned HTTP 500."),
            clock=lambda: NOW,
        ).today()
    finally:
        for name, value in saved_env.items():
            if value is not None:
                os.environ[name] = value
    by_provider = {item.provider: item for item in day.providers}
    check(by_provider["openai"].status == "missing_key", f"missing: {by_provider['openai']}")
    check(OPENAI_ADMIN_SECRET_NAME in by_provider["openai"].message, "missing-key hint")
    check(by_provider["anthropic"].status == "error", f"error: {by_provider['anthropic']}")
    check(
        all("sk-" not in item.message for item in day.providers),
        "a credential leaked into a status message",
    )
    print("missing key and provider failure isolation: ok")


def test_formatter() -> None:
    lines = format_cost_report(
        {
            "date": "2026-11-07",
            "providers": [
                {"provider": "openai", "status": "ok", "amount_usd": 1.75},
                {"provider": "anthropic", "status": "ok", "amount_usd": 2.0},
            ],
        }
    )
    check(lines[0].startswith("organization spend for 2026-11-07"), f"header: {lines}")
    check("  OpenAI: $1.75" in lines and "  Anthropic: $2.00" in lines, f"rows: {lines}")
    check(lines[-1] == "  Total: $3.75", f"total: {lines}")
    single = format_cost_report(
        {
            "date": "2026-11-07",
            "providers": [
                {"provider": "openai", "status": "missing_key", "message": "Set it."},
                {"provider": "anthropic", "status": "ok", "amount_usd": 2.0},
            ],
        }
    )
    check("  OpenAI: not configured. Set it." in single, f"missing row: {single}")
    check(not any(line.startswith("  Total") for line in single), "total with one provider")
    print("cost report formatting: ok")


def test_command_route() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        os.environ["AIIX_HOME"] = temp_dir
        for name in ("OPENAI_ADMIN_KEY", "ANTHROPIC_ADMIN_KEY"):
            os.environ.pop(name, None)
        config = InterfaceConfig.load()
        vault = VaultStore()
        # Only in the OS vault: the command must seed it before the query.
        vault.set_secret(config.credential_service, ANTHROPIC_ADMIN_SECRET_NAME, "sk-ant-admin-vault")
        app = InProcApp(config, secret_store=vault)
        app.start()
        try:
            fake = FakeProviders()
            app.context.org_cost = OrgCostService(
                app.context.secret_store, fetch_json=fake, clock=lambda: NOW
            )
            check(
                ANTHROPIC_ADMIN_SECRET_NAME in app.protocol.available_secret_names(),
                "admin key is not a settable secret item",
            )
            response = app.protocol.handle_input("/cost.today")
            check(response.status["code"] == "COST_REQUESTED", f"command: {response.status}")
            check(
                app.wait_for_type(InterfaceEndpoint.PortDataType.COST_REPORT),
                f"no cost report; saw {app.types()}",
            )
            report = next(
                event
                for event in app.events
                if event.data_type is InterfaceEndpoint.PortDataType.COST_REPORT
            )
            check(report.signature == response.data["signature"], "report not correlated")
            check(report.final is True, "report does not close the request")
            providers = {item.provider: item for item in report.payload.providers}
            check(providers["openai"].status == "missing_key", f"openai: {providers['openai']}")
            check(providers["anthropic"].status == "ok", f"anthropic: {providers['anthropic']}")
            check(
                app.context.secret_store.get_secret(ANTHROPIC_ADMIN_SECRET_NAME)
                == "sk-ant-admin-vault",
                "vault admin key was not seeded to the backend",
            )
            check(app.wait_for(lambda _e: not app.client.has_active_work()), "request left open")
            check(
                app.protocol.handle_input("/cost.today extra").status["code"]
                == "INVALID_ARGUMENT",
                "arguments accepted",
            )
            print("/cost.today package route and vault seeding: ok")
        finally:
            app.stop()


def main() -> int:
    test_service()
    test_formatter()
    test_command_route()
    print("org cost test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
