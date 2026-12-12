"""Restart each engine with the default, disabled and replacement memory configurations."""

import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from aiix.bootstrap import build_application
from aiix.modules import ModuleError
from aiix.orchestration.workspace import Workspace, load_core_config
from aiix.runtime.tool_gateway import DisabledToolGateway
from aiix.runtime.mock_gateway import MockModelGateway
from aiix.runtime.model_gateway import ModelResponse


class ScriptedGateway(MockModelGateway):
    def __init__(self):
        super().__init__()
        self.contexts = []

    def complete_context(self, context):
        self.contexts.append(context)
        return ModelResponse(content="done")

SOURCE = """
from aiix.modules import MemoryHooks
from aiix.domain.context_graph import PromptPart

class Example:
    def register(self, registrar):
        registrar.add_memory_module(self.activate, viewer=lambda root, path: {"classes": []})

    def activate(self, host):
        return MemoryHooks(context=lambda request, focus: (
            PromptPart("memory", "example", "Context from example", "custom"),
        ))

def create_module(context):
    return Example()
"""


def build(root, gateway, **kw):
    return build_application(data_root=root, model_gateway=gateway,
                             tool_gateway=DisabledToolGateway(), **kw)


def verify(root, official, engine):
    from test_topic_attachments import _run
    gateway = ScriptedGateway()
    config = {"example": {"enabled": True}}
    replacement = dict(modules_config=config, official_modules_root=official)
    for index, options in enumerate(({}, {"modules_config": {}}, replacement, {})):
        app = build(root, gateway, **options)
        try:
            manager = app.module_manager
            if index == 0:
                session = app.session_service.create_session(title="Terms", session_config={"engine": engine})
                sid = session.session_id
                from modules.memory.records import TermMemory
                store = manager._loaded["memory"].instance.store
                assert store.claim(sid)
                store.register(sid, TermMemory("Zircon", "nightly export"))
                try:
                    manager._loaded["memory"].instance.host.transcript(sid)
                except PermissionError:
                    pass
                else:
                    raise AssertionError("unapproved read was possible")
            _run(app, sid, "Explain Zircon", "sig_test_" + str(index))
            context = gateway.contexts[-1]
            output = context.project().system_prompt
            names = {t.name for t in context.tools}
            for tool in context.tools:
                if tool.name == "topic_close":
                    assert ("candidate_memories" in tool.input_schema["properties"]) == (index in (0, 3))
            assert ("memory_search" in names) == (index in (0, 3))
            assert ("Context from example" in output) == (index == 2)
            assert ("nightly export" in str(context.messages)) == (index in (0, 3))
            assert not manager._errors, manager._errors
            if index in (1, 2):
                assert not (root / "memory.json.lock").exists()
                assert saved == (root / "memory.json").read_bytes()
        finally:
            app.stop()
        saved = (root / "memory.json").read_bytes()


def verify_delegation(root, engine, replacement):
    """An installed context-only module and memory-off both support real child routing."""
    from aiix.modules.installer import ModuleInstaller
    from aiix_interface import InterfaceConfig
    from inproc_harness import InProcApp

    workspace = root / "workspace"
    workspace.mkdir(parents=True)
    config = {"core": {"agent": {"engine": engine}, "modules": {"memory": {"enabled": False}}}}
    (workspace / "config.json").write_text(json.dumps(config), encoding="utf-8")
    if replacement:
        source = root / "example"
        source.mkdir()
        (source / "module.py").write_text(SOURCE, encoding="utf-8")
        (source / "aiix-module.toml").write_text(
            '[module]\nid="example"\nversion="1.0.0"\nmodule-api="1"\n'
            'requires-aiix=">=1,<2"\nentrypoint="module.py:create_module"\n',
            encoding="utf-8",
        )
        installer = ModuleInstaller(workspace)
        installer.install(source)
        installer.enable("example")

    class Observe(MockModelGateway):
        def complete_context(self, context):
            seen.append(context)
            return super().complete_context(context)

    seen = []
    app = InProcApp(InterfaceConfig.default(workspace=workspace), model_gateway=Observe())
    try:
        sid = app.start()
        app.client.send_message("run subagent demo")
        assert app.client.drain(timeout=15)
        assert any(c.origin.parent_runtime_id for c in seen)
        assert all(("Context from example" in c.project().system_prompt) == replacement for c in seen)
        assert not any("LESSONS:" in c.project().system_prompt for c in seen)
        assert not app.context.module_manager._errors
        assert not (workspace / "memory.json").exists()
        assert not (workspace / "memory.json.lock").exists()
        session = app.context.session_service.get_session(sid)
        assert app.context.session_service.session_agent_engine(session) == engine
    finally:
        app.stop()


def main():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        official = root / "official"
        for name in ("example", "other", "future"):
            folder = official / name
            folder.mkdir(parents=True)
            code = SOURCE if name != "future" else SOURCE.replace("viewer=", "version=99, viewer=")
            (folder / "module.py").write_text(code, encoding="utf-8")
            (folder / "__init__.py").touch()
        from aiix.modules.installer import ModuleInstaller
        catalog = {item["id"]: item for item in ModuleInstaller(root).list()}
        assert catalog["memory"]["enabled"]
        with patch.dict(os.environ, AIIX_DISABLE_MODULES="1"):
            app = build(root / "off", ScriptedGateway())
            assert app.module_manager.memory is None
            app.stop()
        for engine in ("normal_engine", "topic_context_engine"):
            for enabled in (False, True):
                verify_delegation(root / f"{engine}-{enabled}", engine, enabled)
        assert "modules.memory.records" not in sys.modules
        for ids in (("future",), ("example", "other"), ("example",), ()):
            try:
                build(root / "error", ScriptedGateway(), official_modules_root=official,
                      modules_config={i: {"enabled": True} for i in ids},
                      memory_path=root / "unused.json" if len(ids) < 2 else None)
            except (ModuleError, ValueError):
                pass
            else:
                raise AssertionError(ids)
        assert not (root / "unused.json").exists()
        (root / "config.json").write_text(json.dumps({"core": {
            "memory": {"terms": {"capacity": 7, "enabled": False}},
            "engine": {"topic_context_engine": {"topic_memory_max_items": 5}},
            "modules": {"memory": {"enabled": False}},
        }}), encoding="utf-8")
        installer = ModuleInstaller(root)
        installer.disable("memory")
        assert "memory" not in json.loads((root / "config.json").read_text(encoding="utf-8"))["core"]
        config = load_core_config(Workspace(root))
        assert "memory" not in config
        memory = config["modules"]["memory"]
        assert memory["settings"]["topic_memory_max_items"] == 5
        assert "topic_memory_max_items" not in config["engine"]["topic_context_engine"]
        assert not memory["enabled"] and memory["settings"]["terms"] == {"capacity": 7, "enabled": False}
        for engine in ("normal_engine", "topic_context_engine"):
            verify(root / engine, official, engine)
    print("memory selection and session continuity checks passed")


if __name__ == "__main__":
    main()
