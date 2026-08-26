"""Public contracts and management helpers for optional AIIX feature modules."""

from aiix.modules.contracts import (
    ContextProvider,
    FeatureModule,
    ModuleContextRequest,
    ModuleHostContext,
    ModuleRegistrar,
    ModuleRuntimeCreateContext,
    ModuleTaskFlowNode,
    ModuleTaskFlowSnapshot,
    TaskFlowSource,
    ToolAudience,
)
from aiix.modules.manager import ModuleError, ModuleManager

__all__ = [
    "ContextProvider",
    "FeatureModule",
    "ModuleContextRequest",
    "ModuleError",
    "ModuleHostContext",
    "ModuleManager",
    "ModuleRegistrar",
    "ModuleRuntimeCreateContext",
    "ModuleTaskFlowNode",
    "ModuleTaskFlowSnapshot",
    "TaskFlowSource",
    "ToolAudience",
]
