"""Session projections shared by the Orchestrator and the agent turn executor.

These live apart from both because both need them and neither owns them. Keeping them
on the Orchestrator would make the turn executor import it, and the Orchestrator
imports the turn executor — a cycle that exists only because two callers happened to
share three small functions.
"""

from __future__ import annotations

from aiix.orchestration.event_contract import SessionUpdated, TopicUpdated


def _main_agent(session):
    """Return the session's designated user-facing agent."""

    return session.agents[session.main_runtime_id]


def _should_run_initial_triage(session) -> bool:
    """Return whether the orchestrator should classify the session before first run.

    Triage runs only once per session. The decision is made purely from the session's
    stored config: if it already carries an agent area — set explicitly at
    `SESSION_CREATE` or written by a prior triage — the session is already classified
    and triage is skipped. (There is no per-message config to consult, since
    `RUN_MESSAGE` carries only content.)
    """

    session_config = _main_agent(session).config
    if isinstance(session_config, dict):
        existing_area = session_config.get("agent_area")
        if isinstance(existing_area, str) and existing_area.strip():
            return False

    return True


def _session_updated_payload(
    session,
    session_metadata: dict | None = None,
    title_source: str = "backend",
) -> SessionUpdated:
    """Build the session-updated indicator from a session record."""

    main_agent = _main_agent(session)
    config = main_agent.config if isinstance(main_agent.config, dict) else {}
    area = config.get("agent_area")
    return SessionUpdated(
        title=session.title,
        title_source=title_source,
        agent_area=area if isinstance(area, str) and area else None,
        session_metadata=dict(session_metadata) if session_metadata else None,
        model=main_agent.model or None,
    )


def _topic_updated_payload(session) -> TopicUpdated | None:
    """Project one session's topic frame, or `None` when it runs linear.

    Like `_session_updated_payload`, this lives here because both the Orchestrator
    and the agent turn executor need it and neither owns it.
    """

    from aiix.config.session_config import TOPIC_CONTEXT_ENGINE
    from aiix.orchestration.session_service import SessionService

    # Every agent carries a graph now; only the topic engine has a topic frame.
    if SessionService.session_agent_engine(session) != TOPIC_CONTEXT_ENGINE:
        return None
    state = session.main_context_graph()
    if state is None:
        return None
    active = state.focus_node()
    if active is None:
        return None
    folded = [node for node in state.topics() if node.status == "folded"]
    folded.sort(
        key=lambda node: (node.stats.weighted_reference_score, node.updated_at),
        reverse=True,
    )
    last_action = state.decisions[-1].action if state.decisions else ""
    return TopicUpdated(
        active_topic_id=active.node_id,
        title=active.title,
        completion=active.completion,
        folded_count=len(folded),
        archived_count=sum(
            1 for node in state.topics() if node.status == "archived"
        ),
        last_action=last_action,
        folded_titles=tuple(node.title for node in folded[:4]),
    )
