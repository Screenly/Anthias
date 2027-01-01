"""
Django settings for anthias_server.django_project project.

For more information on this file, see
https://docs.djangoproject.com/en/5.2/topics/settings/

For the full list of settings and their values, see
https://docs.djangoproject.com/en/5.2/ref/settings/
"""

import asyncio
import configparser
import errno
import hashlib
import importlib.machinery
import logging
import math
import platform
import secrets
import socket
import sqlite3
import sys
import threading
import time
import zoneinfo
from collections.abc import Iterator
from os import getenv
from pathlib import Path
from typing import Any

import redis.backoff
import redis.exceptions
import redis.retry
import sentry_sdk
from sentry_sdk.integrations.logging import ignore_logger
from sentry_sdk.types import Event, Hint

from anthias_common.version import get_anthias_release
from anthias_server.settings import (
    CONFIG_DIR,
    CONFIG_FILE,
    AnthiasSettings,
)
from anthias_server.settings import settings as device_settings

# django_stubs_ext.monkeypatch() makes Django generic classes
# subscriptable at runtime, and the server side of this repo relies on
# that — anthias_server.app/admin.py defines `class AssetAdmin(admin.ModelAdmin
# [Asset])` at import time, which raises TypeError without the patch.
# Keep the import optional so the viewer image (and any future service
# that doesn't ship django-stubs-ext) can still load this settings
# module; do not remove the patch as a no-op.
try:
    import django_stubs_ext

    django_stubs_ext.monkeypatch()
except ModuleNotFoundError as exc:
    if exc.name != 'django_stubs_ext':
        raise

# Repo root: src/anthias_server/django_project/settings.py → up 3 to repo root.
BASE_DIR = Path(__file__).resolve().parents[3]

# Detect "running under tests" without depending solely on the
# ENVIRONMENT env var. The root conftest.py sets ENVIRONMENT=test via
# os.environ.setdefault, but pytest-django's plugin-time settings load
# can fire before that conftest executes — leaving getenv() blank and
# this module pointed at the production /data path on local pytest
# runs. Detect pytest itself by inspecting argv (covers `pytest ...`,
# `python -m pytest ...`, and `uv run pytest ...`) so the test branch
# is taken regardless of import order. Used by IS_TEST below.
_running_under_pytest = any('pytest' in (a or '') for a in sys.argv)

# The deployment environment: 'development', 'test', or 'production'
# (the default). Everything environment-dependent in this file derives
# from these two names rather than re-reading the env var.
ENVIRONMENT = getenv('ENVIRONMENT', 'production')

# Deliberately not folded into ENVIRONMENT, and deliberately not
# derived from DEBUG:
#
#   * Keeping the argv sniff out of ENVIRONMENT keeps it out of DEBUG.
#     A stray process whose argv mentions pytest must never be able to
#     turn debug error pages on in production.
#   * pytest-django sets settings.DEBUG = False for the duration of a
#     run, so DEBUG is not readable as "is this a test". IS_TEST is
#     computed once at import and cannot be mutated that way.
IS_TEST = ENVIRONMENT == 'test' or _running_under_pytest

# Operators can point crash reporting at their own Sentry project by
# setting SENTRY_DSN, or disable it entirely by setting it to an
# empty string (sentry_sdk treats a falsy DSN as "don't send").
#
# Test AND development runs default to the empty DSN. The unit suite
# is built to run with no external network dependencies (conftest.py
# force-mocks Redis for the same reason), and exceptions raised on
# purpose — by a failing test, or by a developer halfway through a
# feature — must not land in the production Sentry project.
#
# Tagging the event `environment=development` is not sufficient on its
# own. The tag sorts events once they have arrived, but they are
# counted against the organisation's error quota on the way in, where
# they compete with the fleet reports the project exists to collect.
# A half-written branch can be far noisier than any real device, and
# the events are not actionable for anyone but their author, who has
# the traceback in their own terminal already.
#
# The same goes for an operator who opted out of analytics in
# anthias.conf. `analytics_opt_out` is the one switch for everything
# that reports home: GA telemetry (lib/telemetry.py), this, and Sentry
# in the anthias-wifi-connect container, which upgrade_containers.sh
# renders from the same key (bin/analytics_opt_out.sh).
#
# An explicit SENTRY_DSN still wins, so the integration stack — and a
# developer who genuinely wants to exercise the reporting path, or an
# operator reporting to their own Sentry — can opt in deliberately.
_default_sentry_dsn = (
    ''
    if IS_TEST
    or ENVIRONMENT == 'development'
    or device_settings['analytics_opt_out']
    else 'https://bd967e3b72cadc28b293e9a8804714a4@sentry.srly.io/2'
)


def _exception_chain(exc: BaseException | None) -> Iterator[BaseException]:
    """Walk ``exc`` and everything it was raised from.

    Wrappers matter here: channels-redis and kombu re-raise the
    underlying ``redis.exceptions.ConnectionError`` wrapped in their
    own types, so the transient-noise check below has to look at the
    whole ``__cause__``/``__context__`` chain, not just the head.
    """
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        yield exc
        # Mirror traceback rendering: an explicit ``raise ... from
        # None`` sets __suppress_context__, meaning the author
        # deliberately detached the causal chain — don't let a
        # suppressed redis error hide the wrapper exception.
        exc = exc.__cause__ or (
            None if exc.__suppress_context__ else exc.__context__
        )


def _raised_outside_anthias_code(exc: BaseException) -> bool:
    """Whether ``exc``'s traceback contains no Anthias frame at all.

    Used to tell a soft time limit that interrupted *our* code from one
    that landed in third-party teardown after the task body had already
    returned. An exception with no traceback is treated as "unknown" and
    kept, so a missing traceback can never silence a real event.
    """
    tb = exc.__traceback__
    if tb is None:
        return False
    while tb is not None:
        if tb.tb_frame.f_globals.get('__name__', '').startswith('anthias_'):
            return False
        tb = tb.tb_next
    return True


def _is_adhoc_session(argv: list[str] | None = None) -> bool:
    """Whether this process is someone typing code at the device.

    ``python -c '...'``, a script piped to ``python``, the REPL and
    ``manage.py shell`` all load these settings, and with them Sentry,
    as soon as they touch Django. What goes wrong in them is a mistake
    in the code being typed, which the person typing it is already
    looking at: a stale import path (Sentry ANTHIAS-7G), a model
    imported before ``django.setup()`` (ANTHIAS-7T), an ``assert`` in
    a piped script (ANTHIAS-79). None of the services is started this
    way; each runs a file or a module, which Python reports as a path
    in ``argv[0]``. ``-c`` and ``-`` are what Python puts there for
    code passed on the command line or on stdin, and ``''`` for the
    REPL.
    """
    argv = sys.argv if argv is None else argv
    if not argv or argv[0] in ('', '-', '-c'):
        return True
    return (
        Path(argv[0]).name == 'manage.py'
        and len(argv) > 1
        and argv[1] == 'shell'
    )


def _is_late_soft_time_limit(exc: BaseException) -> bool:
    """A celery soft limit that landed after the task body returned.

    Matched by name+module rather than by importing celery: the viewer
    imports this settings module and its image ships no celery.
    """
    cls = type(exc)
    return (
        cls.__name__ == 'SoftTimeLimitExceeded'
        and cls.__module__.split('.')[0] in ('billiard', 'celery')
        and _raised_outside_anthias_code(exc)
    )


def _is_hard_time_limit(exc: BaseException) -> bool:
    """billiard's ``TimeLimitExceeded``: a task killed at its hard limit.

    The same kill is already reported once, by celery's own ERROR log
    line ``Hard time limit (Ns) exceeded for <task>[<id>]``, which names
    the task. This exception is what billiard then hands the request's
    failure handler, which logs it again as ``Task handler raised error:
    TimeLimitExceeded(N)``: a second issue for the same event, with no
    task name and only billiard frames. In Sentry that is ANTHIAS-9
    beside ANTHIAS-A in the old sentry.io project, and ANTHIAS-H beside
    ANTHIAS-K in the self-hosted one the fleet reports to since
    2026.12.1. (Short IDs restarted with the move, so the same ID can
    name different issues; IDs cited before 2026.12.1 are from the
    old project.) Matched by name+module, like the soft limit above.
    """
    cls = type(exc)
    return (
        cls.__name__ == 'TimeLimitExceeded'
        and cls.__module__.split('.')[0] == 'billiard'
    )


# Errors that report the device's storage, not a bug in our code.
#
# A failing SD card answers reads with EIO wherever the bad sectors
# happen to be, and a full one answers writes with ENOSPC wherever the
# next write happens to be. Sentry groups by call site, so one sick
# card opens a new issue for every file it fails on: a package's
# METADATA, a zoneinfo file, an asset being streamed, the web
# certificate state (ANTHIAS-6F / ANTHIAS-77 / ANTHIAS-74 /
# ANTHIAS-7X), none of which has anything to fix at that site.
#
# Bytecode is the same failure seen through the import system. A
# ``.pyc`` whose header still matches its source but whose body is
# cut short or garbled is loaded without question and fails in
# ``marshal``, every start, until the file is replaced (ANTHIAS-7V,
# from a file the image ships and Python never rewrites). So is a
# shipped module the import system could not read, which it reports as
# missing (see ``_vanished_module``).
#
# These are still reported, since a card that is dying is worth
# knowing about, but under one fingerprint per kind of failure, so
# they collect in a few "storage failure" issues instead of spreading
# over many that each look like a bug. They are thinned by the
# repetition throttle under that same key.
#
# The errnos match ``anthias_common.storage_health._classify``: EROFS is
# what every write returns once ext4 has remounted a failing card
# read-only, and a quota running out (EDQUOT) is a full card as far as
# anyone triaging it is concerned.
_STORAGE_FAILURE_ERRNOS = {
    errno.EIO: 'EIO',
    errno.EROFS: 'EROFS',
    errno.ENOSPC: 'ENOSPC',
    errno.EDQUOT: 'ENOSPC',
}
# What ``marshal.loads`` raises for truncated and for garbled data.
_CORRUPT_BYTECODE_MESSAGES = ('marshal data too short', 'bad marshal data')
# SQLite reports the same failures in its own words, with no errno:
# SQLITE_IOERR, SQLITE_FULL and SQLITE_CORRUPT. Django re-raises them
# as its own OperationalError / DatabaseError *from* the sqlite3 one,
# so the cause chain still reaches the message. Without this a failing
# card opened one issue per query site (ANTHIAS-20, ANTHIAS-1T). A
# malformed database is the card having already lost data; there is
# nothing to fix at the query that found it.
_SQLITE_STORAGE_FAILURES = {
    'disk I/O error': 'EIO',
    'database or disk is full': 'ENOSPC',
    'database disk image is malformed': 'corrupt-database',
}
# How ``dlopen`` reports EIO on a shared object; the loader raises it as
# a plain ImportError, so it carries no errno.
_SHARED_OBJECT_EIO_MESSAGE = 'cannot open shared object file: Input/output'
# A circular import names a module that exists, but it is a code bug,
# not a read that failed.
_CIRCULAR_IMPORT_MESSAGE = 'partially initialized module'
# The only two ways the import system itself says a lookup failed. Any
# other ImportError carrying a ``name`` was raised by module code and is
# that module's own failure, whatever the name happens to point at.
_MISSING_MODULE_MESSAGES = ('No module named ', 'cannot import name ')


def _importable_module(name: str) -> bool:
    """Whether the import system finds ``name`` on disk now.

    Looked up without importing anything: through the parent package's
    ``__path__`` when that package is already loaded, and not at all
    when it isn't, so classifying an error never runs module code.
    """
    parent_name = name.rpartition('.')[0]
    search_path = None
    if parent_name:
        parent = sys.modules.get(parent_name)
        search_path = getattr(parent, '__path__', None)
        if search_path is None:
            return False
    try:
        spec = importlib.machinery.PathFinder.find_spec(name, search_path)
    except (ImportError, OSError, ValueError):
        return False
    return spec is not None


def _vanished_module(exc: ImportError) -> bool:
    """Whether ``exc`` says a module is missing that is in fact there.

    The path finder checks a candidate file with a ``stat`` that turns
    any OSError, EIO included, into "not a file". A card that fails one
    read therefore surfaces as ``No module named`` for a module the
    image ships, at whichever import happened to touch the bad block
    (ANTHIAS-Z, ANTHIAS-16, ANTHIAS-1C, ANTHIAS-1G, ANTHIAS-1K, ...).
    Only a module that can be found again by the time the event is
    sent counts: one that is really absent is a packaging bug and keeps
    its own issue.
    """
    message = str(exc)
    if (
        not exc.name
        or not message.startswith(_MISSING_MODULE_MESSAGES)
        or _CIRCULAR_IMPORT_MESSAGE in message
    ):
        return False
    name = exc.name
    name_from = getattr(exc, 'name_from', None)
    if not isinstance(exc, ModuleNotFoundError) and name_from:
        # ``from package import submodule`` where the submodule failed
        # to load reports the package as ``name``.
        name = f'{name}.{name_from}'
    return _importable_module(name)


def _explicit_cause_chain(
    exc: BaseException | None,
) -> Iterator[BaseException]:
    """Walk ``exc`` and its ``__cause__`` links only."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        yield exc
        exc = exc.__cause__


def _storage_failure(exc: BaseException | None) -> str | None:
    """Which storage failure ``exc`` reports, or None for any other error.

    Looks at ``exc`` and what it was explicitly raised from (``raise
    ... from io_error``): an I/O error is often re-raised by whatever
    was reading the file. Unlike the drop rules it does not follow the
    implicit ``__context__``: a different error raised while *handling*
    an I/O error (a bug in a fallback path, say) is its own problem and
    must keep its own issue, not be filed under a hardware fault and
    thinned with every other failing card.
    """
    for link in _explicit_cause_chain(exc):
        if isinstance(link, OSError):
            label = _STORAGE_FAILURE_ERRNOS.get(link.errno or 0)
            if label is not None:
                return label
        if isinstance(link, (EOFError, ValueError)) and str(link).startswith(
            _CORRUPT_BYTECODE_MESSAGES
        ):
            return 'corrupt-bytecode'
        if isinstance(link, sqlite3.DatabaseError):
            label = _SQLITE_STORAGE_FAILURES.get(str(link))
            if label is not None:
                return label
        if isinstance(link, ImportError):
            if _SHARED_OBJECT_EIO_MESSAGE in str(link):
                return 'EIO'
            if _vanished_module(link):
                return 'unreadable-module'
    return None


# Per-issue event throttle.
#
# The project's Sentry quota is finite and is being spent faster than
# it replenishes, which leaves the project blind for most of each
# billing period: errors stop being accepted, and an issue's
# ``lastSeen`` freezes at the day the allowance ran out. "It has not
# recurred since" then means nothing, which is the part that hurts —
# a regression lands and nothing records it.
#
# What spends the quota is not breadth but depth. A device stuck in a
# retry loop repeats one error thousands of times while the rest of
# the fleet contributes a handful each: the worst offender observed
# in a fully recorded day was one board producing 1,761 of an issue's
# 1,762 events, and the second was another board producing 1,063 of
# 1,093. The first copy of that error is worth paying for and so is
# knowing how many devices hit it; the thousandth copy from the same
# board is what crowds out every other issue on the fleet.
#
# So each device counts occurrences per issue over a window and
# keeps the 1st, 2nd, 4th, 8th, 16th, ..., dropping what falls
# between two powers of two. A loop costs O(log n) events instead of
# n — 1,761 becomes 11 — and the magnitude survives the thinning,
# because each kept event carries its true running count in the
# ``throttle.occurrence`` tag. Every device still reports every
# distinct issue it hits, so no issue can be hidden by this; only
# repetition of one already reported is.
#
# The counter lives in redis so it outlasts the container (see
# ``_shared_occurrence``), with the process-local dict below as the
# fallback for when redis cannot answer.
#
# The window has to outlast the loop for that O(log n) to hold, which
# is why it is a day and not an hour. The counter restarts with every
# new window, so a window shorter than the burst charges the full
# 1 + log2(rate) again on each turn: the 1,761-event board above ran
# at ~70/hour for ~25 hours, which an hour-long window bills at 7
# events an hour — about 175, not 11. One day covers every burst
# observed in the fleet, and the budget it has to fit inside is
# 5,000 errors a month (~167/day) for *all* devices together, so the
# difference between 11 and 175 is the difference between fitting and
# spending the month's allowance from a single board.
#
# Longer would thin harder still, but a window is also how quickly a
# recurrence becomes visible again after a fix ships: a day means a
# device that still has the bug tomorrow says so tomorrow.
_SENTRY_THROTTLE_WINDOW_SECONDS = 86400
# Bounds the bookkeeping on a long-lived process. A process producing
# more than this many *distinct* issues within one window has larger
# problems than its quota, and the overflow path only forgets windows,
# which can let more events through but never fewer.
_SENTRY_THROTTLE_MAX_KEYS = 512

_sentry_throttle_lock = threading.Lock()
# key -> (window started at, occurrences counted in that window)
_sentry_throttle_state: dict[tuple[str, ...], tuple[float, int]] = {}


def _throttle_key(event: Event, hint: Hint) -> tuple[str, ...] | None:
    """A stand-in for the Sentry issue this event will group into.

    Sentry fingerprints server-side and the SDK cannot ask it, so this
    approximates the grouping with what grouping itself keys on: the
    exception type plus the innermost Anthias frame (falling back to
    the innermost frame of any kind when our code appears nowhere), or
    for a logging-integration event the logger and the *unformatted*
    message template. Using the template is what keeps "Timed out
    waiting for UP message from <ForkPoolWorker-26>" and the same line
    for worker 27 a single key rather than one per worker.

    Returns ``None`` when neither shape fits, which leaves the event
    unthrottled: a key coarse enough to merge unrelated issues could
    drop a report that has no duplicate anywhere, and this filter must
    never be the reason a real bug goes unseen.
    """
    exc_info = hint.get('exc_info')
    if exc_info:
        # Keyed like its fingerprint, so a failing card is thinned as
        # the one issue it is reported as. Read back from the event
        # rather than reclassified: spotting an unreadable module
        # probes the card, and a second probe may answer differently.
        fingerprint = event.get('fingerprint')
        if fingerprint and fingerprint[0] == 'storage-failure':
            return tuple(fingerprint)
        exc_type, _, tb = exc_info
        innermost = ''
        anthias_frame = ''
        while tb is not None:
            module = tb.tb_frame.f_globals.get('__name__', '')
            innermost = f'{module}:{tb.tb_frame.f_code.co_name}'
            # Prefer the innermost frame of *ours*: the third-party
            # frames below it (django's cursor plumbing, redis' socket
            # read) are shared by otherwise unrelated failures.
            if module.startswith('anthias_'):
                anthias_frame = innermost
            tb = tb.tb_next
        return (
            'exc',
            exc_type.__module__,
            exc_type.__qualname__,
            anthias_frame or innermost,
        )
    record = hint.get('log_record')
    if record is not None:
        return ('log', record.name, str(record.msg)[:200])
    return None


def _evict_throttle_keys(now: float) -> None:
    """Expired windows first, then the oldest, until back under the cap.

    The caller holds ``_sentry_throttle_lock``.
    """
    for key, (window_start, _) in list(_sentry_throttle_state.items()):
        if now - window_start >= _SENTRY_THROTTLE_WINDOW_SECONDS:
            del _sentry_throttle_state[key]
    excess = len(_sentry_throttle_state) - _SENTRY_THROTTLE_MAX_KEYS
    if excess <= 0:
        return
    by_age = sorted(
        _sentry_throttle_state,
        key=lambda key: _sentry_throttle_state[key][0],
    )
    for key in by_age[:excess]:
        del _sentry_throttle_state[key]


def _local_occurrence(key: tuple[str, ...]) -> int:
    """``key``'s running count in this process's window.

    The fallback for when redis cannot answer — see
    ``_shared_occurrence`` for why that is not the normal path.
    """
    # Monotonic: a device that has never had a clock sync can step its
    # wall clock by years the moment NTP lands, which would otherwise
    # expire or freeze every window at once.
    now = time.monotonic()
    with _sentry_throttle_lock:
        window_start, count = _sentry_throttle_state.get(key, (now, 0))
        if now - window_start >= _SENTRY_THROTTLE_WINDOW_SECONDS:
            window_start, count = now, 0
        count += 1
        _sentry_throttle_state[key] = (window_start, count)
        if len(_sentry_throttle_state) > _SENTRY_THROTTLE_MAX_KEYS:
            _evict_throttle_keys(now)
    return count


# Where the counters live.
#
# A process-local dict forgets everything when the process goes away,
# and the issues that spend the most quota are exactly the ones that
# end in the process going away. A board whose webview will not start
# raises ``WebviewLaunchError`` out of the viewer's retry loop, the
# container exits, and the restart comes back to an empty dict: every
# restart pays full price for occurrence 1 and the powers-of-two
# thinning never engages at all. In the last fully recorded window the
# launch-failure issues (ANTHIAS-D / F / 1W / 1C / 4V) were an eighth
# of everything accepted, from a handful of boards in that loop.
#
# Redis outlives those restarts — it is the broker, the channel layer
# and the viewer's signalling bus, and the telemetry cooldown is kept
# there for this same reason — so the count goes there and the window
# becomes the key's TTL. That also makes the window per *device*
# rather than per process, which is the unit the quota is really spent
# in: server, celery and viewer looping on one issue now share a
# budget instead of each being allowed their own.
_SENTRY_THROTTLE_REDIS_PREFIX = 'sentry-throttle:'
# before_send runs inline on whichever thread is reporting, so a sick
# redis must not stall it: short leash on the socket, and a failure
# parks redis for a cooldown rather than being retried per event.
_SENTRY_THROTTLE_REDIS_TIMEOUT = 0.5
_SENTRY_THROTTLE_REDIS_RETRY_AFTER = 60.0

_sentry_throttle_redis: 'redis.Redis | None' = None
_sentry_throttle_redis_blocked_until = 0.0


def _throttle_redis() -> 'redis.Redis | None':
    """The device's redis handle, or ``None`` while it looks unusable.

    Built straight from ``redis.Redis`` rather than through
    ``anthias_common.utils.connect_to_redis``: this module has to stay
    import-light (importing anthias_common.utils here crashes
    django-stubs' mypy plugin in CI's slim environment), and the
    helper sets no timeouts, which this path cannot do without.
    """
    global _sentry_throttle_redis
    if IS_TEST:
        # The unit suite runs with no redis at all. conftest mocks the
        # shared helper, which this deliberately does not go through,
        # so opt out explicitly rather than connect to nothing.
        return None
    if time.monotonic() < _sentry_throttle_redis_blocked_until:
        return None
    if _sentry_throttle_redis is None:
        _sentry_throttle_redis = redis.Redis(
            host=getenv('REDIS_HOST', 'redis'),
            port=6379,
            db=0,
            decode_responses=True,
            socket_timeout=_SENTRY_THROTTLE_REDIS_TIMEOUT,
            socket_connect_timeout=_SENTRY_THROTTLE_REDIS_TIMEOUT,
            # redis-py retries a failed connection three times with
            # backoff by default, which turns the half-second leash
            # above into a ~4s stall on the reporting thread — long
            # enough to matter inside a celery task's soft limit. One
            # attempt is all this needs: the cooldown below is what
            # handles a redis that stays down.
            retry=redis.retry.Retry(redis.backoff.NoBackoff(), 0),
        )
    return _sentry_throttle_redis


def _shared_occurrence(key: tuple[str, ...]) -> int | None:
    """``key``'s running count in the device-wide window.

    ``None`` means redis could not answer and the caller should fall
    back to the in-process counter — a throttle must never be the
    reason an event is lost, and a device whose redis is down is
    already having a worse day than its quota.

    ``SET NX EX`` before ``INCR``, pipelined into one round trip, so
    the counter can never exist without a TTL. ``INCR`` then
    ``EXPIRE`` would leave a key that never expires if the process
    died between the two, silencing that issue on that device for
    good; losing an increment instead costs one extra reported event.
    """
    global _sentry_throttle_redis_blocked_until
    client = _throttle_redis()
    if client is None:
        return None
    digest = hashlib.sha256(
        '\0'.join(key).encode('utf-8', 'replace')
    ).hexdigest()
    try:
        pipe = client.pipeline(transaction=False)
        pipe.set(
            _SENTRY_THROTTLE_REDIS_PREFIX + digest,
            0,
            nx=True,
            ex=_SENTRY_THROTTLE_WINDOW_SECONDS,
        )
        pipe.incr(_SENTRY_THROTTLE_REDIS_PREFIX + digest)
        count = pipe.execute()[-1]
    except Exception:
        # Deliberately not logged above debug: the logging integration
        # would turn an ERROR raised here into another event, decided
        # by this same function. Redis being unreachable is already
        # filtered as expected noise further up.
        _sentry_throttle_redis_blocked_until = (
            time.monotonic() + _SENTRY_THROTTLE_REDIS_RETRY_AFTER
        )
        return None
    return int(count)


def _throttled(event: Event, hint: Hint) -> bool:
    """Whether this event is a suppressed repeat; counts it either way.

    Occurrences 1, 2, 4, 8, ... within the window survive; the ones in
    between are dropped. A survivor past the first is tagged with the
    running count, so the repetition the throttle removed is still
    legible on the event that did get through.
    """
    key = _throttle_key(event, hint)
    if key is None:
        return False
    count = _shared_occurrence(key)
    if count is None:
        count = _local_occurrence(key)
    # ``n & (n - 1)`` is zero exactly on the powers of two.
    if count & (count - 1):
        return True
    if count > 1:
        tags = event.setdefault('tags', {})
        # The protocol also allows a list of pairs; the SDK only ever
        # builds the mapping, so skip the tag rather than guess.
        if isinstance(tags, dict):
            tags['throttle.occurrence'] = str(count)
    return False


def _sentry_before_send(event: Event, hint: Hint) -> Event | None:
    """Drop events that report expected transient states, not bugs.

    The classes of noise dropped here, each observed fleet-wide:

      * ``redis.exceptions.ConnectionError`` AND
        ``redis.exceptions.TimeoutError`` (plus subclasses and
        anything raised from one) — redis restarts after its
        container recycles or before its DNS name resolves during
        compose startup. ``ConnectionError`` is a refusal/reset;
        ``TimeoutError`` is the same outage when the socket hangs
        instead of refusing, and in redis-py the two are *siblings*
        under ``RedisError``, not parent/child — so both must be
        named explicitly (a post-deploy event slipped through on the
        TimeoutError branch: Sentry ANTHIAS-1B). Every consumer
        already self-heals: celery's consumer reconnects with
        backoff, the viewer's reporter loop retries on its next tick,
        and Channels re-establishes on the next WebSocket frame. A
        *persistent* redis outage still surfaces — the device stops
        working and the watchdog restart loop is visible in balena —
        but a 5-second blip is not worth an event per process (Sentry
        ANTHIAS-M / ANTHIAS-K / ANTHIAS-H / ANTHIAS-J / ANTHIAS-1B).
      * ``asyncio.CancelledError`` — an HTTP client hanging up
        mid-request under ASGI; Django/uvicorn cancel the handler by
        design (Sentry ANTHIAS-N).
      * ``AuthSettingsError`` — an operator-facing validation failure
        from the settings-save flow (mismatched/incorrect password,
        a taken username, a too-weak password). It is expected input
        validation, not a bug: the message is already shown to the
        operator and the next attempt self-corrects. The save views
        now log it at warning rather than ``logger.exception`` so it
        never reaches the logging integration in the first place; this
        is the backstop for any other path that logs it as an error
        (Sentry ANTHIAS-3D).
      * ``socket.gaierror`` — DNS resolution failing because the
        device is offline (captive network, upstream outage, no
        uplink at all). Being offline is a routine operating state
        for a signage device, and a DNS-less box otherwise burns an
        event per attempted external call — 253/day from a single
        pi3-64, mostly via asyncio's "Future exception was never
        retrieved" error log (Sentry ANTHIAS-3G). Chain-checked like
        the redis errors because requests wraps it several layers
        deep (urllib3 ``NameResolutionError`` →
        ``requests.ConnectionError``).
      * yt-dlp ``DownloadError`` — a YouTube/remote-video download that
        failed (network timeout, geo-block, private/deleted video, bad
        URL). None of these are Anthias bugs, and the download task's
        ``on_failure`` already records ``metadata.error_message`` so the
        asset renders a "Failed" pill with the reason — the operator
        gets the feedback without a Sentry page (Sentry ANTHIAS-3T).
        Matched by name+module so we don't import yt_dlp here.
      * ``RuntimeError: Response content shorter than Content-Length`` —
        a client that hangs up mid-response while Django's ASGI handler
        is still streaming a static file (WhiteNoise serving e.g. the
        splash SVG as the viewer navigates away). Django declared a
        Content-Length from the file size, then the transfer is cut
        short by the disconnect — a broken pipe, not a truncated file.
        Same client-disconnect class as ``CancelledError`` above, but it
        surfaces as a bare ``RuntimeError``, so it's matched by message
        text to avoid swallowing unrelated RuntimeErrors.

        Note the message: uvicorn raises *shorter* when the body ends
        early and *longer* when it overruns the header, and only the
        first is the client-disconnect case described above. This rule
        was originally credited with ANTHIAS-37, which is the *longer*
        variant and so never matched it — a real overrun is a bug in
        whatever produced the response, not noise, and must keep
        reporting. ANTHIAS-37's own cause (a restore rewriting an asset
        in place under a live ``FileResponse``) is fixed at the source
        in ``backup_helper._extract_asset_atomically``.
      * ``SoftTimeLimitExceeded`` **with no Anthias frame anywhere in
        its traceback** — celery arms the soft-limit timer for the whole
        job, not just the task body, so a task that finishes a hair
        under its budget can still take the signal during teardown. The
        two observed landing sites are celery's ``on_task_postrun``
        fixup (``close_cache``) and billiard's idle ``workloop`` waiting
        for its next job. Neither is inside Anthias code, so no task
        handler can catch them and nothing was interrupted — the task
        had already returned its result. A soft limit that really did
        cut a task short has our frames in the traceback and still
        reports (Sentry ANTHIAS-45 / ANTHIAS-5Y). Matched by
        name+module, like the yt-dlp case above, so this module does not
        import celery — the viewer imports these settings and its image
        ships no celery. This one rule is applied to the head exception
        only rather than down the chain; see the comment at the check.

      * billiard ``TimeLimitExceeded`` as the head exception — the
        second report of a task killed at its hard limit. The kill
        itself still reports once, through celery's "Hard time limit
        exceeded" log line, which names the task (Sentry ANTHIAS-9 /
        ANTHIAS-A on sentry.io, ANTHIAS-H / ANTHIAS-K self-hosted). See
        ``_is_hard_time_limit``.

      * Anything from an ad-hoc session (``python -c``, a script on
        stdin, the REPL, ``manage.py shell``): see ``_is_adhoc_session``.
        Checked first, on log-only events too.

    Storage failures (EIO, ENOSPC, corrupt bytecode and a malformed
    SQLite database, see
    ``_storage_failure``) are never dropped but fingerprinted into one
    issue per kind, so a failing card stops opening an issue per file.
    They are classified before the other rules above run and bypass
    them (only the ad-hoc session check comes first): a dying card that surfaces wrapped in, or while handling, one
    of the noise classes (a short static-file response, a cancelled
    request) is still a dying card.

    Anything that survives all of the above is a real report, and is
    then passed through the repetition throttle (``_throttled``),
    which thins one device's retry loop down to the powers of two so
    a single looping board cannot spend the fleet's whole monthly
    quota. That gate runs last, on log-only events too.
    """
    # Imported lazily — this runs only when an event is about to send,
    # well after Django is configured, and avoids an import cycle at
    # settings-module load. ``lib.auth`` only pulls stdlib at import
    # time, so the cost is a cached module lookup.
    from anthias_server.lib.auth import AuthSettingsError

    if _is_adhoc_session():
        return None
    exc_info = hint.get('exc_info')
    if not exc_info:
        return None if _throttled(event, hint) else event
    # Classified before the drop rules, and exempt from them. Those
    # rules match anywhere in the chain, so an EIO that a file read
    # raised and the ASGI handler then reported as a short response, or
    # one hit while handling a cancelled request, would otherwise be
    # discarded as client noise. The fingerprint and the throttle keep
    # what this lets through to one bounded issue per kind.
    storage_failure = _storage_failure(exc_info[1])
    if storage_failure is not None:
        event['fingerprint'] = ['storage-failure', storage_failure]
        tags = event.setdefault('tags', {})
        if isinstance(tags, dict):
            tags['storage_failure'] = storage_failure
        return None if _throttled(event, hint) else event
    transient_redis = (
        redis.exceptions.ConnectionError,
        redis.exceptions.TimeoutError,
    )
    # Checked on the head exception only, deliberately unlike every
    # rule below it. The late-delivery case is always an *unwrapped*
    # ``SoftTimeLimitExceeded`` logged by celery or billiard itself. If
    # Anthias ever catches one and raises its own error from it, that
    # wrapper is a real bug: walking the chain would discard the report
    # on the strength of its cause, which is the one failure mode a
    # before_send filter must never have.
    if _is_late_soft_time_limit(exc_info[1]):
        return None
    # Head only as well: the hard-limit kill is reported by celery's
    # own log line (see ``_is_hard_time_limit``), and an Anthias error
    # raised from one would be a different report.
    if _is_hard_time_limit(exc_info[1]):
        return None
    for exc in _exception_chain(exc_info[1]):
        if isinstance(exc, asyncio.CancelledError):
            return None
        if isinstance(exc, transient_redis):
            return None
        if isinstance(exc, AuthSettingsError):
            return None
        if isinstance(exc, socket.gaierror):
            return None
        if isinstance(exc, RuntimeError) and (
            'Response content shorter than Content-Length' in str(exc)
        ):
            return None
        exc_cls = type(exc)
        if exc_cls.__name__ == 'DownloadError' and (
            exc_cls.__module__ == 'yt_dlp'
            or exc_cls.__module__.startswith('yt_dlp.')
        ):
            return None
    # The repetition throttle is the last gate deliberately: noise
    # dropped above is not a report at all and must not spend a key's
    # budget, or a loop of filtered redis blips would throttle the one
    # real error raised alongside it.
    return None if _throttled(event, hint) else event


# celery's consumer, the embedded beat scheduler, and the redis
# result backend all log every broker/backend reconnect attempt at
# ERROR ("consumer: Cannot connect to redis://..., Trying again in
# 6.00 seconds" / "beat: Connection error: ..., Trying again in 2.0
# seconds" / "Connection to Redis lost: Retry (4/20) in 1.00
# second.") while they retry on their own — same expected-transient
# rationale as the before_send filter above, but these arrive as log
# messages rather than exceptions, so they have to be silenced at the
# logger. (Sentry ANTHIAS-K / ANTHIAS-P / ANTHIAS-2E.)
ignore_logger('celery.worker.consumer.consumer')
ignore_logger('celery.beat')
ignore_logger('celery.backends.redis')
# The async result backend logs "Retry limit exceeded while trying to
# reconnect to the Celery result store backend. The Celery application
# must be restarted." at a fatal level when redis stays unreachable
# past its reconnect budget — the same transient-redis outage as the
# loggers above, just from the result-backend's polling side. It self-
# heals once redis returns (celery re-establishes on the next result
# fetch); a persistent outage still surfaces via the watchdog restart
# loop. (Sentry ANTHIAS-3X.)
ignore_logger('celery.backends.asynchronous')
# A device exposed to the internet gets a steady drip of background
# scanners and bots hitting it with a bogus/spoofed Host header
# ("Invalid HTTP_HOST header: '141.212.44.121/..'"). Django rejects the
# request with a 400 and logs it at ERROR to ``django.security.
# DisallowedHost``, which the logging integration then turns into a
# Sentry event. It is neither an Anthias bug nor actionable — the
# request never reaches a view — so silence the logger, exactly as
# Django's own docs suggest for this well-known noise source. (Sentry
# ANTHIAS-2A.)
ignore_logger('django.security.DisallowedHost')


def get_sentry_release() -> str | None:
    """CalVer release, postfixed with the build's short git hash.

    The CalVer alone proved ambiguous in the field: a balena OTA
    deploy from master ships new code while pyproject still carries
    the last tagged version, so events from pre- and post-deploy
    builds were indistinguishable in the 2026.6.2 audit.
    ``GIT_SHORT_HASH`` is baked into every image by
    tools/image_builder (the same hash the docker tag carries), which
    pins each event to the exact build. ``+`` is semver
    build-metadata syntax and Sentry handles it natively. Falls back
    to the bare CalVer when the env is absent (host/dev runs), or
    ``None`` when the version itself is unknown so Sentry doesn't
    record a bogus '' release.
    """
    release = get_anthias_release()
    if not release:
        return None
    git_short_hash = getenv('GIT_SHORT_HASH')
    if git_short_hash:
        return f'{release}+{git_short_hash}'
    return release


sentry_sdk.init(
    dsn=getenv('SENTRY_DSN', _default_sentry_dsn),
    before_send=_sentry_before_send,
    # Same value the DEBUG flag below keys off: 'development', 'test',
    # or 'production' (the default) — lets dev events be filtered out
    # in Sentry. (Test runs don't send at all — see the DSN default
    # above.)
    environment=ENVIRONMENT,
    # CalVer (pyproject [project].version, via the same helper the
    # System Info page and v2 info API use) plus the image's git
    # short hash — see get_sentry_release above.
    release=get_sentry_release(),
    # Request headers and user IPs are PII. Attach them only when the
    # operator hasn't opted out of analytics in anthias.conf — the
    # same knob that gates GA telemetry (see lib/telemetry.py) and
    # the default DSN above. With the default DSN an opt-out sends
    # nothing at all; this still matters when SENTRY_DSN points at the
    # operator's own project. See
    # https://docs.sentry.io/platforms/python/data-management/data-collected/
    send_default_pii=not device_settings['analytics_opt_out'],
)


def get_board_model(model_file: str = '/proc/device-tree/model') -> str:
    """Host board model from the device tree, '' when unavailable.

    x86 hosts have no device tree; boards that have one expose the
    model as a NUL-terminated UTF-8 string.

    Read through ``device_helper.read_firmware_file`` like every other
    firmware string, so the bound and the sanitising are shared rather
    than reimplemented here: a Sentry tag is one more sink for a value
    we don't author. The import is function-local and ``device_helper``
    has no imports of its own, so settings load stays as light as it
    was.

    Note this reads '' in the server container on *every* board:
    ``/proc/device-tree`` resolves to ``/sys/firmware/devicetree/base``
    and Docker masks ``/sys/firmware`` in unprivileged containers, so
    the Sentry ``board_model`` tag is only populated where the tree is
    readable (the host, the privileged viewer). Reading the
    host_agent's Redis key instead is not an option here — settings
    load must stay import-light and can't block on a Redis that may
    not be up yet — so triage should lean on ``device_type`` /
    ``kernel_machine`` for server-side events.
    """
    from anthias_common.device_helper import read_firmware_file

    return read_firmware_file(model_file)


# Board / kernel context for fleet triage. Events are sent from inside
# a container, so Sentry's stock OS detection never sees the host —
# which made the armv7 webview-crash cohort (ANTHIAS-D / ANTHIAS-F)
# impossible to segment: the same Qt5/armhf viewer image behaves
# differently under a 32-bit and a 64-bit host kernel, and nothing on
# the event said which one the device boots. A container shares the
# host kernel, so platform.release()/machine() report the host
# values; DEVICE_TYPE is baked into the image at build time (pi1 /
# pi2 / pi3 / pi3-64 / pi4-64 / x86 / ...).
sentry_sdk.set_tag('device_type', getenv('DEVICE_TYPE') or 'unknown')
sentry_sdk.set_tag('kernel_release', platform.release())
sentry_sdk.set_tag('kernel_machine', platform.machine())


def is_balena_deploy() -> bool:
    """True when running under balenaOS.

    Same check as ``anthias_common.utils.is_balena_app`` (the BALENA
    env var the balena supervisor injects), inlined rather than
    imported: pulling anthias_common.utils into this module would
    drag sh/requests/redis into every Django settings load, which the
    slim environment django-stubs' mypy plugin runs under can't
    satisfy.
    """
    return bool(getenv('BALENA'))


# balena vs plain docker-compose installs differ operationally
# (supervisor-managed restarts, no depends_on conditions, journald
# unavailable) — segmenting by deployment kind tells the triage
# which playbook applies.
sentry_sdk.set_tag('balena', 'true' if is_balena_deploy() else 'false')
_board_model = get_board_model()
if _board_model:
    sentry_sdk.set_tag('board_model', _board_model)


# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/5.2/howto/deployment/checklist/


# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = ENVIRONMENT in ['development', 'test']


def _ensure_secret_key(conf: AnthiasSettings) -> str:
    """Return the persisted secret key, generating it on first start.

    The viewer imports these settings too, as an unprivileged user. On
    a fresh install it can get here before the server has written its
    key, with an ``anthias.conf`` the root server created after the
    viewer's start-up chown, so it can't save one (Sentry ANTHIAS-1:
    the viewer crash-looped on ``PermissionError``). That process gets
    whatever key the server has written by now, or failing that a
    key of its own for this run. The server, which runs as root and
    owns the file, is the one that persists it, and the viewer picks
    it up the next time it reloads its settings.
    """
    if conf.get('django_secret_key'):
        return str(conf['django_secret_key'])
    # token_urlsafe: no characters that string interpolation trips on.
    generated = secrets.token_urlsafe(50)
    conf['django_secret_key'] = generated
    try:
        conf.save()
    except PermissionError as exc:
        conf.load()
        if not conf.get('django_secret_key'):
            conf['django_secret_key'] = generated
        logging.getLogger(__name__).warning(
            'Could not save a new secret key to %s (%s); using one for '
            'this process until the server writes it.',
            conf.conf_file,
            exc.strerror,
        )
    return str(conf['django_secret_key'])


if not DEBUG:
    SECRET_KEY = _ensure_secret_key(device_settings)
else:
    # SECURITY WARNING: keep the secret key used in production secret!
    SECRET_KEY = (
        'django-insecure-7rz*$)g6dk&=h-3imq2xw*iu!zuhfb&w6v482_vs!w@4_gha=j'
    )

# Anthias is a local-network signage device with no fixed public
# hostname — the device is reached by LAN IP, mDNS name, or the
# operator's chosen DNS entry. The default of '*' preserves that
# flexibility but is permissive against DNS-rebinding attacks where a
# malicious page rebinds an attacker-controlled hostname to the
# device's IP. Operators on hardened LANs can opt into a strict
# allowlist by setting the ALLOWED_HOSTS env var (comma-separated;
# include the LAN IP / mDNS name / etc.).
ALLOWED_HOSTS = [
    h.strip() for h in getenv('ALLOWED_HOSTS', '*').split(',') if h.strip()
]

# CSRF_TRUSTED_ORIGINS handles the case where a reverse proxy serves
# Anthias under a hostname different from the upstream Host the device
# sees — IIS ARR with preserveHostHeader=false is the canonical
# example (issue #2900): the browser sends
# ``Origin: https://signage.example.com`` while uvicorn sees
# ``Host: anthias.localdomain``, so neither Django's stock
# host-and-scheme check nor the same-host fallback in
# SameHostOriginCsrfMiddleware can recognise the request as
# same-origin. The operator opts in by listing the public origins they
# actually serve Anthias under, e.g.
# ``CSRF_TRUSTED_ORIGINS=https://signage.example.com``.
#
# A wildcard scheme like ``https://*`` is not accepted by Django and
# isn't useful here — operators who proxy under a single fixed
# hostname per device just list that one origin. Default is empty;
# the same-host fallback continues to cover plain LAN / Caddy-sidecar
# deployments where the proxy preserves Host upstream.
CSRF_TRUSTED_ORIGINS = [
    o.strip()
    for o in getenv('CSRF_TRUSTED_ORIGINS', '').split(',')
    if o.strip()
]


# Application definition

# Apps every Django consumer needs: ORM access to the Asset model,
# plus the contenttypes + auth tables those models implicitly depend
# on. Loaded by every service that calls django.setup() — server,
# celery, viewer, test.
INSTALLED_APPS = [
    'anthias_server.app.apps.AnthiasAppConfig',
    'django.contrib.contenttypes',
    'django.contrib.auth',
]

# Apps only the HTTP-serving services need (REST API, OpenAPI schema,
# Channels for WebSockets, the admin UI, sessions/messages, static
# files, DB backups). The viewer never serves HTTP, so it skips these
# at django.setup() time and the viewer image doesn't have to ship
# the packages they live in. Server/celery/test images are unaffected.
if getenv('ANTHIAS_SERVICE') != 'viewer':
    INSTALLED_APPS += [
        'channels',
        'drf_spectacular',
        'rest_framework',
        'anthias_server.api.apps.ApiConfig',
        'anthias_server.controller.apps.ControllerConfig',
        'django.contrib.admin',
        'django.contrib.humanize',
        'django.contrib.sessions',
        'django.contrib.messages',
        'django.contrib.staticfiles',
        'dbbackup',
    ]

# Sonar's S4502 ("disabling CSRF protection") fires on the MIDDLEWARE
# list because it pattern-matches the literal ``CsrfViewMiddleware``
# class name and doesn't see one. SameHostOriginCsrfMiddleware (see
# src/anthias_server/lib/csrf.py) is a subclass of
# ``django.middleware.csrf.CsrfViewMiddleware``, so CSRF protection
# is still wired in — the rule's a false positive. NOSONAR on the
# closing bracket where S4502 actually raises its issue.
MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    # Multi-screen: on a managed screen's :8443 site, only its
    # controller's (unrevoked) client certificate gets through. A no-op
    # for every other request. See anthias_server/lib/management.py.
    'anthias_server.lib.management.M2MClientCertMiddleware',
    # Fault-tolerant subclass of whitenoise's middleware: its startup
    # scan of STATIC_ROOT survives unreadable entries (a corrupted SD
    # card raising EUCLEAN bricked a device into a uvicorn crash-loop
    # — Sentry ANTHIAS-Y). See anthias_server/lib/whitenoise.py.
    'anthias_server.lib.whitenoise.ResilientWhiteNoiseMiddleware',
    # Multi-screen: a managed screen's web interface (80/443) only
    # shows "Managed by …" (and sign-in); its controller manages it.
    # After WhiteNoise so that page still gets its stylesheets.
    'anthias_server.lib.management.ManagedUILockdownMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    # Picks the interface language per request (language cookie set by
    # the Settings picker, then Accept-Language, then LANGUAGE_CODE).
    # After sessions and before CommonMiddleware, as Django requires.
    # Leaves /api/ in LANGUAGE_CODE. See anthias_server/lib/i18n.py.
    'anthias_server.lib.i18n.AnthiasLocaleMiddleware',
    # Re-resolve + activate the operator-selected timezone per request
    # so a Settings change is live without a restart. After sessions so
    # request teardown order is predictable; before the view runs.
    'anthias_server.lib.timezone.TimezoneActivationMiddleware',
    'django.middleware.common.CommonMiddleware',
    'anthias_server.lib.csrf.SameHostOriginCsrfMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]  # NOSONAR

ROOT_URLCONF = 'anthias_server.django_project.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.template.context_processors.i18n',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

ASGI_APPLICATION = 'anthias_server.django_project.asgi.application'

CHANNEL_LAYERS = {
    'default': {
        'BACKEND': 'channels_redis.core.RedisChannelLayer',
        'CONFIG': {
            # channels_redis polls each channel with a blocking BZPOPMIN
            # whose server-side timeout is brpop_timeout (5s). redis-py
            # 8.0.1 introduced a default 5s async socket read timeout
            # (DEFAULT_SOCKET_TIMEOUT = 5); with no override the blocking
            # read inherits it and an empty 5s poll races the socket
            # timeout, raising "Timeout reading from redis:6379" on every
            # cycle of an open WebSocket (issue #3228).
            #
            # Keep a read timeout so a genuinely dead redis connection is
            # still detected, but set it well above the 5s poll so it
            # cannot race: 15s = 3x brpop_timeout, leaving margin for a
            # slow / memory-pressured board to return the empty poll
            # before the socket read gives up.
            'hosts': [
                {
                    'host': getenv('REDIS_HOST', 'redis'),
                    'port': 6379,
                    'socket_timeout': 15,
                }
            ],
        },
    },
}


# Database
# https://docs.djangoproject.com/en/5.2/ref/settings/#databases

# In test mode the DB path defaults to a repo-local file so the suite
# runs without Docker / without writable `/data`. CI containers can
# preserve their existing layout by exporting
# `ANTHIAS_TEST_DB_PATH=/data/.anthias/test.db` (see
# docker-compose.test.yml).
if IS_TEST:
    db_path = getenv('ANTHIAS_TEST_DB_PATH') or str(
        BASE_DIR / '.anthias-test.db'
    )
else:
    db_path = '/data/.anthias/anthias.db'

# Integration tests drive the live anthias-server container in
# docker-compose.test.yml. The test process and the server live in
# different containers but must share DB state — the test asserts on
# `Asset.objects.all()` after the server persists an uploaded file.
# Without TEST.NAME, pytest-django defaults to an in-memory SQLite, so
# writes from the server never reach the test process. Pinning
# TEST.NAME to the same path keeps both ends on one DB; the
# `transaction=True` marker truncates between tests, which is safe
# because the test DB is throwaway.
#
# ONLY set TEST.NAME for the integration step. The unit step runs
# under `pytest -n auto`; pinning every worker to the same SQLite
# file would cause `database is locked` and cross-worker leakage.
# Without TEST.NAME, pytest-django gives each xdist worker its own
# `:memory:` DB, which is what we want for unit runs.
# .github/workflows/test-runner.yml exports ANTHIAS_INTEGRATION_TEST=1
# only for the `pytest -m integration` step.
# Three processes share this SQLite file across containers (uvicorn,
# the celery worker, the viewer — they bind-mount the same
# ~/.anthias). The stock rollback journal allows exactly one writer
# and blocks readers while a write transaction is open, and the stock
# busy timeout is 0 — so a celery sweep UPDATE landing while the
# viewer reads its asset list raised ``OperationalError: database is
# locked`` immediately instead of waiting (Sentry ANTHIAS-C/E/G).
#
#   * ``timeout`` — sqlite's busy handler: wait up to 20s for a lock
#     instead of failing on the spot. Longer than any transaction
#     Anthias runs (the writes are single-row UPDATEs; the longest
#     holder is the startup ``migrate``/``dbbackup`` pass).
#   * ``synchronous=NORMAL`` — the recommended pairing with WAL;
#     FULL's per-commit fsync cost buys nothing extra under WAL on
#     a power-loss-prone SD card (WAL commits are crash-safe at
#     NORMAL; worst case is losing the very last commit).
#   * ``transaction_mode=IMMEDIATE`` — take the write lock at
#     transaction start so two writers queue on the busy handler
#     instead of deadlocking mid-transaction on the read→write lock
#     upgrade (those fail instantly, ignoring the busy timeout).
#
# ``journal_mode=WAL`` is deliberately NOT here. It is a property of
# the database file rather than of a connection, and asserting it per
# connect made the *un*converted case fatal: the switch takes an
# exclusive lock, so with three processes on the file it blocked for
# the whole busy timeout and then raised ``OperationalError: database
# is locked`` out of ``get_new_connection`` — before Django owns the
# connection, so the request 500s and the half-built sqlite handle
# leaks an fd (Sentry ANTHIAS-38, and the ANTHIAS-62/63 EMFILE that
# followed it on the same device). ``lib.sqlite_journal`` performs the
# conversion once per process at startup instead, where a refusal is
# survivable; the busy timeout above is what keeps a database that is
# still on the rollback journal usable meanwhile.
#
# Unit runs (pytest-django's per-worker ``:memory:`` DBs) accept the
# remaining pragma harmlessly.
_db_default: dict[str, Any] = {
    'ENGINE': 'django.db.backends.sqlite3',
    'NAME': db_path,
    'OPTIONS': {
        'timeout': 20,
        'init_command': 'PRAGMA synchronous=NORMAL;',
        'transaction_mode': 'IMMEDIATE',
    },
}
if getenv('ANTHIAS_INTEGRATION_TEST') == '1':
    _db_default['TEST'] = {'NAME': db_path}

DATABASES = {'default': _db_default}


# Password validation
# https://docs.djangoproject.com/en/5.2/ref/settings/#auth-password-validators
AUTH_MODULE_PREFIX = 'django.contrib.auth.password_validation'
AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': f'{AUTH_MODULE_PREFIX}.UserAttributeSimilarityValidator',
    },
    {
        'NAME': f'{AUTH_MODULE_PREFIX}.MinimumLengthValidator',
    },
    {
        'NAME': f'{AUTH_MODULE_PREFIX}.CommonPasswordValidator',
    },
    {
        'NAME': f'{AUTH_MODULE_PREFIX}.NumericPasswordValidator',
    },
]


# Internationalization
# https://docs.djangoproject.com/en/5.2/topics/i18n/

# English is the source language: every msgid in the catalogs is the
# English text, so `en` needs no catalog of its own. To add a language,
# list it here and follow "Translations" in
# website/content/docs/developer-documentation.md.
LANGUAGE_CODE = 'en'

# Names are the language's own name for itself (an English speaker
# finds "English", an Esperanto speaker finds "Esperanto"), so they are
# deliberately not wrapped in gettext.
LANGUAGES = [
    ('en', 'English'),
    ('de', 'Deutsch'),
    ('eo', 'Esperanto'),
    ('es', 'Español'),
    ('fr', 'Français'),
    ('pt-br', 'Português Brasileiro'),
]

USE_I18N = True

# One catalog per domain for the whole server: `django` (templates and
# Python) and `djangojs` (the TypeScript bundles, served by
# JavaScriptCatalog at /jsi18n/). Compiled .mo files are build output
# (gitignored); bin/compile_translations.sh produces them.
LOCALE_PATHS = [BASE_DIR / 'src' / 'anthias_server' / 'locale']

USE_TZ = True


def is_valid_time_zone(
    time_zone: str,
    zoneinfo_root: Path = Path('/usr/share/zoneinfo'),
) -> bool:
    """True if ``time_zone`` is a zone Django will accept at startup.

    Validate the same way Django does in django.conf.Settings.__init__
    — a zoneinfo lookup PLUS the /usr/share/zoneinfo file check.
    Validating with a bundled database alone (the old pytz check) is
    not enough: it accepts names like ``US/Central`` that the image's
    tzdata may not ship on disk, and Django then raises ValueError at
    startup, crash-looping every Django process on the device.
    """
    try:
        zoneinfo.ZoneInfo(time_zone)
    except (ValueError, zoneinfo.ZoneInfoNotFoundError):
        return False
    return not (
        zoneinfo_root.exists()
        and not zoneinfo_root.joinpath(*time_zone.split('/')).exists()
    )


def get_host_time_zone(
    timezone_file: str = '/etc/timezone',
    zoneinfo_root: Path = Path('/usr/share/zoneinfo'),
) -> str:
    """Read the host's /etc/timezone, falling back to UTC.

    /etc/timezone is bind-mounted from the host on docker-compose
    installs, so its value is whatever the host distro wrote there.
    On balena it is not mounted, so this is the container image's own
    zone (UTC) — the reason the in-app override below matters most
    there. An invalid value falls back to UTC, never crash-loops.
    """
    try:
        with open(timezone_file, 'r') as f:
            time_zone = f.read().strip()
    except OSError:
        return 'UTC'
    return time_zone if is_valid_time_zone(time_zone, zoneinfo_root) else 'UTC'


def get_configured_time_zone(
    config_file: str | None = None,
    zoneinfo_root: Path = Path('/usr/share/zoneinfo'),
) -> str | None:
    """Operator-selected timezone from anthias.conf, or None.

    Parsed directly with configparser rather than via AnthiasSettings
    so this stays import-safe during Django settings evaluation (no
    dependency on the device-settings object). ``None`` (empty/absent)
    lets resolve_time_zone() fall through to TZ env -> /etc/timezone ->
    UTC; an invalid value is ignored so a bad hand-edit can never
    crash-loop Django.
    """
    if config_file is None:
        home = getenv('HOME')
        if not home:
            return None
        # Reuse the same constants AnthiasSettings uses so the config
        # location can never drift between the two.
        config_file = str(Path(home) / CONFIG_DIR / CONFIG_FILE)
    parser = configparser.ConfigParser()
    try:
        # See get_configured_upload_chunk_size_mb: this is read on
        # every request too, so the same refusal of non-plain files
        # and of undecodable content applies.
        if not Path(config_file).is_file():
            return None
        parser.read(config_file)
        time_zone = parser.get('main', 'timezone', fallback='').strip()
    except (configparser.Error, OSError, UnicodeDecodeError):
        return None
    if not time_zone:
        return None
    return time_zone if is_valid_time_zone(time_zone, zoneinfo_root) else None


def resolve_time_zone() -> str:
    """Effective Anthias timezone.

    Precedence: anthias.conf ``[main] timezone`` (the in-UI setting) ->
    ``TZ`` env var (respects a balena dashboard TZ variable) ->
    host /etc/timezone -> UTC. Every candidate is validated, so no
    rung can wedge Django at startup.
    """
    configured = get_configured_time_zone()
    if configured:
        return configured
    tz_env = (getenv('TZ') or '').strip()
    if tz_env and is_valid_time_zone(tz_env):
        return tz_env
    return get_host_time_zone()


TIME_ZONE = resolve_time_zone()


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/5.2/howto/static-files/

STATIC_URL = '/static/'
# Baked into the production server image at build time
# (docker/Dockerfile.server.j2 runs `manage.py collectstatic` after
# the bun-built dist/ is copied in). The runtime container treats
# this path as read-only: admin assets and collected app static are
# immutable per-image. Dev (DEBUG=True) bypasses STATIC_ROOT
# entirely via WHITENOISE_USE_FINDERS below, so the path doesn't
# need to exist in the dev image.
STATIC_ROOT = '/usr/src/app/staticfiles'

# Dev runs uvicorn (not runserver) and skips collectstatic, so files
# only exist in STATICFILES_DIRS — let WhiteNoise fall back to the
# finders and re-stat on each request so live-reloaded JS/CSS shows up.
if DEBUG:
    WHITENOISE_USE_FINDERS = True
    WHITENOISE_AUTOREFRESH = True

# Backups can be multi-GB; preserve the 4 GB body capacity nginx provided.
DATA_UPLOAD_MAX_MEMORY_SIZE = None
FILE_UPLOAD_MAX_MEMORY_SIZE = 26_214_400

# Trust X-Forwarded-Proto from a TLS-terminating proxy (the Caddy
# sidecar that bin/enable_ssl.sh installs) only when uvicorn has been
# told to honour proxy headers via FORWARDED_ALLOW_IPS. Without the
# gate, any client could set X-Forwarded-Proto: https on a plain-HTTP
# deploy and flip request.is_secure() — secure-cookied sessions would
# then drop on the next plain-HTTP request, and redirects would point
# at https:// URLs that don't exist.
BEHIND_TLS_PROXY = bool(getenv('FORWARDED_ALLOW_IPS'))
if BEHIND_TLS_PROXY:
    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
    # Behind Caddy the UI is HTTPS-only (:80 redirects everything but
    # /api/*), so the session and CSRF cookies never need to cross the
    # LAN in clear text. Without the flag the browser sends them on the
    # first http://screen/ request, before the redirect, where anyone
    # sniffing the network can lift the session.
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True

# Default primary key field type
# https://docs.djangoproject.com/en/5.2/ref/settings/#default-auto-field

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# Signage app store — the pointers-only index (indexVersion, apps:
# [{id, manifest}]) the Add → Apps tab fetches to populate the app
# catalog. Each app then serves its own manifest at
# /.well-known/signage-app.json on its own origin. The fetch happens
# in the operator's browser (the manifests send Access-Control-Allow-
# Origin: *), so the device itself never needs to reach the store.
# Overridable via env so a device can be pointed at the staging index
# (stage.signage-apps.com) or a self-hosted mirror; defaults to the
# production store index.
APP_STORE_INDEX_URL = getenv(
    'APP_STORE_INDEX_URL',
    'https://signage-apps.com/manifest.json',
)

# Size of each request a large browser upload is split into, for an
# operator behind a proxy that caps request bodies. The ceiling keeps a
# chunk under FILE_UPLOAD_MAX_MEMORY_SIZE above (25 MB), where Django
# holds it in RAM rather than spooling it to the SD card; below the
# floor a large video becomes thousands of sequential requests. Mirrored
# in home/chunking.ts, which a test pins.
UPLOAD_CHUNK_SIZE_MB_DEFAULT = 16
UPLOAD_CHUNK_SIZE_MB_MAX = 24
UPLOAD_CHUNK_SIZE_MB_MIN = 1


def get_configured_upload_chunk_size_mb(
    config_file: str | None = None,
) -> str:
    """Raw ``[main] upload_chunk_size_mb`` from anthias.conf, or ''.

    Refuses anything that is not a plain file, and undecodable content:
    a FIFO here blocks the import forever and the container never
    starts. Same guards as ``get_configured_time_zone`` above.
    """
    if config_file is None:
        home = getenv('HOME')
        if not home:
            return ''
        config_file = str(Path(home) / CONFIG_DIR / CONFIG_FILE)
    try:
        if not Path(config_file).is_file():
            return ''
        parser = configparser.ConfigParser()
        parser.read(config_file)
        return parser.get('main', 'upload_chunk_size_mb', fallback='').strip()
    except (configparser.Error, OSError, UnicodeDecodeError):
        return ''


def resolve_upload_chunk_size_mb() -> int:
    """Effective upload chunk size in MB, clamped to [MIN, MAX].

    anthias.conf first — the rung that survives an upgrade, since
    docker-compose.yml is regenerated from its template every run —
    then ANTHIAS_UPLOAD_CHUNK_SIZE_MB, which is how a balena dashboard
    variable arrives. Resolved once at import; there is no Settings
    field for it, so changing it already means a restart.

    Read as a decimal and rounded down, because MB is decimal and an
    operator writing 8.5 to fit a 10 MB cap must not be handed 16.
    Nothing here may raise: on a headless device a bad value would mean
    a container that never starts, with no shell to find out why.
    """
    raw = get_configured_upload_chunk_size_mb()
    if not raw:
        raw = (getenv('ANTHIAS_UPLOAD_CHUNK_SIZE_MB') or '').strip()
    if not raw:
        return UPLOAD_CHUNK_SIZE_MB_DEFAULT

    logger = logging.getLogger(__name__)
    try:
        # float() then floor: one except covers a stray unit, nan, and
        # the thousand-digit integer that overflows on the way down.
        parsed = math.floor(float(raw))
    except (ValueError, OverflowError):
        logger.warning(
            'Ignoring unparseable upload chunk size %r; using %d MB.',
            raw,
            UPLOAD_CHUNK_SIZE_MB_DEFAULT,
        )
        return UPLOAD_CHUNK_SIZE_MB_DEFAULT

    clamped = max(
        UPLOAD_CHUNK_SIZE_MB_MIN, min(parsed, UPLOAD_CHUNK_SIZE_MB_MAX)
    )
    if clamped != parsed:
        # Reported as written, not as parsed: 0.5 logged as "0 is
        # outside [1, 24]" sends the operator hunting for a zero.
        logger.warning(
            'Upload chunk size %r is outside [%d, %d]; using %d MB.',
            raw,
            UPLOAD_CHUNK_SIZE_MB_MIN,
            UPLOAD_CHUNK_SIZE_MB_MAX,
            clamped,
        )
    return clamped


UPLOAD_CHUNK_SIZE_MB = resolve_upload_chunk_size_mb()


# Host suffixes an installed app's launch URL / manifest may live on.
# The catalog is fetched client-side, so the create endpoint can't
# re-derive the app's real origin from the store; this allowlist keeps
# a `metadata.app`-stamped asset honestly pointed at a store app rather
# than an arbitrary URL dressed up as one. Comma-separated, env-
# overridable for self-hosted stores. Matched as a dotted-suffix (so
# `.srly.io` covers `weather.srly.io` but not `evilsrly.io`).
APP_STORE_ALLOWED_HOST_SUFFIXES = [
    h.strip()
    for h in getenv(
        'APP_STORE_ALLOWED_HOST_SUFFIXES',
        '.srly.io,.signage-apps.com',
    ).split(',')
    if h.strip()
]

REST_FRAMEWORK = {
    'DEFAULT_SCHEMA_CLASS': 'drf_spectacular.openapi.AutoSchema',
    'EXCEPTION_HANDLER': 'anthias_server.api.helpers.custom_exception_handler',
    # Three auth paths for the JSON API.
    #
    # Ordering matters: DRF tries authenticators in sequence and the
    # first one that recognises the request short-circuits the rest.
    # ``SessionAuthentication.authenticate`` enforces CSRF on unsafe
    # methods whenever a session cookie is present, and a missing
    # ``X-CSRFToken`` raises 403 — which would mask a perfectly valid
    # ``Authorization: Basic …`` header on the same request (some CLI
    # tooling shares a cookie jar with the operator's browser).
    # Run BasicAuthentication first so an explicit Authorization
    # header always wins over an incidental session cookie.
    #
    #   * DeprecatedBasicAuthentication — DRF's stock
    #     ``BasicAuthentication`` plus a throttled warning log
    #     (one line per (user, IP, path) per 1-hour TTL) so we can
    #     identify the last callers without flooding the log when a
    #     polling client hammers a single endpoint. Retained for
    #     back-compat with pre-2826 Anthias-CLI builds and
    #     third-party scripts written against the old auth.
    #   * GatedSessionAuthentication — DRF's stock
    #     ``SessionAuthentication`` plus the same ``auth_backend``
    #     gate as DeprecatedBasicAuthentication: when auth is
    #     disabled (``settings['auth_backend'] == ''``) both classes
    #     no-op so the documented "auth disabled = API is fully
    #     open" contract holds even for clients that happen to carry
    #     a session cookie or a malformed Authorization header.
    #
    #   * BearerTokenAuthentication — ``Authorization: Bearer
    #     <token>`` against the hashed, revocable tokens the operator
    #     manages on the settings page. The path new integrations
    #     should use. Same ``auth_backend`` gate. Listed after Basic
    #     so the ``WWW-Authenticate`` challenge on a 401 (DRF takes
    #     it from the first class) stays ``Basic`` for existing
    #     clients, and before Session so an explicit header still
    #     beats an incidental cookie.
    'DEFAULT_AUTHENTICATION_CLASSES': [
        'anthias_server.lib.auth.DeprecatedBasicAuthentication',
        'anthias_server.lib.auth.BearerTokenAuthentication',
        'anthias_server.lib.auth.GatedSessionAuthentication',
    ],
}

SPECTACULAR_SETTINGS = {
    'TITLE': 'Anthias API',
    'VERSION': '2.0.0',
    'PREPROCESSING_HOOKS': [
        'anthias_server.api.api_docs_filter_spec.preprocessing_filter_spec'
    ],
}

# django-dbbackup v5 moved storage config under Django 5's STORAGES
# dict; defining STORAGES replaces the framework defaults entirely.
STORAGES = {
    'default': {
        'BACKEND': 'django.core.files.storage.FileSystemStorage',
    },
    'staticfiles': {
        'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage',
    },
    'dbbackup': {
        'BACKEND': 'django.core.files.storage.FileSystemStorage',
        'OPTIONS': {'location': '/data/.anthias/backups'},
    },
}
DBBACKUP_HOSTNAME = 'anthias'
