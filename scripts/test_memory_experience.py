"""Exercise agent-named lessons: add, update and drop, the search before an add, and frozen child context."""

import json
import tempfile
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from threading import Event

from aiix.runtime.model_gateway import ModelResponse
from modules.memory.records import ExperienceMemory, KeyInfoMemory, SystemMemory
from modules.memory.search import identifier
from modules.memory.store import FilingEdit
from modules.memory.tools import MemoryOperation
from modules.memory.view import build_memory_view
from test_topic_attachments import _app, ScriptedGateway

_DUPLICATE_MARKER = "Decide whether each new memory item repeats a stored one"


class FilingGateway(ScriptedGateway):
    """Answer only the duplicate check, from a queue; count every memory call."""

    def __init__(self):
        super().__init__()
        self.answers = []
        self.checks = 0

    def complete_for_session(self, session_config=None, messages=(), tools=(), system_prompt=None, **_):
        if system_prompt and _DUPLICATE_MARKER in system_prompt:
            self.checks += 1
            return ModelResponse(content=json.dumps(self.answers.pop(0)))
        return ModelResponse(content="{}")


def _age(store, item, days):
    """Move an item's `added` day into the past, as if it was written `days` ago."""

    queues = store._repository.load()
    queues.dates[item.memory_class, item.key()] = {
        "added": (date.today() - timedelta(days=days)).isoformat()}
    store._repository.save(queues)


def main():
    with tempfile.TemporaryDirectory() as tmp:
        gateway = FilingGateway()
        app = _app(Path(tmp), gateway)
        try:
            sid = app.session_service.create_session(title="Build").session_id
            module = app.module_manager._loaded["memory"].instance
            module.host = replace(module.host, attach=lambda *args: None)
            store = module.store
            assert store.claim(sid)

            def report(rid, text):
                module.report(sid, rid, text)
                assert module.tools.wait_idle()

            # Nothing to file, a class a child may not touch, and a secret.
            report("first", "- None\n- add | behavior | silent | yes")
            report("first", "- add | system | login | password=abcdefg")
            assert not store.list_items("system") and not store.list_items("behavior")

            # A plain add needs no search hit and no model call.
            report("first", "- add | system | building quartz | quartz version 4")
            original, = store.list_items("system")
            assert original.lesson == "quartz version 4"
            assert store.snapshot().dates["system", original.key()]["added"] == date.today().isoformat()
            # A lesson for another machine is stored apart and never eligible here.
            other = SystemMemory("building quartz", "wrong machine", (("host", "other"), ("shell", "cmd")))
            store.register(sid, other)
            assert other not in store.list_items("system")
            assert gateway.checks == 0

            # A child may update only an ID its frozen memory showed it.
            store.register(sid, ExperienceMemory("quartz compile", "check path"))
            store.register(sid, KeyInfoMemory("quartz target is blue"))
            module.prepare(sid, "coder", "coder", "quartz", lambda: False)
            frozen = module.children["coder"]
            body = " ".join(p.content for p in frozen)
            assert "version 4" in body and "check path" in body and "wrong machine" not in body
            lesson_id = identifier(original)
            assert lesson_id in module.child_ids["coder"]
            report("stranger", f"- update | {lesson_id} | building quartz | quartz version 9")
            assert store.list_items("system") == [original]
            report("coder", f"- update | [{lesson_id}] | building quartz | quartz version 5")
            updated, = store.list_items("system")
            assert updated.lesson == "quartz version 5" and gateway.checks == 0
            edits = build_memory_view(Path(tmp), None)["edits"]
            assert edits[-1]["action"] == "update"
            assert edits[-1]["old"][0]["fields"]["lesson"] == "quartz version 4"
            # The frozen child keeps its bytes; the next child sees the update.
            assert module.children["coder"] == frozen
            module.prepare(sid, "second", "explorer", "quartz", lambda: False)
            later = " ".join(p.content for p in module.children["second"])
            assert "version 5" in later and "blue" in later and "check path" not in later, later

            # An add with a stored key is that item: other text updates it.
            report("first", "- add | system | Building quartz | quartz version 6")
            assert [i.lesson for i in store.list_items("system")] == ["quartz version 6"]
            assert gateway.checks == 0

            # Close wording goes to one check: "same" refreshes the stored item.
            path_lesson = next(i for i in store.list_items("experience") if i.situation == "quartz compile")
            _age(store, path_lesson, 10)
            assert store.snapshot().importance(path_lesson) == -5.0
            gateway.answers.append({"verdicts": [{"verdict": "same", "target": 1}]})
            report("first", "- add | experience | compiling quartz | check the quartz compile path")
            assert gateway.checks == 1
            assert store.list_items("experience") == [path_lesson]
            assert store.snapshot().importance(path_lesson) == 0.0
            # "newer" replaces it; "different" and an unusable answer add.
            gateway.answers.append({"verdicts": [{"verdict": "newer", "target": 1}]})
            report("first", "- add | experience | compiling quartz | check the quartz compile path and PATH order")
            assert [i.situation for i in store.list_items("experience")] == ["compiling quartz"]
            gateway.answers.append({"verdicts": [{"verdict": "different", "target": None}]})
            report("first", "- add | experience | quartz compile check | check quartz compile output for warnings")
            gateway.answers.append({"verdicts": "nonsense"})
            report("first", "- add | experience | quartz compile check again | check quartz compile output twice")
            assert len(store.list_items("experience")) == 3 and gateway.checks == 4
            assert not gateway.answers

            # Drop forgets an item the child was shown.
            module.prepare(sid, "third", "coder", "quartz", lambda: False)
            current, = store.list_items("system")
            assert identifier(current) in module.child_ids["third"]
            report("third", f"- drop | {identifier(current)}")
            assert store.list_items("system") == []

            # One stale edit is skipped alone; the rest still apply.
            before = store.list_items("experience")[0]
            fresh = ExperienceMemory("quartz lint", "run the linter")
            stale = ExperienceMemory("gone", "never stored")
            applied = store.apply(sid, [FilingEdit(None, (stale,)), FilingEdit(fresh)])
            assert [e.item for e in applied] == [fresh] and before in store.list_items("experience")
            # Without the lease nothing is written.
            assert store.claim("other")
            assert store.apply(sid, [FilingEdit(ExperienceMemory("x", "y"))]) == []
            assert module.worker.file(store, sid, {}, [MemoryOperation("add", "experience", "", "x", "y")]) == 0
            assert store.claim(sid)

            # The bounded wait, cancellation and cleanup of child snapshots.
            module.pending[sid] = {Event(): {"system"}}
            module.child["filing_wait_ms"] = 5
            module.prepare(sid, "timeout", "coder", "quartz", lambda: False)
            module.prepare(sid, "cancel", "coder", "quartz", lambda: True)
            assert "timeout" in module.children and "cancel" not in module.children
            module.forget("coder")
            assert "coder" not in module.children and "coder" not in module.child_ids
        finally:
            app.stop()
    print("memory lesson checks passed")


if __name__ == "__main__":
    main()
