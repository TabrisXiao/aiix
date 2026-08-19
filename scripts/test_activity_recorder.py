"""Verify developer-mode activity recording, redaction, and passivity."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from aiix.orchestration.activity_recorder import ActivityRecorder  # noqa: E402
from aiix.orchestration.event_bus import EventBus  # noqa: E402
from aiix.orchestration.event_contract import (  # noqa: E402
    Event,
    EventType,
    SecretSet,
    Source,
)
from aiix_interface import InterfaceConfig  # noqa: E402
from inproc_harness import InProcApp  # noqa: E402


def _read_records(path: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _test_redacts_credentials() -> None:
    """A recording must never persist the credential a secret request carries."""

    with tempfile.TemporaryDirectory() as temp_dir:
        recorder = ActivityRecorder(Path(temp_dir) / "dev_act_records")
        recorder.record(
            "in",
            Event(
                type=EventType.SECRET_SET,
                source=Source.FRONTEND,
                payload=SecretSet(value="sk-super-secret", secret_name="openai_api_key"),
                request_id="req_secret",
            ),
        )
        recorder.close()

        raw = recorder.path.read_text(encoding="utf-8")
        assert "sk-super-secret" not in raw, raw
        records = _read_records(recorder.path)
        assert records[0]["data"]["value"] == "[redacted]"
        # Redaction must not swallow the surrounding context.
        assert records[0]["data"]["secret_name"] == "openai_api_key"
        assert records[0]["direction"] == "in"
        assert records[0]["type"] == "request.secret.set"
    print("credential redaction: ok")


def _test_retires_old_recordings() -> None:
    """Recordings must not accumulate forever while developer mode is on."""

    with tempfile.TemporaryDirectory() as temp_dir:
        records_dir = Path(temp_dir) / "dev_act_records"
        records_dir.mkdir()
        for index in range(6):
            (records_dir / f"old_{index}.jsonl").write_text("{}\n", encoding="utf-8")

        recorder = ActivityRecorder(records_dir, keep_recordings=3)
        recorder.close()

        remaining = sorted(path.name for path in records_dir.glob("*.jsonl"))
        # Two survivors plus the recording this run just opened.
        assert len(remaining) == 3, remaining
        assert recorder.path.name in remaining
    print("recording retention: ok")


def _test_records_both_directions() -> None:
    """Inbound requests and outbound events both belong in the recording."""

    with tempfile.TemporaryDirectory() as temp_dir:
        recorder = ActivityRecorder(Path(temp_dir) / "dev_act_records")
        bus = EventBus()
        bus.set_recorder(recorder)
        bus.put_input(
            Event(
                type=EventType.STATUS_CHECK,
                source=Source.FRONTEND,
                request_id="req_in",
            )
        )
        bus.emit(
            Event(
                type=EventType.ACCEPTED,
                source=Source.ORCHESTRATOR,
                request_id="req_in",
            )
        )
        recorder.close()

        directions = [record["direction"] for record in _read_records(recorder.path)]
        assert directions == ["in", "out"], directions
    print("both directions recorded: ok")


def _test_disabled_by_default() -> None:
    """Recording is off unless develop_mode is set, and leaves no files behind."""

    with tempfile.TemporaryDirectory() as temp_dir:
        os.environ["AIIX_HOME"] = temp_dir
        os.environ.pop("OPENAI_API_KEY", None)
        app = InProcApp(InterfaceConfig.load())
        session_id = app.start()
        try:
            assert app.orchestrator._activity_recorder is None  # noqa: SLF001
            records_dir = Path(app.context.storage.layout.dev_act_records_dir)
            assert records_dir.exists(), "the workspace should still lay out the folder"
            assert not list(records_dir.glob("*.jsonl"))
            assert session_id
        finally:
            app.stop()
    print("disabled without develop_mode: ok")


def _test_core_develop_mode_is_the_orchestrators_own_switch() -> None:
    """`core.develop_mode` turns recording on without any frontend asking for it."""

    with tempfile.TemporaryDirectory() as temp_dir:
        os.environ["AIIX_HOME"] = temp_dir
        os.environ.pop("OPENAI_API_KEY", None)
        config = InterfaceConfig.load()
        config.ensure_workspace()
        config_path = Path(config.workspace) / "config.json"
        raw = json.loads(config_path.read_text(encoding="utf-8"))
        # Only the backend switch. The frontend's stays off, so this proves the
        # orchestrator can be told to record on its own account.
        raw.setdefault("core", {})["develop_mode"] = True
        raw.setdefault("cli", {})["develop_mode"] = False
        config_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")

        app = InProcApp(InterfaceConfig.load())
        app.start()
        try:
            assert app.orchestrator._activity_recorder is not None, (  # noqa: SLF001
                "core.develop_mode should start the recorder on its own"
            )
        finally:
            app.stop()
    print("core.develop_mode is the orchestrator's own switch: ok")


def _test_port_traffic_records_both_ends_and_payload() -> None:
    """A recorded port send names who sent it, to whom, and what was in it."""

    with tempfile.TemporaryDirectory() as temp_dir:
        os.environ["AIIX_HOME"] = temp_dir
        os.environ.pop("OPENAI_API_KEY", None)
        config = InterfaceConfig.load()
        config.ensure_workspace()
        config_path = Path(config.workspace) / "config.json"
        raw = json.loads(config_path.read_text(encoding="utf-8"))
        raw.setdefault("core", {})["develop_mode"] = True
        config_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")

        app = InProcApp(InterfaceConfig.load())
        session_id = app.start()
        try:
            session = app.context.session_service.get_session(session_id)
            main_runtime = app.context.runtime_registry.get(session.main_runtime_id)
            tool_runtime_id = session.tool_runtime_id
            port = main_runtime.conduit.get_port(tool_runtime_id)
            port.send(
                {
                    "name": "tool_exec",
                    "data": {"signature": "sig_probe", "tool_name": "shell_command"},
                }
            )

            recorder = app.orchestrator._activity_recorder  # noqa: SLF001
            deadline = time.monotonic() + 5.0
            entry = None
            while time.monotonic() < deadline and entry is None:
                for record in _read_records(recorder.path):
                    if record["direction"] != "port":
                        continue
                    content = record.get("data", {}).get("content", "")
                    if "sig_probe" in content:
                        entry = json.loads(content)
                        break
                time.sleep(0.05)
            assert entry is not None, "port send left no usable record"
            # Both ends: a log naming only the receiver describes half an exchange.
            assert entry["from"] == session.main_runtime_id, entry
            assert entry["to"] == tool_runtime_id, entry
            # And the payload, not just the topic.
            assert entry["name"] == "tool_exec", entry
            assert entry["data"]["signature"] == "sig_probe", entry
            assert entry["data"]["tool_name"] == "shell_command", entry
        finally:
            app.stop()
    print("port records name both ends and the payload: ok")


def _test_enabled_records_real_traffic() -> None:
    """With develop_mode on, a real turn leaves a recording of the traffic."""

    with tempfile.TemporaryDirectory() as temp_dir:
        os.environ["AIIX_HOME"] = temp_dir
        os.environ.pop("OPENAI_API_KEY", None)
        config = InterfaceConfig.load()
        config.ensure_workspace()
        config_path = Path(config.workspace) / "config.json"
        raw = json.loads(config_path.read_text(encoding="utf-8"))
        raw.setdefault("cli", {})["develop_mode"] = True
        config_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")

        app = InProcApp(InterfaceConfig.load())
        app.start()
        try:
            recorder = app.orchestrator._activity_recorder  # noqa: SLF001
            assert recorder is not None, "develop_mode should start the recorder"
            app.protocol.handle_input("hello there")
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if recorder.path.exists() and _read_records(recorder.path):
                    break
                time.sleep(0.05)
            records = _read_records(recorder.path)
            assert records, "expected recorded traffic"
            directions = {record["direction"] for record in records}
            assert directions <= {"in", "out", "port"}, directions
            # The harness performs the handshake, as a real frontend now does, so
            # outbound events are addressed to its port and the tap that watches
            # runtime traffic covers the edge too. While the plane still carries the
            # bytes an outbound event records twice -- the port hop and the plane
            # write; the `out` half goes with the plane.
            assert {"in", "out", "port"} <= directions, directions
            assert any(
                record["type"] == "request.run.message" for record in records
            ), sorted({record["type"] for record in records})
            assert recorder.path.parent.name == "dev_act_records"
        finally:
            app.stop()
    print("develop_mode records real traffic: ok")


def main() -> int:
    _test_redacts_credentials()
    _test_retires_old_recordings()
    _test_records_both_directions()
    _test_disabled_by_default()
    _test_core_develop_mode_is_the_orchestrators_own_switch()
    _test_port_traffic_records_both_ends_and_payload()
    _test_enabled_records_real_traffic()
    print("activity recorder test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
