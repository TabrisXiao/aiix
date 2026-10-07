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

from aiix.bootstrap import build_orchestrator  # noqa: E402
from aiix.orchestration.activity_recorder import ActivityRecorder  # noqa: E402
from aiix.orchestration.event_bus import EventBus  # noqa: E402
from aiix.orchestration.ports import (  # noqa: E402
    PORT_INVALID_TARGET,
    PORT_UNKNOWN_DATA,
    InterfaceEndpoint,
    OrchestratorEndpoint,
    build_package,
)
from aiix.orchestration.event_contract import (  # noqa: E402
    Empty,
    SecretSet,
    Source,
    build_workflow_package,
)
from aiix.runtime.runtime_modules import (  # noqa: E402
    AgentRuntimeModule,
    ShellExecutionRuntime,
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
            build_workflow_package(
                OrchestratorEndpoint.PortDataType.SECRET_SET,
                SecretSet(value="sk-super-secret", secret_name="openai_api_key"),
                source=Source.FRONTEND,
                signature="sig_secret",
            ),
        )
        recorder.close()

        raw = recorder.path.read_text(encoding="utf-8")
        assert "sk-super-secret" not in raw, raw
        records = _read_records(recorder.path)
        assert records[0]["data"]["payload"]["value"] == "[redacted]"
        # Redaction must not swallow the surrounding context.
        assert records[0]["data"]["payload"]["secret_name"] == "openai_api_key"
        assert records[0]["direction"] == "in"
        assert records[0]["data_type"] == "request.secret.set"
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
    """Inbound requests and outbound events both belong in the recording.

    The two taps live in different places, which is why both are exercised here.
    Inbound passes through the bus, so the bus records it. Outbound never touches the
    bus -- every reply is addressed to an interface port -- so `_publish` records it,
    and it does so whether or not anyone is attached to receive it.
    """

    with tempfile.TemporaryDirectory() as temp_dir:
        recorder = ActivityRecorder(Path(temp_dir) / "dev_act_records")
        bus = EventBus()
        bus.set_recorder(recorder)
        orchestrator, _ = build_orchestrator(bus=bus)
        orchestrator._activity_recorder = recorder  # noqa: SLF001
        bus.put_input(
            build_workflow_package(
                OrchestratorEndpoint.PortDataType.ORCHESTRATOR_STATUS_REQUEST,
                Empty(),
                source=Source.FRONTEND,
                signature="sig_in",
            )
        )
        orchestrator._publish(  # noqa: SLF001
            build_workflow_package(
                InterfaceEndpoint.PortDataType.ACCEPTED,
                Empty(),
                source=Source.ORCHESTRATOR,
                signature="sig_in",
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
            # Reached as a capability: an agent cannot name the tool runtime by id
            # (`D7`), and never needs to.
            tool_runtime_id = app.orchestrator.tool_runtime_id
            port = main_runtime.conduit.get_any_port("shell_execution")
            assert port is not None
            port.send(
                build_package(
                    ShellExecutionRuntime.PortDataType.TOOL_EXEC,
                    signature="sig_probe",
                    tool_name="shell_command",
                )
            )

            recorder = app.orchestrator._activity_recorder  # noqa: SLF001
            deadline = time.monotonic() + 5.0
            entry = None
            while time.monotonic() < deadline and entry is None:
                for record in _read_records(recorder.path):
                    if record["direction"] != "port":
                        continue
                    content = (
                        record.get("data", {}).get("payload", {}).get("content", "")
                    )
                    if "sig_probe" in content:
                        entry = json.loads(content)
                        break
                time.sleep(0.05)
            assert entry is not None, "port send left no usable record"
            # Both ends: a log naming only the receiver describes half an exchange.
            assert entry["from"] == session.main_runtime_id, entry
            assert entry["to"] == tool_runtime_id, entry
            # And the payload, not just the data type.
            assert (
                entry["data_type"]
                == ShellExecutionRuntime.PortDataType.TOOL_EXEC.value
            ), entry
            assert entry["data"]["signature"] == "sig_probe", entry
            assert entry["data"]["tool_name"] == "shell_command", entry
        finally:
            app.stop()
    print("port records data type, both ends, and the payload: ok")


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
            # The harness performs the handshake, as a real frontend does, so
            # outbound events are addressed to its port and the tap that watches
            # runtime traffic covers the edge too. An outbound event records twice:
            # once as `out` where `_publish` states what is being said, and once as
            # `port` for the hop that carries it to a particular frontend.
            assert {"in", "out", "port"} <= directions, directions
            assert any(
                record["data_type"] == "request.run.message" for record in records
            ), sorted({record["data_type"] for record in records})
            assert recorder.path.parent.name == "dev_act_records"
        finally:
            app.stop()
    print("develop_mode records real traffic: ok")


def _test_refused_sends_are_recorded() -> None:
    """A send that never lands is the line a trace most wants, and it used to vanish.

    The tap sat *after* the malformed-package check and after resolving the target, so
    `unknown_data` and `invalid_target` returned before anything observed them. A
    message to a runtime that is gone left no evidence at all.
    """

    with tempfile.TemporaryDirectory() as temp_dir:
        recorder = ActivityRecorder(Path(temp_dir) / "dev_act_records")
        orchestrator, _ = build_orchestrator()
        orchestrator._activity_recorder = recorder  # noqa: SLF001

        assert orchestrator.io.get_port("runtime_not_here").send(
            build_package(AgentRuntimeModule.PortDataType.UPDATE, content="GHOST")
        ) == PORT_INVALID_TARGET
        # Malformed too: a package with no data type never reaches a target either.
        assert orchestrator.io.get_port("runtime_not_here").send(
            {"not": "a package"}
        ) == PORT_UNKNOWN_DATA
        recorder.close()

        bodies = [
            json.loads(record["data"]["payload"]["content"])
            for record in _read_records(recorder.path)
            if record["direction"] == "port"
        ]
        outcomes = [body["outcome"] for body in bodies]
        assert PORT_INVALID_TARGET in outcomes, outcomes
        assert PORT_UNKNOWN_DATA in outcomes, outcomes
        # The refusal names both ends, like every other port record.
        refused = next(b for b in bodies if b["outcome"] == PORT_INVALID_TARGET)
        assert refused["to"] == "runtime_not_here", refused
        assert refused["data"]["content"] == "GHOST", refused
    print("refused sends are recorded with their outcome: ok")


def _test_every_inbound_route_is_recorded() -> None:
    """`in` must not depend on which method enqueued the event.

    `put_input` was observed and `submit` was not — and `submit` is exactly where a
    port-routed request lands, so an interactive request recorded as `port` and never
    as `in`, while a directly-submitted one did the reverse. Same traffic, different
    log, decided by a call-site detail nobody reading the log can see.
    """

    with tempfile.TemporaryDirectory() as temp_dir:
        recorder = ActivityRecorder(Path(temp_dir) / "dev_act_records")
        bus = EventBus()
        bus.set_recorder(recorder)
        bus.put_input(
            build_workflow_package(
                OrchestratorEndpoint.PortDataType.ORCHESTRATOR_STATUS_REQUEST,
                Empty(),
                source=Source.FRONTEND,
                signature="sig_direct",
            )
        )
        bus.submit(
            build_workflow_package(
                OrchestratorEndpoint.PortDataType.ORCHESTRATOR_STATUS_REQUEST,
                Empty(),
                source=Source.FRONTEND,
                signature="sig_port",
            )
        )
        # Emergency packages route by their own data type, whichever door they use.
        bus.submit(
            build_workflow_package(
                OrchestratorEndpoint.PortDataType.RUN_STOP,
                Empty(),
                source=Source.FRONTEND,
                signature="sig_stop",
            )
        )
        recorder.close()

        inbound = {
            record["data"]["signature"]
            for record in _read_records(recorder.path)
            if record["direction"] == "in"
        }
        assert inbound == {"sig_direct", "sig_port", "sig_stop"}, inbound
        # And the emergency one really did take the emergency plane.
        assert bus.read_next(timeout=0.5).signature == "sig_stop"
    print("every inbound route is recorded: ok")


def _test_the_frontend_has_one_inbound_route() -> None:
    """Every client request leaves by the port, so every one names its sender.

    Seven methods used to write straight to the bus, carrying no sender and bypassing
    the port tap. Checked by *absence* as well as presence: a request that reached the
    orchestrator without a port record would be one develop mode cannot attribute.
    """

    with tempfile.TemporaryDirectory() as temp_dir:
        os.environ["AIIX_HOME"] = temp_dir
        workspace = Path(temp_dir)
        (workspace / "config.json").write_text(
            json.dumps({"core": {"develop_mode": True}}), encoding="utf-8"
        )
        app = InProcApp(InterfaceConfig.load(workspace=workspace))
        app.start()
        try:
            recorder = app.orchestrator._activity_recorder  # noqa: SLF001
            assert recorder is not None, "develop_mode should start the recorder"
            interface_id = app.client.interface_id
            assert interface_id, "the harness client never attached"

            # An *interactive* request, not a startup one: startup already went by
            # port, so looking only for "some port record from the frontend" would
            # pass whether or not this change happened.
            signature = app.client.send_message("hello there")
            assert app.wait_for(
                lambda package: package.data_type
                is InterfaceEndpoint.PortDataType.RUN_RESPONSE
            )

            def port_sends_of(request: str) -> list[dict]:
                found = []
                for record in _read_records(recorder.path):
                    if record["direction"] != "port":
                        continue
                    try:
                        body = json.loads(record["data"]["payload"]["content"])
                    except (KeyError, ValueError):
                        continue
                    data = body.get("data", {})
                    if data.get("signature") == request:
                        found.append(body)
                return found

            deadline = time.monotonic() + 5.0
            carried = port_sends_of(signature)
            while time.monotonic() < deadline and not carried:
                time.sleep(0.05)
                carried = port_sends_of(signature)

            assert carried, (
                "the run message reached the orchestrator with no port record: it "
                "took a second inbound route, carrying no sender"
            )
            outbound = [body for body in carried if body["from"] == interface_id]
            assert outbound, (
                "the run message was recorded, but not as sent by the frontend: "
                f"{sorted({body['from'] for body in carried})}"
            )
            assert {body["data_type"] for body in outbound} == {
                OrchestratorEndpoint.PortDataType.RUN_MESSAGE.value
            }, outbound
            assert all(
                body["data"]["signature"] == signature
                for body in outbound
            ), outbound
        finally:
            app.stop()
    print("the frontend has one inbound route: ok")

def main() -> int:
    _test_redacts_credentials()
    _test_retires_old_recordings()
    _test_records_both_directions()
    _test_disabled_by_default()
    _test_core_develop_mode_is_the_orchestrators_own_switch()
    _test_port_traffic_records_both_ends_and_payload()
    _test_refused_sends_are_recorded()
    _test_every_inbound_route_is_recorded()
    _test_the_frontend_has_one_inbound_route()
    _test_enabled_records_real_traffic()
    print("activity recorder test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
