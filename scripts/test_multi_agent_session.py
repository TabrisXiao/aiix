"""Verify the canonical schema-v8 runtime-native session format."""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aiix.bootstrap import build_application  # noqa: E402
from aiix.runtime.mock_gateway import MockModelGateway  # noqa: E402
from aiix.runtime.tool_gateway import DisabledToolGateway  # noqa: E402


def main() -> int:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        app = build_application(
            data_root=root,
            model_gateway=MockModelGateway(),
            tool_gateway=DisabledToolGateway(),
        )
        project_workspace = root / "project-workspace"
        project_workspace.mkdir()
        session = app.session_service.create_session(
            "multi-agent schema",
            workspace=str(project_workspace),
        )
        main_agent = session.agents[session.main_runtime_id]
        assert main_agent.workspace == str(project_workspace)

        inherited_workspace_agent = app.session_service.create_agent(
            session.session_id,
            agent_type="coding_engineer",
            parent_runtime_id=main_agent.runtime_id,
            task_name="inherit workspace",
        )
        assert inherited_workspace_agent.workspace == main_agent.workspace

        nested = app.session_service.create_agent(
            session.session_id,
            agent_type="coding_engineer",
            parent_runtime_id=main_agent.runtime_id,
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
            runtime_id=nested.runtime_id,
            role="user",
            content="nested-only message",
        )
        persisted = app.session_service.get_session(session.session_id)
        assert set(persisted.agents) == {
            main_agent.runtime_id,
            inherited_workspace_agent.runtime_id,
            nested.runtime_id,
        }
        assert len(app.session_service.list_sessions()) == 1
        assert not any(
            message.content == "nested-only message"
            for message in persisted.agents[main_agent.runtime_id].messages
        )

        stored_nested = persisted.agents[nested.runtime_id]
        assert stored_nested.parent_runtime_id == main_agent.runtime_id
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
        assert "runs" not in stored_nested.to_dict()

        running_command = app.session_service.start_command_tool_call(
            session.session_id,
            runtime_id=main_agent.runtime_id,
            tool_name="shell_command",
            arguments={"command": "echo recover me"},
        )

        session_path = root / "sessions" / f"{session.session_id}.json"
        raw = json.loads(session_path.read_text(encoding="utf-8"))
        assert raw["schema_version"] == 8
        assert "agents" in raw and raw["main_runtime_id"] == main_agent.runtime_id
        assert raw["command_tool_calls"][0]["command_call_id"] == (
            running_command.command_call_id
        )
        assert not ({"session_config", "messages", "runs"} & raw.keys())

        unsupported_id = "sess_unsupported_schema"
        (root / "sessions" / f"{unsupported_id}.json").write_text(
            json.dumps(
                {
                    "schema_version": 7,
                    "session_id": unsupported_id,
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
        assert app.storage.sessions.load(unsupported_id) is None
        assert [item.session_id for item in app.session_service.list_sessions()] == [
            session.session_id
        ]
        app.stop()

        # Provider properties are derived from the current model catalog. A
        # stale duplicated value in a schema-v8 session must not override it or
        # resurrect the removed generic `openai` adapter alias.
        stale = json.loads(session_path.read_text(encoding="utf-8"))
        stale_main = stale["agents"][session.main_runtime_id]
        stale_main["model"] = "gpt-5.6-luna"
        stale_main["adapter_type"] = "openai"
        stale_main["credential_name"] = "old_openai_key"
        session_path.write_text(json.dumps(stale, indent=2), encoding="utf-8")

        recovered_app = build_application(
            data_root=root,
            model_gateway=MockModelGateway(),
            tool_gateway=DisabledToolGateway(),
        )
        recovered = recovered_app.session_service.get_session(session.session_id)
        recovered_main = recovered.agents[recovered.main_runtime_id]
        assert recovered_main.model == "gpt-5.6-luna"
        assert recovered_main.adapter_type == "openai_response"
        assert recovered_main.credential_name == "openai_api_key"
        assert recovered.command_tool_calls[0].status == "interrupted"
        assert recovered.command_tool_calls[0].completed_at is not None
        assert recovered.command_tool_calls[0].result is not None
        assert recovered.command_tool_calls[0].result["success"] is False
        recovered_app.stop()

    print("multi-agent session schema test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
