"""Developer-mode recording of every package crossing the orchestration boundary.

The recorder is a passive observer. It never participates in delivery, never blocks
the thread that produced a package, and never changes behavior — so developer mode
debugs the same system that runs normally, rather than a parallel one.

Records are JSON Lines: append-only, crash-safe (a truncated tail costs one line, not
the file), and independently parseable. One file per process run, so an earlier
recording is never overwritten.
"""

from __future__ import annotations

import json
import queue
import threading
from pathlib import Path
from typing import Any

from aiix.domain.protocol import utc_now_iso
from aiix.orchestration.ports import PortPackage

# Payload fields whose values must never reach disk. `request.secret.set` carries the
# raw credential, and the contract is careful to keep it out of every status payload —
# recording the inbound request verbatim would defeat that care, and persist it.
REDACTED_FIELDS = frozenset({"value", "api_key", "secret", "token", "password"})
REDACTED = "[redacted]"

# Bound the queue so a stalled or full disk degrades the recording rather than growing
# memory without limit. Dropping records is the correct failure mode for an observer.
_MAX_QUEUED = 4096

# One recording per process run accumulates, and stream chunks make them large. Keep a
# useful history and retire the rest, so leaving developer mode on does not slowly
# consume the workspace.
KEEP_RECORDINGS = 20


def _prune(records_dir: Path, keep: int) -> None:
    """Delete all but the newest `keep` recordings."""

    if keep < 1:
        return
    try:
        recordings = sorted(
            records_dir.glob("*.jsonl"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return
    for stale in recordings[keep - 1 :]:
        try:
            stale.unlink()
        except OSError:
            # A recording another process still holds open stays; it is retired later.
            continue


class ActivityRecorder:
    """Write every observed package to a workspace JSONL file, off the hot path."""

    def __init__(self, records_dir: Path, keep_recordings: int = KEEP_RECORDINGS) -> None:
        """Open one recording for this process run, retiring older ones."""

        records_dir.mkdir(parents=True, exist_ok=True)
        _prune(records_dir, keep_recordings)
        stamp = utc_now_iso().replace(":", "").replace("-", "").replace(".", "_")
        self._path = records_dir / f"{stamp}.jsonl"
        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue(_MAX_QUEUED)
        self._dropped = 0
        self._lock = threading.Lock()
        self._writer = threading.Thread(
            target=self._drain,
            name="aiix-activity-recorder",
            daemon=True,
        )
        self._writer.start()

    @property
    def path(self) -> Path:
        """Return the file this run is recording into."""

        return self._path

    def record(self, direction: str, package: PortPackage) -> None:
        """Observe one package. Never raises, never blocks the caller."""

        try:
            entry = {
                "at": utc_now_iso(),
                "direction": direction,
                **_redact(package.to_dict()),
            }
            self._queue.put_nowait(entry)
        except queue.Full:
            with self._lock:
                self._dropped += 1
        except Exception:  # noqa: BLE001
            # An observer must never damage the traffic it is watching.
            pass

    def close(self) -> None:
        """Flush and stop the writer."""

        try:
            self._queue.put_nowait(None)
        except queue.Full:
            return
        self._writer.join(timeout=2.0)

    def _drain(self) -> None:
        """Write queued records until asked to stop."""

        with self._path.open("a", encoding="utf-8", newline="\n") as handle:
            while True:
                entry = self._queue.get()
                if entry is None:
                    with self._lock:
                        dropped = self._dropped
                    if dropped:
                        handle.write(
                            json.dumps(
                                {"at": utc_now_iso(), "dropped_records": dropped},
                                ensure_ascii=False,
                            )
                            + "\n"
                        )
                    handle.flush()
                    return
                try:
                    handle.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
                    handle.flush()
                except Exception:  # noqa: BLE001
                    continue


def _redact(payload: Any) -> Any:
    """Return a copy with credential-bearing fields replaced."""

    if isinstance(payload, dict):
        return {
            key: (REDACTED if key in REDACTED_FIELDS and value else _redact(value))
            for key, value in payload.items()
        }
    if isinstance(payload, (list, tuple)):
        return [_redact(item) for item in payload]
    return payload
