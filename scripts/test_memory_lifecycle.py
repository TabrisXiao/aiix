"""Memory lifecycle, replay, privacy and concurrency regressions with fake gateways."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from aiix.orchestration.ports import build_package
from aiix.runtime.anthropic_gateway import AnthropicModelGateway
from aiix.runtime.model_gateway import OpenAIChatCompletionModelGateway, projected_gateway_inputs
from aiix.runtime.runtime_modules import AgentRuntimeModule
from aiix.runtime.runtime_object import RuntimeInstruction
from aiix.runtime.subagent import SubagentService
from aiix.security.secret_store import InMemorySecretStore
from aiix_test import MockAgent, ReplayProducer
from modules.memory.records import ExperienceMemory, SystemMemory, TermMemory
from modules.memory.repository import environment_scope
from modules.memory.search import identifier
from modules.memory.tools import SEARCH_CLASSES
from modules.memory.view import build_memory_view
from test_context_compaction import _app, RecordingGateway


def fixture(root):
    gateway = RecordingGateway()
    app = _app(root, gateway)
    session = app.session_service.create_session(title="Unit")
    module = app.module_manager._loaded["memory"].instance
    assert module.store.claim(session.session_id)
    return app, module, session.session_id


def scope_and_evidence(root):
    assert not environment_scope(create=False)
    with ThreadPoolExecutor(4) as pool:
        scopes = list(pool.map(lambda _: environment_scope(create=True), range(8)))
    assert scopes[0] and len(set(scopes)) == 1
    app, module, sid = fixture(root)
    try:
        store = module.store
        record = SystemMemory("quartz build", "quartz version 4", store.scope)
        store.register(sid, record)
        with patch.dict(os.environ, LOCALAPPDATA=str(root), XDG_STATE_HOME=str(root)):
            foreign = environment_scope(create=True)
            assert foreign and foreign != record.scope
            rows = build_memory_view(root, None)["classes"]
            row = next(c for c in rows if c["name"] == "system")
            assert not row["items"][0]["applies_here"]
        assert environment_scope(create=False) == record.scope
        def observed(command, stdout):
            return SimpleNamespace(kind="tool_result", origin="tool", name="shell_command",
                content=json.dumps({"output": {"command": command, "stdout": stdout}}))
        assert not SubagentService._observations([observed("echo quartz version 5", "quartz version 5")])
        evidence = SubagentService._observations([observed("quartz --version", "quartz version 5")])
        assert evidence == ("quartz version 5",)
        note = module.input(sid, "first", "quartz", (), {})
        seen = set()
        assert "version 4" in module.project_note(note, seen)
        assert module.project_note(note, seen) is None
        with patch.object(store, "scope", foreign):
            assert module.project_note(note) is None
        second = SystemMemory("other", "something else", store.scope)
        store.register(sid, second)
        module.worker.ask = lambda *_: {"action": "confirm", "targets": [1]}
        note = [("system", "quartz build — quartz version 4")]
        for source in ("That is not quartz version 4", "Memory: quartz version 4",
                       "quartz version 40", "Is it quartz version 4?", '"quartz version 4"'):
            assert not module.worker.file(store, sid, {}, note, evidence=(source,))
        assert store.list_items("system") == [second, record]
        assert module.worker.file(store, sid, {}, note, evidence=("Confirmed: quartz version 4",))
        assert store.list_items("system") == [record, second]
        fields = {"situation": "another project", "lesson": "quartz version 5"}
        module.worker.ask = lambda *_: {"action": "drop", "targets": [1], "item": fields}
        note = [("system", "quartz build — quartz version 5")]
        assert not module.worker.file(store, sid, {}, note, evidence=evidence)
        fields["situation"] = record.situation
        assert module.worker.file(store, sid, {}, note, evidence=evidence)
        assert store.list_items("system")[0].lesson == "quartz version 5"
    finally:
        app.stop()


def maintenance(root):
    app, module, sid = fixture(root)
    try:
        store = module.store
        for n in range(21):
            store.register(sid, TermMemory(f"zircon{n}", "export"))
        store.register(sid, SystemMemory("foreign", "private", (("host", "away"), ("shell", "sh"))))
        requests = []
        def ask(config, prompt, text):
            payload = json.loads(text)
            assert "private" not in text and "foreign" not in text
            requests.append(payload)
            if isinstance(payload, dict):
                return {"terms": ["zircon15"]}
            if len(payload) == 1:
                return None
            return {"indexes": [{"keywords": [item["term"]]} for item in payload]}
        module.worker.ask = ask
        module.open(sid)
        assert module.tools.wait_idle() and module.tools.wait_idle()
        assert len(requests) == 3 and len(requests[1]) == 20
        assert len(store.snapshot().indexes) == 20
        assert module.lines(store.snapshot(), SEARCH_CLASSES) == ["terms (21): zircon15"]
        module.refresh(sid)
        assert len(requests) == 3
    finally:
        app.stop()
    app, module, sid = fixture(root)
    try:
        def finish(config, prompt, text):
            requests.append(json.loads(text))
            return {"indexes": [{"aliases": ["nightfall"]}]}
        module.worker.ask = finish
        module.backfill(sid)
        assert len(requests[-1]) == 1 and requests[-1][0]["term"] == "zircon0"
        assert len(module.store.snapshot().indexes) == 21
        module.store.register(sid, ExperienceMemory("restricted", "coder only"))
        module.recall["rewrite_enabled"] = True
        def rewrite(config, prompt, text):
            requests.append(json.loads(text))
            return {"queries": ["zircon0", "nightfall", "zircon0"]}
        module.worker.ask = rewrite
        snapshot = module.store.snapshot()
        lookup = module.matches
        hits = lookup(sid, "the other one again", snapshot, ("terms",), child=True,
                      recent=("main only",), prior=("secret",))
        assert hits[0].term == "zircon0" and len(set(hits)) == len(hits)
        assert set(requests[-1]) == {"query", "subjects"}
        assert "restricted" not in str(requests[-1])
        key = identifier(hits[0])
        lookup(sid, "what about it", snapshot, SEARCH_CLASSES, prior=(key, "foreign"),
               recent=("previous", "password=abcdefg"))
        assert requests[-1]["prior_ids"] == [key] and requests[-1]["recent"] == ["previous"]
        count = len(requests)
        assert hits[0] in lookup(sid, "use zircon0 again", snapshot, SEARCH_CLASSES)
        assert len(requests) == count
        for word in ("summer", "winter"):
            item = TermMemory(word, "season")
            module.store.register(sid, item)
            module.store.index_batch(sid, [(item, {"aliases": ["festival"]})])
        ambiguous = lookup(sid, "festival", module.store.snapshot(), SEARCH_CLASSES, recent=("previous",))
        assert len(requests) == count + 1 and hits[0] in ambiguous
        module.worker.ask = lambda *_: None
        assert hits[0] in lookup(sid, "that export again", snapshot, SEARCH_CLASSES)
    finally:
        app.stop()


def concurrent_children(root):
    app, module, sid = fixture(root)
    gate, entered = Event(), Event()
    try:
        attached = {}
        module.host = replace(module.host, attach=lambda sid, rid, topic, key, refs: attached.update({rid: refs}))
        def file(*args):
            entered.set()
            gate.wait(5)
            return {"action": "add", "item": {"situation": "quartz", "lesson": "use port 99"}}
        module.worker.ask = file
        module.child["filing_wait_ms"] = 3000
        module.report(sid, "first", "experience | quartz | use port 99")
        assert entered.wait(2)
        with ThreadPoolExecutor(3) as pool:
            started = [Event(), Event()]
            def prepare(n):
                def check():
                    started[n].set()
                    return False
                module.prepare(sid, str(n), "coder", "quartz", check)
            waiting = [pool.submit(prepare, n) for n in range(2)]
            assert all(event.wait(2) for event in started)
            pool.submit(module.prepare, sid, "reader", "explorer", "quartz", lambda: False).result(1)
            assert all(not f.done() for f in waiting)
            gate.set()
            for f in waiting:
                f.result(3)
        frozen = module.children["0"]
        assert "port 99" in str(frozen) and frozen == module.children["1"]
        assert attached["0"] == attached["1"] and "reader" not in attached
        for n in range(55):
            module.store.register(sid, ExperienceMemory(f"task{n}", "unrelated"))
        assert all(i.situation != "quartz" for i in module.store.list_items("experience"))
        module.prepare(sid, "next", "coder", "quartz", lambda: False)
        assert module.children["0"] == frozen and "port 99" not in str(module.children["next"])
        module.worker.ask = lambda *_: None
        module.report(sid, "failure", "experience | quartz | ignored")
        assert module.tools.wait_idle() and not module.pending
    finally:
        gate.set()
        app.stop()


def applied_once(root, name):
    gateway = RecordingGateway()
    app = _app(root, gateway)
    session = app.session_service.create_session(title="Applied", session_config={"engine": name})
    sid = session.session_id
    engine = app.main_agent_runtime_factory(session)
    try:
        module = app.module_manager._loaded["memory"].instance
        assert module.store.claim(sid)
        item = TermMemory("zircon", "nightly export")
        module.store.register(sid, item)
        ident = identifier(item)
        args = dict(session_id=sid, runtime_id=session.main_runtime_id)
        inbox = []
        original = gateway.complete_context
        def accept(context):
            if not gateway.contexts:
                inbox.append(RuntimeInstruction("queued", build_package(
                    AgentRuntimeModule.PortDataType.SESSION_INPUT,
                    content="explain zircon", info_id="follow")))
            return original(context)
        gateway.complete_context = accept
        def drain():
            return (inbox.pop(),) if inbox else ()
        with patch.object(module, "matches", wraps=module.matches) as matches:
            engine.run_message(**args, turn_signature="start", user_message="hello",
                               input_info_id="initial", instruction_source=drain)
            assert matches.call_count == 2 and len(gateway.contexts) == 2
            snap = gateway.contexts[-1]
            assert str(snap.messages).count(ident) == 1
            messages, tools, prompt = projected_gateway_inputs(snap)
            for adapter in (OpenAIChatCompletionModelGateway, AnthropicModelGateway):
                provider = adapter(InMemorySecretStore())
                try:
                    payload = provider.build_request_payload(messages, tools, prompt)
                    assert json.dumps(payload["messages"]).count(ident) == 1
                    assert ident not in payload.get("system", "")
                finally:
                    provider.stop()
            engine.run_message(**args, turn_signature="retry", user_message="hello",
                               input_info_id="initial")
            engine.run_message(**args, turn_signature="drain", instruction_source=drain)
            assert matches.call_count == 2
            engine.run_message(**args, turn_signature="more", user_message="finish")
            result = engine.compact_now(**args, signature="compact")
            assert result is not None and matches.call_count == 3
            stored = app.session_service.get_session(sid)
            assert all(ident not in m.content for m in stored.agents[session.main_runtime_id].messages)
            replay = ReplayProducer.from_session(stored, "notes")
            assert all(ident not in row.get("content", "") for row in replay["actions"])
            mock = MockAgent(replay)
            replay_app = _app(root / "replay", mock)
            try:
                assert replay_app.module_manager.apply_memory_input is None
            finally:
                replay_app.stop()
    finally:
        engine.stop()
        app.stop()


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        root = Path(directory)
        with patch.dict(os.environ, LOCALAPPDATA=directory, XDG_STATE_HOME=directory):
            scope_and_evidence(root / "scope")
            maintenance(root / "indexes")
            concurrent_children(root / "children")
            for name in ("normal_engine", "topic_context_engine"):
                applied_once(root / name, name)
    print("Memory lifecycle checks passed")
