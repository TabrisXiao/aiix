"""Fifty offline retrieval cases with scripted ambiguity resolution and no provider calls."""

import json
import tempfile
from pathlib import Path
from time import perf_counter

from aiix.runtime.model_gateway import ModelResponse
from modules.memory.records import SystemMemory, TermMemory
from modules.memory.search import identifier
from modules.memory.tools import SEARCH_CLASSES
from test_topic_attachments import ScriptedGateway, _app


def main():
    with tempfile.TemporaryDirectory() as tmp:
        app = _app(Path(tmp), ScriptedGateway())
        try:
            module = app.module_manager._loaded["memory"].instance
            sid = app.session_service.create_session(title="Evaluation").session_id
            store = module.store
            assert store.claim(sid)
            terms = [
                ("zircon", "nightly export", "月度报告"),
                ("amethyst", "catalog", "书籍索引"),
                ("emerald", "compiler", "编译工具"),
                ("coral", "printer", "打印设备"),
                ("sapphire", "diagram", "流程图表"),
                ("cobalt", "roster", "人员名单"),
                ("ruby", "backups", "数据备份"),
                ("silver", "invoice", "账单记录"),
                ("diamond", "scheduler", "任务调度"),
                ("onyx", "journal", "工作日志"),
            ]
            cases = []
            for name, meaning, alias in terms:
                item = TermMemory(name, meaning)
                store.register(sid, item)
                store.index_batch(sid, [(item, {"aliases": [alias]})])
                store.register(sid, SystemMemory(name, "obsolete", (("host", "elsewhere"), ("shell", "cmd"))))
                cases.extend([(f"Explain {name}", item), (alias[:2], item),
                              (identifier(item), item), ("What about that?", item),
                              ("thanks", None)])
            snapshot = store.snapshot()
            for mode in ("off", "direct", "rewrite"):
                module.recall["rewrite_enabled"] = mode == "rewrite"
                calls, correct, wrong, missed = [], 0, 0, 0
                start = perf_counter()
                for number, (query, expected) in enumerate(cases):
                    def resolve(**kwargs):
                        calls.append(number)
                        return ModelResponse(content=json.dumps({"query": expected.term}))
                    module.worker.complete = resolve
                    hits = [] if mode == "off" else module.matches(
                        sid, query, snapshot, SEARCH_CLASSES, child=bool(number % 2)
                    )
                    assert all(item.memory_class == "terms" for item in hits)
                    correct += int(expected in hits)
                    wrong += sum(i != expected for i in hits)
                    missed += int(expected is not None and expected not in hits)
                assert len(calls) == (10 if mode == "rewrite" else 0)
                assert len(set(calls)) == len(calls)
                assert missed == {"off": 40, "direct": 10, "rewrite": 0}[mode], (mode, missed)
                assert not wrong, (mode, wrong)
                print(mode, "hits", correct, "misses", missed, "false matches", wrong,
                      "rewrites", len(calls), "ms", round((perf_counter() - start) * 1000, 2))
        finally:
            app.stop()


if __name__ == "__main__":
    main()
