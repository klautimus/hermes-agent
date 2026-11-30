"""``delegate_task`` runs a nested orchestrator's whole batch inside one tool call by design, so it must not
sit under the generic sequential-call deadline: with it, every batch longer than the deadline "timed out"
while its children kept running as orphans and the orchestrator polled transcripts for hours.

``consult_advisor`` is exempt for the same class of reason: it runs a whole second agent, its leaves are
already bounded, and ``auxiliary.advisor.run_timeout`` is only a SOFT wrap-up budget that cannot stop a
run. Under the 420s deadline a real consultation was abandoned mid-run while its orphan kept billing.

Exempt means no deadline, not no control: the poll loop must still abort within a slice on /stop.
"""
import concurrent.futures
import time

from agent import tool_executor as te


def test_delegate_task_is_exempt_from_the_sequential_deadline():
    assert "delegate_task" in te._SEQUENTIAL_DEADLINE_EXEMPT_TOOLS


def test_consult_advisor_is_exempt_from_the_sequential_deadline():
    assert "consult_advisor" in te._SEQUENTIAL_DEADLINE_EXEMPT_TOOLS


class _Gate:
    def excluded_seconds(self):
        return 0.0


class _Agent:
    """Only the attributes the poll loop touches."""

    def __init__(self, interrupt=False):
        self._interrupt_requested = interrupt
        self._tool_interrupt_reason = None

    def _touch_activity(self, message):
        pass


def _poll(agent, delay):
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    future = pool.submit(time.sleep, delay)
    started = time.monotonic()
    try:
        return te._poll_sequential_future(agent, future, "consult_advisor", None, started, _Gate())
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def test_no_deadline_still_completes_a_normal_run():
    state, _ = _poll(_Agent(interrupt=False), 0.2)
    assert state == "done"


def test_no_deadline_still_aborts_on_stop():
    """deadline=None is what an exempt tool gets; /stop must still win within one poll slice."""
    started = time.monotonic()
    state, result = _poll(_Agent(interrupt=True), 5.0)

    assert state == "interrupted"
    assert result is None
    assert time.monotonic() - started < 2.5
