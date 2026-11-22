"""Exercise xlibrary tool contracts, handlers, confirmation hooks, and composition."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aiix.bootstrap import build_application  # noqa: E402
from aiix.config.agent_areas import select_area_tools  # noqa: E402
from aiix.modules import ModuleRegistrar, ToolAudience, ToolConfirmationRequest  # noqa: E402
from aiix.runtime.tool_gateway import DisabledToolGateway  # noqa: E402
from aiix.runtime.tool_registry import ToolExecutionContext  # noqa: E402
from modules.xlibrary.store import LibraryStore  # noqa: E402
from modules.xlibrary.tools import LibraryTools  # noqa: E402

READ_TOOLS = {"xlibrary_search", "xlibrary_tree", "xlibrary_get", "xlibrary_read"}
WRITE_TOOLS = {
    "xlibrary_import",
    "xlibrary_write",
    "xlibrary_update",
    "xlibrary_export",
    "xlibrary_remove",
    "xlibrary_purge",
    "xlibrary_verify",
}
ALL_TOOLS = READ_TOOLS | WRITE_TOOLS | {"xlibrary_checkout"}
MODULE_TOOLS = ALL_TOOLS | {"xlibrary_memory_note"}


def call(tools: dict, name: str, arguments: dict, context: ToolExecutionContext):
    contribution = tools[name]
    resolved = dict(contribution.definition.argument_defaults)
    resolved.update(arguments)
    return contribution.handler(resolved, context)


def check_contracts_and_handlers(root: Path) -> None:
    store = LibraryStore(root / "module_data" / "xlibrary", {})
    store.start()
    registrar = ModuleRegistrar("xlibrary")
    LibraryTools(store).register(registrar)
    tools = {item.definition.name: item for item in registrar.contributions.tools}
    assert set(tools) == ALL_TOOLS
    for name, item in tools.items():
        assert item.definition.tool_group == "module.xlibrary", name
        assert ToolAudience.SUBAGENT in item.audiences
        assert ToolAudience.MAIN_AGENT not in item.audiences
        direct = ToolAudience.DIRECT in item.audiences
        assert direct == (name in READ_TOOLS or name == "xlibrary_verify"), name
        expected_class = "parallel" if name in READ_TOOLS | {"xlibrary_checkout"} else "xlibrary_write"
        assert item.definition.concurrency_class == expected_class, name
    assert tools["xlibrary_export"].confirmation is not None
    assert tools["xlibrary_purge"].confirmation is not None

    session_workspace = root / "workspace"
    session_workspace.mkdir()
    desk = store.desk_root / "runtime_subagent_tools"
    desk.mkdir(parents=True)
    librarian = ToolExecutionContext(
        signature="sig_tools",
        session_id="sess_tools",
        workspace=str(desk),
        session_workspace=str(session_workspace),
    )

    (desk / "report.md").write_text("# Q3\nRevenue grew in the third quarter.", encoding="utf-8")
    outside = root / "contract.txt"
    outside.write_text("Consulting agreement between Jane and Acme.", encoding="utf-8")
    imported = call(
        tools,
        "xlibrary_import",
        {
            "items": [
                {
                    "source": "report.md",
                    "title": "Q3 report",
                    "path": "/work/reports/q3",
                    "kind": "report",
                    "summary": "Q3 business report.",
                },
                {
                    "source": str(outside),
                    "title": "Acme contract",
                    "path": "/work/contracts/acme",
                    "kind": "contract",
                    "summary": "Consulting agreement with Acme.",
                    "sensitivity": "confidential",
                },
                {"source": "missing.md", "title": "x", "path": "/x", "kind": "x", "summary": "x"},
                {"title": "no source"},
            ]
        },
        librarian,
    )
    assert imported.success, imported.error
    results = imported.output["results"]
    assert [item["status"] for item in results] == ["created", "created", "failed", "failed"]
    assert "does not exist" in results[2]["error"]
    assert imported.output["failed"] == 2
    report_id, contract_id = results[0]["doc_id"], results[1]["doc_id"]
    assert store.get(report_id)["versions"][0]["source"]["kind"] == "agent_written"
    assert store.get(contract_id)["versions"][0]["source"]["kind"] == "user_file"

    nothing = call(tools, "xlibrary_import", {"items": [{"source": "missing.md"}]}, librarian)
    assert not nothing.success and nothing.output["failed"] == 1
    too_many = call(
        tools, "xlibrary_import", {"items": [{"source": "a"}] * (store.max_import_files + 1)}, librarian
    )
    assert not too_many.success and "At most" in too_many.error

    written = call(
        tools,
        "xlibrary_write",
        {
            "content": "# Resume\nBackend engineer.",
            "title": "Base resume",
            "path": "/career/resumes/base",
            "kind": "resume",
            "summary": "Base resume.",
        },
        librarian,
    )
    assert written.success and written.output["file"] == "v1.md"
    resume_id = written.output["doc_id"]

    found = call(tools, "xlibrary_search", {"query": "third quarter"}, librarian)
    assert found.success and found.output["hits"][0]["doc_id"] == report_id
    tree = call(tools, "xlibrary_tree", {"depth": 1}, librarian)
    assert [item["path"] for item in tree.output["folders"]] == ["/career", "/work"]
    got = call(tools, "xlibrary_get", {"doc_id": report_id}, librarian)
    assert got.output["path"] == "/work/reports/q3"
    read = call(tools, "xlibrary_read", {"doc_id": report_id, "limit": 4}, librarian)
    assert read.output["text"] == "# Q3"
    bad = call(tools, "xlibrary_get", {"doc_id": "nope"}, librarian)
    assert not bad.success and "not a document id" in bad.error

    checkout = call(tools, "xlibrary_checkout", {"doc_id": resume_id}, librarian)
    assert Path(checkout.output["path"]).parent == desk
    no_desk = call(
        tools,
        "xlibrary_checkout",
        {"doc_id": resume_id},
        ToolExecutionContext(signature="sig_none", session_id="sess_tools"),
    )
    assert not no_desk.success and "workspace" in no_desk.error

    updated = call(
        tools, "xlibrary_update", {"doc_id": resume_id, "path": "/career/resumes/base-2026"}, librarian
    )
    assert updated.success and updated.output["document"]["path"] == "/career/resumes/base-2026"
    empty_update = call(tools, "xlibrary_update", {"doc_id": resume_id}, librarian)
    assert not empty_update.success and "at least one change" in empty_update.error

    exported = call(tools, "xlibrary_export", {"doc_id": resume_id}, librarian)
    assert Path(exported.output["path"]).parent == session_workspace / "xlibrary_exports"
    named = call(
        tools, "xlibrary_export", {"doc_id": resume_id, "destination": "out/jane.md"}, librarian
    )
    assert Path(named.output["path"]) == session_workspace / "out" / "jane.md"

    def confirm(name: str, arguments: dict) -> str | None:
        return tools[name].confirmation(
            ToolConfirmationRequest(
                tool_name=name,
                arguments=arguments,
                session_id="sess_tools",
                session_workspace=str(session_workspace),
            )
        )

    assert confirm("xlibrary_export", {"doc_id": resume_id}) is None
    assert confirm("xlibrary_export", {"doc_id": resume_id, "destination": "sub/file.md"}) is None
    outside_ask = confirm("xlibrary_export", {"doc_id": resume_id, "destination": str(root / "elsewhere")})
    assert outside_ask and "outside the session workspace" in outside_ask
    assert confirm("xlibrary_export", {"doc_id": resume_id, "destination": "../escape"})

    removed = call(tools, "xlibrary_remove", {"doc_id": report_id}, librarian)
    assert removed.output["status"] == "trashed"
    purge_ask = confirm("xlibrary_purge", {"doc_ids": [report_id]})
    assert "'Q3 report'" in purge_ask and "cannot be undone" in purge_ask
    refused = call(tools, "xlibrary_purge", {"doc_ids": [contract_id]}, librarian)
    assert not refused.success and "Only trashed" in refused.error
    purged = call(tools, "xlibrary_purge", {"doc_ids": [report_id]}, librarian)
    assert purged.success and purged.output["purged"][0]["doc_id"] == report_id

    verified = call(tools, "xlibrary_verify", {}, librarian)
    assert verified.success and verified.output["findings"] == []
    assert verified.output["mode"] == "size" and verified.output["scope"] == "/"
    hashed = call(tools, "xlibrary_verify", {"doc_id": contract_id, "mode": "hash"}, librarian)
    assert hashed.output["files_checked"] == 1
    store.stop()
    print("xlibrary tool contracts, handlers, and confirmation hooks: ok")


def check_composition(root: Path) -> None:
    app = build_application(
        data_root=root,
        tool_gateway=DisabledToolGateway(),
        modules_config={"xlibrary": {"enabled": True, "settings": {}}},
    )
    try:
        assert "xlibrary" in app.module_manager.enabled_ids
        assert (root / "module_data" / "xlibrary" / "library.json").exists()
        execution = {item.name for item in app.exec_tool_registry.list_definitions()}
        assert MODULE_TOOLS <= execution
        main = {item.name for item in app.main_tool_registry.list_definitions()}
        assert not (MODULE_TOOLS & main)
        # Only the librarian area lists the group, so only librarians are offered
        # library tools; they also get the local surface but no delegation, web, or
        # user-memory tools.
        definitions = app.subagent_tool_registry.list_definitions()
        assert MODULE_TOOLS <= {item.name for item in definitions}
        for area in app.area_registry.list_areas():
            advertised = {item.name for item in select_area_tools(definitions, area)}
            if area.name == "xlibrary":
                assert MODULE_TOOLS <= advertised
                assert {"shell_command", "apply_patch", "yield_control"} <= advertised
                assert not any(
                    name.startswith(("web_", "memory_", "start_subagent", "recall_"))
                    for name in advertised
                ), advertised
            else:
                assert not (MODULE_TOOLS & advertised), area.name
        librarian = app.area_registry.get_area("xlibrary", "subagent")
        assert librarian.module_id == "xlibrary" and librarian.max_iterations == 16
        direct = {
            item.name
            for item in app.exec_tool_registry.list_definitions()
            if item.direct_callable and item.name.startswith("xlibrary_")
        }
        assert direct == READ_TOOLS | {"xlibrary_verify"}
    finally:
        app.stop()
    assert not (root / "module_data" / "xlibrary" / "library.lock").exists()
    print("xlibrary module composition and tool exposure: ok")


def main() -> int:
    old_backend = os.environ.get("AIIX_MODEL_BACKEND")
    os.environ["AIIX_MODEL_BACKEND"] = "mock"
    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            check_contracts_and_handlers(Path(temp_dir))
        with tempfile.TemporaryDirectory() as temp_dir:
            check_composition(Path(temp_dir))
    finally:
        if old_backend is None:
            os.environ.pop("AIIX_MODEL_BACKEND", None)
        else:
            os.environ["AIIX_MODEL_BACKEND"] = old_backend
    print("xlibrary tool checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
