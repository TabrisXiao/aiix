"""Deterministic in-flight inference for the frontend cancellation tests."""

from threading import Event

from aiix.runtime.mock_gateway import MockModelGateway


class PausedGateway(MockModelGateway):
    def __init__(self):
        super().__init__()
        self.inference_started = Event()
        self.release = Event()

    def release_on_interrupt(self, orchestrator):
        """Unblock only after the real emergency request has been dispatched."""
        stop = orchestrator._handle_run_stop

        def interrupt(request):
            stop(request)
            self.release.set()

        orchestrator._handle_run_stop = interrupt

    def complete_context(self, context):
        if any(m.content == "slow mock inference" for m in context.messages):
            self.inference_started.set()
            if not self.release.wait(timeout=15):
                raise TimeoutError("The test did not release its inference.")
        return super().complete_context(context)
