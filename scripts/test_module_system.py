"""Exercise official/external modules, contributions, and module runtime routing."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from pathlib import Path

from aiix.bootstrap import build_application, build_orchestrator
from aiix.domain.inference import (
    CanonicalMessage,
    InformationMetadata,
    InferenceOrigin,
    InferenceTarget,
)
from aiix.modules.contracts import ModuleContextRequest
from aiix.modules.installer import ModuleInstaller
from aiix.orchestration.ports import PORT_ACCEPTED, build_package
from aiix.runtime.agentic_context_engineering import AgenticContextEngineer
from aiix.runtime.tool_gateway import DisabledToolGateway
from aiix.runtime.tool_registry import ToolExecutionContext
from aiix_interface import EventBus, GatewayClient, InterfaceConfig


EXTERNAL_MODULE = '''from enum import Enum
import json
from pathlib import Path

from aiix.domain.inference import InstructionBlock
from aiix.modules import ToolAudience
from aiix.orchestration.ports import read_package
from aiix.runtime.tool_registry import ToolDefinition, ToolResult

Path(__file__).with_name("imported.marker").write_text("imported", encoding="utf-8")


class DemoRuntime:
    class PortDataType(str, Enum):
        WORK = "demo.work"

    def __init__(self, data_dir):
        self.data_dir = data_dir

    def run(self, context, payload):
        _data_type, data = read_package(payload)
        result = {
            "runtime_id": context.runtime_id,
            "conduit_runtime_id": context.conduit.runtime_id,
            "value": data.get("value"),
        }
        self.data_dir.joinpath("runtime-result.json").write_text(
            json.dumps(result), encoding="utf-8"
        )
        return result

    def cancel(self, context, reason):
        context.cancellation.cancel()


class DemoModule:
    def __init__(self, host):
        self.host = host

    def register(self, registrar):
        def echo(arguments, context):
            return ToolResult(
                tool_name="demo_echo",
                success=True,
                output={"text": arguments.get("text", "")},
            )

        registrar.add_tool(
            ToolDefinition(
                name="demo_echo",
                description="Echo module input.",
                input_schema={
                    "type": "object",
                    "properties": {"text": {"type": "string"}},
                    "required": ["text"],
                },
            ),
            echo,
            audiences={ToolAudience.MAIN_AGENT, ToolAudience.DIRECT},
        )

        registrar.add_context_provider(
            lambda request: (
                InstructionBlock(
                    kind="module_instruction",
                    source="module:demo",
                    content=f"demo setting={self.host.settings.get('label', 'missing')}",
                ),
            )
        )

        def created(runtime):
            self.host.data_dir.joinpath("created.txt").write_text(
                runtime.runtime_id, encoding="utf-8"
            )

        def completed(runtime, instruction, result):
            self.host.data_dir.joinpath("callback.json").write_text(
                json.dumps({
                    "runtime_id": runtime.runtime_id,
                    "signature": instruction.signature,
                    "result": result,
                }),
                encoding="utf-8",
            )

        registrar.add_runtime(
            "worker",
            lambda create_context: DemoRuntime(create_context.data_dir),
            on_created=created,
            on_result=completed,
        )


def create_module(host):
    return DemoModule(host)
'''


OFFICIAL_MODULE = '''from aiix.domain.inference import InstructionBlock


class OfficialModule:
    def register(self, registrar):
        registrar.add_context_provider(
            lambda request: (
                InstructionBlock(
                    kind="module_instruction",
                    source="module:official_demo",
                    content="official module active",
                ),
            )
        )


def create_module(host):
    return OfficialModule()
'''


def _context_request() -> ModuleContextRequest:
    return ModuleContextRequest(
        origin=InferenceOrigin(
            session_id="session_demo",
            runtime_id="runtime_demo",
            agent_area="general",
            workspace=".",
        ),
        target=InferenceTarget(
            model="mock",
            adapter_type="mock",
            credential_name="mock",
        ),
        messages=(
            CanonicalMessage(
                sys=InformationMetadata(info_id="info_demo"),
                role="user",
                content="hello",
                origin="user",
            ),
        ),
        session_config={},
    )


def _wait_for(path: Path) -> None:
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if path.exists():
            return
        time.sleep(0.02)
    raise AssertionError(f"Timed out waiting for {path}")


def main() -> int:
    old_backend = os.environ.get("AIIX_MODEL_BACKEND")
    os.environ["AIIX_MODEL_BACKEND"] = "mock"
    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            workspace = root / "workspace"
            source = root / "external-source"
            source.mkdir()
            source.joinpath("aiix-module.toml").write_text(
                '''[module]
id = "demo"
version = "1.0.0"
module-api = "1"
requires-aiix = ">=0.1,<1"
entrypoint = "module.py:create_module"
''',
                encoding="utf-8",
            )
            source.joinpath("module.py").write_text(EXTERNAL_MODULE, encoding="utf-8")

            installer = ModuleInstaller(workspace)
            packaged_source = root / "packaged-source"
            packaged_source.mkdir()
            packaged_source.joinpath("pyproject.toml").write_text(
                '''[project]
name = "aiix-packaged-demo"
version = "2.0.0"

[project.entry-points."aiix.modules"]
packaged_demo = "packaged_demo:create_module"

[tool.aiix.module]
id = "packaged_demo"
module-api = "1"
requires-aiix = ">=0.1,<1"
''',
                encoding="utf-8",
            )
            packaged = installer.inspect_source(packaged_source)
            assert packaged.packaging == "python"
            assert packaged.entrypoint == "packaged_demo:create_module"
            assert packaged.version == "2.0.0"

            record = installer.install(source)
            assert record["id"] == "demo"
            installed_bundle = workspace / "modules" / "demo" / "bundle"
            assert not installed_bundle.joinpath("imported.marker").exists()

            # Discovery and a disabled composition must not execute external code.
            disabled = build_application(
                data_root=workspace,
                tool_gateway=DisabledToolGateway(),
                modules_config={},
            )
            try:
                assert disabled.module_manager.enabled_ids == ()
                assert not installed_bundle.joinpath("imported.marker").exists()
            finally:
                disabled.stop()

            installer.enable("demo")
            config_payload = json.loads(
                workspace.joinpath("config.json").read_text(encoding="utf-8")
            )
            config_payload["core"]["modules"]["demo"]["settings"] = {
                "label": "configured"
            }
            workspace.joinpath("config.json").write_text(
                json.dumps(config_payload, indent=2) + "\n", encoding="utf-8"
            )

            config = InterfaceConfig.load(workspace=workspace)
            bus = EventBus()
            orchestrator, _ = build_orchestrator(bus=bus)
            thread = threading.Thread(target=orchestrator.run_forever, daemon=True)
            thread.start()
            client = GatewayClient(config, bus, core_tool_service=orchestrator)
            client.attach()
            client.init_workspace()
            context = orchestrator.context
            assert context is not None
            assert context.module_manager.enabled_ids == ("demo",)
            assert installed_bundle.joinpath("imported.marker").exists()

            definitions = {
                definition.name: definition
                for definition in context.exec_tool_registry.list_definitions()
            }
            assert "demo_echo" in definitions
            assert definitions["demo_echo"].direct_callable is True
            echoed = context.exec_tool_registry.call(
                "demo_echo",
                {"text": "works"},
                ToolExecutionContext(signature="sig_demo_echo"),
            )
            assert echoed.output == {"text": "works"}

            blocks = context.module_manager.contribute_context(_context_request())
            assert [block.content for block in blocks] == ["demo setting=configured"]
            request = _context_request()
            canonical = AgenticContextEngineer(
                module_manager=context.module_manager
            ).prepare_context(
                origin=request.origin,
                target=request.target,
                messages=list(request.messages),
                tools=[],
                session_config={"agent_area": "general"},
            )
            assert canonical.instructions[-1].content == "demo setting=configured"
            assert "demo" in context.module_manager.loaded_module_ids()
            assert "demo" not in context.module_manager.module_errors()

            tool_runtime = context.runtime_registry.get(orchestrator.tool_runtime_id or "")
            assert tool_runtime is not None and tool_runtime.conduit is not None
            runtime_id = tool_runtime.conduit.create_runtime("module.demo.worker")
            assert runtime_id
            module_runtime = context.runtime_registry.get(runtime_id)
            assert module_runtime is not None
            work_type = type(module_runtime.module).PortDataType.WORK
            outcome = tool_runtime.conduit.get_port(runtime_id).send(
                build_package(work_type, signature="sig_demo_work", value=7)
            )
            assert outcome == PORT_ACCEPTED
            result_path = workspace / "module_data" / "demo" / "runtime-result.json"
            callback_path = workspace / "module_data" / "demo" / "callback.json"
            _wait_for(result_path)
            _wait_for(callback_path)
            runtime_result = json.loads(result_path.read_text(encoding="utf-8"))
            callback = json.loads(callback_path.read_text(encoding="utf-8"))
            assert runtime_result == {
                "runtime_id": runtime_id,
                "conduit_runtime_id": runtime_id,
                "value": 7,
            }
            assert callback["runtime_id"] == runtime_id
            assert callback["signature"] == "sig_demo_work"

            bus.close_input()
            thread.join(timeout=3)

            # Official modules use only the folder convention, with no metadata file.
            official_root = root / "official"
            official_dir = official_root / "official_demo"
            official_dir.mkdir(parents=True)
            official_dir.joinpath("module.py").write_text(
                OFFICIAL_MODULE, encoding="utf-8"
            )
            official_app = build_application(
                data_root=root / "official-workspace",
                tool_gateway=DisabledToolGateway(),
                modules_config={
                    "official_demo": {"enabled": True, "settings": {}}
                },
                official_modules_root=official_root,
            )
            try:
                assert not official_dir.joinpath("aiix-module.toml").exists()
                catalog = official_app.module_manager.catalog()
                assert catalog[0]["source"] == "official"
                assert official_app.module_manager.contribute_context(
                    _context_request()
                )[0].content == "official module active"
            finally:
                official_app.stop()

            installer.disable("demo")
            uninstalled = installer.uninstall("demo", purge_data=True)
            assert uninstalled["uninstalled"] is True
            assert uninstalled["data_removed"] is True
            assert not workspace.joinpath("modules", "demo").exists()
            assert not workspace.joinpath("module_data", "demo").exists()

        print("module discovery, contributions, runtime, and installer: ok")
    finally:
        if old_backend is None:
            os.environ.pop("AIIX_MODEL_BACKEND", None)
        else:
            os.environ["AIIX_MODEL_BACKEND"] = old_backend
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
