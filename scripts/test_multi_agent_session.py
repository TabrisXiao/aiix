"""Verify the canonical schema-v4 multi-agent session format."""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aiix.bootstrap import build_application  # noqa: E402
from aiix.runtime.mock_gateway import MockModelGateway  # noqa: E402


def main() -> int:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        app = build_application(data_root=root, model_gateway=MockModelGateway())
        project_workspace = root / "project-workspace"
        project_workspace.mkdir()
        session = app.session_service.create_session(
            "multi-agent schema",
            workspace=str(project_workspace),
        )
        main_agent = session.agents[session.main_agent_id]
        assert main_agent.workspace == str(project_workspace)

        inherited_workspace_agent = app.session_service.create_agent(
            session.session_id,
            agent_type="coding_engineer",
            parent_agent_id=main_agent.agent_id,
            task_name="inherit workspace",
        )
        assert inherited_workspace_agent.workspace == main_agent.workspace

        nested = app.session_service.create_agent(
            session.session_id,
            agent_type="coding_engineer",
            parent_agent_id=main_agent.agent_id,
            task_name="verify schema",
            workspace=str(root / "nested-workspace"),
            model="claude-sonnet-4-6",
            appended_message="Use the nested-agent constraints.",
            agent_config={
                "agent_category": "coding_engineer",
                "instruction_names": ["core_identity", "coding_engineer"],
                "enable_session_memory": False,
            },
        )
        app.session_service.save_message(
            session.session_id,
            agent_id=nested.agent_id,
            role="user",
            content="nested-only message",
        )
        run = app.run_service.start_run(session.session_id, agent_id=nested.agent_id)
        app.run_service.complete_run(run.run_id)

        persisted = app.session_service.get_session(session.session_id)
        assert set(persisted.agents) == {
            main_agent.agent_id,
            inherited_workspace_agent.agent_id,
            nested.agent_id,
        }
        assert len(app.session_service.list_sessions()) == 1
        assert not any(
            message.content == "nested-only message"
            for message in persisted.agents[main_agent.agent_id].messages
        )

        stored_nested = persisted.agents[nested.agent_id]
        assert stored_nested.parent_agent_id == main_agent.agent_id
        assert stored_nested.task_name == "verify schema"
        assert stored_nested.workspace == str(root / "nested-workspace")
        assert stored_nested.model == "claude-sonnet-4-6"
        assert stored_nested.adapter_type == "anthropic"
        assert stored_nested.credential_name == "claude_api_key"
        assert stored_nested.appended_message == "Use the nested-agent constraints."
        assert not (
            {"model", "adapter_type", "credential_name"}
            & set(stored_nested.config)
        )
        assert len(stored_nested.runs) == 1

        running_command = app.session_service.start_command_tool_call(
            session.session_id,
            agent_id=main_agent.agent_id,
            tool_name="shell_command",
            arguments={"command": "echo recover me"},
        )

        session_path = root / "sessions" / f"{session.session_id}.json"
        raw = json.loads(session_path.read_text(encoding="utf-8"))
        assert raw["schema_version"] == 4
        assert "agents" in raw and raw["main_agent_id"] == main_agent.agent_id
        assert raw["command_tool_calls"][0]["command_call_id"] == (
            running_command.command_call_id
        )
        assert not ({"session_config", "messages", "runs"} & raw.keys())

        legacy_id = "sess_schema_v1"
        (root / "sessions" / f"{legacy_id}.json").write_text(
            json.dumps(
                {
                    "session_id": legacy_id,
                    "title": "discard me",
                    "status": "idle",
                    "updated_at": "2026-01-01T00:00:00Z",
                    "session_config": {},
                    "messages": [],
                    "runs": [],
                }
            ),
            encoding="utf-8",
        )
        assert app.storage.sessions.load(legacy_id) is None
        assert [item.session_id for item in app.session_service.list_sessions()] == [
            session.session_id
        ]
        app.stop()

        recovered_app = build_application(
            data_root=root,
            model_gateway=MockModelGateway(),
        )
        recovered = recovered_app.session_service.get_session(session.session_id)
        assert recovered.command_tool_calls[0].status == "interrupted"
        assert recovered.command_tool_calls[0].completed_at is not None
        assert recovered.command_tool_calls[0].result is not None
        assert recovered.command_tool_calls[0].result["success"] is False
        recovered_app.stop()

    print("multi-agent session schema test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
