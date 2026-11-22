"""Exercise /debug.context.show and the live context viewer server.

The viewer must serve only loopback requests carrying its token, follow the
active session per poll, report build failures in the payload instead of dying,
answer `since=<revision>` polls with `unchanged`, and -- end to end -- show the
same canonical context the dump commands write.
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

from aiix_interface import InMemorySecretStore, InterfaceConfig  # noqa: E402
from aiix_interface.viewers import (  # noqa: E402
    CONTEXT_PAGE,
    ContextSnapshotSource,
    LoopbackViewer,
)
from inproc_harness import InProcApp  # noqa: E402


def _get(url: str, path_and_query: str, host: str | None = None):
    parts = urlsplit(url)
    connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=10)
    try:
        headers = {"Host": host} if host else {}
        connection.request("GET", path_and_query, headers=headers)
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def _token(url: str) -> str:
    return urlsplit(url).query.removeprefix("t=")


def _test_server_contract() -> None:
    state = {"session": None, "fail": False, "content": "hello"}
    calls: list[str] = []

    def builder(workspace: Path, session_id: str):
        calls.append(session_id)
        if state["fail"]:
            raise RuntimeError("session file is unreadable")
        return [
            {
                "origin": {"runtime_id": f"rt_{session_id}", "parent_runtime_id": None},
                "prompt": [],
                "graph": [],
                "path": [
                    {
                        "node_id": "top_root",
                        "kind": "topic",
                        "messages": [{"role": "user", "content": state["content"]}],
                    }
                ],
                "tools": [],
            }
        ]

    viewer = LoopbackViewer(
        ContextSnapshotSource(Path("."), lambda: state["session"], builder),
        CONTEXT_PAGE,
    )
    url, started = viewer.start()
    try:
        assert started and url.startswith("http://127.0.0.1:")
        assert viewer.start() == (url, False), "a second show must reuse the server"
        token = _token(url)

        status, body = _get(url, f"/?t={token}")
        assert status == 200 and b"AIIX context" in body
        assert _get(url, "/")[0] == 403, "the token is mandatory"
        assert _get(url, "/?t=wrong")[0] == 403
        assert _get(url, f"/?t={token}", host="evil.example:80")[0] == 403
        assert _get(url, f"/missing?t={token}")[0] == 404

        # No session yet: an error payload, not a failure, and no build attempted.
        status, body = _get(url, f"/api/snapshot?t={token}&force=1")
        payload = json.loads(body)
        assert status == 200 and payload["contexts"] == [] and payload["error"]
        assert calls == []

        state["session"] = "sess_a"
        payload = json.loads(_get(url, f"/api/snapshot?t={token}&force=1")[1])
        assert payload["session_id"] == "sess_a" and payload["error"] is None
        assert payload["contexts"][0]["origin"]["runtime_id"] == "rt_sess_a"
        revision = payload["revision"]

        unchanged = json.loads(
            _get(url, f"/api/snapshot?t={token}&force=1&since={revision}")[1]
        )
        assert unchanged == {
            "unchanged": True,
            "revision": revision,
            "generated_at": unchanged["generated_at"],
        }

        state["content"] = "hello again"
        changed = json.loads(
            _get(url, f"/api/snapshot?t={token}&force=1&since={revision}")[1]
        )
        assert changed["revision"] != revision
        assert changed["contexts"][0]["path"][0]["messages"][0]["content"] == "hello again"

        # The view follows a session switch on the next poll, even inside the TTL.
        state["session"] = "sess_b"
        payload = json.loads(_get(url, f"/api/snapshot?t={token}")[1])
        assert payload["session_id"] == "sess_b"

        state["fail"] = True
        payload = json.loads(_get(url, f"/api/snapshot?t={token}&force=1")[1])
        assert payload["contexts"] == []
        assert "session file is unreadable" in payload["error"]
    finally:
        assert viewer.stop() is True
    assert viewer.stop() is False and viewer.url is None
    print("context viewer server contract: ok")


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
            session = app.context.session_service.get_session(session_id)
            app.context.session_service.save_message(
                session_id=session_id,
                runtime_id=session.main_runtime_id,
                role="user",
                origin="user",
                content="what is in my context?",
            )

            response = app.protocol.handle_input("/debug.context.show")
            payload = response.to_dict()
            assert payload["status"]["ok"], payload
            assert payload["status"]["code"] == "CONTEXT_VIEWER_STARTED"
            url = payload["data"]["url"]
            assert opened == [url] and payload["data"]["started"] is True
            assert url in payload["message"]["text"]

            again = app.protocol.handle_input("/debug.context.show").to_dict()
            assert again["data"]["url"] == url and again["data"]["started"] is False

            snapshot = json.loads(
                _get(url, f"/api/snapshot?t={_token(url)}&force=1")[1]
            )
            assert snapshot["session_id"] == session_id and snapshot["error"] is None
            main = next(
                context
                for context in snapshot["contexts"]
                if context["origin"]["runtime_id"] == session.main_runtime_id
            )
            kinds = {block["kind"] for block in main["prompt"]}
            assert "working_area" in kinds and "tool_instructions" in kinds
            assert main["tools"], "the main agent's tool surface must be shown"
            assert "what is in my context?" in [
                message["content"] for node in main["path"] for message in node["messages"]
            ]

            stopped = app.protocol.handle_input("/debug.context.stop").to_dict()
            assert stopped["status"]["code"] == "CONTEXT_VIEWER_STOPPED"
            assert stopped["data"]["stopped"] is True
            assert (
                app.protocol.handle_input("/debug.context.stop").to_dict()["data"][
                    "stopped"
                ]
                is False
            )
        finally:
            app.protocol.stop_viewers()
            app.stop()
    print("debug.context.show end to end: ok")


def main() -> int:
    _test_server_contract()
    _test_command_end_to_end()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
