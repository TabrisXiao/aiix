# AIIX module developer guide

AIIX modules add optional agent behavior through explicit contributions. A module
can add tools, canonical context, lifecycle services, and custom runtime
implementations. AIIX retains ownership of routing, runtime creation, admission,
persistence, cancellation, and shutdown.

This guide covers official modules shipped in the repository and external modules
installed into a user's AIIX workspace.

## Memory modules

At startup AIIX selects zero or one memory contribution from enabled modules.
The default `core.modules.memory.enabled` is true. For a replacement named
`notes`, set the following in the workspace configuration and restart.

```json
{"core":{"modules":{"memory":{"enabled":false},"notes":{"enabled":true}}}}
```

Set both switches to false for no memory. `AIIX_DISABLE_MODULES=1` disables
all modules. Multiple enabled memory contributions fail before activation.
The following minimal context-only replacement uses version 1.

```python
from aiix.modules import MemoryHooks
from aiix.domain.context_graph import PromptPart


class Notes:
    def register(self, registrar):
        registrar.add_memory_module(self.activate, version=1)

    def activate(self, host):
        def context(request, focus):
            if request.origin.parent_runtime_id:
                return ()
            return (PromptPart("memory", "notes:context", "Project notes available.", "custom"),)

        return MemoryHooks(context=context, guide="Notes supplies project context.")


def create_module(context):
    return Notes()
```

Use the public `MemoryHost` and `MemoryHooks` contracts. Activation runs after
selection. The module's normal start and stop methods own its resources.
Session hooks handle open, end snapshots, close and shutdown. Context callbacks
must be read-only. `input_applied` can return a historical note for one
message. A module can instead return a JSON object and supply
`project_note(data, seen)` to filter it for the current scope. The set is
shared only within one projection, for suppressing repeated items. Projection
must never trigger retrieval. `child_start` receives task, cancellation and separate context and
report permissions. Use `section`, `child_report` and `child_end` for optional
report extensions and cleanup. Use `topic_focus` for topic switches and
`fold_prompt` for optional summarizer instructions. Declare optional
`topic_close` properties in `fold_schema`. Core passes only declared fields to
`parse_fold`. Return a JSON object to save it atomically with the fold, or
an empty object to skip it. The post-commit `topic_fold` callback receives
`attachment_key`. Use `host.read_attachment(session_id, topic_id, key)` to
read a copy and `host.attach` to record an outcome. Core scopes both to the
selected owner and preserves inactive attachments.

A tool registry is optional. Memory tools use the logical main-only `memory`
permission and the addressed `module.<id>.memory` runtime. Use module-prefixed
names or the reserved `memory_register`, `memory_search` and `recall_context`.
Declare `transcript_target(name, arguments)` for any earlier-session read.
Core checks approval and bounds `host.transcript` to the approved target during
execution. Declare a read-only `viewer` callback and `accepts_path=True` only
if supported. Supply `guide` for the active module's in-app help.

An agent area has a single audience. Use `exclude_tools` for per-area restrictions
and a tool definition's `guidance` for a registered prompt fragment. ACE includes
each selected fragment once. Module child areas keep their normal context and
shared report contract. They opt into memory context and report extensions
independently through `allow_memory_context` and `allow_memory_reports`.
Core enforces inspection command restrictions on reviewers and explorers.
See [default memory](memory.md) for the official implementation.

## What modules can extend

A module may contribute:

- model-visible or directly callable tools;
- provider-neutral `PromptPart` values added to the prompt node's custom context;
- lifecycle and health units;
- custom runtime implementations wrapped in real AIIX `RuntimeObject` instances;
- agent working areas, with their own prompt, tool groups, and (for subagent areas)
  an agent workspace, end hook, and shell guards.

A module does not receive the orchestrator, runtime registry, session repositories,
frontend endpoints, or provider-specific model requests. Runtime communication uses
typed `PortPackage` values and the runtime's bound `RuntimeConduit`. Module tools use
the existing shared shell execution runtime.

Modules are trusted in-process Python code. The module API is an architectural and
maintenance boundary, not a security sandbox.

## Five-minute official module

Create `src/modules/hello/module.py`:

```python
from aiix.domain.context_graph import PromptPart


class HelloModule:
    def __init__(self, host):
        self.host = host

    def register(self, registrar):
        registrar.add_context_provider(
            lambda request: (
                PromptPart(
                    kind="module_instruction",
                    source="module:hello",
                    content=str(
                        self.host.settings.get(
                            "instruction",
                            "Answer with short, direct explanations.",
                        )
                    ),
                ),
            )
        )


def create_module(host):
    return HelloModule(host)
```

Enable it in `<AIIX_HOME>/config.json`:

```json
{
  "core": {
    "modules": {
      "hello": {
        "enabled": true,
        "settings": {
          "instruction": "Answer with short, direct explanations."
        }
      }
    }
  }
}
```

Restart AIIX. Official modules use the folder name as their ID, use the fixed
`module.py:create_module` entry point, and need no manifest or install record.

## Locations and activation

```text
AIIX repository/
  src/modules/<official_module_id>/
    module.py
    resources/

<AIIX_HOME>/
  modules/<external_module_id>/
    install-record.json
    bundle/ or site-packages/
  module_data/<module_id>/
```

Installed modules are disabled by default. Activation is workspace-scoped and takes
effect on the next AIIX start. Disabled modules are not imported.

An explicitly enabled module that is missing, incompatible, or fails registration
causes workspace initialization to fail. Set `AIIX_DISABLE_MODULES=1` to start in
module-safe mode while repairing configuration.

Code and persistent data are deliberately separate. Store durable module state only
under the supplied `host.data_dir`. External code can be upgraded or uninstalled
without deleting that data unless the user requests `--purge-data`.

## Module entry point

Every entry point is a callable named by `file-or-package:symbol`. It receives one
immutable `ModuleHostContext` and returns an object implementing `register()`:

```python
class MyModule:
    def __init__(self, host):
        self.host = host

    def register(self, registrar):
        ...


def create_module(host):
    return MyModule(host)
```

`ModuleHostContext` exposes:

| Field | Meaning |
| --- | --- |
| `module_id` | Normalized module ID |
| `source` | `official` or `external` |
| `workspace_root` | Active AIIX workspace root |
| `data_dir` | Persistent private directory for this module |
| `settings` | Copy of `core.modules.<id>.settings` |
| `shell_job_active` | Read-only `signature -> bool \| None`: whether a shell job is still queued or running (`None` when it cannot be told yet, before the shell job manager is bound at composition) |

The data directory exists before `create_module()` runs. Validate settings during
creation or registration so invalid configuration fails with a useful startup error.

## Registering tools

Tool names must start with `<module_id>_`. This prevents accidental collisions with
core tools and other modules.

```python
from aiix.modules import ToolAudience
from aiix.runtime.tool_registry import ToolDefinition, ToolResult


class MemoryModule:
    def register(self, registrar):
        registrar.add_tool(
            ToolDefinition(
                name="memory_search",
                description="Search module-owned memory.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "limit": {"type": "integer"},
                    },
                    "required": ["query"],
                },
                argument_defaults={"limit": 5},
                concurrency_class="parallel",
            ),
            self.search,
            audiences={ToolAudience.MAIN_AGENT, ToolAudience.DIRECT},
        )

    def search(self, arguments, context):
        matches = self.find(
            str(arguments["query"]),
            limit=int(arguments.get("limit", 5)),
        )
        return ToolResult(
            tool_name="memory_search",
            success=True,
            output={"matches": matches},
        )
```

Tool audiences control exposure:

| Audience | Effect |
| --- | --- |
| `ToolAudience.MAIN_AGENT` | Advertise the definition to main-session agents |
| `ToolAudience.SUBAGENT` | Advertise it to delegated agents |
| `ToolAudience.DIRECT` | Expose `/core.tool_call.<tool_name>` |

Every contributed tool is placed in the core execution registry because agent tool
execution is inverted through the shared shell execution runtime. Audiences do not
create an alternate execution route, and a module tool must keep the default
`runtime_kind="shell_execution"`.

### Tool groups

A working area advertises only the tool groups it lists. A module tool's
`tool_group` is either `local` (every area that lists `local` sees it, which is
every core area except `internet_researcher`) or one of the module's own groups:
`module.<module_id>` or `module.<module_id>.<name>`. Use a module group when only
your own area should see a tool:

```python
ToolDefinition(name="vault_get", ..., tool_group="module.vault")
```

The orchestrator re-checks the sender's persisted area before admitting any tool
whose group is not `local`, so a package forged by an agent of another area is
refused. Direct user calls (`/core.tool_call.<name>`) are the user's own request and
are not area-checked.

### Conditional confirmation

`requires_confirmation=True` on a module tool's definition always asks the user
first, through the normal tool confirmation flow. To decide per call, pass a hook:

```python
def confirm(request):  # ToolConfirmationRequest
    target = Path(str(request.arguments.get("destination", "")))
    inside = Path(request.session_workspace or "") in target.parents
    return None if inside else "export outside the session workspace"

registrar.add_tool(definition, handler, audiences=..., confirmation=confirm)
```

The hook returns `None` or `False` to run the call directly, `True` to ask with a
generic reason, or a string to ask with that reason. A hook that raises asks, and
records the error as module health. Calls the hook lets through are still decided by
the core policy (`ShellCommandPolicy`).

Handlers receive `ToolExecutionContext`. Useful fields include `signature`,
`session_id`, `workspace`, `cancellation`, `emit_stream`, `conduit`, `requests`, and
`source_runtime_id`. Always return `ToolResult`; never write directly to a frontend.

## Contributing an agent area

A module can declare its own working area. A subagent area appears in the
`start_subagent` schema, so the main agent can delegate to it like any core area:

```python
registrar.add_agent_area(
    "vault",                                   # the module ID, or "<module_id>_..."
    description="Store and retrieve the user's files.",
    prompt=area_prompt_text,                   # the area prompt's text
    audiences=("subagent",),
    tool_groups=("local", "module.vault"),
    max_iterations=16,
    summary_budget=4000,
    workspace=lambda ctx: self.host.data_dir / "desk" / ctx.runtime_id,
    on_end=lambda ctx, end_state: self.release_desk(ctx),
)
registrar.add_shell_guard("vault", self.guard)
```

Rules:

- The name is the module ID or starts with `<module_id>_`. It cannot shadow a core
  area or another module's area. Module areas follow the core areas in the catalog.
- `audiences` are `main` and/or `subagent`. A main-audience module area also joins
  triage.
- `tool_groups` may contain `local`, the module's own `module.<id>*` groups, and
  `memory` for a main-only area. `internet` is never grantable.
- The prompt is registered as `module:<module_id>/areas/<name>`.
- `workspace` and `on_end` are for subagent-only areas. `workspace` returns the new
  agent's own workspace instead of the session's. It must be a directory inside the
  module's data directory (AIIX checks this and creates it), and a failing provider
  fails the delegation. The agent's shell commands, `apply_patch`, and runtime
  environment facts then use it, and the child `AgentRecord` stores it as its sparse
  `workspace`. Tools that agent calls receive the session's own workspace as
  `ToolExecutionContext.session_workspace`.
- `on_end(ctx, end_state)` runs once the agent's runtime ended, with `end_state`
  `completed`, `failed`, `interrupted`, or `yielded`; a yield passes the handed-off
  job signatures in `ctx.handoff_job_signatures`. It is best effort: a failure is
  recorded as module health. It is not called for a subagent that a restart marked
  lost, so clean up such leftovers in your unit's `start()`.
- `add_shell_guard(area, guard)` vets every `shell_command` an agent of that area
  runs, before it runs. The guard receives a `ShellGuardContext` with the command,
  the resolved working directory, and both workspaces, and returns a refusal reason
  or `None`. A guard that raises refuses. Guards see the working directory, not
  every path a command names, so they stop mistakes rather than sandbox the shell.

## Contributing agent context

A context provider is a callable or an object implementing `contribute(request)`. It
receives a `ModuleContextRequest` containing canonical origin, target, messages, and
a copy of session configuration. It returns `PromptPart` values, which are filed as
the prompt node's `custom` section:

```python
from aiix.domain.context_graph import PromptPart


def contribute_memory(request):
    if request.origin.parent_runtime_id is not None:
        return ()
    return (
        PromptPart(
            kind="module_memory",
            source="module:memory",
            content="Relevant stored facts...",
        ),
    )


class MemoryModule:
    def register(self, registrar):
        registrar.add_context_provider(contribute_memory, priority=100)
```

Providers run in stable priority, module-ID, and registration order. They must not
mutate messages or depend on provider SDK request shapes. A provider failure fails
the inference and marks module health as an error.

## Contributing a task flow

A module with ordered work can register an object implementing
`subscribe_task_flow(listener)`. It must call the listener with complete
`ModuleTaskFlowSnapshot` values and return an idempotent unsubscribe callback:

```python
from aiix.modules import ModuleTaskFlowNode, ModuleTaskFlowSnapshot


class FlowSource:
    def subscribe_task_flow(self, listener):
        self.listener = listener
        return lambda: setattr(self, "listener", None)

    def publish(self, session_id):
        self.listener(
            ModuleTaskFlowSnapshot(
                session_id=session_id,
                flow_id="flow_build",
                name="build",
                status="running",
                revision=1,
                nodes=(
                    ModuleTaskFlowNode("inspect", "Inspect", "succeeded"),
                    ModuleTaskFlowNode("implement", "Implement", "running"),
                ),
            )
        )


class BuildModule:
    def __init__(self):
        self.flows = FlowSource()

    def register(self, registrar):
        registrar.add_task_flow_source(self.flows)
```

The source does not receive a frontend or orchestrator object. `ModuleManager`
validates snapshots and converts them to session-scoped
`signal.task_flow.updated` packages. Frontends therefore consume one generic task
sequence without importing module code.

## Lifecycle and health

The module object and objects passed to `registrar.add_unit()` may implement:

```python
def start(self): ...
def stop(self): ...
def last_error(self) -> str | None: ...
```

Registration happens once during workspace composition. `register()` should declare
capabilities and validate settings; it should not start background threads or perform
long-running work. Acquire resources in `start()` and release them in `stop()`.

`last_error()` returns the current failure detail, or `None` when healthy. The
orchestrator status summary lists each loaded module once, as `error` when the
manager recorded an error for it (a failed context contribution, runtime factory, or
task-flow snapshot) or when the module or any added unit reports one, and as `idle`
otherwise. Lifecycle startup is rolled back if a later unit fails to start.

## Registering a custom runtime

A runtime implementation owns a nested `PortDataType` enum and implements
`run(context, package)`. The following complete example registers a one-shot indexer
runtime and starts it from a module tool:

```python
import json
from enum import Enum

from aiix.modules import ToolAudience
from aiix.orchestration.ports import (
    PORT_ACCEPTED,
    build_package,
    read_package,
)
from aiix.runtime.tool_registry import ToolDefinition, ToolResult


class IndexRuntime:
    class PortDataType(str, Enum):
        BUILD = "memory.index.build"

    def __init__(self, data_dir):
        self.data_dir = data_dir

    def run(self, context, package):
        _data_type, data = read_package(package)
        paths = [str(path) for path in data.get("paths", [])]
        result = {"indexed": len(paths), "paths": paths}
        self.data_dir.joinpath("last-index.json").write_text(
            json.dumps(result),
            encoding="utf-8",
        )
        return result

    def cancel(self, context, reason):
        context.cancellation.cancel()


class MemoryModule:
    def __init__(self, host):
        self.host = host
        self.runtime_kind = ""
        self.last_runtime_id = None
        self.last_result = None

    def register(self, registrar):
        self.runtime_kind = registrar.add_runtime(
            "indexer",
            lambda create_context: IndexRuntime(create_context.data_dir),
            persistent=False,
            max_operations=1,
            on_created=self.runtime_created,
            on_result=self.runtime_completed,
        )
        registrar.add_tool(
            ToolDefinition(
                name="memory_reindex",
                description="Start a background memory index build.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "paths": {
                            "type": "array",
                            "items": {"type": "string"},
                        }
                    },
                    "required": ["paths"],
                },
            ),
            self.start_index,
            audiences={ToolAudience.MAIN_AGENT, ToolAudience.DIRECT},
        )

    def start_index(self, arguments, context):
        if context.conduit is None:
            return ToolResult(
                tool_name="memory_reindex",
                success=False,
                error="The runtime conduit is unavailable.",
            )
        runtime_id = context.conduit.create_runtime(self.runtime_kind)
        if runtime_id is None:
            return ToolResult(
                tool_name="memory_reindex",
                success=False,
                error="The index runtime could not be admitted.",
            )
        outcome = context.conduit.get_port(runtime_id).send(
            build_package(
                IndexRuntime.PortDataType.BUILD,
                signature=context.signature,
                session_id=context.session_id,
                parent_runtime_id=context.source_runtime_id,
                paths=arguments.get("paths", []),
            )
        )
        return ToolResult(
            tool_name="memory_reindex",
            success=outcome == PORT_ACCEPTED,
            output={"runtime_id": runtime_id, "admission": outcome},
        )

    def runtime_created(self, runtime):
        # This is the real, admitted AIIX RuntimeObject.
        self.last_runtime_id = runtime.runtime_id

    def runtime_completed(self, runtime, instruction, result):
        self.last_result = result


def create_module(host):
    return MemoryModule(host)
```

`add_runtime("indexer", ...)` returns the full kind
`module.memory.indexer`. The factory creates the domain runtime implementation, not
the wrapper. The orchestrator admits creation and `RuntimeRegistry` constructs the
real `RuntimeObject`. The callbacks receive that wrapper, while `run()` receives the
ordinary `RuntimeOperationContext`.

### Runtime context and rules

`RuntimeOperationContext` provides:

- `runtime_id` and operation `key`;
- cooperative `cancellation`;
- an operation-scoped `artifact_dir`;
- the runtime's transient `requests` controller;
- its identity-bound `conduit`;
- `drain_instructions()` for safe-checkpoint processing.

Additional rules:

- Module runtime kinds use `module.<module_id>.<local_kind>`.
- Runtime classes must expose a nested string-valued `PortDataType` enum.
- `persistent=False` creates a one-shot wrapper.
- `persistent=True` permits multiple operations during the current process; it does
  not make interrupted work restart-recoverable.
- `max_operations` sets wrapper concurrency. Scheduler limits still apply.
- Initial session-scoped work should include `session_id` and `parent_runtime_id` in
  package data. A runtime created by the process-wide tool runtime initially has no
  session; AIIX binds it before invoking `run()`.
- A port send reports mailbox admission, not completion. Completion must be a later
  typed package or signed response when another runtime is waiting for it.
- Module runtimes receive a bound conduit and can address agents or other runtimes
  through it. They should not construct ports or wrappers themselves.

Interrupted module runtimes are currently marked `lost` during startup. There is no
module-specific recovery or reattachment protocol yet.

## Official workflow module

The repository ships an optional official `workflow` module under
`src/modules/workflow/`. It provides a durable, revisioned dependency graph that
assigns exactly one node at a time to the session's main agent. Enable it and restart
AIIX:

```powershell
aiix-module enable workflow
```

New workspaces include the module and its settings in `config.json` with
`enabled: false`; enabling it changes that switch to `true`. Existing workspaces can
use the command above or add the equivalent configuration manually.

The equivalent workspace configuration is:

```json
{
  "core": {
    "modules": {
      "workflow": {
        "enabled": true,
        "settings": {
          "default_advance_mode": "automatic",
          "max_nodes": 100,
          "max_audit_events": 500
        }
      }
    }
  }
}
```

The module contributes these main-agent tools; all except
`workflow_complete_node` are also directly callable through
`/core.tool_call.<tool_name>`:

- `workflow_create`, `workflow_validate`, `workflow_get`, and `workflow_patch`;
- `workflow_start`, `workflow_pause`, `workflow_resume`, and `workflow_cancel`;
- `workflow_approve` and `workflow_retry_node`;
- main-agent-only `workflow_complete_node` for structured node outcomes and
  acceptance-criterion evidence.

Creation accepts a title, overall goal, terminal node ID, and an array of nodes. A
node carries `node_id`, `title`, `objective`, `acceptance_criteria`, `depends_on`,
`kind=task|verification|human_gate`, `rank`, and optional `instructions`. Node IDs
are stable lowercase identifiers. The graph must be acyclic, every dependency must
exist, and every node must be an ancestor of the terminal node.

`workflow_patch` uses optimistic concurrency: callers provide `base_revision` and
an atomic operation array. Supported operations are `add_node`, `update_node`,
`remove_node`, `set_dependencies`, `set_terminal`, and `update_workflow`. Only
pending nodes are editable. The driver pins a running attempt to its definition
revision, reloads the latest graph after completion, and then selects the next ready
node by `(rank, node_id)`.

The module's process-persistent `module.workflow.driver` runtime performs only
coordination. It sends a typed `AgentRuntimeModule.SESSION_INPUT` package for one
claimed node and waits for the agent to call `workflow_complete_node`; project tools
still execute through the ordinary shared shell execution runtime. The canonical
context provider repeats the overall goal, current node, acceptance criteria, and
the instruction not to start downstream work.

The store also contributes a task-flow source. Creation immediately publishes the
rank-ordered node sequence, and every durable node transition publishes a complete
replacement snapshot. The TUI displays it above the transcript and restores the
latest saved snapshot when the module starts.

Workflow files are private module data under:

```text
<AIIX_HOME>/module_data/workflow/sessions/<session-hash>/workflows/<workflow-id>.json
```

Writes are atomic and revisioned. On startup, the module changes an in-progress node
to `interrupted`, pauses its workflow, and clears the stale driver ID. Retry the
interrupted node and call `workflow_resume`; it is never replayed automatically.

Use `advance_mode=review_each_node` when the user needs a guaranteed inspection and
editing boundary after every completed node. The current direct-tool surface rejects
calls while the main agent is actively running, so user-originated direct patches
are reliable at these review boundaries rather than during an uninterrupted node.

The focused executable coverage is:

```powershell
python scripts/test_workflow_module.py
```

## Official xlibrary module

The optional official `xlibrary` module (`src/modules/xlibrary/`) keeps the user's
own documents in an agent-managed library inside the workspace, under
`module_data/xlibrary/` or the folder named by its `root` setting. Each workspace
loads exactly one library. Documents are versioned, keyed by a stable `doc_id`,
and placed at a logical path such as `/career/resumes/acme-2026`. Their `meta.json`
is the authority and `catalog.json` is a rebuildable index. A cross-process write
lease (`library.lock`) makes one process the writer.

Its tools are all in the `module.xlibrary` group: `xlibrary_search`,
`xlibrary_tree`, `xlibrary_get`, `xlibrary_read`, `xlibrary_checkout`,
`xlibrary_import`, `xlibrary_write`, `xlibrary_update`, `xlibrary_export`,
`xlibrary_remove`, `xlibrary_purge`, `xlibrary_verify`, and
`xlibrary_memory_note`. `xlibrary_export` outside the session workspace and every
`xlibrary_purge` ask the user first. The read tools and `xlibrary_verify` are also
direct user commands (`/core.tool_call.xlibrary_search ...`).

The user moves, backs up, or merges a whole library with the `aiix-xlibrary`
command, not an agent tool. `aiix-xlibrary export` writes a verified `.xlib`
archive (documents, their text, and library memory; never the lease, desks,
staging, or derived caches). `aiix-xlibrary import` loads one with `--mode
restore` (into an empty library, keeping identities) or `--mode merge` (skipping
duplicates and renaming collisions, optionally `--under` a prefix), and
`--dry-run` only validates and plans. The importer treats an archive as untrusted.
See `docs/xlibrary-design.md` §20.

Only the module's subagent-only `xlibrary` area, the *librarian*, lists the group.
Main agents get no library tools; a short context card gives them document counts
and the rule to delegate every library task to that area. Each librarian works on
its own *desk*, `module_data/xlibrary/desk/<runtime_id>/`, as its agent workspace,
with the local shell, job, `apply_patch`, and `yield_control` tools. A shell guard
refuses its commands that run inside the library outside its desk or that name the
library's internal files. The end hook removes the desk, or keeps it while jobs it
yielded to the parent still run (checked with `host.shell_job_active`). The
librarian's context block carries its desk and export locations, the library card,
and *library memory* (`memory.json` in the library root: conventions, preferences,
lessons), which only the librarian writes.

Plain-text formats are always searchable. PDF and Word text needs the optional
`aiix[xlibrary]` extra (`pypdf`, `python-docx`); OCR of images and scanned PDFs
needs its `pytesseract` and `Pillow` plus the separate tesseract program (`ocr`
settings). Without them those files are filed with no text, and each import result
says so (`text_extracted`, `text_note`). Extraction is bounded by
`extract_max_chars` and `extract_timeout_seconds`.

Search is lexical unless an embedding provider is configured. A provider is a
package that registers a factory in the `aiix.xlibrary.embedders` entry-point
group; `embedding.provider` names it and `embedding.options` is passed to the
factory, which returns an object with `model_id` and `embed(texts)`. Vectors are
cached in the library's `vectors.json`, computed at search time (at most
`embedding.max_per_search` per search), and fused with the lexical ranking.
Confidential documents are not embedded unless `embedding.include_confidential`.
The librarian reads a file's content only when the task and the user's words are not
enough, never runs a user or library file, and asks (through the main agent) what an
unknown file is instead of guessing. `xlibrary_export` with `path_prefix` writes one zip of the documents under it, with
a `manifest.json`. `/debug.xlibrary.show` opens a live, read-only view of the
library. Design and status: `docs/xlibrary-design.md`.

```powershell
python -m pip install -e ".[xlibrary]"
aiix-module enable xlibrary
python scripts/test_xlibrary_store.py
python scripts/test_xlibrary_search.py
python scripts/test_xlibrary_tools.py
python scripts/test_xlibrary_desk.py
python scripts/test_xlibrary_module.py
python scripts/test_xlibrary_extract.py
python scripts/test_xlibrary_semantic.py
python scripts/test_xlibrary_viewer.py
```

## External folder module

A lightweight folder module contains:

```text
memory-module/
  aiix-module.toml
  module.py
  resources/
```

`aiix-module.toml` contains non-executable discovery metadata:

```toml
[module]
id = "memory"
version = "1.0.0"
module-api = "1"
requires-aiix = ">=1,<2"
entrypoint = "module.py:create_module"
```

The installer copies the directory into a staged bundle, rejects symbolic links,
records file hashes, and atomically publishes it under the workspace modules root.

## External packaged module

A Python package can keep its AIIX metadata in `pyproject.toml`:

```toml
[build-system]
requires = ["setuptools>=77", "wheel"]
build-backend = "setuptools.build_meta"

[project]
name = "aiix-memory"
version = "1.0.0"
requires-python = ">=3.14"

[project.entry-points."aiix.modules"]
memory = "aiix_memory:create_module"

[tool.aiix.module]
id = "memory"
module-api = "1"
requires-aiix = ">=1,<2"
```

Package installation uses `pip --target` with a private `site-packages` directory
inside the module's installed folder. This provides a clean uninstall boundary, but
all enabled packages still execute in the same Python process and should avoid
dependency conflicts.

## Installation and configuration commands

```powershell
aiix-module install <source-directory>
aiix-module install <source-directory> --upgrade
aiix-module inspect <source-directory>
aiix-module list
aiix-module enable memory
aiix-module disable memory
aiix-module doctor
aiix-module uninstall memory
aiix-module uninstall memory --disable --purge-data
```

Pass `--workspace <path>` before the subcommand to manage a non-default workspace:

```powershell
aiix-module --workspace C:\work\my-aiix-home list
```

Official modules can be enabled and disabled but cannot be installed or uninstalled.
External modules cannot shadow official IDs. Enable, disable, upgrade, and uninstall
changes require an AIIX restart because Python modules and live runtime references
are not hot-unloaded.

## Naming and compatibility rules

- IDs start with a lowercase letter and contain lowercase letters, numbers, and
  underscores only.
- Official IDs come from folder names. External IDs come from metadata and match
  their installed folder.
- Tool names start with `<module_id>_`.
- Runtime local kinds follow the module-ID character rules.
- Duplicate tool and runtime names fail composition.
- External `module-api` is currently `1`.
- `requires-aiix` is a Python version specifier checked against the installed AIIX
  version.

## Testing a module

Keep module unit tests independent of a live provider. At minimum, test:

1. `create_module(host)` and `register(registrar)`;
2. tool names, schemas, audiences, defaults, and handler results;
3. deterministic context-provider output;
4. runtime receiver enums, cancellation, callbacks, and port admission;
5. empty, invalid, and boundary settings;
6. repeated lifecycle `start()` and `stop()` calls.

For integration tests, use a temporary workspace, set
`AIIX_MODEL_BACKEND=mock`, initialize the normal orchestrator, and send runtime work
through a bound conduit. The repository's executable reference is:

```powershell
python scripts/test_module_system.py
python scripts/test_module_areas.py
```

Before submitting an official module, run the focused tests for every surface it
contributes and the full regression pass documented in `AGENTS.md`.

## Troubleshooting

### AIIX reports `INIT_FAILED`

Run `aiix-module doctor` and inspect `core.modules` in the active workspace's
`config.json`. An enabled missing, incompatible, or registration-failing module
stops workspace initialization. Temporarily set `AIIX_DISABLE_MODULES=1`, start AIIX,
and disable or repair the module.

### `aiix-module` is not recognized

Refresh the installation after pulling module-system changes:

```powershell
python -m pip install -e .
```

The development equivalent is `python -m aiix.modules.cli`.

### A module is installed but inactive

Installation does not enable code. Run `aiix-module enable <module_id>` and restart
AIIX. Confirm the command and AIIX use the same workspace.

### A tool is missing from an agent

Check the required tool-name prefix and `ToolAudience`. `DIRECT` only affects the
`/core.tool_call.*` surface; it does not advertise a tool to an agent. A tool in a
module group (`module.<id>*`) is advertised only to areas that list that group.

### A runtime cannot reach an agent

Include `session_id` and `parent_runtime_id` in its initial typed work package. This
binds a runtime created by the process-wide tool runtime to the requesting session
before `run()` starts.
