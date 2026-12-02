"""Shared wording for the result of recovering earlier unfinished shell jobs."""

from __future__ import annotations

from typing import Any, Mapping


def format_job_recovery(data: Mapping[str, Any]) -> str:
    """Say in one line what a `signal.shell_jobs.recovery` decision did."""

    if str(data.get("decision") or "") == "discard":
        count = int(data.get("discarded") or 0)
        return f"discarded {count} unfinished job(s) from an earlier run"
    parts = [
        f"{int(data.get(key) or 0)} {label}"
        for key, label in (
            ("reattached", "reattached"),
            ("finished", "finished while AIIX was closed"),
            ("lost", "lost"),
        )
        if int(data.get(key) or 0)
    ]
    if not parts:
        return "no unfinished jobs needed recovery"
    return "recovered earlier jobs: " + ", ".join(parts)
