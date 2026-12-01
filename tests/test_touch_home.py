"""Touch to start: the touch home asset (SIRI-2498).

A touch on a non-interactive asset jumps to the asset marked
``touch_home``. Covers the "only one" database constraint and the helper
that keeps it, the API, the edit form, the controller mirror, and the
viewer's wait/wake logic.
"""

import json
from datetime import timedelta
from typing import Any
from unittest import mock

import pytest
from django.db import IntegrityError, transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

import anthias_viewer as viewer
from anthias_common import touch_stats
from anthias_server.app.models import Asset, set_touch_home
from anthias_server.controller import mirror
from anthias_server.settings import settings as device_settings
from anthias_viewer.scheduling import Scheduler


def _asset(name: str, interactive: bool, mimetype: str = 'webpage') -> Asset:
    now = timezone.now()
    return Asset.objects.create(
        name=name,
        uri='https://example.com/' + name,
        mimetype=mimetype,
        duration=10,
        is_enabled=True,
        is_processing=False,
        play_order=0,
        start_date=now - timedelta(days=1),
        end_date=now + timedelta(days=30),
        metadata={'interactive': True} if interactive else {},
    )


def _homes() -> list[str]:
    return [a.name or '' for a in Asset.objects.filter(touch_home=True)]


# --- server ----------------------------------------------------------------


@pytest.mark.django_db
def test_database_allows_only_one_touch_home() -> None:
    a = _asset('a', True)
    b = _asset('b', True)
    Asset.objects.filter(pk=a.pk).update(touch_home=True)
    with pytest.raises(IntegrityError), transaction.atomic():
        Asset.objects.filter(pk=b.pk).update(touch_home=True)
    # Any number of assets can be "not home".
    assert Asset.objects.filter(touch_home=False).count() == 1


@pytest.mark.django_db
def test_set_touch_home_moves_it_and_checks_eligibility() -> None:
    a = _asset('a', True)
    b = _asset('b', True)
    plain = _asset('plain', False)
    image = _asset('img', True, mimetype='image')
    set_touch_home(a, True)
    assert _homes() == ['a']
    set_touch_home(b, True)
    assert _homes() == ['b']
    set_touch_home(plain, True)
    set_touch_home(image, True)
    assert _homes() == ['b']
    set_touch_home(b, False)
    assert _homes() == []


@pytest.mark.django_db
@pytest.mark.parametrize(
    'edit',
    [{'mimetype': 'image'}, {'metadata': {}}],
    ids=['mimetype', 'metadata'],
)
def test_any_save_drops_touch_home_from_an_ineligible_asset(
    edit: dict[str, Any],
) -> None:
    # The admin (and any other plain save) can change these fields
    # without going through set_touch_home().
    home = _asset('home', True)
    set_touch_home(home, True)
    for field, value in edit.items():
        setattr(home, field, value)
    home.save()
    assert _homes() == []


@pytest.mark.django_db
def test_save_with_update_fields_still_drops_touch_home() -> None:
    home = _asset('home', True)
    set_touch_home(home, True)
    home.metadata = {}
    home.save(update_fields=['metadata'])
    assert _homes() == []


@pytest.mark.django_db
def test_concurrent_move_retries_instead_of_failing() -> None:
    a = _asset('a', True)
    b = _asset('b', True)
    real_update = type(Asset.objects.all()).update
    raced = {'done': False}

    def racing_update(qs: Any, **kwargs: Any) -> int:
        # Between b's "clear the old home" and "set b", another request
        # makes a the home, as if it committed in between.
        if kwargs == {'touch_home': True} and not raced['done']:
            raced['done'] = True
            Asset.objects.filter(pk=a.pk).update(touch_home=True)
        return real_update(qs, **kwargs)

    with mock.patch.object(type(Asset.objects.all()), 'update', racing_update):
        set_touch_home(b, True)
    assert _homes() == ['b']


@pytest.mark.django_db
def test_api_moves_touch_home_and_rejects_ineligible() -> None:
    client = APIClient()
    a = _asset('a', True)
    b = _asset('b', True)
    plain = _asset('plain', False)

    def patch(asset: Asset, body: dict[str, Any]) -> Any:
        return client.patch(
            reverse('api:asset_detail_v2', args=[asset.asset_id]),
            body,
            format='json',
        )

    assert patch(a, {'touch_home': True}).data['touch_home'] is True
    assert patch(b, {'touch_home': True}).status_code == 200
    assert _homes() == ['b']
    assert patch(plain, {'touch_home': True}).status_code == 400
    # Turning interactive off takes the home role away too.
    assert patch(b, {'interactive': False}).data['touch_home'] is False
    assert _homes() == []


@pytest.mark.django_db
def test_api_create_with_touch_home() -> None:
    client = APIClient()
    _asset('old', True)
    set_touch_home(Asset.objects.get(name='old'), True)
    now = timezone.now()
    body = {
        'name': 'kiosk',
        'uri': 'https://example.com/kiosk',
        'mimetype': 'webpage',
        'is_enabled': True,
        'start_date': (now - timedelta(days=1)).isoformat(),
        'end_date': (now + timedelta(days=30)).isoformat(),
        'duration': 30,
        'skip_asset_check': True,
        'interactive': True,
        'touch_home': True,
    }
    response = client.post(reverse('api:asset_list_v2'), body, format='json')
    assert response.status_code == 201, response.data
    assert response.data['touch_home'] is True
    assert _homes() == ['kiosk']
    body.update(name='not-interactive', interactive=False)
    response = client.post(reverse('api:asset_list_v2'), body, format='json')
    assert response.status_code == 400


@pytest.mark.django_db
def test_edit_form_sets_touch_home() -> None:
    a = _asset('a', True)
    b = _asset('b', True)
    set_touch_home(a, True)
    data = {
        'name': b.name,
        'duration': '10',
        'start_date': timezone.localtime(b.start_date).strftime(
            '%Y-%m-%dT%H:%M'
        ),
        'end_date': timezone.localtime(b.end_date).strftime('%Y-%m-%dT%H:%M'),
        'interactive': ['false', 'true'],
        'idle_timeout_s': '60',
        'touch_home': ['false', 'true'],
    }
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        Client().post(
            reverse('anthias_app:assets_update', args=[b.asset_id]), data
        )
    assert _homes() == ['b']
    body = Client().get(reverse('anthias_app:home')).content.decode()
    assert 'Touch home' in body


@pytest.mark.django_db
def test_mirror_publishes_touch_home() -> None:
    a = _asset('a', True)
    set_touch_home(a, True)
    (item,) = mirror.build_manifest().items
    assert item.spec['touch_home'] is True


# --- viewer ----------------------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


def _scheduler(current: str, assets: list[dict[str, Any]]) -> mock.Mock:
    sched = mock.Mock()
    sched.current_asset_id = current
    sched.assets = assets
    return sched


HOME = {
    'asset_id': 'home',
    'mimetype': 'webpage',
    'touch_home': True,
    'metadata': {'interactive': True},
}
OTHER = {'asset_id': 'other', 'touch_home': False, 'metadata': {}}
NOT_INTERACTIVE_HOME = {
    'asset_id': 'home',
    'mimetype': 'webpage',
    'touch_home': True,
    'metadata': {},
}


UNREACHABLE_HOME = {
    **HOME,
    'uri': 'https://example.com/kiosk',
    'is_reachable': False,
    'last_reachability_check': timezone.now(),
}
MISSING_LOCAL_HOME = {
    **HOME,
    'uri': '/data/anthias_assets/missing.html',
}


@pytest.mark.parametrize(
    ('current', 'assets', 'expected'),
    [
        ('other', [OTHER], None),
        ('other', [OTHER, HOME], 'home'),
        ('home', [OTHER, HOME], None),
        ('other', [OTHER, NOT_INTERACTIVE_HOME], None),
        ('other', [OTHER, UNREACHABLE_HOME], None),
        ('other', [OTHER, MISSING_LOCAL_HOME], None),
    ],
)
def test_touch_home_target(
    current: str, assets: list[dict[str, Any]], expected: str | None
) -> None:
    with mock.patch.object(viewer, 'scheduler', _scheduler(current, assets)):
        assert viewer._touch_home_target() == expected


def _run(
    counts: list[int] | None,
    target: str | None,
    timeout: float = 5,
    skip_at: int | None = None,
) -> tuple[bool, mock.Mock, mock.Mock, int]:
    clock = _Clock()
    bus = mock.Mock()
    if counts is None:
        bus.blockedTapCount.side_effect = RuntimeError(
            'org.freedesktop.DBus.Error.UnknownMethod'
        )
    else:
        bus.blockedTapCount.side_effect = counts
    waits = {'n': 0}

    def fake_wait(timeout: float) -> bool:
        waits['n'] += 1
        clock.now += timeout
        return skip_at is not None and waits['n'] == skip_at

    event = mock.Mock()
    event.wait.side_effect = fake_wait
    navigate = mock.Mock()
    with (
        mock.patch.object(viewer, 'browser_bus', bus),
        mock.patch.object(viewer, '_webview_supports_interactive', True),
        mock.patch.object(viewer, '_webview_supports_tap_count', True),
        mock.patch.object(viewer, 'monotonic', clock.monotonic),
        mock.patch.object(viewer, 'get_skip_event', return_value=event),
        mock.patch.object(viewer, '_touch_home_target', return_value=target),
        mock.patch.object(viewer, 'navigate_to_asset', navigate),
        mock.patch.object(viewer, 'scheduler', _scheduler('other', [])),
    ):
        result = viewer._wait_or_wake(timeout)
    return result, navigate, event, waits['n']


def test_without_home_asset_it_is_the_plain_wait() -> None:
    result, navigate, event, _ = _run([0], None)
    assert result is False
    event.wait.assert_called_once_with(timeout=5)
    navigate.assert_not_called()


def test_touch_jumps_to_home_asset() -> None:
    result, navigate, _, waits = _run([7, 7, 7, 8], 'home')
    assert result is True
    navigate.assert_called_once()
    assert navigate.call_args[0][1] == 'home'
    assert navigate.call_args.kwargs == {'from_playlist': True}
    assert waits == 3


def test_no_touch_lasts_the_full_slot() -> None:
    result, navigate, _, waits = _run([3] * 20, 'home', timeout=2)
    assert result is False
    navigate.assert_not_called()
    assert waits == 4


def test_skip_still_works() -> None:
    result, navigate, _, _ = _run([3] * 20, 'home', skip_at=2)
    assert result is True
    navigate.assert_not_called()


def test_missing_tap_count_slot_keeps_interactive_pages_working() -> None:
    # A webview with the interactive slots but not blockedTapCount must
    # only lose touch to start, not every interactive page.
    bus = mock.Mock()
    bus.blockedTapCount.side_effect = RuntimeError(
        'org.freedesktop.DBus.Error.UnknownMethod: No such method'
    )
    with (
        mock.patch.object(viewer, 'browser_bus', bus),
        mock.patch.object(viewer, '_webview_supports_interactive', True),
        mock.patch.object(viewer, '_webview_supports_tap_count', True),
    ):
        assert viewer._blocked_tap_count() is None
        assert viewer._webview_supports_interactive is True
        assert viewer._webview_supports_tap_count is False
        assert viewer._blocked_tap_count() is None
    assert bus.blockedTapCount.call_count == 1


def test_old_webview_falls_back_to_plain_wait() -> None:
    result, _, event, _ = _run(None, 'home')
    assert result is False
    event.wait.assert_called_once_with(timeout=5)


def _stats(
    counts: list[int], target: str | None | list[str | None]
) -> tuple[list[tuple[Any, ...]], mock.Mock]:
    """``_wait_or_wake`` with the telemetry counter captured. A list
    ``target`` is read one value per ``_touch_home_target`` call."""
    home = mock.Mock()
    if isinstance(target, list):
        home.side_effect = target
    else:
        home.return_value = target
    with (
        mock.patch.dict(device_settings, {'analytics_opt_out': False}),
        mock.patch.object(viewer, '_record_touch_stat') as record,
        mock.patch.object(viewer, '_touch_home_target', home),
    ):
        _, navigate, _, _ = _run_untargeted(counts)
    return [c.args for c in record.call_args_list], navigate


def _run_untargeted(
    counts: list[int], timeout: float = 5
) -> tuple[bool, mock.Mock, mock.Mock, int]:
    """``_run`` without overriding ``_touch_home_target``."""
    clock = _Clock()
    bus = mock.Mock()
    bus.blockedTapCount.side_effect = counts
    event = mock.Mock()

    def fake_wait(timeout: float) -> bool:
        clock.now += timeout
        return False

    event.wait.side_effect = fake_wait
    navigate = mock.Mock()
    with (
        mock.patch.object(viewer, 'browser_bus', bus),
        mock.patch.object(viewer, '_webview_supports_interactive', True),
        mock.patch.object(viewer, '_webview_supports_tap_count', True),
        mock.patch.object(viewer, 'monotonic', clock.monotonic),
        mock.patch.object(viewer, 'get_skip_event', return_value=event),
        mock.patch.object(viewer, 'navigate_to_asset', navigate),
        mock.patch.object(viewer, 'scheduler', _scheduler('other', [])),
    ):
        result = viewer._wait_or_wake(timeout)
    return result, navigate, event, bus.blockedTapCount.call_count


def test_touches_without_home_are_counted_as_ignored() -> None:
    calls, _ = _stats([2, 5], None)
    assert calls == [(touch_stats.IGNORED_TAPS, 3)]


def test_no_touches_counts_nothing() -> None:
    calls, _ = _stats([2, 2], None)
    assert calls == []


def test_opted_out_screen_does_not_poll_taps_without_home() -> None:
    with mock.patch.dict(device_settings, {'analytics_opt_out': True}):
        _, _, _, polls = _run_untargeted([2, 5])
    assert polls == 0


def test_wake_is_counted() -> None:
    calls, navigate = _stats([7, 7, 8], 'home')
    navigate.assert_called_once()
    assert calls == [(touch_stats.HOME_WAKES,)]


def test_touch_when_home_became_ineligible_is_ignored() -> None:
    calls, navigate = _stats([7, 9] + [9] * 10, ['home', None])
    navigate.assert_not_called()
    assert calls == [(touch_stats.IGNORED_TAPS, 2)]


@pytest.mark.parametrize(
    ('index', 'expected'),
    [(1, 0), (0, 0)],
)
def test_home_turn_is_skipped_when_it_was_next(
    index: int, expected: int
) -> None:
    sched = _scheduler('other', [OTHER, HOME])
    sched.index = index
    with mock.patch.object(viewer, 'scheduler', sched):
        viewer._skip_home_turn_if_next('home')
    assert sched.index == expected


@pytest.mark.django_db
@pytest.mark.parametrize(
    'change',
    [
        'disabled',
        'expired',
        'schedule_elapsed',
        'window',
        'not_interactive',
        'processing',
        'not_web',
        'deleted',
        'cleared',
        'moved',
    ],
)
def test_wake_revalidates_home_during_playback(change: str) -> None:
    plain = _asset('plain', False)
    home = _asset('home', True)
    home.play_order = 1
    if change == 'schedule_elapsed':
        home.end_date = timezone.now() + timedelta(seconds=1)
    home.save()
    replacement = _asset('replacement', True)
    replacement.play_order = 2
    replacement.save()
    set_touch_home(home, True)
    sched = Scheduler()
    sched.current_asset_id = plain.asset_id
    # The normal next asset is home; an invalid wake must not skip it
    # by changing the cursor before checking eligibility.
    sched.index = next(
        i
        for i, asset in enumerate(sched.assets)
        if asset['asset_id'] == home.asset_id
    )
    clock = _Clock()
    event = mock.Mock()
    waits = 0
    now = timezone.now()

    def wait(timeout: float) -> bool:
        nonlocal waits, now
        waits += 1
        clock.now += timeout
        if waits == 1:
            if change == 'schedule_elapsed':
                now += timedelta(seconds=2)
            elif change == 'deleted':
                home.delete()
            elif change == 'cleared':
                set_touch_home(home, False)
            elif change == 'moved':
                set_touch_home(replacement, True)
            else:
                edits: dict[str, dict[str, Any]] = {
                    'disabled': {'is_enabled': False},
                    'expired': {'end_date': now - timedelta(seconds=1)},
                    'window': {
                        'play_days': json.dumps(
                            [timezone.localtime(now).isoweekday() % 7 + 1]
                        )
                    },
                    'not_interactive': {'metadata': {}},
                    'processing': {'is_processing': True},
                    'not_web': {'mimetype': 'image'},
                }
                Asset.objects.filter(pk=home.pk).update(**edits[change])
        return False

    event.wait.side_effect = wait
    bus = mock.Mock()
    # One touch after the edit, then no further input.
    bus.blockedTapCount.side_effect = [0, 1, 1]
    with (
        mock.patch.object(viewer, 'scheduler', sched),
        mock.patch.object(viewer, 'browser_bus', bus),
        mock.patch.object(viewer, '_webview_supports_interactive', True),
        mock.patch.object(viewer, '_webview_supports_tap_count', True),
        mock.patch.object(viewer, 'monotonic', clock.monotonic),
        mock.patch.object(viewer, 'get_skip_event', return_value=event),
        mock.patch.object(timezone, 'now', side_effect=lambda: now),
    ):
        woke = viewer._wait_or_wake(1)
    if change == 'moved':
        assert woke is True
        shown = sched.get_next_asset()
        assert shown is not None
        assert shown['asset_id'] == replacement.asset_id
    else:
        assert woke is False
        assert sched.extra_asset is None
        # Even the old explicit-jump path must not be queued: it would
        # serve a disabled asset without checking the active playlist.
        assert sched.current_asset_id == plain.asset_id


@pytest.mark.django_db
@pytest.mark.parametrize('change', ['none', 'disabled', 'expired'])
def test_queued_home_is_revalidated_when_it_plays(change: str) -> None:
    """The touch jump is queued after validation but consumed on the
    next loop pass: a home asset disabled or out of schedule in between
    must not play (it never overrides the schedule)."""
    from anthias_viewer.playback import navigate_to_asset

    plain = _asset('plain', False)
    home = _asset('home', True)
    set_touch_home(home, True)
    sched = Scheduler()
    sched.current_asset_id = plain.asset_id
    with mock.patch('anthias_viewer.playback.skip_event'):
        navigate_to_asset(sched, home.asset_id, from_playlist=True)
    if change == 'disabled':
        Asset.objects.filter(pk=home.pk).update(is_enabled=False)
    elif change == 'expired':
        Asset.objects.filter(pk=home.pk).update(
            end_date=timezone.now() - timedelta(seconds=1)
        )
    shown = sched.get_next_asset()
    assert shown is not None
    assert sched.extra_asset is None
    assert sched.extra_asset_from_playlist is False
    if change == 'none':
        assert shown['asset_id'] == home.asset_id
    else:
        assert shown['asset_id'] == plain.asset_id


@pytest.mark.django_db
def test_operator_jump_stays_unconditional() -> None:
    """An explicit operator jump keeps its old meaning: it plays even
    an asset that isn't in the active playlist."""
    from anthias_viewer.playback import navigate_to_asset

    _asset('plain', False)
    other = _asset('other', True)
    Asset.objects.filter(pk=other.pk).update(is_enabled=False)
    sched = Scheduler()
    with mock.patch('anthias_viewer.playback.skip_event'):
        navigate_to_asset(sched, other.asset_id)
    shown = sched.get_next_asset()
    assert shown is not None
    assert shown['asset_id'] == other.asset_id
