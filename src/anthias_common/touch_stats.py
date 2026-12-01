"""Daily touch counters for telemetry (SIRI-2498).

The viewer counts what happens on the screen in a Redis hash; the
server's daily telemetry task reports the totals to GA4 and subtracts
what it sent. Only counts and durations are kept: no URLs, positions or
anything else about what a visitor did.
"""

from typing import Any

STATS_KEY = 'anthias:touch_stats'
TOUCHSCREEN_KEY = 'anthias:touchscreen_attached'
# A screen whose telemetry never goes out (opted out after the counters
# started, no network) mustn't keep them forever.
STATS_TTL_S = 8 * 24 * 3600

SESSIONS = 'sessions'
# Touch to start: a touch on another asset that jumped to the touch home
# page, and touches dropped because no interactive page was on screen.
HOME_WAKES = 'home_wakes'
IGNORED_TAPS = 'ignored_taps'
SESSION_SECONDS = 'session_seconds'
# Upper bounds (seconds) of the session length buckets; the last one is
# open. A short session is usually a stray tap, a long one real use.
SESSION_BUCKETS: tuple[tuple[float | None, str], ...] = (
    (10, 'sessions_lt10s'),
    (60, 'sessions_10_60s'),
    (300, 'sessions_1_5m'),
    (None, 'sessions_gt5m'),
)
FIELDS = (SESSIONS, SESSION_SECONDS, HOME_WAKES, IGNORED_TAPS) + tuple(
    name for _, name in SESSION_BUCKETS
)


def session_bucket(seconds: float) -> str:
    for upper, name in SESSION_BUCKETS:
        if upper is None or seconds < upper:
            return name
    raise AssertionError('unreachable: the last bucket is open')


def record(r: Any, field: str, amount: int = 1) -> None:
    pipe = r.pipeline()
    pipe.hincrby(STATS_KEY, field, amount)
    pipe.expire(STATS_KEY, STATS_TTL_S)
    pipe.execute()


def record_session(r: Any, seconds: float) -> None:
    seconds = max(0.0, seconds)
    pipe = r.pipeline()
    pipe.hincrby(STATS_KEY, SESSIONS, 1)
    pipe.hincrby(STATS_KEY, SESSION_SECONDS, round(seconds))
    pipe.hincrby(STATS_KEY, session_bucket(seconds), 1)
    pipe.expire(STATS_KEY, STATS_TTL_S)
    pipe.execute()


def snapshot(r: Any) -> dict[str, int]:
    """Current totals, with every known field present."""
    raw = r.hgetall(STATS_KEY) or {}
    out: dict[str, int] = {}
    for key, value in raw.items():
        name = key.decode() if isinstance(key, bytes) else str(key)
        try:
            out[name] = int(value)
        except (TypeError, ValueError):
            continue
    for name in FIELDS:
        out.setdefault(name, 0)
    return out


def consume(r: Any, sent: dict[str, int]) -> None:
    """Subtract what was reported. Increments made since the snapshot
    stay for the next report."""
    pipe = r.pipeline()
    for name, value in sent.items():
        if value:
            pipe.hincrby(STATS_KEY, name, -value)
    pipe.execute()


def set_touchscreen_attached(r: Any, attached: bool) -> None:
    r.set(TOUCHSCREEN_KEY, '1' if attached else '0')


def touchscreen_attached(r: Any) -> bool:
    value = r.get(TOUCHSCREEN_KEY)
    return value in (b'1', '1')
