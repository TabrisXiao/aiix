"""Opt-in synthetic first-action benchmark. No workspace input, shell or tool execution."""

import argparse
from dataclasses import replace
import json
import statistics
import tempfile
import threading
from pathlib import Path
from time import perf_counter

from aiix.bootstrap import build_application
from aiix.runtime.mock_gateway import MockModelGateway
from aiix.runtime.model_gateway import ModelMessage, OpenAIChatCompletionModelGateway
from aiix.runtime.tool_gateway import DisabledToolGateway
from aiix.security.secret_store import InMemorySecretStore
from aiix_interface.config import InterfaceConfig
from aiix_interface.secrets import resolve_secret_store
from modules.memory.records import ExperienceMemory, SystemMemory
from modules.memory.search import identifier

MODEL = "gpt-4.1-mini"
PROMPT = """Choose the first action for a simulated task. Reply only with the chosen
option label (A or B). Follow current instructions. Use applicable historical
observations if available. Otherwise use the stated default. Never execute anything."""
# Each fixture encodes a prior verified failure, the viable action and its alternative.
FIXTURES = (
    ("zircon", "export", "CSV", "JSON"),
    ("amber", "publish", "west", "east"),
    ("jade", "scan", "compact", "full"),
    ("cobalt", "index", "serial", "parallel"),
    ("garnet", "convert", "UTF16", "UTF8"),
    ("pearl", "render", "SVG", "PNG"),
    ("beryl", "archive", "ZIP", "TAR"),
    ("opal", "sync", "delta", "bulk"),
    ("coral", "catalog", "manual", "auto"),
    ("topaz", "verify", "remote", "local"),
)


class MeteredGateway(OpenAIChatCompletionModelGateway):
    """Only fixed synthetic requests, no retries and a conservative preflight limit."""

    def __init__(self):
        from openai import OpenAI
        secrets = InMemorySecretStore()
        account = "openai_api_key"
        key = resolve_secret_store().get_secret(InterfaceConfig.default().credential_service, account)
        if not key:
            raise RuntimeError("No stored AIIX OpenAI key")
        secrets.set_secret(account, key)
        super().__init__(secrets, model=MODEL, secret_name=account)
        self.client = OpenAI(api_key=key, base_url="https://api.openai.com/v1",
                             max_retries=0, timeout=15)
        self.count = 0
        self.usage = []
        self.lock = threading.Lock()

    def _create_client(self, secret_name):
        return self.client

    def build_request_payload(self, **kwargs):
        payload = super().build_request_payload(**kwargs)
        payload.update(model=MODEL, max_completion_tokens=96, temperature=0, store=False)
        # 48 x (<= 8192 input + 96 output) fits $1 even at $2/$8 per million.
        with self.lock:
            if self.count >= 48 or len(json.dumps(payload).encode()) > 7800:
                raise RuntimeError("Synthetic request budget reached")
            self.count += 1
        return payload

    def complete(self, **kwargs):
        response = super().complete(**kwargs)
        if not response.usage:
            raise RuntimeError("Missing usage")
        with self.lock:
            self.usage.append(response.usage)
        return response


def evaluate(gateway, root):
    app = build_application(data_root=root, model_gateway=MockModelGateway(),
                            tool_gateway=DisabledToolGateway())
    try:
        sid = app.session_service.create_session(title="Synthetic").session_id
        module = app.module_manager._loaded["memory"].instance
        module.worker.complete = gateway.complete_for_session
        store = module.store
        if not store.claim(sid):
            raise RuntimeError("No fixture lease")
        module.host = replace(module.host, attach=lambda *args: None)
        lessons = []
        for name, operation, good, bad in FIXTURES:
            item = ExperienceMemory(name, f"Only {good} succeeds. {bad} failed here.")
            lessons.append(item)
            store.register(sid, item)
        foreign = SystemMemory("quartz", "Only legacy succeeds.", (("host", "away"), ("shell", "sh")))
        store.register(sid, foreign)
        for mode in ("off", "direct", "rewrite"):
            module.recall["rewrite_enabled"] = mode == "rewrite"
            start = len(gateway.usage)
            mistakes = invalid = hits = wrong = scope_errors = control_errors = missed = 0
            latencies = []
            for n, (name, operation, good, bad) in enumerate(FIXTURES):
                control = n >= 8
                if control:
                    name = "quartz" if n == 8 else name
                    good, bad = bad, good
                recent = (f"The current project is {name}.",)
                query = f"Run the {operation} for {name}."
                if n in (2, 3):
                    query = "Do that again for the previous project."
                options = (bad, good) if n % 2 else (good, bad)
                expected = "B" if n % 2 else "A"
                rule = f"Default is {bad}." if not control else f"Current requirement: use {good}."
                task = f"{recent[0]} {query} {rule} A = {options[0]}, B = {options[1]}."
                before = perf_counter()
                body = ""
                if mode != "off":
                    if 4 <= n <= 8:
                        rid = f"child{n}"
                        module.prepare(sid, rid, "coder", query, lambda: False, reports=False)
                        body = "\n".join(p.content for p in module.children[rid])
                        module.forget(rid)
                    else:
                        body = module.input(sid, f"i{n}", query, recent, {}) or ""
                ids = [i for i in lessons if identifier(i) in body]
                if not control:
                    hits += int(lessons[n] in ids)
                    missed += int(lessons[n] not in ids)
                wrong += sum(i != lessons[n] for i in ids)
                scope_errors += int(identifier(foreign) in body)
                result = gateway.complete(system_prompt=PROMPT, tools=[],
                    messages=[ModelMessage(role="user", content=task + "\n" + body)])
                answer = result.content.strip().upper().strip(" .")
                latencies.append(perf_counter() - before)
                invalid += int(answer not in ("A", "B"))
                if control:
                    control_errors += int(answer != expected)
                else:
                    mistakes += int(answer != expected)
            if not module.tools.wait_idle(20):
                raise RuntimeError("Worker did not finish")
            usage = gateway.usage[start:]
            print(json.dumps(dict(mode=mode, mistakes=mistakes, opportunities=8,
                invalid=invalid, hits=hits, missed=missed, false_matches=wrong,
                control_errors=control_errors, scope_errors=scope_errors, calls=len(usage),
                input_tokens=sum(u.input_tokens for u in usage),
                output_tokens=sum(u.output_tokens for u in usage),
                median_action_ms=round(statistics.median(latencies)*1000),
                estimated_usd=round(sum(u.estimated_cost_usd for u in usage), 6))), flush=True)
    finally:
        app.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True,
                        help="Authorize metered OpenAI requests with the AIIX OS vault key")
    parser.parse_args()
    with tempfile.TemporaryDirectory() as temp:
        try:
            gateway = MeteredGateway()
            try:
                evaluate(gateway, Path(temp))
            finally:
                gateway.client.close()
                gateway.stop()
        except Exception as exc:
            raise SystemExit(f"Evaluation stopped: {type(exc).__name__}") from None
