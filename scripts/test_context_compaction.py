"""Exercise the context size limit and the compaction placeholder (G11)."""

from __future__ import annotations

import tempfile
from pathlib import Path

from aiix.bootstrap import build_application
from aiix.config.context_settings import ContextLimitSettings
from aiix.domain.context_snapshot import ContextSnapshot
from aiix.runtime.context_compaction import ContextCompactor, estimate_snapshot_tokens
from aiix.runtime.model_gateway import ModelResponse
from aiix.runtime.tool_gateway import DisabledToolGateway


class RecordingGateway:
    """Answer every main-loop inference and keep the snapshots it was given."""

    def __init__(self) -> None:
        self.contexts: list[ContextSnapshot] = []

    def start(self) -> None:
        return None

    def complete_context(self, context: ContextSnapshot) -> ModelResponse:
        self.contexts.append(context)
        return ModelResponse(content="done")

    def complete_for_session(self, *args, **kwargs):
        raise AssertionError("unused")

    def complete(self, *args, **kwargs):
        raise AssertionError("unused")


def _test_settings() -> None:
    default = ContextLimitSettings.from_dict(None)
    assert default.limit_for(None) is None, "no window and no explicit limit: no limit"
    assert default.limit_for(1000) == 900
    explicit = ContextLimitSettings.from_dict({"limit_tokens": 50, "limit_ratio": 0.5})
    assert explicit.limit_for(None) == 50 and explicit.limit_for(10_000) == 50
    fallback = ContextLimitSettings.from_dict({"limit_tokens": -3, "limit_ratio": 7})
    assert fallback == ContextLimitSettings()


def _snapshot(root: Path) -> ContextSnapshot:
    gateway = RecordingGateway()
    app = build_application(data_root=root, model_gateway=gateway, tool_gateway=DisabledToolGateway())
    session = app.session_service.create_session(title="Limit")
    engine = app.main_agent_runtime_factory(session)
    engine.run_message(
        session_id=session.session_id,
        user_message="hello",
        runtime_id=session.main_runtime_id,
        turn_signature="sig_1",
    )
    engine.stop()
    app.stop()
    assert gateway.contexts, "the default limit lets an ordinary turn through"
    return gateway.contexts[0]


def _test_enforce(snapshot: ContextSnapshot) -> None:
    estimate = estimate_snapshot_tokens(snapshot)
    assert estimate > 0
    under = ContextCompactor(ContextLimitSettings(limit_tokens=estimate))
    assert under.enforce(snapshot, context_window=None) is snapshot, "a fitting context is untouched"
    unlimited = ContextCompactor()
    assert unlimited.enforce(snapshot, context_window=None) is snapshot
    over = ContextCompactor(ContextLimitSettings(limit_tokens=estimate - 1))
    try:
        over.enforce(snapshot, context_window=None)
    except NotImplementedError as error:
        assert "not implemented" in str(error)
    else:
        raise AssertionError("an over-limit context must reach the compaction placeholder")


def main() -> int:
    _test_settings()
    with tempfile.TemporaryDirectory() as temp_dir:
        _test_enforce(_snapshot(Path(temp_dir)))
    print("context size limit and compaction placeholder: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
