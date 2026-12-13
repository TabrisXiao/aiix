"""Verify the five memory classes, their sliding queues, the write lease, and --load_memory."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path

from modules.memory.settings import MemorySettings
from modules.memory.records import (
    BehaviorMemory,
    ConversationMemory,
    ExperienceMemory,
    KeyInfoMemory,
    MemoryQueues,
    TermMemory,
)
from modules.memory.search import rank
from modules.memory.store import HISTORICAL_NOTE, MemoryStore
from modules.memory.repository import FilesystemMemoryRepository, MemoryLayout, resolve_memory_path


def _service(root: Path, settings: dict | None = None, **storage) -> MemoryStore:
    return MemoryStore(
        FilesystemMemoryRepository(MemoryLayout(root, **storage)),
        settings=MemorySettings.from_dict(settings),
    )


def _test_sliding_queue() -> None:
    queues = MemoryQueues()
    for index in range(3):
        assert queues.register(BehaviorMemory(text=f"rule {index}"), capacity=3)
    assert [item.text for item in queues.items("behavior")] == ["rule 2", "rule 1", "rule 0"]

    # Full: a new item pushes the oldest out.
    queues.register(BehaviorMemory(text="rule 3"), capacity=3)
    assert [item.text for item in queues.items("behavior")] == ["rule 3", "rule 2", "rule 1"]

    # Recall moves an item to the top without changing the size.
    assert queues.touch("behavior", "rule 1")
    assert [item.text for item in queues.items("behavior")] == ["rule 1", "rule 3", "rule 2"]

    # Same key replaces and moves to the top: this is how an update lands.
    queues.register(TermMemory(term="ACE", means="old meaning"), capacity=5)
    queues.register(TermMemory(term="ace", means="Agentic Context Engineering"), capacity=5)
    assert [item.to_dict() for item in queues.items("terms")] == [
        {"term": "ace", "means": "Agentic Context Engineering"}
    ]
    # Re-registering the identical top item changes nothing.
    assert not queues.register(TermMemory(term="ace", means="Agentic Context Engineering"), 5)
    print("sliding queue register/evict/touch: ok")


def _test_dates_and_importance() -> None:
    today = date(2026, 12, 12)
    queues = MemoryQueues()
    old = KeyInfoMemory(text="Old decision.")
    fresh = KeyInfoMemory(text="Fresh decision.")
    used = KeyInfoMemory(text="Used decision.")
    for item in (old, fresh, used):
        queues.register(item, 3, today=today)
    queues.dates["key_info", old.key()] = {"added": "2026-12-02"}
    queues.dates["key_info", used.key()] = {"added": "2026-11-12", "recalled": "2026-12-09"}
    # max(-1 x days since recalled, -0.5 x days since added); never positive.
    assert queues.importance(fresh, today) == 0.0
    assert queues.importance(old, today) == -5.0
    assert queues.importance(used, today) == -3.0
    # A recall sets `recalled` to today; it is still not positive.
    assert queues.touch("key_info", used.key(), today=today)
    assert queues.importance(used, today) == 0.0
    # A full dated class removes its least important item, not its oldest.
    newest = KeyInfoMemory(text="Newest decision.")
    queues.register(newest, 3, today=today)
    assert old not in queues.items("key_info") and len(queues.items("key_info")) == 3
    assert ("key_info", old.key()) not in queues.dates
    # Re-adding refreshes `added` and keeps `recalled`; an update carries it.
    queues.dates["key_info", fresh.key()] = {"added": "2026-12-01", "recalled": "2026-12-10"}
    assert queues.register(fresh, 3, today=today)
    assert queues.dates["key_info", fresh.key()] == {"added": "2026-12-12", "recalled": "2026-12-10"}
    # Undated classes keep no dates and still drop their tail.
    behavior = MemoryQueues()
    for text in ("a1", "b2", "c3"):
        behavior.register(BehaviorMemory(text=text), 2, today=today)
    assert [i.text for i in behavior.items("behavior")] == ["c3", "b2"] and not behavior.dates
    # Undated items written before dates existed are stamped once.
    loaded = MemoryQueues.from_dict({"terms": [{"term": "ACE", "means": "x"}],
                                     "key_info": [{"text": "t", "added": "bad"}]})
    assert not loaded.dates and loaded.stamp(today) and not loaded.stamp(today)
    assert loaded.to_dict()["terms"] == [{"term": "ACE", "means": "x", "added": "2026-12-12"}]
    # Search orders relevant items by importance; the threshold ignores it.
    ranked = MemoryQueues()
    stale = KeyInfoMemory(text="Deploy the quartz service on Fridays.")
    recent = KeyInfoMemory(text="Deploy the quartz worker on Mondays.")
    for item in (recent, stale):
        ranked.register(item, 5, today=today)
    ranked.dates["key_info", stale.key()] = {"added": "2026-12-12", "recalled": "2026-12-12"}
    ranked.dates["key_info", recent.key()] = {"added": "2025-01-01"}
    assert rank("quartz deploy", [stale, recent], ranked, weight=0.0) == [stale, recent]
    assert rank("quartz deploy", [recent, stale], ranked, weight=0.0) == [recent, stale]
    assert rank("quartz deploy", [recent, stale], ranked, weight=0.01, today=today) == [stale, recent]
    assert rank("weather", [recent, stale], ranked, weight=0.01, today=today) == []
    print("dates, importance, eviction by importance, stamping, ranking: ok")


def _test_minimal_file_format(root: Path) -> None:
    service = _service(root)
    assert service.claim("sess_a")
    assert service.register(
        "sess_a", ConversationMemory(title="Memory", abstract="Designed memory.", ref="sess_a#t1")
    )
    service.register("sess_a", ExperienceMemory(situation="grep in PowerShell", lesson="Use rg."))
    service.register("sess_a", KeyInfoMemory(text="Deploy to staging first."))
    service.register("sess_a", KeyInfoMemory(text="Use port 8443.", when="local dev"))
    service.register("sess_a", TermMemory(term="ACE", means="Agentic Context Engineering"))
    service.register("sess_a", BehaviorMemory(text="Skip closing summaries."))

    payload = json.loads((root / "memory.json").read_text(encoding="utf-8"))
    # Searchable classes carry their `added` day; the others stay content only.
    today = date.today().isoformat()
    assert payload == {
        "conversation": [{"title": "Memory", "abstract": "Designed memory.", "ref": "sess_a#t1"}],
        "experience": [{"situation": "grep in PowerShell", "lesson": "Use rg.", "added": today}],
        "key_info": [
            {"text": "Use port 8443.", "when": "local dev", "added": today},
            {"text": "Deploy to staging first.", "added": today},
        ],
        "terms": [{"term": "ACE", "means": "Agentic Context Engineering", "added": today}],
        "behavior": [{"text": "Skip closing summaries."}],
    }

    # Malformed items, unknown classes, and duplicate keys are skipped on load.
    payload["behavior"].extend([{"text": ""}, "junk", {"text": "skip closing summaries."}])
    payload["unknown"] = [{"text": "x"}]
    (root / "memory.json").write_text(json.dumps(payload), encoding="utf-8")
    assert [item.text for item in service.list_items("behavior")] == ["Skip closing summaries."]
    service.release()
    print("minimal per-class file format: ok")


def _test_exclusive_lease(root: Path) -> None:
    first = _service(root)
    assert first.claim("sess_a")
    assert first.can_write("sess_a")
    assert not first.can_write("sess_b")
    assert not first.register("sess_b", BehaviorMemory(text="from b"))

    # Within one process the lease moves to the session claimed last.
    assert first.claim("sess_b")
    assert first.register("sess_b", BehaviorMemory(text="from b"))
    assert not first.register("sess_a", BehaviorMemory(text="from a"))

    # Another live process holding the lease leaves this one read-only.
    lock = root / "memory.json.lock"
    holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        lock.write_text(json.dumps({"pid": holder.pid, "session_id": "sess_other"}), encoding="utf-8")
        assert not first.claim("sess_c")
        assert not first.register("sess_c", BehaviorMemory(text="from c"))
        assert [item.text for item in first.list_items("behavior")] == ["from b"]
    finally:
        holder.kill()
        holder.wait()
        # Drop our handle too: like a real crashed aiix, nothing keeps it open.
        del holder
    # Its process has exited, so the lease is stale and can be taken over.
    assert first.claim("sess_c")
    assert json.loads(lock.read_text(encoding="utf-8")) == {
        "pid": os.getpid(),
        "session_id": "sess_c",
    }
    first.stop()
    assert not lock.exists()
    print("exclusive write lease: ok")


def _test_class_switches_and_capacity(root: Path) -> None:
    service = _service(
        root,
        {"terms": {"enabled": False}, "behavior": {"capacity": 2}},
    )
    assert service.claim("sess_a")
    assert not service.register("sess_a", TermMemory(term="ACE", means="x"))
    for text in ("one", "two", "three"):
        service.register("sess_a", BehaviorMemory(text=text))
    assert [item.text for item in service.list_items("behavior")] == ["three", "two"]
    settings = MemorySettings.from_dict({"experience": {"capacity": "bad", "enabled": "yes"}})
    assert settings.capacity("experience") == 50 and settings.enabled("experience")
    service.release()
    print("per-class switches and capacity: ok")


def _test_prompt_snapshots(root: Path) -> None:
    service = _service(root)
    assert service.claim("sess_new")
    service.register("sess_new", BehaviorMemory(text="Answer in English."))
    service.register(
        "sess_new", ConversationMemory(title="Old", abstract="Earlier work.", ref="sess_old#t1")
    )
    service.register(
        "sess_new", ConversationMemory(title="Own", abstract="This session.", ref="sess_new#t1")
    )

    behavior = service.behavior_block("sess_new")
    assert HISTORICAL_NOTE in behavior and "- Answer in English." in behavior
    conversation = service.conversation_block("sess_new")
    assert "Old: Earlier work. (ref: sess_old#t1)" in conversation
    assert "This session." not in conversation

    # Fixed per session: later registrations reach the next session only.
    service.register("sess_new", BehaviorMemory(text="Be brief."))
    assert "Be brief." not in service.behavior_block("sess_new")
    assert "Be brief." in service.behavior_block("sess_next")

    disabled = _service(root / "off", {"behavior": {"enabled": False}})
    assert disabled.behavior_block("sess_x") == ""
    service.release()
    print("prompt snapshots fixed per session: ok")


def _test_load_memory_path(root: Path) -> None:
    folder = root / "team_memory"
    folder.mkdir()
    assert resolve_memory_path(folder) == (folder / "memory.json").resolve()
    explicit = root / "work.json"
    assert resolve_memory_path(explicit) == explicit.resolve()

    workspace = root / "workspace"
    service = _service(workspace, memory_path=explicit)
    assert service.location == str(explicit.resolve())
    assert service.claim("sess_a")
    service.register("sess_a", BehaviorMemory(text="Reviews before merging."))
    assert explicit.exists() and not (workspace / "memory.json").exists()
    service.release()
    print("--load_memory file and folder resolution: ok")


def _test_frontend_flags() -> None:
    from aiix_cli.app import build_parser as cli_parser
    from aiix_tui.app import AiixApp
    from aiix_tui.app import build_parser as tui_parser

    assert cli_parser().parse_args(["--load_memory", "mem.json"]).load_memory == Path("mem.json")
    assert tui_parser().parse_args(["--load_memory", "mem"]).load_memory == Path("mem")
    assert tui_parser().parse_args([]).load_memory is None
    try:
        AiixApp(replay_path="case.json", memory_path="mem.json")
    except ValueError as exc:
        assert "memory" in str(exc)
    else:
        raise AssertionError("a replay accepted a memory file")
    print("--load_memory CLI/TUI flags: ok")


def main() -> int:
    _test_sliding_queue()
    _test_dates_and_importance()
    with tempfile.TemporaryDirectory(prefix="aiix-memory-") as raw_root:
        root = Path(raw_root)
        _test_minimal_file_format(root / "format")
        _test_exclusive_lease(root / "lease")
        _test_class_switches_and_capacity(root / "switches")
        _test_prompt_snapshots(root / "snapshots")
        _test_load_memory_path(root)
    _test_frontend_flags()
    print("memory store test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
