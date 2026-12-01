"""The touch counters the viewer keeps for telemetry (SIRI-2498)."""

from unittest import mock

import pytest

from anthias_common import touch_stats


@pytest.mark.parametrize(
    ('seconds', 'bucket'),
    [
        (0, 'sessions_lt10s'),
        (9.9, 'sessions_lt10s'),
        (10, 'sessions_10_60s'),
        (59, 'sessions_10_60s'),
        (60, 'sessions_1_5m'),
        (299, 'sessions_1_5m'),
        (300, 'sessions_gt5m'),
        (86400, 'sessions_gt5m'),
    ],
)
def test_session_bucket(seconds: float, bucket: str) -> None:
    assert touch_stats.session_bucket(seconds) == bucket


def test_record_session_counts_length_and_bucket() -> None:
    r = mock.Mock()
    pipe = r.pipeline.return_value
    touch_stats.record_session(r, 42.4)
    pipe.hincrby.assert_has_calls(
        [
            mock.call(touch_stats.STATS_KEY, 'sessions', 1),
            mock.call(touch_stats.STATS_KEY, 'session_seconds', 42),
            mock.call(touch_stats.STATS_KEY, 'sessions_10_60s', 1),
        ]
    )
    pipe.expire.assert_called_once_with(
        touch_stats.STATS_KEY, touch_stats.STATS_TTL_S
    )
    pipe.execute.assert_called_once_with()


def test_record_counts_one_field() -> None:
    r = mock.Mock()
    pipe = r.pipeline.return_value
    touch_stats.record(r, 'home_wakes')
    pipe.hincrby.assert_called_once_with(
        touch_stats.STATS_KEY, 'home_wakes', 1
    )
    pipe.expire.assert_called_once()


def test_snapshot_fills_missing_fields_and_skips_junk() -> None:
    r = mock.Mock()
    r.hgetall.return_value = {
        b'sessions': b'2',
        b'session_seconds': b'30',
        b'junk': b'x',
    }
    stats = touch_stats.snapshot(r)
    assert stats['sessions'] == 2
    assert stats['session_seconds'] == 30
    assert stats['sessions_gt5m'] == 0
    assert 'junk' not in stats


def test_consume_subtracts_only_what_was_sent() -> None:
    r = mock.Mock()
    pipe = r.pipeline.return_value
    touch_stats.consume(r, {'sessions': 2, 'sessions_gt5m': 0})
    pipe.hincrby.assert_called_once_with(touch_stats.STATS_KEY, 'sessions', -2)
    pipe.execute.assert_called_once_with()


@pytest.mark.parametrize(
    ('stored', 'attached'),
    [(b'1', True), ('1', True), (b'0', False), (None, False)],
)
def test_touchscreen_attached(stored: object, attached: bool) -> None:
    r = mock.Mock()
    r.get.return_value = stored
    assert touch_stats.touchscreen_attached(r) is attached


def test_set_touchscreen_attached() -> None:
    r = mock.Mock()
    touch_stats.set_touchscreen_attached(r, True)
    r.set.assert_called_once_with(touch_stats.TOUCHSCREEN_KEY, '1')
