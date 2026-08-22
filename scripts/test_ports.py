"""Verify the port conduit: acquisition, admission outcomes, and delivery."""

from __future__ import annotations

import os
import sys
import tempfile
import time
from enum import Enum
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from aiix.orchestration.ports import (  # noqa: E402
    ORCHESTRATOR_TARGET,
    PORT_ACCEPTED,
    PORT_INVALID,
    PORT_INVALID_TARGET,
    PORT_UNKNOWN_DATA,
    PORT_VALID,
    InterfaceEndpoint,
    OrchestratorEndpoint,
    PortPackage,
    build_package,
    read_package,
)
from aiix.orchestration.event_contract import (  # noqa: E402
    Empty,
    Source,
    build_workflow_package,
)
from aiix.runtime.agent_update import AgentUpdateType  # noqa: E402
from aiix.runtime.runtime_modules import (  # noqa: E402
    AgentRuntimeModule,
    SubagentRuntimeModule,
)
from aiix.runtime.runtime_object import RuntimeInstruction  # noqa: E402
from aiix.runtime.tool_registry import ToolExecutionContext  # noqa: E402
from aiix.runtime.runtime_request import (  # noqa: E402
    TERMINAL_REQUEST_STATUSES,
    RequestResponse,
    RequestStage,
)
from aiix_interface import InterfaceConfig, InterfaceInbox  # noqa: E402
from inproc_harness import InProcApp  # noqa: E402


class _UnsupportedPortDataType(str, Enum):
    UNKNOWN = "test.unsupported"


def _test_package_shape() -> None:
    """A package requires a receiver-owned enum member and a data object."""

    data_type = AgentRuntimeModule.PortDataType.SESSION_INPUT
    assert read_package(build_package(data_type, content="hi")) == (
        data_type,
        {"content": "hi"},
    )
    workflow = build_workflow_package(
        OrchestratorEndpoint.PortDataType.STATUS_CHECK,
        Empty(),
        source=Source.FRONTEND,
        signature="sig_contract",
        session_id="sess_contract",
    )
    assert workflow.signature == "sig_contract"
    assert workflow.session_id == "sess_contract"
    assert "request_id" not in workflow.data
    assert "turn_signature" not in workflow.data
    assert not hasattr(workflow, "request_id")
    assert not hasattr(workflow, "turn_signature")
    assert read_package({"data_type": data_type}) == (None, {})
    assert read_package({"data": {}}) == (None, {})
    assert read_package({"data_type": "agent.session.input", "data": {}}) == (
        None,
        {},
    )
    assert read_package("not a package") == (None, {})
    try:
        build_package("agent.session.input", content="hi")  # type: ignore[arg-type]
    except TypeError:
        pass
    else:
        raise AssertionError("plain strings must not be accepted as port data types")
    print("package shape: ok")


def main() -> int:
    _test_package_shape()

    with tempfile.TemporaryDirectory() as temp_dir:
        os.environ["AIIX_HOME"] = temp_dir
        os.environ.pop("OPENAI_API_KEY", None)
        os.environ.pop("ANTHROPIC_API_KEY", None)
        app = InProcApp(InterfaceConfig.load())
        session_id = app.start()
        try:
            session = app.context.session_service.get_session(session_id)
            io = app.orchestrator.io

            # A port to a live runtime is valid and admits a well-formed package.
            port = io.get_port(session.main_runtime_id)
            assert port.target_id == session.main_runtime_id
            assert port.status() == PORT_VALID

            # Refusal distinguishes "I cannot parse this" from "you cannot reach that".
            assert port.send({"nonsense": True}) == PORT_UNKNOWN_DATA
            assert (
                port.send(build_package(_UnsupportedPortDataType.UNKNOWN))
                == PORT_UNKNOWN_DATA
            )

            missing = io.get_port("runtime_does_not_exist")
            assert missing.status() == PORT_INVALID
            assert missing.send(
                build_package(AgentRuntimeModule.PortDataType.SESSION_INPUT, content="x")
            ) == PORT_INVALID_TARGET

            # Naming a capability rather than an instance resolves to a live runtime.
            # The conduit is bound to the asking runtime, so the session it resolves
            # within is derived from that identity — it is never an argument.
            conduit = io.for_runtime(session.main_runtime_id)
            assert conduit.runtime_id == session.main_runtime_id
            any_agent = conduit.get_any_port("agent")
            assert any_agent is not None
            assert any_agent.target_id == session.main_runtime_id
            assert conduit.get_any_port("no_such_kind") is None

            # A conduit bound to nothing resolves nothing: with no record to derive a
            # session from, there is no session to reach into.
            assert io.for_runtime("runtime_does_not_exist").get_any_port("agent") is None
            assert io.for_runtime("").get_any_port("agent") is None

            # Every runtime holds its own conduit, minted at creation and bound to its
            # id. This is what a module routes through, so identity is never something
            # a caller passes alongside the work.
            main_runtime = app.context.runtime_registry.get(session.main_runtime_id)
            assert main_runtime.conduit is not None
            assert main_runtime.conduit.runtime_id == session.main_runtime_id
            tool_runtime_id = app.orchestrator.tool_runtime_id
            assert tool_runtime_id, "the orchestrator has no tool runtime"
            tool_runtime = app.context.runtime_registry.get(tool_runtime_id)
            assert tool_runtime.conduit is not None
            assert tool_runtime.conduit.runtime_id == tool_runtime_id
            # It belongs to the orchestrator, not to a session (`D7`).
            assert tool_runtime.record.session_id is None

            # Asking for a capability never mints: the same ask twice resolves to the
            # same runtime, so acquiring a port has no side effect and a caller that
            # changes its mind leaves nothing behind.
            before = len(app.context.runtime_registry.list_session(session_id))
            assert (
                tool_runtime.conduit.get_any_port("standby_tool").target_id
                == tool_runtime.conduit.get_any_port("standby_tool").target_id
            )
            assert len(app.context.runtime_registry.list_session(session_id)) == before

            # Creation is the explicit door, and it is the *only* thing that creates.
            # The caller keeps the id it was given and addresses it from then on.
            job_id = main_runtime.conduit.create_runtime("job")
            assert isinstance(job_id, str) and job_id
            second_job_id = main_runtime.conduit.create_runtime("job")
            assert second_job_id != job_id, "explicit creation must not reuse"
            created = app.context.runtime_registry.get(job_id)
            assert created is not None
            assert created.record.runtime_kind == "job"
            # A job is not session-scoped (`D7`): it belongs to the agent it
            # reports to, and that agent belongs to the session.
            assert created.record.session_id is None
            # And a port to it is free and repeatable, because it resolves rather
            # than creates.
            assert main_runtime.conduit.get_port(job_id).status() == PORT_VALID
            assert main_runtime.conduit.get_port(job_id).target_id == job_id
            # A kind with no registered factory cannot be created out of thin air.
            assert main_runtime.conduit.create_runtime("no_such_kind") is None
            # Dispose of both probes. A job runtime left idle in this session is
            # parented to the main agent, and when it is eventually reconciled it
            # reports its own loss there -- which lands as a message, wakes the agent,
            # and breaks the message-count assertions further down. Creating a runtime
            # is not free of consequences just because no work was sent to it.
            for probe_id in (job_id, second_job_id):
                app.context.runtime_registry.cancel_runtime(probe_id, "port test probe")

            # And the whole detached-job path end to end: a tool holding the tool
            # runtime's conduit creates a job runtime, sends it the work by id, and
            # gets back a started job. This is the only coverage of that path --
            # `test_shell_jobs.py` builds its application without a conduit factory,
            # so `context.conduit` is None there and this branch never runs.
            shell = app.context.shell_execution
            # Its own session: a finished job reports into the agent transcript, and
            # later assertions here count messages in the main session.
            job_session = app.context.session_service.create_session("port shell job")
            app.orchestrator._ensure_session_runtimes(job_session.session_id)  # noqa: SLF001
            job_session = app.context.session_service.get_session(job_session.session_id)
            # The same shared tool runtime serves this second session too.
            job_tool_runtime = app.context.runtime_registry.get(tool_runtime_id)
            job_context = ToolExecutionContext(
                signature="sig_port_shell_job",
                session_id=job_session.session_id,
                turn_signature="turn_port_shell_job",
                workspace=job_session.agents[job_session.main_runtime_id].workspace,
                runtime_id=tool_runtime_id,
                source_runtime_id=job_session.main_runtime_id,
                conduit=job_tool_runtime.conduit,
            )
            before_jobs = {
                runtime.runtime_id
                for runtime in app.context.runtime_registry.list_session_tree(
                    job_session.session_id
                )
                if runtime.record.runtime_kind == "job"
            }
            started = shell.execute_shell(
                {
                    "command": (
                        f'"{sys.executable}" -c "import time; time.sleep(0.4)"'
                    ),
                    "mode": "job",
                },
                job_context,
            )
            assert started.success, started.error
            after_jobs = {
                runtime.runtime_id
                for runtime in app.context.runtime_registry.list_session_tree(
                    job_session.session_id
                )
                if runtime.record.runtime_kind == "job"
            }
            new_jobs = after_jobs - before_jobs
            assert len(new_jobs) == 1, new_jobs
            job_runtime = app.context.runtime_registry.get(next(iter(new_jobs)))
            # Parented to the runtime this work *reports to* -- the requesting agent,
            # not the tool runtime whose conduit created it. Startup reconciliation
            # writes a lost-work notice into the parent's transcript, so parenting to
            # the tool runtime would file it where nothing reads it and leave the
            # agent waiting on a request that can never close.
            assert job_runtime.record.parent_runtime_id == job_session.main_runtime_id
            assert job_runtime.conduit is not None
            assert started.output["job_id"] == job_runtime.runtime_id
            manifest = shell.load_manifest(job_runtime.runtime_id)
            assert manifest["source_runtime_id"] == job_session.main_runtime_id
            assert manifest["signature"] == "sig_port_shell_job"
            assert manifest["detached"] is True

            # Let the supervisor finish before teardown; a live child process holds
            # its log files open and Windows refuses to remove the spool.
            deadline = time.monotonic() + 20.0
            while time.monotonic() < deadline:
                if str(shell.load_manifest(job_runtime.runtime_id)["status"]) in {
                    "succeeded",
                    "failed",
                    "cancelled",
                    "lost",
                }:
                    break
                time.sleep(0.05)
            print("detached job created and sent by id: ok")

            # Subagents take the same two steps: create, then send the task by id.
            # Failures *after* creation are asynchronous -- `send` returns admission,
            # never an outcome -- so the parent learns by receiving a completion
            # carrying the error. Without that it waits forever on work that never ran.
            subagents = app.context.subagent_service
            reported: list[object] = []
            subagents.set_result_sink(reported.append)
            doomed_id = job_tool_runtime.conduit.create_runtime("subagent")
            assert doomed_id, "no subagent runtime was created"
            assert job_tool_runtime.conduit.get_port(doomed_id).send(
                build_package(
                    SubagentRuntimeModule.PortDataType.TASK,
                    subagent_type="no_such_profile",
                    task_name="doomed",
                    task="this cannot run",
                    parent_session_id=job_session.session_id,
                    source_runtime_id=job_session.main_runtime_id,
                    parent_signature="turn_doomed",
                    parent_tool_signature="sig_doomed",
                    parent_runtime_id=job_session.main_runtime_id,
                    signature="sig_doomed",
                )
            ) == PORT_ACCEPTED
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline and not reported:
                time.sleep(0.05)
            assert reported, "a failed subagent reported nothing back"
            assert reported[0].signature == "sig_doomed", reported[0].signature
            assert reported[0].success is False
            print("subagent start failure is reported, not swallowed: ok")

            # A runtime that receives a package it has no handler for raises rather
            # than dropping it. Dropping loses work whose sender was told "accepted";
            # treating it as something else applies it under a policy nobody chose.
            # In the job session, not the main one: draining a runtime perturbs it,
            # and later assertions here count messages in the main session.
            spare_job_id = job_tool_runtime.conduit.create_runtime("job")
            spare_job = app.context.runtime_registry.get(spare_job_id)
            spare_job.queue_instruction(
                RuntimeInstruction(
                    "sig_bad_job",
                    build_package(_UnsupportedPortDataType.UNKNOWN, x=1),
                ),
                notify=False,
            )
            try:
                shell._drain_job_inbox(spare_job_id)  # noqa: SLF001
            except NotImplementedError as exc:
                assert _UnsupportedPortDataType.UNKNOWN.value in str(exc), exc
            else:
                raise AssertionError("job runtime silently dropped an unknown package")

            job_tool_runtime.queue_instruction(
                RuntimeInstruction(
                    "sig_bad_tool",
                    build_package(_UnsupportedPortDataType.UNKNOWN, x=1),
                ),
                notify=False,
            )
            try:
                app.orchestrator._drain_tool_inbox(tool_runtime_id)  # noqa: SLF001
            except NotImplementedError as exc:
                assert _UnsupportedPortDataType.UNKNOWN.value in str(exc), exc
            else:
                raise AssertionError("tool runtime silently dropped an unknown package")
            print("unknown package raises rather than dropping: ok")

            # The frontend performed the handshake during startup, so it holds a port
            # identity and the orchestrator has somewhere to address replies.
            assert app.client.interface_id, "the frontend never attached at startup"
            assert io.get_port(app.client.interface_id).status() == PORT_VALID

            # Inbound is addressed too: having been given an identity, the frontend
            # holds a port back to the orchestrator and sends through it rather than
            # writing to a shared plane.
            assert app.client._orchestrator_port is not None, (  # noqa: SLF001
                "the frontend never took a port back to the orchestrator"
            )
            assert (
                app.client._orchestrator_port.target_id  # noqa: SLF001
                == ORCHESTRATOR_TARGET
            )
            # The orchestrator is nameable before anything has been assigned -- a
            # frontend must be able to address it to ask for an identity at all.
            assert io.get_port(ORCHESTRATOR_TARGET).status() == PORT_VALID
            # The endpoint advertises its contract, so the port rejects an unrelated
            # enum before the package can enter its inbox.
            assert io.get_port(ORCHESTRATOR_TARGET).send(
                build_package(_UnsupportedPortDataType.UNKNOWN)
            ) == PORT_UNKNOWN_DATA

            # The handshake as a frontend actually performs it: it hands over an inbox
            # and is given back the id it will be addressed by. It cannot itself be a
            # request -- creating a conduit cannot travel over the conduit it creates,
            # so a frontend has to be able to receive before it can be told anything.
            first_inbox = InterfaceInbox()
            attached_id = app.orchestrator.attach_interface(first_inbox.deliver)
            assert isinstance(attached_id, str) and attached_id
            assert io.get_port(attached_id).status() == PORT_VALID
            # The first thing to arrive on the new port is the id of that port, which
            # is what proves the port delivers before startup relies on it.
            announced = first_inbox.poll(timeout=5.0)
            assert isinstance(announced, PortPackage), announced
            assert (
                announced.data_type
                is InterfaceEndpoint.PortDataType.INTERFACE_ATTACHED
            )
            assert announced.payload.interface_id == attached_id

            # A frontend cannot name its own identity: it supplies only where to reach
            # it, and attaching twice yields two distinct ports rather than one reused.
            second_inbox = InterfaceInbox()
            interface_id = app.orchestrator.attach_interface(second_inbox.deliver)
            assert isinstance(interface_id, str) and interface_id
            assert interface_id != attached_id
            interface_port = io.get_port(interface_id)
            assert interface_port.status() == PORT_VALID
            attached = second_inbox.poll(timeout=5.0)
            assert isinstance(attached, PortPackage), attached
            marker = build_workflow_package(
                InterfaceEndpoint.PortDataType.STATUS_CHECK,
                Empty(),
                source=Source.ORCHESTRATOR,
                signature="sig_interface_marker",
            )
            assert interface_port.send(marker) == PORT_ACCEPTED

            # It arrives on that frontend's own inbox. An unrelated receiver's type
            # is rejected at admission rather than becoming accepted-but-unhandled.
            delivered_marker = second_inbox.poll(timeout=5.0)
            assert isinstance(delivered_marker, PortPackage)
            assert delivered_marker == marker
            assert interface_port.send(
                build_package(AgentRuntimeModule.PortDataType.UPDATE, content="wrong")
            ) == PORT_UNKNOWN_DATA
            assert second_inbox.poll(block=False) is None

            # And it arrives *only* there. Delivery is per port, so a package addressed
            # to one frontend does not reach another -- the property a shared output
            # plane could not have had, and the reason this is checked by absence.
            assert not any(
                isinstance(item, PortPackage) and item.signature == marker.signature
                for item in first_inbox.drain()
            ), "a package addressed to one interface reached another"
            # Dispose of the one this check needed; `interface_id` is retired below.
            assert app.orchestrator.detach_interface(attached_id) is True

            # A runtime cannot address the frontend. Only the Orchestrator holds ports
            # to interfaces -- it observes runtime traffic and broadcasts it there. If
            # a runtime could write straight to the screen, it would bypass the one
            # place that can watch what is being said.
            assert main_runtime.conduit.get_port(interface_id).status() == PORT_INVALID
            assert (
                main_runtime.conduit.get_port(interface_id).send(marker)
                == PORT_INVALID_TARGET
            )

            # Detaching retires the identity: a port to it reports invalid, which is
            # the same answer a departed runtime gives.
            assert app.orchestrator.detach_interface(interface_id) is True
            assert io.get_port(interface_id).status() == PORT_INVALID
            assert app.orchestrator.detach_interface(interface_id) is False
            print("interface handshake, delivery, and boundary: ok")
            # Every outbound event says whether it closed its request, so a consumer
            # asks rather than memorising which types are terminal. A list like that
            # is wrong the moment a type is added, and silently: the request never
            # clears and the frontend waits forever.
            #
            # One ordinary request, sent while the drainer is running, so both halves
            # of a handshake are observed: startup's requests were answered before the
            # drainer existed and never reach `app.events`.
            catalog_request = app.client.list_runtimes()
            assert app.wait_for(
                lambda package: package.signature == catalog_request
                and package.data_type is InterfaceEndpoint.PortDataType.RUNTIME_CATALOG
            ), "the runtime catalog request was never answered"
            with app._lock:  # noqa: SLF001
                observed = list(app.events)
            marked = [package for package in observed if package.final is not None]
            assert marked, "no outbound package carried a final mark"
            closers = {package.data_type for package in marked if package.final}
            openers = {package.data_type for package in marked if not package.final}
            # A result closes; the handshake that opens a request does not.
            assert InterfaceEndpoint.PortDataType.ACCEPTED in openers, sorted(
                t.value for t in openers
            )
            assert InterfaceEndpoint.PortDataType.ACCEPTED not in closers
            for data_type in closers:
                assert data_type.closes_request or data_type in {
                    InterfaceEndpoint.PortDataType.RUNTIME_CONTROL,
                    InterfaceEndpoint.PortDataType.AGENT_INSTRUCTION,
                }, data_type
            print("outbound packages carry a final mark: ok")

            # Refusal is a handshake status, not a type of its own. There is no
            # `signal.busy`: a consumer that had to know two shapes for "your request
            # was received" now knows one.
            assert not hasattr(InterfaceEndpoint.PortDataType, "BUSY")
            assert "signal.busy" not in {
                member.value for member in InterfaceEndpoint.PortDataType
            }



            # There is one tool runtime for the whole orchestrator (`D7`), so two
            # sessions asking for the same capability land on the same instance. This
            # assertion used to say the opposite -- a tool runtime per session -- which
            # is the thing ruling 5 removed.
            foreign = app.context.session_service.create_session("foreign ports")
            app.orchestrator._ensure_session_runtimes(foreign.session_id)  # noqa: SLF001
            foreign_runtime = app.context.runtime_registry.get(foreign.main_runtime_id)
            foreign_tool_port = foreign_runtime.conduit.get_any_port("standby_tool")
            own_tool_port = main_runtime.conduit.get_any_port("standby_tool")
            assert foreign_tool_port is not None and own_tool_port is not None
            assert foreign_tool_port.target_id == own_tool_port.target_id
            assert own_tool_port.target_id == tool_runtime_id

            # A conduit does not filter which runtime ids may be named. It cannot be
            # abused by guessing -- an id is `uuid4().hex[:12]` and a session's
            # transcript names only its own runtimes -- and anything able to read
            # another session's ids off disk can read that session's transcript from
            # the same directory, which is the data the address would lead to.
            # Filtering here withheld an address from someone already holding the
            # contents, and cost real reachability: identity is a process-lifetime
            # fact, so a restarted tool runtime could no longer address a job it had
            # created.
            crossed = main_runtime.conduit.get_port(foreign.main_runtime_id)
            assert crossed.status() == PORT_VALID
            assert main_runtime.conduit.get_port(tool_runtime_id).status() == PORT_VALID
            # Ownership is still enforced, where it is durable: against the manifest,
            # by the runtime that owns the work.

            # Sender identity is still fixed at hand-out time, so traffic stays
            # attributable no matter which id is named.
            assert crossed._source_id == main_runtime.runtime_id  # noqa: SLF001

            # Admission does not depend on the target being busy: an idle runtime takes
            # the package and wakes itself to drain it.
            assert (
                port.send(
                    build_package(
                        AgentRuntimeModule.PortDataType.SESSION_INPUT,
                        signature="sig_port_test",
                        content="PORT_DELIVERED_MARKER",
                        role="user",
                        origin="tool",
                        info_id="info_port_test",
                    )
                )
                == PORT_ACCEPTED
            )

            def _delivered() -> bool:
                return any(
                    "PORT_DELIVERED_MARKER" in message.content
                    for message in app.context.session_service.list_messages(
                        session_id, session.main_runtime_id
                    )
                )

            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not _delivered():
                time.sleep(0.05)
            assert _delivered(), "a port send must reach the target's transcript"
            print("port acquisition, admission, and delivery: ok")

            # `on_queued` runs once the package is in the inbox and *before* the target
            # is woken. The return value cannot serve for that: waking happens before
            # `send` returns, so by then the receiver may already have acted. This is
            # what lets a caller emit a request's handshake ahead of any reply to it.
            main_port = app.orchestrator.io.get_port(session.main_runtime_id)
            order: list[str] = []
            assert main_port.send(
                build_package(
                    AgentRuntimeModule.PortDataType.SESSION_INPUT,
                    content="ON_QUEUED_MARKER",
                    signature="sig_on_queued",
                ),
                on_queued=lambda: order.append("queued"),
            ) == PORT_ACCEPTED
            assert order == ["queued"], order

            # And it is a gate, not a notification: raising from it takes the package
            # back out, so nothing is delivered under a handshake that never landed.
            def _refuse() -> None:
                raise RuntimeError("handshake failed")

            before = app.orchestrator.io.get_port(
                session.main_runtime_id
            ).status()
            try:
                main_port.send(
                    build_package(
                        AgentRuntimeModule.PortDataType.SESSION_INPUT,
                        content="NEVER_DELIVERED_MARKER",
                        signature="sig_rolled_back",
                    ),
                    on_queued=_refuse,
                )
            except RuntimeError as exc:
                assert "handshake failed" in str(exc), exc
            else:
                raise AssertionError("a raising on_queued must not be swallowed")
            assert app.orchestrator.io.get_port(session.main_runtime_id).status() == before

            time.sleep(0.5)
            rolled_back = any(
                "NEVER_DELIVERED_MARKER" in message.content
                for message in app.context.session_service.list_messages(
                    session_id, session.main_runtime_id
                )
            )
            assert not rolled_back, "a rolled-back package must not reach the target"
            print("on_queued gates delivery and rolls back: ok")

            # A response goes to the port that asked, and to no other. Two frontends
            # attach; only the one that sent the request hears the answer. Checked by
            # absence as well as presence -- with a single frontend attached, targeted
            # and broadcast are indistinguishable, which is how this went unnoticed
            # while the inbox work landed.
            asker, bystander = InterfaceInbox(), InterfaceInbox()
            asker_id = app.orchestrator.attach_interface(asker.deliver)
            bystander_id = app.orchestrator.attach_interface(bystander.deliver)
            asker.drain()
            bystander.drain()

            probe_id = "sig_targeted_probe"
            assert app.orchestrator.io.get_port(
                ORCHESTRATOR_TARGET, asker_id
            ).send(
                build_workflow_package(
                    OrchestratorEndpoint.PortDataType.STATUS_CHECK,
                    Empty(),
                    source=Source.FRONTEND,
                    signature=probe_id,
                )
            ) == PORT_ACCEPTED

            deadline = time.monotonic() + 5.0
            answered: list[PortPackage] = []
            while time.monotonic() < deadline and not answered:
                item = asker.poll(timeout=0.1)
                if isinstance(item, PortPackage) and item.signature == probe_id:
                    answered.append(item)
            assert answered, "the asking port never received its answer"
            assert not any(
                isinstance(item, PortPackage) and item.signature == probe_id
                for item in bystander.drain()
            ), "a response reached a port that did not ask"

            # The correlation is dropped once the request closes. Without this the map
            # grows one entry per request for the life of the process -- invisible
            # until it is not.
            with app.orchestrator._lock:  # noqa: SLF001
                origins = dict(app.orchestrator._signature_origins)  # noqa: SLF001
            assert probe_id not in origins, origins
            assert app.orchestrator.detach_interface(asker_id) is True
            assert app.orchestrator.detach_interface(bystander_id) is True

            # Closing is not enough on its own: a request whose frontend leaves never
            # closes, so detaching has to take its entries too. That needs an origin
            # that is still *open*, which a completed request cannot provide -- asking
            # after a close would pass whether or not detach cleaned anything up.
            departing = InterfaceInbox()
            departing_id = app.orchestrator.attach_interface(departing.deliver)
            app.orchestrator._remember_origin(  # noqa: SLF001
                build_workflow_package(
                    OrchestratorEndpoint.PortDataType.STATUS_CHECK,
                    Empty(),
                    source=Source.FRONTEND,
                    signature="sig_never_closes",
                ),
                departing_id,
            )
            with app.orchestrator._lock:  # noqa: SLF001
                open_origins = dict(app.orchestrator._signature_origins)  # noqa: SLF001
            assert open_origins.get("sig_never_closes") == departing_id, open_origins
            assert app.orchestrator.detach_interface(departing_id) is True
            with app.orchestrator._lock:  # noqa: SLF001
                remaining = dict(app.orchestrator._signature_origins)  # noqa: SLF001
            assert "sig_never_closes" not in remaining, remaining
            print("a response goes only to the port that asked: ok")

            # A status update is recorded but must not cost a model call: the agent
            # applies it to context and stops, rather than inferring about a job that
            # has only just started.
            def _agent_messages():
                return app.context.session_service.list_messages(
                    session_id, session.main_runtime_id
                )

            # Count *agent* turns, not total messages. The property under test is
            # "this update bought no inference", and a total count also moves when
            # something unrelated appends to the session -- which made this assertion
            # a timing race rather than a statement about the update.
            def _agent_turns() -> int:
                return sum(
                    message.role == "agent" for message in _agent_messages()
                )

            # Let the earlier turn finish before measuring. It was woken by the
            # `session_input` above and its reply may still be in flight; counted
            # against the wrong baseline it looks exactly like the inference this
            # update is supposed not to cause.
            settle = time.monotonic() + 10.0
            while (
                time.monotonic() < settle
                and main_runtime.check_status().status != "idle"
            ):
                time.sleep(0.05)
            assert main_runtime.check_status().status == "idle", (
                main_runtime.check_status().status
            )

            before = _agent_turns()
            assert (
                port.send(
                    build_package(
                        AgentRuntimeModule.PortDataType.UPDATE,
                        type=AgentUpdateType.STATUS_UPDATE.value,
                        signature="sig_status_test",
                        content="STATUS_MARKER job started",
                        role="user",
                        origin="tool",
                        info_id="info_status_test",
                    )
                )
                == PORT_ACCEPTED
            )

            def _status_recorded() -> bool:
                return any(
                    "STATUS_MARKER" in message.content for message in _agent_messages()
                )

            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not _status_recorded():
                time.sleep(0.05)
            assert _status_recorded(), "a status update must still reach context"

            # Give any inference a chance to land before asserting none happened.
            time.sleep(0.5)
            assert _agent_turns() == before, [
                message.role for message in _agent_messages()
            ]
            assert (
                sum(
                    "STATUS_MARKER" in message.content
                    for message in _agent_messages()
                )
                == 1
            )
            print("status update recorded without inference: ok")

            # `stage` is the only thing that ends a request. A report that is not the
            # last one must leave it open, or dependents unblock before the work is
            # actually done.
            controller = port._resolve().requests  # noqa: SLF001 - direct book check
            controller.plan("sig_staged", {"tool": "shell"})
            controller.mark_dispatched("sig_staged")

            def _report(stage: RequestStage, text: str, info_id: str) -> None:
                assert (
                    port.send(
                        build_package(
                            AgentRuntimeModule.PortDataType.UPDATE,
                            **RequestResponse(
                                signature_id="sig_staged",
                                stage=stage,
                                reporter_signature_id="runtime_job_staged",
                                content={"text": text, "success": True},
                            ).to_dict(),
                            type=AgentUpdateType.STATUS_UPDATE.value,
                            role="user",
                            origin="tool",
                            info_id=info_id,
                        )
                    )
                    == PORT_ACCEPTED
                )

            _report(RequestStage.UPDATE, "STAGED_ONE still running", "info_staged_1")
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if controller.get("sig_staged").latest_partial is not None:
                    break
                time.sleep(0.05)
            assert controller.get("sig_staged").status not in TERMINAL_REQUEST_STATUSES, (
                "an `update` stage must leave the request open"
            )

            _report(RequestStage.CLOSE, "STAGED_TWO finished", "info_staged_2")
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if controller.get("sig_staged").status in TERMINAL_REQUEST_STATUSES:
                    break
                time.sleep(0.05)
            assert controller.get("sig_staged").status == "succeeded", (
                controller.get("sig_staged").status
            )
            # A report carries no runtime id — both ends already hold the other's. The
            # reporter's own key is kept so the requester can name that job later.
            assert (
                controller.get("sig_staged").reporter_signature_id
                == "runtime_job_staged"
            )
            print("stage update keeps open, close ends: ok")

            # Tool execution reaches the standby tool runtime through a port, not the
            # bus. `get_any_port` names the capability; the orchestrator picks the
            # instance.
            tool_port = io.for_runtime(session.main_runtime_id).get_any_port(
                "standby_tool"
            )
            assert tool_port is not None
            assert tool_port.target_id == tool_runtime_id
            assert tool_port.target_id != session.main_runtime_id

            observed: list[str] = []
            original = app.orchestrator._handle_tool_exec  # noqa: SLF001

            def _record(request):
                observed.append(getattr(request.payload, "tool_name", ""))
                return original(request)

            app.orchestrator._handle_tool_exec = _record  # noqa: SLF001
            try:
                # Earlier steps woke the agent; a direct core tool call is refused
                # while a run is active, so let it settle first.
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    if not port._resolve().check_status().active_operations:  # noqa: SLF001
                        break
                    time.sleep(0.05)
                call = app.protocol.handle_input(
                    '/core.tool_call.shell_command "echo PORTED_TOOL"'
                )
                assert call.status["code"] == "TOOL_CALL_COMPLETED", call.status
                assert "shell_command" in observed, observed
            finally:
                app.orchestrator._handle_tool_exec = original  # noqa: SLF001
            print("tool execution routed through a port: ok")
        finally:
            app.stop()

    print("port conduit test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
