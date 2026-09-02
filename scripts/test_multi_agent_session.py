"""Verify the canonical schema-v10 compact session format."""

from __future__ import annotations

import json
import sys
import threading
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aiix.bootstrap import build_application  # noqa: E402
from aiix.runtime.mock_gateway import MockModelGateway  # noqa: E402
from aiix.runtime.tool_gateway import DisabledToolGateway  # noqa: E402


def _test_concurrent_agents_do_not_clobber_each_other() -> None:
    """Two agents writing to one session must both survive.

    This is the multi-agent failure mode. A session record is loaded fresh from disk
    on every `get_session`, mutated, and saved back **whole** — so two agents in one
    session that read the same version, change different parts of it, and save will
    have the later write silently discard the earlier one. Nothing errors; the update
    is simply gone, and whichever agent lost it carries on against state that no
    longer says what it believes.

    Cross-session is not the risk: sessions are separate files. The risk is *inside*
    one session, where a parent agent and its subagents share a record and run at the
    same time by design.

    Written to fail against the unserialised version: with enough concurrent writers
    the lost update is reliable, not a rare interleaving.
    """

    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        app = build_application(
            data_root=root,
            model_gateway=MockModelGateway(),
            tool_gateway=DisabledToolGateway(),
        )
        workspace = root / "concurrent-workspace"
        workspace.mkdir()
        session = app.session_service.create_session(
            "concurrent agents",
            workspace=str(workspace),
        )
        session_id = session.session_id

        # One agent per writer, so each has its own slot on the shared record and a
        # lost update is unambiguous rather than a merge question.
        writers = 8
        runtime_ids = [session.main_runtime_id]
        for index in range(writers - 1):
            agent = app.session_service.create_agent(
                session_id,
                agent_area="general",
                agent_config=dict(session.agents[session.main_runtime_id].config),
                parent_runtime_id=session.main_runtime_id,
                task_name=f"writer {index}",
            )
            runtime_ids.append(agent.runtime_id)

        start = threading.Barrier(writers)
        errors: list[BaseException] = []

        def write(runtime_id: str, index: int) -> None:
            try:
                start.wait(timeout=10)
                for round_number in range(10):
                    app.session_service.update_agent_metadata(
                        session_id,
                        runtime_id,
                        {"writer": index, "round": round_number},
                    )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [
            threading.Thread(target=write, args=(runtime_id, index), daemon=True)
            for index, runtime_id in enumerate(runtime_ids)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert not errors, errors

        stored = app.session_service.get_session(session_id)
        missing = [
            runtime_id
            for index, runtime_id in enumerate(runtime_ids)
            if stored.agents[runtime_id].metadata.get("writer") != index
        ]
        assert not missing, (
            "these agents' updates were overwritten by a concurrent writer: "
            f"{missing}"
        )
        # And no agent was lost from the record entirely.
        assert set(runtime_ids) <= set(stored.agents), set(runtime_ids) - set(stored.agents)

    print("concurrent agents do not clobber each other: ok")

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
            agent_area="software_engineering",
            parent_runtime_id=main_agent.runtime_id,
            task_name="inherit workspace",
        )
        assert inherited_workspace_agent.workspace == main_agent.workspace

        nested = app.session_service.create_agent(
            session.session_id,
            agent_area="software_engineering",
            parent_runtime_id=main_agent.runtime_id,
            task_name="verify schema",
            model="claude-sonnet-4-6",
            appended_message="Use the nested-agent constraints.",
            agent_config={
                "agent_area": "software_engineering",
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
        assert stored_nested.workspace == str(project_workspace)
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

        session_path = root / "sessions" / session.session_id / "session.json"
        raw = json.loads(session_path.read_text(encoding="utf-8"))
        assert raw["schema_version"] == 11
        assert raw["workspace"] == str(project_workspace)
        assert "agents" in raw and raw["main_runtime_id"] == main_agent.runtime_id
        assert raw["command_tool_calls"][0]["command_call_id"] == (
            running_command.command_call_id
        )
        assert not ({"session_config", "messages", "runs"} & raw.keys())
        raw_main = raw["agents"][main_agent.runtime_id]
        raw_nested = raw["agents"][nested.runtime_id]
        duplicated_agent_fields = {
            "runtime_id",
            "agent_area",
            "workspace",
            "adapter_type",
            "credential_name",
        }
        assert not (duplicated_agent_fields & raw_main.keys())
        assert not (duplicated_agent_fields & raw_nested.keys())
        assert raw_nested["area"] == "software_engineering"
        assert "area" not in raw_main
        assert "appended_message" not in raw_main
        assert "parent_runtime_id" not in raw_main
        assert "task_name" not in raw_main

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

        # Provider properties are derived from the current model catalog. Even
        # ignored extra keys cannot override it or resurrect a removed adapter.
        stale = json.loads(session_path.read_text(encoding="utf-8"))
        stale_main = stale["agents"][session.main_runtime_id]
        stale_main["model"] = "gpt-5.6-luna"
        stale_main["adapter_type"] = "openai"
        stale_main["credential_name"] = "old_openai_key"
        stale_main["config"].pop("agent_area", None)
        stale_main["config"]["agent_category"] = "general_assistant"
        stale_main["config"]["instruction_names"] = [
            "core_identity",
            "general_assistant",
        ]
        stale_nested = stale["agents"][nested.runtime_id]
        stale_nested["profile"] = "coding_engineer"
        stale_nested.pop("area", None)
        stale_nested["config"].pop("agent_area", None)
        stale_nested["config"]["agent_category"] = "coding_engineer"
        stale_nested["config"]["instruction_names"] = [
            "core_identity",
            "coding_engineer",
        ]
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
        assert recovered_main.agent_area == "general"
        assert recovered_main.config["agent_area"] == "general"
        assert recovered.agents[nested.runtime_id].agent_area == "software_engineering"
        assert recovered.command_tool_calls[0].status == "interrupted"
        assert recovered.command_tool_calls[0].completed_at is not None
        assert recovered.command_tool_calls[0].result is not None
        assert recovered.command_tool_calls[0].result["success"] is False
        recovered_app.session_service.touch_session(session.session_id)
        migrated = json.loads(session_path.read_text(encoding="utf-8"))
        migrated_main = migrated["agents"][session.main_runtime_id]
        migrated_nested = migrated["agents"][nested.runtime_id]
        assert migrated_main["config"]["agent_area"] == "general"
        assert "agent_category" not in migrated_main["config"]
        assert "instruction_names" not in migrated_main["config"]
        assert migrated_nested["area"] == "software_engineering"
        assert "profile" not in migrated_nested
        recovered_app.stop()

    _test_concurrent_agents_do_not_clobber_each_other()

    print("multi-agent session schema test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
