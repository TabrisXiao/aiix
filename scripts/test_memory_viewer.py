"""Exercise /debug.memory.show and the memory-file view behind it.

The view must report the six queues as the backend loads them, against each
class's configured capacity and switch; count what the loader skips and the
classes it ignores; report an unreadable file instead of failing; follow
`--load_memory`; and -- end to end -- show items and the write lease of the live
session through the shared loopback viewer.
"""

from __future__ import annotations

import http.client
import json
import os
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from modules.memory.records import MEMORY_CLASSES, KeyInfoMemory  # noqa: E402
from aiix_interface import InMemorySecretStore, InterfaceConfig  # noqa: E402
from aiix_interface.viewers import build_memory_view  # noqa: E402
from inproc_harness import InProcApp  # noqa: E402


def _get(url: str, path_and_query: str):
    parts = urlsplit(url)
    connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=10)
    try:
        connection.request("GET", path_and_query)
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def _classes(view: dict) -> dict[str, dict]:
    return {entry["name"]: entry for entry in view["classes"]}


def _test_missing_file(root: Path) -> None:
    view = build_memory_view(root, None)
    assert view["location"] == str((root / "memory.json").resolve())
    assert view["exists"] is False and view["raw"] is None and view["error"] is None
    assert [entry["name"] for entry in view["classes"]] == list(MEMORY_CLASSES)
    assert all(not entry["items"] and entry["enabled"] for entry in view["classes"])
    assert view["lease"] is None
    assert not list(root.iterdir()), "reading the view must not create anything"
    print("missing memory file: ok")


def _test_parsed_view(root: Path) -> None:
    (root / "config.json").write_text(
        json.dumps(
            {
                "core": {
                    "memory": {
                        "behavior": {"enabled": False},
                        "terms": {"capacity": 7},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    (root / "memory.json").write_text(
        json.dumps(
            {
                "key_info": [
                    {"text": "Ship on Fridays", "when": "2026-11"},
                    {"text": "Prefers PowerShell"},
                ],
                "experience": [
                    {"situation": "flaky TUI test", "lesson": "wait on the event"},
                    {"situation": "no lesson field"},
                ],
                "terms": [{"term": "ACE", "means": "agentic context engineering"}],
                "mystery": [{"x": 1}],
            }
        ),
        encoding="utf-8",
    )
    view = build_memory_view(root, None)
    classes = _classes(view)
    assert view["exists"] is True and view["error"] is None
    assert [item["fields"]["text"] for item in classes["key_info"]["items"]] == [
        "Ship on Fridays",
        "Prefers PowerShell",
    ], "queues keep most-recent-first order"
    assert classes["key_info"]["items"][0]["key"] == "ship on fridays"
    assert classes["experience"]["skipped"] == 1, "a malformed item is counted"
    assert len(classes["experience"]["items"]) == 1
    assert view["unknown_classes"] == ["mystery"]
    assert classes["behavior"]["enabled"] is False
    assert classes["terms"]["capacity"] == 7
    assert view["raw"]["mystery"] == [{"x": 1}], "the raw file is shown as stored"
    print("parsed memory view: ok")


def _test_unreadable_and_loaded(root: Path) -> None:
    broken = root / "broken"
    broken.mkdir()
    (broken / "memory.json").write_text("{not json", encoding="utf-8")
    view = build_memory_view(root, broken)
    assert view["location"] == str((broken / "memory.json").resolve())
    assert view["error"] and "JSON" in view["error"]
    assert all(not entry["items"] for entry in view["classes"])
    print("unreadable and --load_memory file: ok")


def _test_command_end_to_end() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        os.environ["AIIX_HOME"] = temp_dir
        os.environ.pop("OPENAI_API_KEY", None)
        os.environ.pop("ANTHROPIC_API_KEY", None)
        app = InProcApp(InterfaceConfig.load(), secret_store=InMemorySecretStore())
        opened: list[str] = []
        app.protocol._browser_opener = lambda url: opened.append(url) or True  # noqa: SLF001
        original_cwd = Path.cwd()
        os.chdir(temp_dir)
        try:
            app.start()
        finally:
            os.chdir(original_cwd)
        try:
            session_id = app.client.session_id
            memory = app.context.module_manager._loaded["memory"].instance.store
            assert memory.register(session_id, KeyInfoMemory(text="likes foldable views"))

            payload = app.protocol.handle_input("/debug.memory.show").to_dict()
            assert payload["status"]["ok"], payload
            assert payload["status"]["code"] == "MEMORY_VIEWER_STARTED"
            url = payload["data"]["url"]
            assert opened == [url] and url in payload["message"]["text"]
            token = urlsplit(url).query.removeprefix("t=")

            status, page = _get(url, f"/?t={token}")
            assert status == 200 and b"AIIX memory" in page
            assert _get(url, "/api/snapshot")[0] == 403

            snapshot = json.loads(_get(url, f"/api/snapshot?t={token}&force=1")[1])
            assert snapshot["error"] is None and snapshot["revision"]
            items = _classes(snapshot)["key_info"]["items"]
            assert [item["fields"]["text"] for item in items] == ["likes foldable views"]
            assert snapshot["lease"]["session_id"] == session_id
            assert snapshot["lease"]["pid"] == os.getpid()

            # A later register shows on the next poll with a new revision.
            memory.register(session_id, KeyInfoMemory(text="second fact"))
            refreshed = json.loads(
                _get(
                    url,
                    f"/api/snapshot?t={token}&force=1&since={snapshot['revision']}",
                )[1]
            )
            assert refreshed["revision"] != snapshot["revision"]
            assert _classes(refreshed)["key_info"]["items"][0]["fields"]["text"] == (
                "second fact"
            )

            # Both viewers run side by side on their own servers.
            context_url = app.protocol.handle_input("/debug.context.show").to_dict()[
                "data"
            ]["url"]
            assert urlsplit(context_url).port != urlsplit(url).port

            stopped = app.protocol.handle_input("/debug.memory.stop").to_dict()
            assert stopped["status"]["code"] == "MEMORY_VIEWER_STOPPED"
            assert stopped["data"]["stopped"] is True
            again = app.protocol.handle_input("/debug.memory.stop").to_dict()
            assert again["data"]["stopped"] is False
        finally:
            app.protocol.stop_viewers()
            app.stop()
    print("debug.memory.show end to end: ok")


def main() -> int:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        (root / "a").mkdir()
        (root / "b").mkdir()
        (root / "c").mkdir()
        _test_missing_file(root / "a")
        _test_parsed_view(root / "b")
        _test_unreadable_and_loaded(root / "c")
    _test_command_end_to_end()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
