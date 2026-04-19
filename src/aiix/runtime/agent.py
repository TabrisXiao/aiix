"""Agent runtime for the aiix prototype."""

from __future__ import annotations

import json
from dataclasses import dataclass

from aiix.application.run_service import RunService
from aiix.application.session_service import SessionService
from aiix.domain.models import MessageRecord
from aiix.runtime.model_gateway import ModelGateway, ModelMessage
from aiix.runtime.tool_registry import ToolRegistry, ToolResult


@dataclass(slots=True)
class AgentRunResult:
    """Summarize the result of one agent runtime loop."""

    run_id: str
    session_id: str
    response_text: str
    tool_call_count: int
    status: str


class AgentRuntime:
    """Coordinate model calls, tool execution, and response generation.

    The runtime follows a simple iterative loop:
    1. start a run
    2. save the user message
    3. call the model
    4. if tool calls are requested, execute them and feed results back
    5. repeat until the model returns a normal assistant response
    """

    def __init__(
        self,
        session_service: SessionService,
        run_service: RunService,
        model_gateway: ModelGateway,
        tool_registry: ToolRegistry,
        system_prompt: str | None = None,
        max_iterations: int = 8,
    ) -> None:
        """Store the runtime dependencies needed for one loop execution."""

        self._session_service = session_service
        self._run_service = run_service
        self._model_gateway = model_gateway
        self._tool_registry = tool_registry
        self._system_prompt = system_prompt
        self._max_iterations = max_iterations

    def run_message(self, session_id: str, user_message: str) -> AgentRunResult:
        """Run the iterative model/tool loop for one user message.

        The loop stops only when the model returns a normal assistant message
        without any function calls.
        """

        session = self._session_service.get_session(session_id)
        run = self._run_service.start_run(session_id)
        self._session_service.save_message(session_id=session_id, role="user", content=user_message)
        self._run_service.update_run_status(run.run_id, "running")

        conversation = self._build_conversation(session_id)
        tool_call_count = 0
        session_config = session.session_config
        max_iterations = int(session_config.get("max_iterations", self._max_iterations))

        try:
            for _ in range(max_iterations):
                provider = str(session_config.get("provider", "openai"))
                if provider != "openai":
                    raise RuntimeError(f"Unsupported session provider: {provider}")

                model_response = self._model_gateway.complete(
                    messages=conversation,
                    tools=self._tool_registry.list_definitions(),
                    system_prompt=str(
                        session_config.get("system_prompt", self._system_prompt or "")
                    ),
                    model=str(session_config.get("model", "")) or None,
                    secret_name=str(session_config.get("secret_name", "")) or None,
                )

                if not model_response.tool_calls:
                    assistant_text = model_response.content or ""
                    self._session_service.save_message(
                        session_id=session_id,
                        role="assistant",
                        content=assistant_text,
                    )
                    self._run_service.complete_run(run.run_id)
                    return AgentRunResult(
                        run_id=run.run_id,
                        session_id=session_id,
                        response_text=assistant_text,
                        tool_call_count=tool_call_count,
                        status="completed",
                    )

                self._run_service.update_run_status(run.run_id, "waiting")
                conversation.append(
                    ModelMessage(
                        role="assistant",
                        content=model_response.content or "",
                        tool_calls=model_response.tool_calls,
                    )
                )

                for tool_call in model_response.tool_calls:
                    tool_call_count += 1
                    tool_result = self._execute_tool_call(tool_call.name, tool_call.arguments)
                    conversation.append(
                        ModelMessage(
                            role="tool",
                            name=tool_call.name,
                            tool_call_id=tool_call.id,
                            content=json.dumps(tool_result.to_dict(), ensure_ascii=True),
                        )
                    )

                self._run_service.update_run_status(run.run_id, "running")

            raise RuntimeError(
                f"Agent runtime exceeded the maximum iteration count of {max_iterations}."
            )
        except Exception:
            self._run_service.fail_run(run.run_id)
            raise

    def run_message_with_config(
        self,
        session_id: str,
        user_message: str,
        session_config: dict[str, object] | None,
    ) -> AgentRunResult:
        """Update session config if provided, then run the message loop."""

        if session_config:
            self._session_service.update_session_config(session_id, session_config)
        return self.run_message(session_id, user_message)

    def _build_conversation(self, session_id: str) -> list[ModelMessage]:
        """Build model-facing conversation messages from stored session history."""

        messages = self._session_service.list_messages(session_id)
        return [self._message_record_to_model_message(message) for message in messages]

    def _message_record_to_model_message(self, message: MessageRecord) -> ModelMessage:
        """Convert one stored message record into a model-facing message."""

        return ModelMessage(role=message.role, content=message.content)

    def _execute_tool_call(self, tool_name: str, payload: dict[str, object]) -> ToolResult:
        """Execute one registered tool and normalize unexpected failures.

        The tool registry usually returns structured results already, but this
        wrapper ensures the runtime can continue even if a tool raises.
        """

        try:
            return self._tool_registry.call(tool_name, payload)
        except Exception as exc:  # noqa: BLE001
            return ToolResult(
                tool_name=tool_name,
                success=False,
                error=str(exc),
            )
