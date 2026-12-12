"""Mock model gateway for local smoke tests and UI integration checks."""

from __future__ import annotations

import json
import os

from aiix.domain.context_snapshot import ContextSnapshot
from aiix.runtime.model_gateway import (
    ModelResponse,
    RequestedToolCall,
    projected_gateway_inputs,
)
from aiix.runtime.usage_cost_plugin import UsageSnapshot
from aiix.unit import AiixUnit


class MockModelGateway(AiixUnit):
    """Return deterministic responses without external model calls.

    The mock gateway exists so the stdio server and smoke-test path can be
    exercised end to end without a live API key or network access.
    """

    def __init__(self) -> None:
        super().__init__()
        self.start()

    def complete(
        self,
        messages,
        tools,
        system_prompt=None,
        model=None,
        secret_name=None,
    ) -> ModelResponse:
        """Return a simple final response based on the latest user message."""

        _ = tools
        _ = system_prompt
        _ = model
        _ = secret_name

        forced_response = os.getenv("AIIX_MOCK_RESPONSE")
        if forced_response:
            return ModelResponse(
                content=forced_response,
                usage=self._build_mock_usage(forced_response),
            )

        user_messages = [message for message in messages if message.role == "user"]
        latest_user_text = user_messages[-1].content if user_messages else ""
        tool_messages = [message for message in messages if message.role == "tool"]

        # Deterministic delegation scenario for the subagent context test. The
        # gateway is shared by the major loop and the subagent loop, so it tells
        # them apart by the available tools and the system prompt.
        tool_names = {getattr(tool, "name", None) for tool in tools}
        is_major_with_delegate = "start_subagent" in tool_names
        is_subagent = "apply_patch" in tool_names and "start_subagent" not in tool_names

        if is_subagent:
            return self._mock_subagent_turn(tool_messages)

        # Match anywhere in history, not just the newest user message: the subagent
        # completion arrives as a role=user input, so it becomes the latest one on
        # the follow-up turn while the original prompt stays earlier in the context.
        delegation_requested = any(
            "run subagent demo" in message.content for message in user_messages
        )
        if is_major_with_delegate and delegation_requested:
            return self._mock_major_delegation_turn(messages, tool_messages)

        demos = ("run mock stream tool", "what's my python version?")
        if is_major_with_delegate and latest_user_text in demos:
            initial = ("I will run the mock shell tool now." if latest_user_text == demos[0]
                       else "I will check your Python version now.")
            return ModelResponse(
                content=initial,
                tool_calls=[RequestedToolCall(
                    id="tool_delegate_command", name="start_subagent",
                    arguments={"area": "operator", "task_name": "run command", "task": latest_user_text},
                )],
                usage=self._build_mock_usage(initial),
            )
        if is_major_with_delegate and user_messages and user_messages[-1].origin == "subagent":
            result = self._extract_subagent_completion(latest_user_text)
            if result:
                return ModelResponse(content=result, usage=self._build_mock_usage(result))
        if not is_major_with_delegate and "shell_command" in tool_names:
            latest_user_text = next((demo for demo in demos if demo in latest_user_text), latest_user_text)
        if latest_user_text in demos:
            if not tool_messages:
                default_command = (
                    "python --version"
                    if latest_user_text == "what's my python version?"
                    else "echo mock stdout && echo mock stderr 1>&2 && echo mock done"
                )
                initial_message = (
                    "I will check your Python version now."
                    if latest_user_text == "what's my python version?"
                    else "I will run the mock shell tool now."
                )
                return ModelResponse(
                    content=initial_message,
                    tool_calls=[
                        RequestedToolCall(
                            id="tool_mock_stream",
                            name="shell_command",
                            arguments={
                                "command": os.getenv(
                                    "AIIX_MOCK_STREAM_COMMAND",
                                    default_command,
                                ),
                            },
                        )
                    ],
                    usage=self._build_mock_usage(initial_message),
                )
            if latest_user_text == "what's my python version?":
                version_text = self._extract_tool_stdout(tool_messages[-1].content)
                if version_text:
                    final_text = f"Your Python version is {version_text}."
                    return ModelResponse(
                        content=final_text,
                        usage=self._build_mock_usage(final_text),
                    )
                final_text = "I could not determine your Python version."
                return ModelResponse(
                    content=final_text,
                    usage=self._build_mock_usage(final_text),
                )
            final_text = "Mock stream tool finished."
            return ModelResponse(
                content=final_text,
                usage=self._build_mock_usage(final_text),
            )

        final_text = f"Mock reply: {latest_user_text}"
        return ModelResponse(content=final_text, usage=self._build_mock_usage(final_text))

    def complete_for_session(
        self,
        session_config,
        messages,
        tools,
        system_prompt=None,
    ) -> ModelResponse:
        """Mirror the real gateway shape while ignoring provider specifics."""

        _ = session_config
        return self.complete(
            messages=messages,
            tools=tools,
            system_prompt=system_prompt,
        )

    def complete_context(
        self,
        context: ContextSnapshot,
    ) -> ModelResponse:
        """Complete one canonical context through the deterministic mock."""

        messages, tools, system_prompt = projected_gateway_inputs(context)
        return self.complete(
            messages=messages,
            tools=tools,
            system_prompt=system_prompt,
            model=context.target.model,
            secret_name=context.target.credential_name,
        )

    def _mock_subagent_turn(self, tool_messages) -> ModelResponse:
        """Drive the subagent: run two read-only shell scans, then summarize.

        The shell output strings (`SUBAGENT_SCAN_*`) are the "churn" that should
        stay in the subagent context only. The final answer follows the
        SUMMARY / REFERENCES / CONFIDENCE format the runner parses.
        """

        scan_count = len(tool_messages)
        if scan_count < 2:
            step = scan_count + 1
            return ModelResponse(
                content=f"Scanning the codebase (step {step}).",
                tool_calls=[
                    RequestedToolCall(
                        id=f"sub_tool_{step}",
                        name="shell_command",
                        arguments={"command": f"echo SUBAGENT_SCAN_{step}"},
                    )
                ],
                usage=self._build_mock_usage(f"Scanning the codebase (step {step})."),
            )

        final_text = (
            "CRITICAL STEPS:\n"
            "- Hypothesis: shell confirmation behavior is centralized in a policy class.\n"
            "- Pattern: classification and evaluation are separate policy operations.\n\n"
            "RESULT:\n"
            "The read-only shell policy is implemented by the ShellCommandPolicy class, "
            "which classifies each shell command and lets read-only ones run without "
            "confirmation.\n\n"
            "REFERENCES:\n"
            "- tool_policy.py:60 - ShellCommandPolicy.classify_command\n"
            "- tool_policy.py:90 - ShellCommandPolicy.evaluate\n\n"
            "CONFIDENCE: 0.9"
        )
        return ModelResponse(content=final_text, usage=self._build_mock_usage(final_text))

    def _mock_major_delegation_turn(self, messages, tool_messages) -> ModelResponse:
        """Drive the major agent: delegate once, then answer from the summary."""

        already_delegated = any(
            "start_subagent" in message.content for message in tool_messages
        )
        if not already_delegated:
            return ModelResponse(
                content="This needs a codebase investigation; I'll delegate it.",
                tool_calls=[
                    RequestedToolCall(
                        id="tool_delegate_1",
                        name="start_subagent",
                        arguments={
                            "area": "coder",
                            "task_name": "inspect shell command policy",
                            "task": (
                                "Find where the read-only shell-command policy is defined "
                                "and summarize it."
                            ),
                        },
                    )
                ],
                usage=self._build_mock_usage("This needs a codebase investigation; I'll delegate it."),
            )

        subagent_messages = [
            message for message in messages if message.origin == "subagent"
        ]
        task_result = (
            self._extract_subagent_completion(subagent_messages[-1].content)
            if subagent_messages
            else ""
        )
        if task_result:
            final_text = f"Here is what I found. {task_result}"
            return ModelResponse(content=final_text, usage=self._build_mock_usage(final_text))
        final_text = "The subagent did not return a usable summary."
        return ModelResponse(content=final_text, usage=self._build_mock_usage(final_text))

    @staticmethod
    def _extract_subagent_completion(raw_content: str) -> str:
        """Extract compact content from one runtime-origin completion message."""

        # Locate the JSON body rather than counting prose lines: the projection
        # layer may prepend an origin tag ahead of the completion envelope.
        start = raw_content.find("{")
        if start < 0:
            return ""
        try:
            payload = json.loads(raw_content[start:])
        except json.JSONDecodeError:
            return ""
        content = payload.get("content") if isinstance(payload, dict) else None
        return str(content) if isinstance(content, str) else ""

    def _extract_subagent_result(self, raw_tool_content: str) -> str:
        """Extract the result field from one serialized delegate tool result."""

        try:
            payload = json.loads(raw_tool_content)
        except json.JSONDecodeError:
            return ""
        if not isinstance(payload, dict):
            return ""
        output = payload.get("output")
        if not isinstance(output, dict):
            return ""
        task_result = output.get("result")
        if not isinstance(task_result, str):
            task_result = output.get("summary")
        return task_result if isinstance(task_result, str) else ""

    def _extract_tool_stdout(self, raw_tool_content: str) -> str:
        """Extract the first stdout line from one serialized tool result."""

        try:
            payload = json.loads(raw_tool_content)
        except json.JSONDecodeError:
            return ""

        if not isinstance(payload, dict):
            return ""
        output = payload.get("output")
        if not isinstance(output, dict):
            return ""
        stdout_text = output.get("stdout")
        if not isinstance(stdout_text, str):
            return ""
        return stdout_text.strip().splitlines()[0] if stdout_text.strip() else ""

    def _build_mock_usage(self, content: str) -> UsageSnapshot:
        """Return a deterministic fake usage snapshot for local testing."""

        output_tokens = max(len(content.split()), 1)
        input_tokens = max(output_tokens * 2, 8)
        total_tokens = input_tokens + output_tokens
        estimated_cost_usd = (input_tokens / 1_000_000) * 0.4 + (output_tokens / 1_000_000) * 1.6
        return UsageSnapshot(
            provider="openai",
            model="gpt-4.1-mini",
            input_tokens=input_tokens,
            cached_input_tokens=0,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
            estimated_cost_usd=estimated_cost_usd,
            pricing_source="mock",
        )
