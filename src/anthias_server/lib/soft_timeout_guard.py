"""Stop a late celery soft-timeout signal from killing a pool child.

Celery arms the soft limit against the *job slot*, not the task body,
and the parent decides to fire it from a timer that only knows whether
the job is still in ``Pool._cache``. A job leaves that cache when the
parent drains the child's result off the outqueue -- which is a
separate step from the child finishing the work. On a memory-pressured
board the parent's event loop lags (soft limits observed firing 113s
after a 30s timer was armed), so the gap between "child finished and
went back to ``wait_for_job()``" and "parent noticed" is seconds wide.

Inside that gap ``asynpool._on_soft_timeout`` still finds the job in
the cache and sends ``SIGUSR1`` to a child that is now idle.
``billiard.pool.soft_timeout_sighandler`` raises ``SoftTimeLimitExceeded``
unconditionally, so the exception lands in the idle ``workloop``, where
no task handler can ever catch it. It propagates out of
``Worker.__call__``, the child exits 1, and billiard's parent logs

    Process 'ForkPoolWorker-N' pid:M exited with 'exitcode 1'

at ERROR -- which is Sentry ANTHIAS-B, the largest issue in the
project, with the respawn churn it causes showing up as ANTHIAS-1Q
("Timed out waiting for UP message from ForkPoolWorker-N"). The
escaping exception itself was ANTHIAS-45, whose traceback is the
evidence for all of the above:

    billiard/pool.py:292  in __call__   sys.exit(self.workloop(pid=pid))
    billiard/pool.py:351  in workloop   req = wait_for_job()
    ...
    billiard/pool.py:228  in soft_timeout_sighandler
                                        raise SoftTimeLimitExceeded()

#3352 taught ``before_send`` to drop that report, which silenced the
symptom but left the child dying. This module fixes the cause: the
signal is only honoured while a task body is actually running in this
process, and a signal that arrives with nothing to interrupt is logged
and discarded.

Nothing is lost by discarding it. A soft limit exists to interrupt a
running task; with no task running there is nothing to cut short, and
the hard limit remains the backstop for a task genuinely wedged in C
code where the soft signal cannot be delivered.

The guard has to be installed by *replacing the module attribute* on
``billiard.pool``, not from a ``worker_process_init`` receiver:
``Worker.after_fork`` runs the pool initializer (which is what sends
``worker_process_init``) and only *then* calls
``signal.signal(SIG_SOFT_TIMEOUT, soft_timeout_sighandler)``, so a
handler installed from that receiver is immediately overwritten.
Because ``after_fork`` resolves the name on the module at call time,
rebinding it before the pool forks is enough, and every child inherits
it.

Prefork-specific by construction: the flag is a plain module global
because a prefork child runs one task body at a time on its main
thread, which is also the only thread CPython delivers signals on.
"""

from __future__ import annotations

import logging
import sys
from time import monotonic
from types import CodeType, FrameType
from typing import Any

from celery.exceptions import SoftTimeLimitExceeded
from celery.signals import (
    task_failure,
    task_postrun,
    task_prerun,
    task_retry,
    task_success,
)

logger = logging.getLogger(__name__)

# True only while a task body is on the stack in this process.
#
# Cleared on the earliest signal each outcome reaches, not on
# ``task_postrun``. The tracer runs, in order: the body, then
# ``task_success`` or ``task_failure``/``task_retry``, then
# ``Task.after_return``, then ``task_postrun``
# (``celery/app/trace.py``, the ``-* POST *-`` block). Clearing at
# ``task_postrun`` alone would leave the flag set across
# ``after_return`` and every postrun receiver connected ahead of this
# one -- a body-less window in which the handler would still raise.
#
# That raise could not kill the child: ``send_postrun`` sits inside the
# tracer's ``try``, whose ``except Exception`` turns anything escaping
# teardown into ``report_internal_error``. But it would convert a task
# that had already succeeded into a reported internal error, so the
# window is worth closing rather than reasoning around.
#
# ``task_postrun`` stays connected as the backstop: it is the one
# signal every outcome reaches, including ``Ignore``, which celery
# raises without a dedicated signal.
_task_running = False

# What the running body's own soft limit implies for an arriving
# signal, as a pair: the ``monotonic()`` deadline it falls due at, and
# whether the limit was resolved at all.
#
# A signal carries no job identity -- billiard sends a bare
# ``SIGUSR1`` -- so "a task is running" does not mean the signal was
# armed for *that* task. A child can finish job A, leave its result on
# the outqueue, and pick job B off the inq before the parent has
# drained A from ``Pool._cache``; A's late timer then fires at a child
# that is busy with B, and interrupting B would abort a task whose own
# limit has not expired.
#
# The one job-correlated fact the child does hold is how long the
# current body has been running against the limit that body was
# dispatched with. The parent arms the timer at handover, so a
# legitimate signal cannot arrive before the running body has reached
# its own limit; one that does belongs to an earlier job.
#
# The three states are distinct and must not be collapsed:
#
# * a deadline -- honour the signal once it is reached, drop it before;
# * resolved to *no* soft limit -- celery passed ``soft_timeout=None``
#   for this job, so no timer was ever armed for it and any soft
#   timeout signal arriving now belongs to an earlier one. Several
#   tasks are in this state until #3385 gives them soft limits;
# * unresolved -- fall open and honour the signal. Suppressing a real
#   soft limit would hand the task to the hard limit instead: a
#   SIGKILL with no ``on_failure``, which is the failure mode #3385
#   exists to remove.
_task_deadline: float | None = None
_task_limit_resolved = False

# The code object of the function the tracer calls as the task body,
# or ``None`` when it could not be resolved.
#
# ``_task_running`` covers more than the body. The tracer stores the
# result *before* it sends ``task_success`` (``mark_as_done`` sits
# between the body returning and the signal), and on the failure path
# it stores the error and runs ``on_failure`` before ``task_failure``.
# A soft limit honoured in there has nothing left to cut short, and
# it does real damage: the exception escapes the tracer's body
# handlers into its internal-error path, so a task that succeeded is
# recorded as failed, and the redis command it interrupted can leave
# its reply unread on a pooled connection, so the next command on that
# connection reads the wrong reply. That is Sentry ANTHIAS-7P: a soft
# limit on a display-power tick, then ``Task handler raised error:
# DecodeError('Expecting value: line 1 column 1')`` from the
# result-backend GET that ran next.
#
# The handler is given the interrupted frame, so it can tell whether
# the body is still on the stack by looking for this code object.
_task_body_code: CodeType | None = None

# Whether the body recorded in ``_task_body_code`` has been entered
# since prerun.
#
# "Body not on the stack" is true on both sides of the body, and only
# the far side is safe to suppress. ``task_prerun`` fires *before* the
# tracer calls the body: after this module's receiver come the rest of
# the prerun receivers, ``loader_task_init`` (Django's loader closes
# stale DB connections there), the ``track_started`` store and
# ``before_start``. A soft limit landing there belongs to the task and
# must be honoured as it always was; dropping it would leave only the
# hard limit to stop a task that has overrun.
#
# The flag is set by a ``sys.monitoring`` ``PY_START`` callback armed
# on that one code object, so it costs one callback per body call and
# nothing for any other code. Left ``False`` when monitoring could not
# be armed, which keeps the body check from ever suppressing a signal.
_task_body_started = False

# The ``sys.monitoring`` tool id the body-start callback is registered
# under, or ``None`` before the first attempt; ``-1`` once acquiring
# one has failed, so it is not retried on every task.
_monitoring_tool_id: int | None = None

# Covers the skew between the parent arming the timer and this child
# reaching ``task_prerun`` (pickling, inq transit, the tracer's
# preamble). Only has to outlast that handover, so it is small next to
# any real limit -- the shortest in this project is 90s. Erring high
# costs only that a stale signal landing within five seconds of the
# running body's own deadline is still honoured; erring low would risk
# dropping a real limit.
_SOFT_LIMIT_SKEW_S = 5.0


def _soft_limit_deadline(task: Any) -> tuple[float | None, bool]:
    """When the body now starting reaches its own soft limit.

    Returns the deadline and whether the limit was resolved, so the
    caller can tell "this task has no soft limit" from "the limit
    could not be read" -- the first is grounds for dropping a signal,
    the second is grounds for honouring it.

    Resolved the way celery resolves the limit it arms the timer with
    (``worker/request.py``, ``execute_using_pool``): the per-call
    ``timelimit`` on the request, then the task's own
    ``soft_time_limit``, then the worker-wide default.
    """
    try:
        request_limits = getattr(task.request, 'timelimit', None)
        soft = (request_limits or (None, None))[1]
        soft = (
            soft or task.soft_time_limit or task.app.conf.task_soft_time_limit
        )
        return (monotonic() + float(soft) if soft else None), True
    except Exception:
        logger.debug(
            'Could not resolve a soft time limit for the running task; '
            'the guard will honour any soft timeout signal it gets.',
            exc_info=True,
        )
        return None, False


def _body_code(task: Any) -> CodeType | None:
    """The code object the tracer runs as ``task``'s body, if known.

    ``task.run`` at prerun is the callable the tracer built itself
    around, including any wrapper put there by ``autoretry_for`` or by
    sentry-sdk's Celery integration. A wrapper's frame is on the stack
    exactly as long as the body is, so matching it is as good as
    matching the body itself.
    """
    run = getattr(task, 'run', None)
    run = getattr(run, '__func__', run)
    code = getattr(run, '__code__', None)
    return code if isinstance(code, CodeType) else None


def _monitoring_tool() -> int | None:
    """A ``sys.monitoring`` tool id with the body-start callback set.

    Takes the first id no other tool (a debugger, coverage, a
    profiler) holds. ``None`` if every id is taken, in which case the
    body check stays disarmed and signals are honoured as before.
    """
    global _monitoring_tool_id
    if _monitoring_tool_id is None:
        _monitoring_tool_id = -1
        for tool_id in range(6):
            if sys.monitoring.get_tool(tool_id) is not None:
                continue
            try:
                sys.monitoring.use_tool_id(tool_id, 'anthias-soft-timeout')
            except ValueError:  # taken between the check and the claim
                continue
            sys.monitoring.register_callback(
                tool_id, sys.monitoring.events.PY_START, _on_body_start
            )
            _monitoring_tool_id = tool_id
            break
        else:
            logger.debug(
                'No free sys.monitoring tool id; the soft timeout guard '
                'will honour signals that arrive after the task body.'
            )
    return None if _monitoring_tool_id < 0 else _monitoring_tool_id


def _on_body_start(code: CodeType, _offset: int) -> None:
    global _task_body_started
    if code is _task_body_code:
        _task_body_started = True


def _watch_body(code: CodeType | None, watch: bool) -> None:
    """Arm or disarm the body-start callback on ``code``."""
    if code is None:
        return
    tool_id = _monitoring_tool()
    if tool_id is None:
        return
    events = sys.monitoring.events.PY_START if watch else 0
    try:
        sys.monitoring.set_local_events(tool_id, code, events)
    except Exception:
        logger.debug('Could not watch the task body', exc_info=True)


def _on_task_prerun(task: Any = None, **_kwargs: Any) -> None:
    global _task_running, _task_deadline, _task_limit_resolved
    global _task_body_code, _task_body_started
    _watch_body(_task_body_code, watch=False)
    _task_deadline, _task_limit_resolved = _soft_limit_deadline(task)
    _task_body_code = _body_code(task)
    _task_body_started = False
    _watch_body(_task_body_code, watch=True)
    _task_running = True


def _on_task_finished(**_kwargs: Any) -> None:
    global _task_running, _task_deadline, _task_limit_resolved
    global _task_body_code, _task_body_started
    _watch_body(_task_body_code, watch=False)
    _task_running = False
    _task_deadline = None
    _task_limit_resolved = False
    _task_body_code = None
    _task_body_started = False


def _body_has_returned(frame: FrameType | None) -> bool:
    """Whether the running task's body has run and left the stack.

    Absent from the stack is not enough on its own: before the body is
    entered it is absent too, and a signal there is the task's own (see
    ``_task_body_started``).

    Falls open: with no frame, no resolved body code, or no record of
    the body starting there is no way to tell, and the signal is
    honoured as before.
    """
    if frame is None or _task_body_code is None or not _task_body_started:
        return False
    current: FrameType | None = frame
    while current is not None:
        if current.f_code is _task_body_code:
            return False
        current = current.f_back
    return True


def _is_for_an_earlier_job() -> bool:
    """Whether a signal arriving now cannot be for the running body."""
    if not _task_limit_resolved:
        return False
    if _task_deadline is None:
        # No soft limit on this job, so the parent never armed a timer
        # for it. Whatever this signal is, it is not this task's.
        return True
    return monotonic() < _task_deadline - _SOFT_LIMIT_SKEW_S


def guarded_soft_timeout_sighandler(
    signum: int, frame: FrameType | None
) -> None:
    """Raise the soft limit only when there is a task body to interrupt.

    Drop-in replacement for ``billiard.pool.soft_timeout_sighandler``,
    down to the parameter names: the assignment in :func:`install` is
    only type-compatible with billiard's own signature if they match.
    """
    del signum  # a signal handler's argument, unused here

    if _task_running:
        if _is_for_an_earlier_job():
            # Armed for a job this child has already finished and the
            # parent has not yet drained. Interrupting the body that
            # happens to be running now would abort the wrong task.
            logger.warning(
                'Discarded a soft time limit signal that arrived while a '
                'task was running that the signal cannot belong to; it '
                'was armed for an earlier job. This would otherwise have '
                'interrupted the wrong task.'
            )
            return

        if _body_has_returned(frame):
            # The body is done and celery is recording the outcome.
            # See ``_task_body_code`` for what raising here would do.
            logger.warning(
                'Discarded a soft time limit signal that arrived after '
                'the task body had returned, while its result was being '
                'stored. This would otherwise have failed a finished task.'
            )
            return

        raise SoftTimeLimitExceeded()

    # Warning, not exception: this is a diagnosable condition rather
    # than a fault, and at WARNING it reaches journald without the
    # Sentry logging integration (ERROR and above) filing an event --
    # which would just reintroduce the noise this change removes.
    logger.warning(
        'Discarded a soft time limit signal that arrived with no task '
        'running; the job it was armed for had already finished. This '
        'would otherwise have killed the pool child.'
    )


def install() -> None:
    """Arm the guard for this process and every pool child it forks.

    Idempotent, and safe to call from a process that never starts a
    pool (the server imports the task module to enqueue work): it only
    rebinds an attribute and connects two signal receivers.
    """
    import billiard.pool

    if (
        billiard.pool.soft_timeout_sighandler
        is guarded_soft_timeout_sighandler
    ):
        return

    # ``weak=False`` so the receivers survive regardless of what else
    # holds a reference to this module. ``task_success`` is only
    # dispatched when it has receivers at tracer-build time, which
    # connecting here -- before the worker builds any tracer --
    # guarantees.
    task_prerun.connect(_on_task_prerun, weak=False)
    for finished in (task_success, task_failure, task_retry, task_postrun):
        finished.connect(_on_task_finished, weak=False)
    billiard.pool.soft_timeout_sighandler = guarded_soft_timeout_sighandler
