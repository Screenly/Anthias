import logging
import os
from collections.abc import Iterator
from datetime import UTC, datetime, time, timedelta
from typing import Any

import pytest
import time_machine
from django.utils import timezone

from anthias_server.app.models import Asset
from anthias_server.settings import settings
from anthias_viewer.scheduling import (
    WINDOWED_DEADLINE_CAP_SECONDS,
    Scheduler,
    generate_asset_list,
)

logging.disable(logging.CRITICAL)


_DEFAULT_PLAY_DAYS = '[1, 2, 3, 4, 5, 6, 7]'

ASSET_X = {
    'mimetype': 'web',
    'asset_id': '4c8dbce552edb5812d3a866cfe5f159d',
    'name': 'WireLoad',
    'uri': 'http://www.wireload.net',
    'start_date': timezone.now() - timedelta(days=3),
    'end_date': timezone.now() + timedelta(days=3),
    'duration': 5,
    'is_enabled': 1,
    'nocache': 0,
    'is_processing': 0,
    'play_order': 1,
    'skip_asset_check': 0,
    'skip_ssl_verify': 0,
    'play_days': _DEFAULT_PLAY_DAYS,
    'play_time_from': None,
    'play_time_to': None,
    'is_reachable': True,
    'last_reachability_check': None,
    'metadata': {},
    'touch_home': False,
}

ASSET_X_DIFF = {'duration': 10}

ASSET_Y = {
    'mimetype': 'image',
    'asset_id': '7e978f8c1204a6f70770a1eb54a76e9b',
    'name': 'Google',
    'uri': 'https://www.google.com/images/srpr/logo3w.png',
    'start_date': timezone.now() - timedelta(days=1),
    'end_date': timezone.now() + timedelta(days=2),
    'duration': 6,
    'is_enabled': 1,
    'nocache': 0,
    'is_processing': 0,
    'play_order': 0,
    'skip_asset_check': 0,
    'skip_ssl_verify': 0,
    'play_days': _DEFAULT_PLAY_DAYS,
    'play_time_from': None,
    'play_time_to': None,
    'is_reachable': True,
    'last_reachability_check': None,
    'metadata': {},
    'touch_home': False,
}

ASSET_Z = {
    'mimetype': 'image',
    'asset_id': '7e978f8c1204a6f70770a1eb54a76e9c',
    'name': 'Google',
    'uri': 'https://www.google.com/images/srpr/logo3w.png',
    'start_date': timezone.now() - timedelta(days=1),
    'end_date': timezone.now() + timedelta(days=1),
    'duration': 6,
    'is_enabled': 1,
    'nocache': 0,
    'is_processing': 0,
    'play_order': 2,
    'skip_asset_check': 0,
    'skip_ssl_verify': 0,
    'play_days': _DEFAULT_PLAY_DAYS,
    'play_time_from': None,
    'play_time_to': None,
    'is_reachable': True,
    'last_reachability_check': None,
    'metadata': {},
    'touch_home': False,
}

ASSET_TOMORROW = {
    'mimetype': 'image',
    'asset_id': '7e978f8c1204a6f70770a1eb54a76e9c',
    'name': 'Google',
    'uri': 'https://www.google.com/images/srpr/logo3w.png',
    'start_date': timezone.now() + timedelta(days=1),
    'end_date': timezone.now() + timedelta(days=1),
    'duration': 6,
    'is_enabled': 1,
    'nocache': 0,
    'is_processing': 0,
    'play_order': 2,
    'skip_asset_check': 0,
    'skip_ssl_verify': 0,
    'play_days': _DEFAULT_PLAY_DAYS,
    'play_time_from': None,
    'play_time_to': None,
    'is_reachable': True,
    'last_reachability_check': None,
    'metadata': {},
    'touch_home': False,
}

FAKE_DB_PATH = '/tmp/fakedb'


@pytest.fixture
def restore_shuffle_setting() -> Iterator[None]:
    try:
        yield
    finally:
        settings['shuffle_playlist'] = False


def _create_assets(assets: list[dict[str, Any]]) -> None:
    for asset in assets:
        Asset.objects.create(**asset)


@pytest.mark.django_db
def test_generate_asset_list_assets_should_return_list_sorted_by_play_order(
    restore_shuffle_setting: None,
) -> None:
    _create_assets([ASSET_X, ASSET_Y])
    assets, _ = generate_asset_list()
    assert assets == [ASSET_Y, ASSET_X]


@pytest.mark.django_db
def test_generate_asset_list_skips_assets_still_processing(
    restore_shuffle_setting: None,
) -> None:
    _create_assets([ASSET_X, {**ASSET_Y, 'is_processing': True}])
    assets, _ = generate_asset_list()
    assert assets == [ASSET_X]


@pytest.mark.django_db
def test_generate_asset_list_check_deadline_if_both_active(
    restore_shuffle_setting: None,
) -> None:
    _create_assets([ASSET_X, ASSET_Y])
    _, deadline = generate_asset_list()
    assert deadline == ASSET_Y['end_date']


@pytest.mark.django_db
def test_generate_asset_list_check_deadline_if_asset_scheduled(
    restore_shuffle_setting: None,
) -> None:
    """If ASSET_X is active and ASSET_X[end_date] == (now + 3) and
    ASSET_TOMORROW will be active tomorrow then deadline should be
    ASSET_TOMORROW[start_date]
    """
    _create_assets([ASSET_X, ASSET_TOMORROW])
    _, deadline = generate_asset_list()
    assert deadline == ASSET_TOMORROW['start_date']


@pytest.mark.django_db
def test_get_next_asset_should_be_y_and_x(
    restore_shuffle_setting: None,
) -> None:
    _create_assets([ASSET_X, ASSET_Y])
    scheduler = Scheduler()

    expected_y = scheduler.get_next_asset()
    expected_x = scheduler.get_next_asset()

    assert [expected_y, expected_x] == [ASSET_Y, ASSET_X]


@pytest.mark.django_db
def test_get_next_asset_missing_extra_asset_warns_and_falls_back(
    restore_shuffle_setting: None,
) -> None:
    """An operator jump to a since-deleted / still-processing asset is
    a benign race, not a bug — it must log at warning (not error, which
    pages Sentry) and fall back to the playlist (Sentry ANTHIAS-3V)."""
    from unittest import mock

    _create_assets([ASSET_X, ASSET_Y])
    scheduler = Scheduler()
    scheduler.extra_asset = 'nonexistent-asset-id'

    with (
        mock.patch('anthias_viewer.scheduling.logger.warning') as m_warn,
        mock.patch('anthias_viewer.scheduling.logger.error') as m_error,
    ):
        result = scheduler.get_next_asset()

    m_warn.assert_called_once()
    m_error.assert_not_called()
    assert scheduler.extra_asset is None
    assert result in (ASSET_X, ASSET_Y)


@pytest.mark.django_db
def test_keep_same_position_on_playlist_update(
    restore_shuffle_setting: None,
) -> None:
    _create_assets([ASSET_X, ASSET_Y])
    scheduler = Scheduler()
    scheduler.get_next_asset()

    _create_assets([ASSET_Z])
    scheduler.update_playlist()

    assert scheduler.index == 1


@pytest.mark.django_db
def test_removing_playing_asset_does_not_skip_the_next_one(
    restore_shuffle_setting: None,
) -> None:
    """Removing the asset on screen must not cost the playlist a second
    asset.

    Playlist [Y, X, Z] with Y on screen leaves the cursor at index 1
    (X is up next). Deactivating Y shortens the list to [X, Z]; holding
    the numeric index would land on Z and X would never get its turn.
    """
    _create_assets([ASSET_X, ASSET_Y, ASSET_Z])
    scheduler = Scheduler()
    playing = scheduler.get_next_asset()
    assert playing is not None

    Asset.objects.filter(asset_id=playing['asset_id']).update(is_enabled=False)
    scheduler.update_playlist()

    next_asset = scheduler.get_next_asset()
    assert next_asset is not None
    assert next_asset['asset_id'] == ASSET_X['asset_id']


@pytest.mark.django_db
def test_removing_the_up_next_asset_falls_back_to_position(
    restore_shuffle_setting: None,
) -> None:
    """When the asset that was up next is itself removed there is
    nothing to anchor to, so the cursor holds its numeric position and
    the asset that slid into that slot plays."""
    _create_assets([ASSET_X, ASSET_Y, ASSET_Z])
    scheduler = Scheduler()
    scheduler.get_next_asset()  # plays Y, cursor now on X

    Asset.objects.filter(asset_id=ASSET_X['asset_id']).update(is_enabled=False)
    scheduler.update_playlist()

    next_asset = scheduler.get_next_asset()
    assert next_asset is not None
    assert next_asset['asset_id'] == ASSET_Z['asset_id']


@pytest.mark.django_db
def test_counter_should_increment_after_full_asset_loop(
    restore_shuffle_setting: None,
) -> None:
    settings['shuffle_playlist'] = True
    _create_assets([ASSET_X, ASSET_Y])
    scheduler = Scheduler()

    assert scheduler.counter == 0

    scheduler.get_next_asset()
    scheduler.get_next_asset()

    assert scheduler.counter == 1


@pytest.mark.django_db
def test_check_get_db_mtime(restore_shuffle_setting: None) -> None:
    original_database = settings['database']
    try:
        settings['database'] = FAKE_DB_PATH
        with open(FAKE_DB_PATH, 'a'):
            os.utime(FAKE_DB_PATH, (0, 0))

        assert Scheduler().get_db_mtime() == 0
    finally:
        settings['database'] = original_database


@pytest.mark.django_db
def test_get_db_mtime_tracks_wal_sidecar(
    restore_shuffle_setting: None,
    tmp_path: Any,
) -> None:
    # Under journal_mode=WAL (#3015) commits land in the -wal/-shm
    # sidecars while the main DB file's mtime stays frozen. get_db_mtime
    # must surface the newer sidecar mtime, otherwise refresh_playlist
    # never reloads and the first asset on a fresh install never shows
    # (issue #3061). Uses a unique tmp_path dir so the -wal sidecar can't
    # leak into test_check_get_db_mtime under `pytest -n auto`.
    db_path = str(tmp_path / 'anthias.db')
    wal_path = db_path + '-wal'
    original_database = settings['database']
    try:
        settings['database'] = db_path
        with open(db_path, 'a'):
            os.utime(db_path, (1000, 1000))
        with open(wal_path, 'a'):
            os.utime(wal_path, (2000, 2000))

        # The newer -wal write wins over the stale main-file mtime.
        assert Scheduler().get_db_mtime() == 2000
    finally:
        settings['database'] = original_database


@pytest.mark.django_db
def test_playlist_should_be_updated_after_deadline_reached(
    restore_shuffle_setting: None,
) -> None:
    _create_assets([ASSET_X, ASSET_Y])
    _, deadline = generate_asset_list()
    assert deadline is not None

    traveller = time_machine.travel(deadline + timedelta(seconds=1))
    traveller.start()

    scheduler = Scheduler()
    scheduler.refresh_playlist()

    assert scheduler.assets == [ASSET_X]
    traveller.stop()


def _aware(
    year: int, month: int, day: int, hour: int, minute: int = 0
) -> datetime:
    return timezone.make_aware(
        datetime(year, month, day, hour, minute),
        timezone.get_current_timezone(),
    )


def _scheduled_asset(
    asset_id: str = 'abc123', **overrides: Any
) -> dict[str, Any]:
    """Asset payload with date range covering the test reference era
    (so time_machine.travel into 2026 doesn't fall outside it)."""
    base = dict(ASSET_X)
    base['asset_id'] = asset_id
    base['name'] = asset_id
    base['start_date'] = _aware(2025, 1, 1, 0, 0)
    base['end_date'] = _aware(2027, 1, 1, 0, 0)
    base.update(overrides)
    return base


def _first_asset() -> Asset:
    asset = Asset.objects.first()
    assert asset is not None
    return asset


@pytest.mark.django_db
def test_play_days_restricts_weekday() -> None:
    # 2026-01-05 is a Monday.
    Asset.objects.create(**_scheduled_asset(play_days='[1]'))
    with time_machine.travel(_aware(2026, 1, 5, 12, 0)):
        assert _first_asset().is_active()
    with time_machine.travel(_aware(2026, 1, 6, 12, 0)):
        assert not _first_asset().is_active()


@pytest.mark.django_db
def test_play_time_window_restricts_hour() -> None:
    Asset.objects.create(
        **_scheduled_asset(
            play_time_from=time(9, 0),
            play_time_to=time(17, 0),
        ),
    )
    with time_machine.travel(_aware(2026, 1, 5, 10, 0)):
        assert _first_asset().is_active()
    with time_machine.travel(_aware(2026, 1, 5, 6, 0)):
        assert not _first_asset().is_active()
    with time_machine.travel(_aware(2026, 1, 5, 17, 0)):
        assert not _first_asset().is_active()


@pytest.mark.django_db
def test_overnight_window_active_before_and_after_midnight() -> None:
    Asset.objects.create(
        **_scheduled_asset(
            play_days='[1]',
            play_time_from=time(22, 0),
            play_time_to=time(6, 0),
        ),
    )
    # Mon 23:30 — pre-midnight portion.
    with time_machine.travel(_aware(2026, 1, 5, 23, 30)):
        assert _first_asset().is_active()
    # Tue 02:30 — post-midnight, "yesterday" was Mon (in days).
    with time_machine.travel(_aware(2026, 1, 6, 2, 30)):
        assert _first_asset().is_active()
    # Tue 23:30 — pre-midnight, today is Tue (not in days).
    with time_machine.travel(_aware(2026, 1, 6, 23, 30)):
        assert not _first_asset().is_active()
    # Wed 02:30 — post-midnight, "yesterday" was Tue (not in days).
    with time_machine.travel(_aware(2026, 1, 7, 2, 30)):
        assert not _first_asset().is_active()


@pytest.mark.django_db
def test_play_time_window_follows_active_timezone() -> None:
    """The core of the timezone feature end-to-end: the play-time window
    is matched in the *active* timezone, so one fixed UTC instant is
    inside or outside the window purely as a function of the
    operator-selected zone. This is what makes an in-UI timezone
    correct scheduling on balena, where the host is always UTC.
    """
    Asset.objects.create(
        **_scheduled_asset(
            play_time_from=time(9, 0),
            play_time_to=time(17, 0),
        ),
    )
    # 08:00 UTC on a Monday. Europe/Berlin (UTC+1) sees 09:00 — inside
    # the 09:00-17:00 window; America/Chicago (UTC-6) sees 02:00 —
    # outside it.
    instant = datetime(2026, 1, 5, 8, 0, tzinfo=UTC)
    with time_machine.travel(instant):
        timezone.activate('Europe/Berlin')
        try:
            assert _first_asset().is_active()
        finally:
            timezone.deactivate()

        timezone.activate('America/Chicago')
        try:
            assert not _first_asset().is_active()
        finally:
            timezone.deactivate()


@pytest.mark.django_db
def test_unscheduled_asset_unchanged() -> None:
    """Backward compat: defaults must not narrow is_active().

    ASSET_X carries no play_days/play_time_* overrides, so the new
    window filter should be a no-op and the existing date-range
    check should continue to govern is_active().
    """
    Asset.objects.create(**ASSET_X)
    assert _first_asset().is_active()


@pytest.mark.django_db
def test_windowed_cap_applies_when_any_asset_has_window() -> None:
    # An asset with a play_days filter should cap the deadline at
    # ~ now + WINDOWED_DEADLINE_CAP_SECONDS, even if its date
    # boundaries are far out.
    Asset.objects.create(**_scheduled_asset(play_days='[1]'))
    with time_machine.travel(_aware(2026, 1, 5, 12, 0)):
        now = timezone.now()
        _, deadline = generate_asset_list()
        assert deadline is not None
        cap = now + timedelta(seconds=WINDOWED_DEADLINE_CAP_SECONDS)
        # Allow tiny clock drift; deadline should be at the cap.
        assert abs((deadline - cap).total_seconds()) <= 1


@pytest.mark.django_db
def test_windowed_cap_does_not_apply_without_window() -> None:
    Asset.objects.create(**ASSET_X)
    _, deadline = generate_asset_list()
    assert deadline == ASSET_X['end_date']


@pytest.mark.django_db
def test_windowed_cap_does_not_apply_for_partial_time_window() -> None:
    """Partial windows (only one of from/to set) are no-ops in
    _matches_play_window — has_window_filter() must agree, otherwise
    the 60s cap fires forever without actually filtering anything.
    The v2 API rejects this shape, but admin/DB edits can produce it.
    """
    Asset.objects.create(
        **_scheduled_asset(play_time_from=time(9, 0), play_time_to=None)
    )
    _, deadline = generate_asset_list()
    # Cap should NOT apply: deadline tracks the asset's end_date, not now+60s
    assert deadline is not None
    assert (deadline - timezone.now()).total_seconds() > 60


@pytest.mark.django_db
def test_windowed_cap_does_not_apply_before_start_date() -> None:
    """A windowed asset whose start_date is in the future shouldn't
    drag the cap into the picture — its activeness can't flip until
    start_date arrives, so the deadline should track start_date, not
    now+60s."""
    Asset.objects.create(
        **_scheduled_asset(
            play_days='[1]',
            start_date=_aware(2027, 1, 1, 0, 0),
            end_date=_aware(2027, 12, 31, 0, 0),
        )
    )
    with time_machine.travel(_aware(2026, 1, 5, 12, 0)):
        now = timezone.now()
        _, deadline = generate_asset_list()
    assert deadline is not None
    assert (deadline - now).total_seconds() > 60


@pytest.mark.django_db
def test_windowed_cap_does_not_apply_after_end_date() -> None:
    """An expired windowed asset can never become active again, so it
    must not keep the cap firing every 60s."""
    Asset.objects.create(
        **_scheduled_asset(
            play_days='[1]',
            start_date=_aware(2024, 1, 1, 0, 0),
            end_date=_aware(2024, 12, 31, 0, 0),
        )
    )
    with time_machine.travel(_aware(2026, 1, 5, 12, 0)):
        _, deadline = generate_asset_list()
    # No live deadlines at all: end_date is past, no cap, no other assets.
    assert deadline is None


@pytest.mark.django_db
def test_deadline_never_lands_in_the_past() -> None:
    """A windowed-but-currently-inactive asset must not poison the
    deadline with its long-past start_date — that would cause
    refresh_playlist() to fire on every tick.
    """
    # Tue (day 2) at noon. Asset is restricted to Mon only.
    Asset.objects.create(**_scheduled_asset(play_days='[1]'))
    with time_machine.travel(_aware(2026, 1, 6, 12, 0)):
        now = timezone.now()
        _, deadline = generate_asset_list()
    assert deadline is not None
    assert deadline > now


@pytest.mark.django_db
def test_get_play_days_malformed_json_falls_back_to_all_days() -> None:
    a = Asset.objects.create(**_scheduled_asset(play_days='not json'))
    assert a.get_play_days() == [1, 2, 3, 4, 5, 6, 7]


@pytest.mark.django_db
def test_get_play_days_non_list_json_falls_back_to_all_days() -> None:
    a = Asset.objects.create(**_scheduled_asset(play_days='{"a": 1}'))
    assert a.get_play_days() == [1, 2, 3, 4, 5, 6, 7]


@pytest.mark.django_db
def test_get_play_days_out_of_range_int_falls_back_to_all_days() -> None:
    a = Asset.objects.create(**_scheduled_asset(play_days='[0, 8]'))
    assert a.get_play_days() == [1, 2, 3, 4, 5, 6, 7]


@pytest.mark.django_db
def test_get_play_days_non_int_element_falls_back_to_all_days() -> None:
    a = Asset.objects.create(**_scheduled_asset(play_days='["mon"]'))
    assert a.get_play_days() == [1, 2, 3, 4, 5, 6, 7]


@pytest.mark.django_db
def test_play_order_change_propagates_when_shuffle_off(
    restore_shuffle_setting: None,
) -> None:
    """With shuffle off, an admin reordering assets via play_order
    should take effect on the next refresh — the membership-equality
    fast path is shuffle-only."""
    a = Asset.objects.create(**_scheduled_asset(asset_id='a', play_order=0))
    b = Asset.objects.create(**_scheduled_asset(asset_id='b', play_order=1))
    scheduler = Scheduler()
    assert [x['asset_id'] for x in scheduler.assets] == ['a', 'b']

    a.play_order = 2
    a.save()
    scheduler.update_playlist()
    assert [x['asset_id'] for x in scheduler.assets] == ['b', 'a']
    # Silence unused-binding warnings
    _ = b


@pytest.mark.django_db
def test_cap_driven_refresh_preserves_shuffle_play_through(
    restore_shuffle_setting: None,
) -> None:
    """With shuffle_playlist on, the ~60s windowed-asset deadline cap
    must not reshuffle mid-cycle. Membership is unchanged, so the
    Scheduler should keep its current order/index/counter and only
    refresh the deadline.
    """
    settings['shuffle_playlist'] = True
    # Enough assets for shuffle to almost certainly differ from sort order.
    for i in range(8):
        Asset.objects.create(
            **_scheduled_asset(asset_id=f'a{i}', play_order=i)
        )
    # Make one asset windowed so generate_asset_list() applies the cap.
    a0 = Asset.objects.get(asset_id='a0')
    a0.play_days = '[1]'
    a0.save()

    with time_machine.travel(_aware(2026, 1, 5, 12, 0)):  # Mon noon
        scheduler = Scheduler()
        original_assets = list(scheduler.assets)
        scheduler.index = 3
        scheduler.counter = 2
        # Simulate an expired cap-driven deadline.
        scheduler.deadline = timezone.now() - timedelta(seconds=1)
        scheduler.refresh_playlist()

    assert scheduler.assets == original_assets
    assert scheduler.index == 3
    assert scheduler.counter == 2


@pytest.mark.django_db
def test_shuffle_refresh_picks_up_field_edits_when_membership_unchanged(
    restore_shuffle_setting: None,
) -> None:
    """With shuffle on and membership unchanged, the cap-driven refresh
    must still surface DB-driven field edits (e.g. duration) on the
    next play-through — order is preserved, contents are refreshed."""
    settings['shuffle_playlist'] = True
    Asset.objects.create(**_scheduled_asset(asset_id='a', play_days='[1]'))
    Asset.objects.create(**_scheduled_asset(asset_id='b'))

    with time_machine.travel(_aware(2026, 1, 5, 12, 0)):
        scheduler = Scheduler()
        original_order = [x['asset_id'] for x in scheduler.assets]

        target = Asset.objects.get(asset_id='b')
        target.duration = 999
        target.save()

        scheduler.deadline = timezone.now() - timedelta(seconds=1)
        scheduler.refresh_playlist()

    assert [x['asset_id'] for x in scheduler.assets] == original_order
    refreshed = next(x for x in scheduler.assets if x['asset_id'] == 'b')
    assert refreshed['duration'] == 999
