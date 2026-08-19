"""Session projections shared by the Orchestrator and the agent turn executor.

These live apart from both because both need them and neither owns them. Keeping them
on the Orchestrator would make the turn executor import it, and the Orchestrator
imports the turn executor — a cycle that exists only because two callers happened to
share three small functions.
"""

from __future__ import annotations

from aiix.orchestration.event_contract import SessionUpdated


def _main_agent(session):
    """Return the session's designated user-facing agent."""

    return session.agents[session.main_runtime_id]


def _should_run_initial_triage(session) -> bool:
    """Return whether the orchestrator should classify the session before first run.

    Triage runs only once per session. The decision is made purely from the session's
    stored config: if it already carries an agent category — set explicitly at
    `SESSION_CREATE` or written by a prior triage — the session is already classified
    and triage is skipped. (There is no per-message config to consult, since
    `RUN_MESSAGE` carries only content.)
    """

    session_config = _main_agent(session).config
    if isinstance(session_config, dict):
        existing_category = session_config.get("agent_category")
        if isinstance(existing_category, str) and existing_category.strip():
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
    category = config.get("agent_category")
    names = config.get("instruction_names")
    return SessionUpdated(
        title=session.title,
        title_source=title_source,
        agent_category=category if isinstance(category, str) and category else None,
        instruction_names=(
            tuple(item for item in names if isinstance(item, str))
            if isinstance(names, list)
            else ()
        ),
        session_metadata=dict(session_metadata) if session_metadata else None,
        model=main_agent.model or None,
    )
