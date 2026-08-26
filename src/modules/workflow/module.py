"""Official durable workflow-roadmap module for AIIX."""

from __future__ import annotations

from aiix.modules import ModuleHostContext

from .context import contribute_workflow_context
from .runtime import WorkflowDriverRuntime
from .store import WorkflowStore
from .tools import WorkflowTools


class WorkflowModule:
    """Declare workflow tools, context, persistence health, and driver runtime."""

    def __init__(self, host: ModuleHostContext) -> None:
        self.host = host
        self.store = WorkflowStore(host.data_dir, host.settings)

    def register(self, registrar) -> None:
        def retire_idle_driver(runtime, _instruction, result) -> None:
            if isinstance(result, dict) and result.get("action") != "dispatched":
                runtime.request_cancel("workflow driver reached a durable boundary")

        driver_kind = registrar.add_runtime(
            "driver",
            lambda _create_context: WorkflowDriverRuntime(self.store),
            persistent=True,
            max_operations=1,
            on_result=retire_idle_driver,
        )
        WorkflowTools(self.store, driver_kind).register(registrar)
        registrar.add_context_provider(
            lambda request: contribute_workflow_context(self.store, request),
            priority=50,
        )
        registrar.add_task_flow_source(self.store)
        registrar.add_unit(self.store)


def create_module(host: ModuleHostContext) -> WorkflowModule:
    """Create the official workflow module for one AIIX workspace."""

    return WorkflowModule(host)
