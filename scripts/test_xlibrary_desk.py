"""Exercise xlibrary desks, the shell guard, library memory, and context blocks."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aiix.modules import AreaAgentContext, ModuleRegistrar, ShellGuardContext  # noqa: E402
from aiix.modules.manager import ModuleManager  # noqa: E402
from aiix.runtime.tool_registry import ToolExecutionContext  # noqa: E402
from modules.xlibrary.context import LibraryContext  # noqa: E402
from modules.xlibrary.desk import DeskManager  # noqa: E402
from modules.xlibrary.memory import LibraryMemory  # noqa: E402
from modules.xlibrary.model import LibraryError  # noqa: E402
from modules.xlibrary.store import LibraryStore  # noqa: E402
from modules.xlibrary.tools import LibraryTools  # noqa: E402

SESSION = "sess_desk_test"


def agent(data_dir: Path, runtime_id: str, session_workspace: Path, handoffs=()) -> AreaAgentContext:
    return AreaAgentContext(
        module_id="xlibrary",
        area="xlibrary",
        session_id=SESSION,
        runtime_id=runtime_id,
        parent_runtime_id="runtime_main",
        session_workspace=str(session_workspace),
        data_dir=data_dir,
        handoff_job_signatures=tuple(handoffs),
    )


def expect_error(action, fragment: str) -> None:
    try:
        action()
    except LibraryError as exc:
        assert fragment in str(exc), (fragment, str(exc))
        return
    raise AssertionError(f"Expected LibraryError containing {fragment!r}")


def check_desks(root: Path) -> None:
    data_dir = root / "module_data" / "xlibrary"
    session_workspace = root / "workspace"
    session_workspace.mkdir()
    store = LibraryStore(data_dir, {})
    store.start()
    jobs: dict[str, bool | None] = {}
    desks = DeskManager(store, {"desk_max_bytes": 64}, shell_job_active=lambda sig: jobs.get(sig, False))
    desks.start()
    released: list[str] = []
    desks.on_release(released.append)

    # Creation: owner.json names the process, agent, and session workspace.
    desk = desks.create(agent(data_dir, "runtime_lib_a", session_workspace))
    assert desk == store.desk_root / "runtime_lib_a" and desk.is_dir()
    owner = desks.owner("runtime_lib_a")
    assert owner["pid"] == os.getpid() and owner["session_workspace"] == str(session_workspace)
    assert desks.sweep() == []  # a live desk is never swept
    expect_error(lambda: desks.create(agent(data_dir, "../escape", session_workspace)), "Unusable")

    # Shell guard: own desk and outside paths run; library internals and other
    # desks are refused, by working directory or by naming internal files.
    def guard(command: str, directory: Path) -> str | None:
        return desks.guard(
            ShellGuardContext(
                session_id=SESSION,
                runtime_id="runtime_lib_a",
                area="xlibrary",
                command=command,
                working_directory=directory,
                workspace=str(desk),
                session_workspace=str(session_workspace),
            )
        )

    assert guard("dir", desk) is None
    assert guard("dir", desk / "sub") is None
    assert guard("dir", session_workspace) is None
    assert "own desk" in guard("dir", store.docs_dir)
    assert "own desk" in guard("dir", data_dir)
    assert "own desk" in guard("dir", store.desk_root / "runtime_other")
    named = guard(f'type "{store.root / "catalog.json"}"', desk)
    assert named and "catalog.json" in named
    slashed = guard("copy x " + str(store.docs_dir).replace("\\", "/") + "/doc_x", desk)
    assert slashed and "docs" in slashed

    # Desk size cap: imports from an over-cap desk are refused by the tool.
    registrar = ModuleRegistrar("xlibrary")
    LibraryTools(store, desks=desks).register(registrar)
    tools = {item.definition.name: item for item in registrar.contributions.tools}
    context = ToolExecutionContext(
        signature="sig_desk",
        session_id=SESSION,
        workspace=str(desk),
        session_workspace=str(session_workspace),
    )
    (desk / "small.md").write_text("# Small\nA short note.", encoding="utf-8")
    item = {"source": "small.md", "title": "Small", "path": "/notes/small", "kind": "note", "summary": "A note."}
    filed = tools["xlibrary_import"].handler({"items": [item]}, context)
    assert filed.success and filed.output["results"][0]["status"] == "created", filed
    (desk / "big.bin").write_bytes(b"x" * 100)
    refused = tools["xlibrary_import"].handler({"items": [dict(item, path="/notes/other")]}, context)
    assert not refused.success and "cap" in refused.output["results"][0]["error"]
    (desk / "big.bin").unlink()

    # Checkout lands on the desk; the round trip files a new version.
    checkout = tools["xlibrary_checkout"].handler({"doc_id": filed.output["results"][0]["doc_id"]}, context)
    copy = Path(checkout.output["path"])
    assert copy.parent == desk
    copy.write_text("# Small\nA longer note.", encoding="utf-8")
    again = tools["xlibrary_import"].handler(
        {"items": [{"source": copy.name, "doc_id": filed.output["results"][0]["doc_id"]}]}, context
    )
    assert again.output["results"][0]["status"] == "version_added", again.output
    copy.unlink()
    (desk / "small.md").unlink()

    # Release removes the desk and tells listeners.
    desks.release(agent(data_dir, "runtime_lib_a", session_workspace), "completed")
    assert not desk.exists() and released == ["runtime_lib_a"]

    # A yield with handed-off jobs keeps the desk until those jobs end.
    kept = desks.create(agent(data_dir, "runtime_lib_b", session_workspace))
    jobs["sig_job_1"] = True
    desks.release(agent(data_dir, "runtime_lib_b", session_workspace, ["sig_job_1"]), "yielded")
    assert kept.is_dir()
    assert desks.owner("runtime_lib_b")["handoff_job_signatures"] == ["sig_job_1"]
    jobs["sig_job_1"] = None  # unknown activity keeps it too
    assert desks.sweep() == [] and kept.is_dir()
    jobs["sig_job_1"] = False
    assert desks.sweep() == ["runtime_lib_b"] and not kept.exists()

    # Start-time sweep: dead owners and missing owners go; a live foreign owner stays.
    dead = store.desk_root / "runtime_dead"
    dead.mkdir()
    (dead / "owner.json").write_text(json.dumps({"pid": 999_999_999}), encoding="utf-8")
    ownerless = store.desk_root / "runtime_ownerless"
    ownerless.mkdir()
    foreign = store.desk_root / "runtime_foreign"
    foreign.mkdir()
    (foreign / "owner.json").write_text(json.dumps({"pid": os.getppid()}), encoding="utf-8")
    fresh = DeskManager(store, {}, shell_job_active=lambda sig: False)
    fresh.start()
    assert not dead.exists() and not ownerless.exists() and foreign.is_dir()
    expect_error(lambda: DeskManager(store, {"desk_max_bytes": 0}), "at least 1")
    store.stop()
    print("xlibrary desks, shell guard, size cap, release, and sweep: ok")


def check_memory(root: Path) -> None:
    data_dir = root / "lib"
    store = LibraryStore(data_dir, {})
    store.start()
    memory = LibraryMemory(store, {"memory": {"conventions": {"capacity": 2}}})
    assert memory.capacity == {"conventions": 2, "preferences": 30, "lessons": 50}

    first = memory.note("conventions", {"rule": "Resumes go under /career/resumes"}, session_id=SESSION)
    assert first["replaced"] is False and first["count"] == 1
    memory.note("conventions", {"rule": "Tax files go under /finance/tax/<year>"}, session_id=SESSION)
    replaced = memory.note("conventions", {"rule": "resumes go under /career/RESUMES"}, session_id=SESSION)
    assert replaced["replaced"] is True and replaced["count"] == 2
    evicted = memory.note("conventions", {"rule": "Reports go under /work/reports"}, session_id=SESSION)
    assert evicted["evicted"] == ["Tax files go under /finance/tax/<year>"]
    rules = [item["rule"] for item in memory.load()["conventions"]]
    assert rules == ["Reports go under /work/reports", "resumes go under /career/RESUMES"]

    memory.note("preferences", {"text": "Never file payslips."}, session_id=SESSION)
    memory.note(
        "lessons",
        {"situation": "Scanned PDFs", "lesson": "They have no text; write a thorough summary."},
        session_id=SESSION,
    )
    removed = memory.note("preferences", {"text": "never FILE payslips."}, session_id=SESSION, remove=True)
    assert removed["removed"] is True and memory.load()["preferences"] == []
    expect_error(lambda: memory.note("preferences", {"text": "gone"}, session_id=SESSION, remove=True), "nothing was removed")
    expect_error(lambda: memory.note("lessons", {"situation": "x"}, session_id=SESSION), "'lesson'")
    expect_error(lambda: memory.note("terms", {"rule": "x"}, session_id=SESSION), "Unknown library memory class")
    expect_error(
        lambda: memory.note("preferences", {"text": "api_key=sk-abcdef0123456789abcdef0123"}, session_id=SESSION),
        "credential",
    )

    # The file lives in the library root and survives a restart; bad items are skipped.
    stored = json.loads((data_dir / "memory.json").read_text(encoding="utf-8"))
    assert stored["schema"] == 1 and "preferences" not in stored
    stored["lessons"].append({"situation": "broken"})
    (data_dir / "memory.json").write_text(json.dumps(stored), encoding="utf-8")
    reopened = LibraryMemory(store, {})
    assert [item["situation"] for item in reopened.load()["lessons"]] == ["Scanned PDFs"]
    assert reopened.load()["lessons"][0]["noted_at"]

    # Another live process holding the write lease makes memory read-only here.
    store.release_lease()
    (data_dir / "library.lock").write_text(json.dumps({"pid": os.getppid(), "session_id": "other"}), encoding="utf-8")
    expect_error(lambda: memory.note("preferences", {"text": "x"}, session_id=SESSION), "read-only")
    (data_dir / "library.lock").unlink()
    expect_error(lambda: LibraryMemory(store, {"memory": {"lessons": {"capacity": 0}}}), "at least 1")
    store.stop()
    print("xlibrary library memory queues, keys, capacity, removal, and lease: ok")


def check_context(root: Path) -> None:
    data_dir = root / "module_data" / "xlibrary"
    session_workspace = root / "workspace"
    session_workspace.mkdir()
    store = LibraryStore(data_dir, {})
    store.start()
    desks = DeskManager(store, {})
    desks.start()
    memory = LibraryMemory(store, {})
    context = LibraryContext(store, memory, desks)

    def request(area: str, runtime_id: str, parent: str | None, workspace: str = ""):
        return SimpleNamespace(
            origin=SimpleNamespace(
                session_id=SESSION,
                runtime_id=runtime_id,
                agent_area=area,
                workspace=workspace,
                parent_runtime_id=parent,
            )
        )

    main = context.contribute(request("general", "runtime_main", None))
    assert len(main) == 1 and "AIIX library: no documents yet." in main[0].content
    assert "`xlibrary` subagent area" in main[0].content

    store.write_text(
        "Confidential agreement.", media_type="text/plain", session_id=SESSION,
        fields={"title": "Secret deal", "path": "/work/contracts/deal", "kind": "contract",
                "summary": "Agreement.", "sensitivity": "confidential"},
    )
    store.write_text(
        "# Resume", media_type="text/markdown", session_id=SESSION,
        fields={"title": "Base resume", "path": "/career/resumes/base", "kind": "resume", "summary": "Resume."},
    )
    card = context.contribute(request("general", "runtime_main", None))[0].content
    assert "AIIX library: 2 documents (career 1, work 1)." in card
    assert "Secret deal" not in card and "doc_" not in card

    # Coding subagents and research subagents get nothing.
    assert context.contribute(request("software_engineering", "runtime_child", "runtime_main")) == ()

    memory.note("conventions", {"rule": "Resumes go under /career/resumes"}, session_id=SESSION)
    desk = desks.create(agent(data_dir, "runtime_lib", session_workspace))
    librarian = request("xlibrary", "runtime_lib", "runtime_main", str(desk))
    block = context.contribute(librarian)[0].content
    assert f"Your desk (shell working directory): {desk}" in block
    assert str(session_workspace) in block and "xlibrary_exports/" in block
    assert "Documents: 2 live, 0 in trash." in block and "- /career: 1" in block
    assert '/career/resumes/base "Base resume"' in block
    assert "- Resumes go under /career/resumes" in block
    assert "Preferences (the user's filing instructions):\n- (none yet)" in block

    # The block is fixed for the librarian's run, then rebuilt for the next one.
    memory.note("preferences", {"text": "Never file payslips."}, session_id=SESSION)
    assert context.contribute(librarian)[0].content == block
    desks.release(agent(data_dir, "runtime_lib", session_workspace), "completed")
    desk = desks.create(agent(data_dir, "runtime_lib", session_workspace))
    assert "- Never file payslips." in context.contribute(librarian)[0].content
    store.stop()
    print("xlibrary librarian block and main-agent card: ok")


def check_shell_job_activity() -> None:
    manager = ModuleManager.__new__(ModuleManager)
    manager._shell_job_status = None
    assert manager.shell_job_active("sig_x") is None
    statuses = {"sig_run": "running", "sig_done": "succeeded", "sig_lost": "lost"}
    manager.bind_shell_job_status(statuses.get)
    assert manager.shell_job_active("sig_run") is True
    assert manager.shell_job_active("sig_done") is False
    assert manager.shell_job_active("sig_lost") is False
    assert manager.shell_job_active("sig_missing") is False

    def broken(signature: str) -> str:
        raise OSError("disk")

    manager.bind_shell_job_status(broken)
    assert manager.shell_job_active("sig_run") is None
    print("module host shell-job activity reader: ok")


def main() -> int:
    for check in (check_desks, check_memory, check_context):
        with tempfile.TemporaryDirectory() as temp_dir:
            check(Path(temp_dir))
    check_shell_job_activity()
    print("xlibrary desk, memory, and context checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
