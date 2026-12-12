"""Verify replay production, scripted mock inference, and orchestrator consumption."""

from __future__ import annotations

import asyncio
from copy import deepcopy
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from aiix.orchestration.ports import InterfaceEndpoint  # noqa: E402
from aiix_interface import InterfaceConfig  # noqa: E402
from aiix_tui.app import AiixApp, build_parser as build_tui_parser  # noqa: E402
from inproc_harness import InProcApp  # noqa: E402
from aiix_test import MockAgent, ReplayProducer, ReplayRunner  # noqa: E402


async def _exercise_tui_replay(replay_path: Path) -> None:
    """Verify the public TUI mode starts and renders a replay automatically."""

    app = AiixApp(replay_path=replay_path)
    async with app.run_test() as pilot:
        for _ in range(240):
            history = app._conversation_history()  # noqa: SLF001
            composer = app.query_one("#composer")
            if (
                "replay completed" in history
                and composer.disabled
                and composer.placeholder == "Replay finished. Press Q to exit."
            ):
                break
            await pilot.pause(0.05)
        history = app._conversation_history()  # noqa: SLF001
        assert "run the recorded shell request" in history
        assert "The recorded command finished." in history
        assert "replay completed" in history
        assert "MOCK" in str(app.query_one("#status").render())
        assert app.query_one("#composer").disabled
        assert app.query_one("#composer").placeholder == "Replay finished. Press Q to exit."
        with patch.object(app, "exit") as exit_replay:
            await pilot.press("q")
            await pilot.pause()
            exit_replay.assert_called_once_with()


def main() -> int:
    parsed = MockAgent.response_from_json(
        {
            "message": "I will repeat this exactly.",
            "tool_calls": [
                {
                    "signature": "sig_exact_tool",
                    "name": "shell_command",
                    "arguments": {"command": "echo replayed"},
                }
            ],
        }
    )
    assert parsed.content == "I will repeat this exactly."
    assert parsed.tool_calls[0].id == "sig_exact_tool"
    assert parsed.tool_calls[0].execution_signature == "sig_exact_tool"
    assert parsed.tool_calls[0].arguments == {"command": "echo replayed"}

    artifact = {
        "schema_version": 1,
        "kind": "mock_replay_session",
        "test_name": "simple_shell_replay",
        "source": {
            "session_id": "sess_source",
            "title": "Source replay",
            "workspace": "unused",
        },
        "session": {
            "title": "Replay: simple shell",
            "config": {"model": "gpt-4.1-mini", "agent_area": "general"},
        },
        "runtime": {
            "shell": {"confirm_side_effecting": True},
            "modules": {
                "workflow": {
                    "enabled": True,
                    "settings": {
                        "default_advance_mode": "automatic",
                        "max_nodes": 100,
                        "max_audit_events": 500,
                    },
                }
            },
        },
        "actions": [
            {
                "kind": "message",
                "content": "run the recorded shell request",
                "created_at": "2026-08-23T12:00:00+00:00",
                "wait_for_main_responses": 2,
            }
        ],
        "actors": [
            {
                "actor_id": "main",
                "selector": {"role": "main"},
                "responses": [
                    {
                        "message": "Running the recorded command.",
                        "tool_calls": [
                            {
                                "signature": "sig_replay_workflow",
                                "name": "workflow_create",
                                "arguments": {
                                    "title": "Replay workflow",
                                    "goal": "Verify module tools remain available in replay.",
                                    "terminal_node_id": "verify",
                                    "advance_mode": "review_each_node",
                                    "failure_policy": "pause",
                                    "nodes": [
                                        {
                                            "node_id": "verify",
                                            "title": "Verify replay",
                                            "objective": (
                                                "Confirm the workflow tool executes."
                                            ),
                                            "acceptance_criteria": [
                                                "The workflow is created in draft state."
                                            ],
                                            "depends_on": [],
                                            "kind": "verification",
                                            "rank": 1,
                                        }
                                    ],
                                },
                                "confirmation": "approve",
                            },
                            {
                                "signature": "sig_delegate_command",
                                "name": "start_subagent",
                                "arguments": {"area": "operator", "task_name": "command",
                                              "task": "Run the command."},
                            },
                        ],
                    },
                    {
                        "message": "The recorded command finished.",
                        "tool_calls": [],
                    },
                ],
            },
            {
                "actor_id": "operator_1",
                "selector": {"role": "child", "agent_area": "operator",
                             "initial_message": "Run the command.", "task_name": "command"},
                "responses": [
                    {
                        "message": "",
                        "tool_calls": [
                            {
                                "signature": "sig_replay_shell",
                                "name": "shell_command",
                                "arguments": {
                                    "command": (
                                        "powershell -NoProfile -Command "
                                        "\"Write-Output REPLAY_TOOL_OUTPUT\""
                                    )
                                },
                                "confirmation": "approve",
                            },
                        ],
                    },
                    {"message": "RESULT:\nDone.\n\nCONFIDENCE: 1.0", "tool_calls": []},
                ],
            },
        ],
    }

    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        replay_root = root / "replay_workspace"
        agent_workspace = root / "agent_workspace"
        agent_workspace.mkdir()
        result = ReplayRunner(artifact).run(
            replay_root,
            agent_workspace=agent_workspace,
        )
        event_types = [event.data_type for event in result.events]
        assert InterfaceEndpoint.PortDataType.TOOL_CALL_REQUESTED in event_types
        assert InterfaceEndpoint.PortDataType.TOOL_COMPLETED in event_types
        assert InterfaceEndpoint.PortDataType.TASK_FLOW_UPDATED in event_types
        assert InterfaceEndpoint.PortDataType.RUN_RESPONSE in event_types
        requested = next(
            event
            for event in result.events
            if event.data_type is InterfaceEndpoint.PortDataType.TOOL_CALL_REQUESTED
            and event.data["payload"].signature == "sig_replay_shell"
        )
        assert requested.data["payload"].signature == "sig_replay_shell"
        assert requested.data["payload"].requires_confirmation is True

        session_path = (
            replay_root / "sessions" / result.session_id / "session.json"
        )
        generated = ReplayProducer.from_session_file(
            session_path,
            "generated_from_replay",
        )
        assert generated["actions"][0]["content"] == (
            "run the recorded shell request"
        )
        assert [response["message"] for response in generated["actors"][0]["responses"]] == [
            "Running the recorded command.",
            "The recorded command finished.",
        ]
        assert generated["runtime"]["shell"]["confirm_side_effecting"] is True
        assert generated["runtime"]["modules"]["workflow"]["enabled"] is True
        written = ReplayProducer.write(generated, root / "cases")
        assert json.loads(written.read_text(encoding="utf-8")) == generated

        tui_artifact = deepcopy(artifact)
        tui_artifact["source"]["workspace"] = str(agent_workspace)
        tui_replay = root / "tui-replay.json"
        tui_replay.write_text(
            json.dumps(tui_artifact, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        parsed_args = build_tui_parser().parse_args(["--replay", str(tui_replay)])
        assert parsed_args.replay == tui_replay
        asyncio.run(_exercise_tui_replay(tui_replay))

    workflow_artifact = {
        "schema_version": 1,
        "kind": "mock_replay_session",
        "test_name": "workflow_identifier_replay",
        "source": {
            "session_id": "sess_workflow_source",
            "title": "Workflow replay",
            "workspace": "unused",
        },
        "session": {
            "title": "Replay: workflow identifiers",
            "config": {"model": "gpt-4.1-mini", "agent_area": "software_engineering"},
        },
        "runtime": {
            "modules": {
                "workflow": {
                    "enabled": True,
                    "settings": {
                        "default_advance_mode": "automatic",
                        "max_nodes": 100,
                        "max_audit_events": 500,
                    },
                }
            }
        },
        "actions": [
            {
                "kind": "message",
                "content": "create the recorded workflow",
                "created_at": "2026-08-26T01:00:00+00:00",
                "wait_for_main_responses": 2,
            },
            {
                "kind": "message",
                "content": "execute the recorded workflow",
                "created_at": "2026-08-26T01:01:00+00:00",
                "wait_for_main_responses": 4,
            },
        ],
        "actors": [
            {
                "actor_id": "main",
                "selector": {"role": "main"},
                "responses": [
                    {
                        "message": "",
                        "tool_calls": [
                            {
                                "signature": "sig_replay_create_workflow",
                                "name": "workflow_create",
                                "arguments": {
                                    "title": "Identifier replay",
                                    "goal": "Verify regenerated workflow identifiers.",
                                    "terminal_node_id": "verify",
                                    "advance_mode": "automatic",
                                    "failure_policy": "pause",
                                    "nodes": [
                                        {
                                            "node_id": "verify",
                                            "title": "Verify identifiers",
                                            "objective": "Complete the replay node.",
                                            "acceptance_criteria": [
                                                "The node uses live replay identifiers."
                                            ],
                                            "depends_on": [],
                                            "kind": "verification",
                                            "rank": 1,
                                        }
                                    ],
                                },
                            }
                        ],
                    },
                    {"message": "The workflow was created.", "tool_calls": []},
                    {
                        "message": "",
                        "tool_calls": [
                            {
                                "signature": "sig_replay_start_workflow",
                                "name": "workflow_start",
                                "arguments": {"workflow_id": "wf_recorded_source"},
                            }
                        ],
                    },
                    {
                        "message": "",
                        "tool_calls": [
                            {
                                "signature": "sig_replay_complete_workflow",
                                "name": "workflow_complete_node",
                                "arguments": {
                                    "workflow_id": "wf_recorded_source",
                                    "node_id": "verify",
                                    "attempt_id": "attempt_recorded_source",
                                    "outcome": "succeeded",
                                    "summary": "Live replay identifiers were used.",
                                    "criteria": [
                                        {
                                            "criterion": (
                                                "The node uses live replay identifiers."
                                            ),
                                            "passed": True,
                                        }
                                    ],
                                    "evidence": [],
                                },
                            }
                        ],
                    },
                ],
            }
        ],
    }
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        agent_workspace = root / "agent_workspace"
        agent_workspace.mkdir()
        result = ReplayRunner(workflow_artifact).run(
            root / "replay_workspace",
            agent_workspace=agent_workspace,
        )
        flow_updates = [
            event.data["payload"]
            for event in result.events
            if event.data_type is InterfaceEndpoint.PortDataType.TASK_FLOW_UPDATED
        ]
        assert flow_updates[-1].status == "completed"
        assert flow_updates[-1].flow_id != "wf_recorded_source"
        assert flow_updates[-1].nodes[0].status == "succeeded"

    subagent_artifact = {
        "schema_version": 1,
        "kind": "mock_replay_session",
        "test_name": "subagent_replay",
        "source": {
            "session_id": "sess_subagent_source",
            "title": "Subagent source",
            "workspace": "unused",
        },
        "session": {
            "title": "Replay: subagent",
            "config": {"model": "gpt-4.1-mini", "agent_area": "software_engineering"},
        },
        "actions": [
            {
                "kind": "message",
                "content": "delegate the recorded task",
                "created_at": "2026-08-23T12:00:00+00:00",
                "wait_for_main_responses": 2,
            }
        ],
        "actors": [
            {
                "actor_id": "main",
                "selector": {"role": "main"},
                "responses": [
                    {
                        "message": "Starting the recorded child.",
                        "tool_calls": [
                            {
                                "signature": "sig_replay_subagent",
                                "name": "start_subagent",
                                "arguments": {
                                    "area": "coder",
                                    "task_name": "recorded child",
                                    "task": "Return the recorded child result.",
                                },
                            }
                        ],
                    },
                    {
                        "message": "The recorded child finished.",
                        "tool_calls": [],
                    },
                ],
            },
            {
                "actor_id": "coder_1",
                "selector": {
                    "role": "child",
                    "agent_area": "coder",
                    "initial_message": "Return the recorded child result.",
                    "task_name": "recorded child",
                },
                "responses": [
                    {
                        "message": (
                            "RESULT:\nThe child response was replayed.\n\n"
                            "CONFIDENCE: 1.0"
                        ),
                        "tool_calls": [],
                    }
                ],
            },
        ],
    }
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        agent_workspace = root / "agent_workspace"
        agent_workspace.mkdir()
        result = ReplayRunner(subagent_artifact).run(
            root / "replay_workspace",
            agent_workspace=agent_workspace,
        )
        event_types = [event.data_type for event in result.events]
        assert InterfaceEndpoint.PortDataType.SUBAGENT_STARTED in event_types
        assert InterfaceEndpoint.PortDataType.SUBAGENT_COMPLETED in event_types
        generated = ReplayProducer.from_session_file(
            root
            / "replay_workspace"
            / "sessions"
            / result.session_id
            / "session.json",
            "generated_subagent_replay",
        )
        assert len(generated["actors"]) == 2
        assert generated["actors"][1]["selector"]["task_name"] == "recorded child"

    with tempfile.TemporaryDirectory() as temp_dir:
        previous_home = os.environ.get("AIIX_HOME")
        previous_cases = os.environ.get("AIIX_REPLAY_CASES_DIR")
        os.environ["AIIX_HOME"] = temp_dir
        os.environ.pop("AIIX_REPLAY_CASES_DIR", None)
        try:
            config = InterfaceConfig.load()
            app = InProcApp(config)
            app.start()
            try:
                app.protocol.handle_input("capture this replay")
                assert app.wait_for_type(
                    InterfaceEndpoint.PortDataType.RUN_RESPONSE,
                    timeout=10.0,
                )
                response = app.protocol.handle_input(
                    "/debug.make_replay tui_case"
                )
                assert response.status["code"] == "REPLAY_CREATED"
                destination = Path(response.data["path"])
                assert destination == Path(temp_dir) / "replays" / "tui_case.json"
                produced = json.loads(destination.read_text(encoding="utf-8"))
                assert produced["kind"] == "mock_replay_session"
                assert produced["test_name"] == "tui_case"
                assert produced["actions"][-1]["content"] == "capture this replay"
            finally:
                app.stop()
        finally:
            if previous_home is None:
                os.environ.pop("AIIX_HOME", None)
            else:
                os.environ["AIIX_HOME"] = previous_home
            if previous_cases is None:
                os.environ.pop("AIIX_REPLAY_CASES_DIR", None)
            else:
                os.environ["AIIX_REPLAY_CASES_DIR"] = previous_cases

    print("mock-agent replay production + orchestrator consumption checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
