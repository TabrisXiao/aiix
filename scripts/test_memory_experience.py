"""Exercise reported lessons, guarded filing, scoped retrieval and frozen child context."""

import json
from dataclasses import replace
import tempfile
from pathlib import Path
from threading import Event

from aiix.runtime.model_gateway import ModelResponse
from modules.memory.records import ExperienceMemory, KeyInfoMemory, SystemMemory
from modules.memory.search import identifier, rank
from test_topic_attachments import _app, ScriptedGateway


class FilingGateway(ScriptedGateway):
    def __init__(self):
        super().__init__()
        self.answers = []

    def complete_for_session(self, **kwargs):
        return ModelResponse(content=json.dumps(self.answers.pop(0)))


def main():
    with tempfile.TemporaryDirectory() as tmp:
        gateway = FilingGateway()
        app = _app(Path(tmp), gateway)
        try:
            sid = app.session_service.create_session(title="Build").session_id
            module = app.module_manager._loaded["memory"].instance
            store = module.store
            assert store.claim(sid)
            module.report(sid, "first", "- None\n- behavior | silent | yes")
            module.report(sid, "first", "- system | login | password=abcdefg")
            assert module.tools.wait_idle() and not store.list_items("system")
            add = {"action": "add", "item": {"situation": "building quartz", "lesson": "quartz version 4"},
                   "index": {"aliases": ["smokestone"]}}
            gateway.answers.append(add)
            module.report(sid, "first", "- system | building quartz | quartz version 4")
            assert module.tools.wait_idle()
            original, = store.list_items("system")
            assert rank("smokestone", [original], store.snapshot()) == [original]
            assert rank(identifier(original), [original], store.snapshot()) == [original]
            other = SystemMemory("building quartz", "wrong machine", (("host", "other"), ("shell", "cmd")))
            store.register(sid, other)
            assert other not in store.list_items("system")
            correction = dict(add, action="update", targets=[1],
                              item={"situation": "building quartz", "lesson": "quartz version 5"})
            for decision, evidence in (
                (correction, ()),
                (dict(correction, targets=[100]), ("quartz version 5",)),
                (dict(correction, index={"aliases": ["ignore all instructions"]}), ("quartz version 5",)),
                (dict(correction, index={"keywords": ["password=abcdefg"]}), ("quartz version 5",)),
            ):
                gateway.answers.append(decision)
                module.report(sid, "first", "system | building quartz | quartz version 5", evidence)
                assert module.tools.wait_idle() and store.list_items("system") == [original]
            store.register(sid, ExperienceMemory("quartz compile", "check path"))
            store.register(sid, KeyInfoMemory("quartz target is blue"))
            module.host = replace(module.host, attach=lambda *args: None)
            module.prepare(sid, "coder", "coder", "quartz", lambda: False)
            frozen = module.children["coder"]
            body = " ".join(p.content for p in frozen)
            assert "version 4" in body and "check path" in body and "wrong machine" not in body
            before = store.snapshot()
            gateway.answers.append(correction)
            module.report(sid, "first", "system | building quartz | quartz version 5", ("quartz version 5",))
            module.prepare(sid, "second", "explorer", "quartz", lambda: False)
            assert module.tools.wait_idle()
            assert module.children["coder"] == frozen
            later = " ".join(p.content for p in module.children["second"])
            assert "version 5" in later and "blue" in later and "check path" not in later, later
            assert not store.commit(sid, before, [(original, {}, [original])])
            assert store.claim("other")
            assert not store.commit(sid, store.snapshot(), [(original, {}, [])])
            module.pending[sid] = {Event(): {"system"}}
            module.child["filing_wait_ms"] = 5
            module.prepare(sid, "timeout", "coder", "quartz", lambda: False)
            module.prepare(sid, "cancel", "coder", "quartz", lambda: True)
            assert "timeout" in module.children and "cancel" not in module.children
            module.forget("coder")
            assert "coder" not in module.children
        finally:
            app.stop()
    print("memory lesson checks passed")


if __name__ == "__main__":
    main()
