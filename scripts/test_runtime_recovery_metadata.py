"""Verify active-turn and pending-confirmation recovery reconciliation."""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aiix.bootstrap import build_application  # noqa: E402
from aiix.runtime.mock_gateway import MockModelGateway  # noqa: E402
from aiix.runtime.tool_gateway import DisabledToolGateway  # noqa: E402


def _build(root: Path):
    return build_application(
        data_root=root,
        model_gateway=MockModelGateway(),
        tool_gateway=DisabledToolGateway(),
    )


def main() -> int:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        app = _build(root)
        session = app.session_service.create_session("recovery metadata")
        app.session_service.begin_turn_recovery(
            session.session_id,
            session.main_runtime_id,
            "sig_interrupted_turn",
            "request_interrupted_turn",
        )
        app.session_service.set_pending_tool_interaction(
            session.session_id,
            "sig_pending_tool",
            {
                "signature": "sig_pending_tool",
                "runtime_id": session.main_runtime_id,
                "turn_signature": "sig_interrupted_turn",
                "tool_name": "shell_command",
                "status": "waiting_instruction",
            },
        )
        app.stop()

        recovered = _build(root)
        record = recovered.session_service.get_session(session.session_id)
        payload = record.recovery_payload
        assert "active_turn" not in payload
        assert payload["last_turn"]["status"] == "interrupted"
        assert payload["last_turn"]["turn_signature"] == "sig_interrupted_turn"
        assert payload["pending_tool_interactions"] == {}
        interrupted = payload["interrupted_tool_interactions"]
        assert len(interrupted) == 1
        assert interrupted[0]["signature"] == "sig_pending_tool"
        assert interrupted[0]["status"] == "interrupted"

        recovered.session_service.begin_turn_recovery(
            session.session_id,
            session.main_runtime_id,
            "sig_completed_turn",
            "request_completed_turn",
        )
        recovered.session_service.finish_turn_recovery(
            session.session_id,
            "sig_completed_turn",
            "completed",
        )
        completed = recovered.session_service.get_session(session.session_id)
        assert "active_turn" not in completed.recovery_payload
        assert completed.recovery_payload["last_turn"]["status"] == "completed"
        recovered.stop()

    print("runtime recovery metadata checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
