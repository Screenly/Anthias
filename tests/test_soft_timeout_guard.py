"""Tests for the celery soft-timeout signal guard.

The behaviour under test is the one that keeps an idle prefork child
alive when a late ``SIGUSR1`` arrives for a job that has already
finished (Sentry ANTHIAS-B / ANTHIAS-1Q / ANTHIAS-45).
"""

from __future__ import annotations

import signal
import sys
from collections.abc import Iterator
from time import monotonic
from typing import Any, cast
from unittest import mock

import billiard.pool
import pytest
from celery.exceptions import SoftTimeLimitExceeded
from celery.signals import (
    task_failure,
    task_postrun,
    task_prerun,
    task_retry,
    task_success,
)

from anthias_server.lib import soft_timeout_guard


class _FakeTask:
    """Just the attributes the limit resolution reads off a task."""

    def __init__(
        self,
        request_limits: tuple[Any, Any] | None = None,
        soft_time_limit: float | None = None,
        conf_default: float | None = None,
    ) -> None:
        self.request = mock.Mock(timelimit=request_limits)
        self.soft_time_limit = soft_time_limit
        self.app = mock.Mock(conf=mock.Mock(task_soft_time_limit=conf_default))
        # The task body; ``None`` leaves it unresolvable.
        self.run: Any = None


@pytest.fixture(autouse=True)
def _restore_billiard_handler() -> Iterator[None]:
    """Leave ``billiard.pool`` exactly as the test found it."""
    original = billiard.pool.soft_timeout_sighandler
    try:
        yield
    finally:
        billiard.pool.soft_timeout_sighandler = original


@pytest.fixture(autouse=True)
def _idle_between_tests() -> Iterator[None]:
    """Clear the running-task flag either side of every test."""
    soft_timeout_guard._on_task_finished()
    try:
        yield
    finally:
        soft_timeout_guard._on_task_finished()


def test_signal_during_a_task_still_raises() -> None:
    """A real soft limit must reach the task's own handler."""
    soft_timeout_guard._on_task_prerun()

    with pytest.raises(SoftTimeLimitExceeded):
        soft_timeout_guard.guarded_soft_timeout_sighandler(
            signal.SIGUSR1, None
        )


def test_signal_while_idle_is_discarded(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The case that used to kill the child: no task body running.

    ``workloop`` has no try/except around ``wait_for_job()``, so before
    this guard the raise propagated out of ``Worker.__call__`` and the
    child exited 1.
    """
    with caplog.at_level('WARNING', logger=soft_timeout_guard.__name__):
        soft_timeout_guard.guarded_soft_timeout_sighandler(
            signal.SIGUSR1, None
        )

    assert 'already finished' in caplog.text


def test_postrun_clears_the_flag_after_a_failed_task() -> None:
    """Celery sends ``task_postrun`` from a ``finally``.

    So a task that raised must leave the child just as disarmed as one
    that returned -- otherwise the first failure would re-arm the old
    child-killing behaviour for the rest of that child's life.
    """
    soft_timeout_guard._on_task_prerun()
    soft_timeout_guard._on_task_finished()

    # Raising here would be the regression; pytest fails the test on
    # any exception escaping the call.
    soft_timeout_guard.guarded_soft_timeout_sighandler(signal.SIGUSR1, None)


@pytest.mark.parametrize(
    'outcome', [task_success, task_failure, task_retry, task_postrun]
)
def test_every_outcome_signal_disarms_the_handler(outcome: Any) -> None:
    """The flag must be down before teardown, on every exit path.

    ``task_postrun`` is the last signal of the tracer's ``-* POST *-``
    block, so clearing only there leaves the handler armed across
    ``Task.after_return`` and any postrun receiver connected ahead of
    this module's. A signal landing in that window has no body to
    interrupt, and would turn a task that already succeeded into a
    reported internal error.

    Each outcome is dispatched here the way celery dispatches it --
    through the signal, to the receivers ``install()`` connected --
    rather than by calling the receiver directly, so the test fails if
    a signal is ever dropped from the ``install()`` loop.
    """
    soft_timeout_guard.install()
    soft_timeout_guard._on_task_prerun()

    outcome.send(sender=None)

    assert soft_timeout_guard._task_running is False
    # Raising here is the defect under test.
    soft_timeout_guard.guarded_soft_timeout_sighandler(signal.SIGUSR1, None)


def test_a_signal_arriving_during_teardown_is_discarded(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The window a postrun-only guard leaves open.

    Replays the tracer's ``-* POST *-`` order: the body returns,
    ``task_success`` fires, and only later does ``task_postrun``. The
    gap between them is ``Task.after_return`` plus every postrun
    receiver connected ahead of this module's -- real work, during
    which a postrun-only guard still has the flag up.

    SIGUSR1 delivered in that gap has no body to interrupt. Under the
    old arrangement it raised, and the tracer's ``except Exception``
    turned a task that had already succeeded into a reported internal
    error.
    """
    soft_timeout_guard.install()
    soft_timeout_guard._on_task_prerun()

    task_success.send(sender=None)

    with caplog.at_level('WARNING', logger=soft_timeout_guard.__name__):
        # Raising here is the defect; pytest fails on anything escaping.
        soft_timeout_guard.guarded_soft_timeout_sighandler(
            signal.SIGUSR1, None
        )

    task_postrun.send(sender=None)

    assert 'already finished' in caplog.text


def test_a_late_signal_does_not_interrupt_the_next_job() -> None:
    """A prefork child can be running B when A's timer finally fires.

    The child picks the next job off the inq as soon as it has put the
    previous result on the outqueue, which is a separate step from the
    parent draining that result out of ``Pool._cache``. Until it does,
    ``_on_soft_timeout`` still finds job A there and signals a child
    that has already moved on to B.

    The signal carries no job identity, so the only thing separating
    the two is that B is nowhere near its own limit.
    """
    soft_timeout_guard._on_task_prerun(task=_FakeTask(soft_time_limit=90))

    # Raising here would abort B on A's timer.
    soft_timeout_guard.guarded_soft_timeout_sighandler(signal.SIGUSR1, None)


def test_a_signal_at_the_bodys_own_deadline_still_raises() -> None:
    """The case the whole soft limit exists for must survive the guard.

    Suppressing this would hand the task to the hard limit instead --
    SIGKILL with no ``on_failure`` to clear the Processing pill.
    """
    soft_timeout_guard._on_task_prerun(task=_FakeTask(soft_time_limit=90))
    soft_timeout_guard._task_deadline = monotonic() - 1

    with pytest.raises(SoftTimeLimitExceeded):
        soft_timeout_guard.guarded_soft_timeout_sighandler(
            signal.SIGUSR1, None
        )


def test_a_signal_inside_the_handover_skew_still_raises() -> None:
    """The parent arms the timer before this child reaches prerun.

    So a real signal can land fractionally early. The guard must not
    read that as a stale one.
    """
    soft_timeout_guard._on_task_prerun(task=_FakeTask(soft_time_limit=90))
    soft_timeout_guard._task_deadline = (
        monotonic() + soft_timeout_guard._SOFT_LIMIT_SKEW_S / 2
    )

    with pytest.raises(SoftTimeLimitExceeded):
        soft_timeout_guard.guarded_soft_timeout_sighandler(
            signal.SIGUSR1, None
        )


@pytest.mark.parametrize(
    'task',
    [
        mock.Mock(request=mock.Mock(timelimit=(None, 'not a number'))),
        None,
    ],
    ids=['junk limit', 'no task'],
)
def test_an_unresolvable_limit_falls_open(task: Any) -> None:
    """Never suppress a soft limit the guard could not reason about.

    Dropping a real one would hand the task to the hard limit: a
    SIGKILL with no ``on_failure`` to clear the Processing pill.
    """
    soft_timeout_guard._on_task_prerun(task=task)

    assert soft_timeout_guard._task_limit_resolved is False
    with pytest.raises(SoftTimeLimitExceeded):
        soft_timeout_guard.guarded_soft_timeout_sighandler(
            signal.SIGUSR1, None
        )


@pytest.mark.parametrize(
    'task',
    [_FakeTask(), _FakeTask(request_limits=(300, None))],
    ids=['no limit anywhere', 'hard limit only'],
)
def test_a_task_with_no_soft_limit_cannot_be_the_target(task: Any) -> None:
    """A hard-only task is never the job a soft timer was armed for.

    Celery passes ``soft_timeout=None`` for it, so the parent arms no
    timer; a soft timeout signal arriving while it runs can only have
    come from an earlier job. This is not the same state as a limit
    that could not be read, and collapsing the two would leave the
    cross-job race open for every hard-only task -- which, until
    #3385, is ``probe_video_duration``, ``download_youtube_asset`` and
    the normalisation tasks.
    """
    soft_timeout_guard._on_task_prerun(task=task)

    assert soft_timeout_guard._task_limit_resolved is True
    assert soft_timeout_guard._task_deadline is None
    # Raising here would abort a task no timer was ever armed for.
    soft_timeout_guard.guarded_soft_timeout_sighandler(signal.SIGUSR1, None)


@pytest.mark.parametrize(
    ('task', 'expected'),
    [
        (_FakeTask(request_limits=(300, 120), soft_time_limit=90), 120),
        (_FakeTask(soft_time_limit=90), 90),
        (_FakeTask(conf_default=60), 60),
    ],
    ids=['per-call request limit', "task's own", 'worker-wide default'],
)
def test_the_limit_is_resolved_the_way_celery_resolves_it(
    task: Any, expected: float
) -> None:
    """``execute_using_pool`` arms the timer off this same precedence.

    A guard reading a different limit than the one the timer was armed
    with would compare against the wrong deadline.
    """
    before = monotonic()
    soft_timeout_guard._on_task_prerun(task=task)

    assert soft_timeout_guard._task_deadline is not None
    assert (
        expected <= soft_timeout_guard._task_deadline - before < expected + 1
    )


def test_finishing_a_task_clears_the_deadline() -> None:
    """A stale deadline must not be read against the next body."""
    soft_timeout_guard._on_task_prerun(task=_FakeTask(soft_time_limit=90))
    soft_timeout_guard._on_task_finished()

    assert soft_timeout_guard._task_deadline is None
    assert soft_timeout_guard._task_limit_resolved is False


def test_install_replaces_the_billiard_handler() -> None:
    def _stand_in_for_billiards_own(signum: int, frame: Any) -> None: ...

    billiard.pool.soft_timeout_sighandler = _stand_in_for_billiards_own

    soft_timeout_guard.install()

    assert (
        billiard.pool.soft_timeout_sighandler
        is soft_timeout_guard.guarded_soft_timeout_sighandler
    )


def test_install_is_idempotent() -> None:
    soft_timeout_guard.install()

    with mock.patch.object(task_prerun, 'connect') as connect:
        soft_timeout_guard.install()

    connect.assert_not_called()


def test_install_connects_a_clearer_to_every_outcome_signal() -> None:
    """Pins the set, so a new exit path is not silently left armed."""
    soft_timeout_guard.install()

    for outcome in (task_success, task_failure, task_retry, task_postrun):
        assert soft_timeout_guard._on_task_finished in [
            receiver for _, receiver in outcome.receivers
        ], outcome


def test_forked_child_installs_the_guarded_handler() -> None:
    """The load-bearing claim: ``after_fork`` picks up our rebinding.

    ``Worker.after_fork`` resolves ``soft_timeout_sighandler`` on the
    module at call time, *after* running the pool initializer -- which
    is why the guard cannot be installed from a
    ``worker_process_init`` receiver. This asserts the child really
    ends up with our handler armed on ``SIG_SOFT_TIMEOUT``.
    """
    soft_timeout_guard.install()

    class _Child:
        """Just the attributes ``after_fork`` touches."""

        inq = object()
        outq = object()
        initializer = None
        initargs = ()
        sigprotection = False

    installed: dict[int, Any] = {}

    def _record(signum: int, handler: Any) -> None:
        installed[signum] = handler

    with (
        mock.patch.object(billiard.pool, 'reset_signals'),
        mock.patch('signal.signal', _record),
    ):
        billiard.pool.Worker.after_fork(cast(billiard.pool.Worker, _Child()))

    assert (
        installed[billiard.pool.SIG_SOFT_TIMEOUT]
        is soft_timeout_guard.guarded_soft_timeout_sighandler
    )


def _start_overdue_task(body: Any) -> None:
    """Prerun for a task running ``body`` that is past its soft limit.

    Overdue, so the earlier-job check lets the signal through and only
    the body check can decide it.
    """
    task = _FakeTask(soft_time_limit=90)
    task.run = body
    soft_timeout_guard._on_task_prerun(task=task)
    soft_timeout_guard._task_deadline = monotonic() - 1


def test_a_signal_inside_the_body_still_raises() -> None:
    """The body (or anything it calls) is on the stack: honour it."""

    def body() -> None:
        soft_timeout_guard.guarded_soft_timeout_sighandler(
            signal.SIGUSR1, sys._getframe()
        )

    _start_overdue_task(body)

    with pytest.raises(SoftTimeLimitExceeded):
        body()


def test_a_signal_after_the_body_returned_is_discarded(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The flag is still up while celery stores the result.

    Raising there failed a finished task and could desync the
    result-backend connection (ANTHIAS-7P).
    """

    def body() -> None:
        return None

    _start_overdue_task(body)
    body()

    with caplog.at_level('WARNING', logger=soft_timeout_guard.__name__):
        soft_timeout_guard.guarded_soft_timeout_sighandler(
            signal.SIGUSR1, sys._getframe()
        )

    assert 'after the task body had returned' in caplog.text


def test_a_signal_before_the_body_starts_still_raises() -> None:
    """Prerun fires before the tracer calls the body.

    The rest of the prerun receivers, ``loader_task_init`` and the
    ``track_started`` store all run in between, with the body no more
    on the stack than after it returns. A soft limit there is the
    task's own; dropping it would leave only the hard limit.
    """

    def body() -> None:
        return None

    _start_overdue_task(body)

    with pytest.raises(SoftTimeLimitExceeded):
        soft_timeout_guard.guarded_soft_timeout_sighandler(
            signal.SIGUSR1, sys._getframe()
        )


def test_only_the_running_body_marks_the_body_started() -> None:
    """Other code running in the pre-body window must not count."""

    def body() -> None:
        return None

    def unrelated() -> None:
        return None

    _start_overdue_task(body)
    unrelated()

    assert soft_timeout_guard._task_body_started is False
    body()
    assert soft_timeout_guard._task_body_started is True


def test_without_monitoring_a_returned_body_falls_open() -> None:
    """No record of the body starting: honour the signal as before."""

    def body() -> None:
        return None

    with mock.patch.object(soft_timeout_guard, '_monitoring_tool_id', -1):
        _start_overdue_task(body)
        body()

        with pytest.raises(SoftTimeLimitExceeded):
            soft_timeout_guard.guarded_soft_timeout_sighandler(
                signal.SIGUSR1, sys._getframe()
            )


def test_an_unresolvable_body_falls_open() -> None:
    """No code object to look for: behave as before and raise."""
    _start_overdue_task(None)

    with pytest.raises(SoftTimeLimitExceeded):
        soft_timeout_guard.guarded_soft_timeout_sighandler(
            signal.SIGUSR1, sys._getframe()
        )


def test_storing_the_result_is_not_interrupted() -> None:
    """End to end through celery's own tracer.

    A soft limit delivered while the backend stores a successful
    result must leave the task successful, not turn it into an
    internal error.
    """
    from celery import Celery
    from celery.app.trace import build_tracer

    soft_timeout_guard.install()
    app = Celery('soft-timeout-guard-test', set_as_current=False)

    @app.task(soft_time_limit=30)
    def tick() -> str:
        return 'done'

    def store_result(*_args: Any, **_kwargs: Any) -> None:
        # Past the body's own deadline, so only the body check can
        # stop the raise.
        soft_timeout_guard._task_deadline = monotonic() - 1
        soft_timeout_guard.guarded_soft_timeout_sighandler(
            signal.SIGUSR1, sys._getframe()
        )

    with mock.patch.object(
        tick.backend, 'mark_as_done', side_effect=store_result
    ) as mark_as_done:
        tracer = build_tracer(tick.name, tick, app=app)
        result = tracer('task-id', [], {}, {})

    mark_as_done.assert_called_once()
    assert result.retval == 'done'
    assert result.info is None


def test_a_signal_during_a_later_prerun_receiver_is_honoured() -> None:
    """End to end: the pre-body window inside celery's own tracer.

    A prerun receiver connected after the guard's runs with the guard
    already armed and the body not yet called. The soft limit has to
    reach it.
    """
    from celery import Celery
    from celery.app.trace import build_tracer

    soft_timeout_guard.install()
    app = Celery('soft-timeout-guard-test', set_as_current=False)

    @app.task(soft_time_limit=30)
    def tick() -> str:
        return 'done'

    raised: list[BaseException] = []

    def slow_prerun_receiver(**_kwargs: Any) -> None:
        soft_timeout_guard._task_deadline = monotonic() - 1
        try:
            soft_timeout_guard.guarded_soft_timeout_sighandler(
                signal.SIGUSR1, sys._getframe()
            )
        except SoftTimeLimitExceeded as exc:
            raised.append(exc)

    task_prerun.connect(slow_prerun_receiver, weak=False)
    try:
        with mock.patch.object(tick.backend, 'mark_as_done'):
            tracer = build_tracer(tick.name, tick, app=app)
            tracer('task-id', [], {}, {})
    finally:
        task_prerun.disconnect(slow_prerun_receiver)

    assert len(raised) == 1
