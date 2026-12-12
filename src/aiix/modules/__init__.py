"""Public contracts and management helpers for optional AIIX feature modules."""

from aiix.modules.contracts import (
    AreaAgentContext,
    ContextProvider,
    FeatureModule,
    MemoryHooks,
    MemoryHost,
    ModuleContextRequest,
    ModuleHostContext,
    ModuleRegistrar,
    ModuleRuntimeCreateContext,
    ModuleTaskFlowNode,
    ModuleTaskFlowSnapshot,
    ShellGuardContext,
    TaskFlowSource,
    ToolAudience,
    ToolConfirmationRequest,
)
from aiix.modules.manager import ModuleError, ModuleManager

__all__ = [
    "AreaAgentContext",
    "ContextProvider",
    "FeatureModule",
    "MemoryHooks",
    "MemoryHost",
    "ModuleContextRequest",
    "ModuleError",
    "ModuleHostContext",
    "ModuleManager",
    "ModuleRegistrar",
    "ModuleRuntimeCreateContext",
    "ModuleTaskFlowNode",
    "ModuleTaskFlowSnapshot",
    "ShellGuardContext",
    "TaskFlowSource",
    "ToolAudience",
    "ToolConfirmationRequest",
]
