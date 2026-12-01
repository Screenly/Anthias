"""Interactive (touch) webpage assets (SIRI-2498).

Covers the ``metadata`` helpers, the edit-form handler, the controller
mirror, and the viewer's input-gate / idle-reset loop. The v2 API
round-trips live with the other asset API tests in
``src/anthias_server/api/tests/test_assets.py``.
"""

import time
from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from unittest import mock

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

import anthias_viewer as viewer
from anthias_common import touch_stats
from anthias_server.app.models import (
    IDLE_TIMEOUT_S_DEFAULT,
    IDLE_TIMEOUT_S_MAX,
    IDLE_TIMEOUT_S_MIN,
    Asset,
    clamp_idle_timeout,
    is_interactive,
)
from anthias_server.controller import mirror
from anthias_server.settings import settings as device_settings
from anthias_viewer.media_player import MediaPlayerProxy

# --- helpers ---------------------------------------------------------------


@pytest.mark.parametrize(
    ('value', 'expected'),
    [
        (30, 30),
        ('45', 45),
        (0, IDLE_TIMEOUT_S_MIN),
        (-5, IDLE_TIMEOUT_S_MIN),
        (10**9, IDLE_TIMEOUT_S_MAX),
        (None, IDLE_TIMEOUT_S_DEFAULT),
        ('junk', IDLE_TIMEOUT_S_DEFAULT),
        ([], IDLE_TIMEOUT_S_DEFAULT),
        (True, IDLE_TIMEOUT_S_DEFAULT),
    ],
)
def test_clamp_idle_timeout(value: Any, expected: int) -> None:
    assert clamp_idle_timeout(value) == expected


@pytest.mark.parametrize(
    ('metadata', 'expected'),
    [
        ({'interactive': True}, True),
        ({'interactive': False}, False),
        ({'interactive': 'true'}, False),
        ({'interactive': 1}, False),
        ({}, False),
        (None, False),
        ('interactive', False),
    ],
)
def test_is_interactive_is_strict(metadata: Any, expected: bool) -> None:
    assert is_interactive(metadata) is expected


# --- edit form -------------------------------------------------------------


@pytest.fixture
def client() -> Client:
    return Client()


@pytest.fixture
def web_asset() -> Asset:
    now = timezone.now()
    return Asset.objects.create(
        name='Kiosk',
        uri='https://example.com',
        mimetype='webpage',
        duration=10,
        is_enabled=True,
        is_processing=False,
        play_order=0,
        start_date=now,
        end_date=now + timedelta(days=30),
        metadata={'refresh_interval_s': 30},
    )


def _post_update(client: Client, asset: Asset, **extra: Any) -> None:
    data = {
        'name': asset.name,
        'duration': str(asset.duration),
        'start_date': timezone.localtime(asset.start_date).strftime(
            '%Y-%m-%dT%H:%M'
        ),
        'end_date': timezone.localtime(asset.end_date).strftime(
            '%Y-%m-%dT%H:%M'
        ),
        **extra,
    }
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        client.post(
            reverse('anthias_app:assets_update', args=[asset.asset_id]),
            data=data,
        )


@pytest.mark.django_db
def test_form_enables_interactive_and_clamps_timeout(
    client: Client, web_asset: Asset
) -> None:
    _post_update(
        client,
        web_asset,
        interactive=['false', 'true'],
        idle_timeout_s='1',
    )
    web_asset.refresh_from_db()
    assert web_asset.metadata == {
        'refresh_interval_s': 30,
        'interactive': True,
        'idle_timeout_s': IDLE_TIMEOUT_S_MIN,
    }


@pytest.mark.django_db
def test_form_unticking_pops_interactive(
    client: Client, web_asset: Asset
) -> None:
    web_asset.metadata = {'interactive': True, 'idle_timeout_s': 90}
    web_asset.save()
    _post_update(client, web_asset, interactive='false', idle_timeout_s='90')
    web_asset.refresh_from_db()
    assert web_asset.metadata == {'idle_timeout_s': 90}


@pytest.mark.django_db
def test_form_without_field_leaves_metadata_alone(
    client: Client, web_asset: Asset
) -> None:
    web_asset.metadata = {'interactive': True}
    web_asset.save()
    _post_update(client, web_asset)
    web_asset.refresh_from_db()
    assert web_asset.metadata == {'interactive': True}


# --- controller mirror -----------------------------------------------------


@pytest.mark.django_db
def test_manifest_carries_interactive_fields(web_asset: Asset) -> None:
    web_asset.metadata = {'interactive': True, 'idle_timeout_s': 120}
    web_asset.save()
    (item,) = mirror.build_manifest().items
    assert item.spec['interactive'] is True
    assert item.spec['idle_timeout_s'] == 120


@pytest.mark.django_db
def test_screen_without_the_fields_is_not_drifted(web_asset: Asset) -> None:
    """A screen on an older release doesn't report ``interactive`` /
    ``idle_timeout_s``; that must not read as drift, or every sync would
    re-PATCH the asset forever."""
    (item,) = mirror.build_manifest().items
    remote = {
        k: v
        for k, v in item.patch_body().items()
        if k not in ('interactive', 'idle_timeout_s')
    }
    assert mirror._drifted(remote, item) is False
    assert mirror._drifted({**remote, 'interactive': True}, item) is True


# --- viewer ----------------------------------------------------------------


@pytest.fixture
def bus() -> Iterator[mock.Mock]:
    fake_bus = mock.Mock()
    fake_browser = mock.Mock()
    fake_browser.is_alive.return_value = True
    with (
        mock.patch.object(viewer, 'browser_bus', fake_bus),
        mock.patch.object(viewer, 'browser', fake_browser),
        mock.patch.object(viewer, 'current_browser_url', None),
        mock.patch.object(viewer, 'current_browser_headers', {}),
        mock.patch.object(viewer, '_webview_supports_interactive', True),
        mock.patch.object(
            viewer, '_webview_supports_set_request_headers', True
        ),
    ):
        yield fake_bus


def _gate_calls(bus: mock.Mock) -> list[str]:
    return [
        c[0]
        for c in bus.mock_calls
        if c[0] in ('loadPage', 'setInteractive', 'loadImage')
    ]


def test_interactive_page_opens_gate_after_loading(bus: mock.Mock) -> None:
    viewer.view_webpage('https://kiosk.example', interactive=True)
    assert _gate_calls(bus) == ['loadPage', 'setInteractive']
    bus.setInteractive.assert_called_once_with(True)


def test_ordinary_page_closes_gate_before_loading(bus: mock.Mock) -> None:
    viewer.view_webpage('https://example.com')
    assert _gate_calls(bus) == ['setInteractive', 'loadPage']
    bus.setInteractive.assert_called_once_with(False)


def test_image_closes_gate(bus: mock.Mock) -> None:
    viewer.view_image('https://example.com/a.png')
    bus.setInteractive.assert_called_once_with(False)


def test_video_closes_gate_before_playback(bus: mock.Mock) -> None:
    """The gate closes before the player starts, so a previous
    interactive page can't take touches while the video spins up."""
    order: list[str] = []
    bus.setInteractive.side_effect = lambda *_: order.append('gate')
    player = mock.Mock()
    player.play.side_effect = lambda: order.append('play')
    skip_event = mock.Mock()
    skip_event.wait.return_value = False
    with (
        mock.patch.object(
            MediaPlayerProxy, 'get_instance', return_value=player
        ),
        mock.patch.object(viewer, 'get_skip_event', return_value=skip_event),
    ):
        viewer.view_video('/data/a.mp4', 10, time.monotonic())
    assert order[:2] == ['gate', 'play']
    bus.setInteractive.assert_called_with(False)


def test_gate_stays_closed_while_load_is_deferred(bus: mock.Mock) -> None:
    """A transient setRequestHeaders failure defers the load, leaving the
    previous asset's page up; it must not become touchable."""
    bus.setRequestHeaders.side_effect = RuntimeError('Timeout')
    viewer.view_webpage(
        'https://kiosk.example',
        headers={'X-Token': 'a'},
        interactive=True,
    )
    bus.loadPage.assert_not_called()
    bus.setAllowedSites.assert_not_called()
    # Closed, not just left alone: the page still up may be a previous
    # interactive asset's, whose gate is open.
    bus.setInteractive.assert_called_once_with(False)


def test_gate_stays_closed_when_only_url_matches(bus: mock.Mock) -> None:
    """An ordinary page on the same URL is up and the interactive load
    is deferred: matching the URL alone must not open the gate."""
    bus.setRequestHeaders.side_effect = RuntimeError('Timeout')
    with (
        mock.patch.object(
            viewer, 'current_browser_url', 'https://same.example'
        ),
        mock.patch.object(viewer, 'current_browser_isolated', False),
    ):
        viewer.view_webpage('https://same.example', interactive=True)
    bus.loadPage.assert_not_called()
    bus.setInteractive.assert_called_once_with(False)


def test_load_deferred_when_page_isolation_fails(bus: mock.Mock) -> None:
    """A transient setPageIsolated failure must not load an interactive
    page into the persistent default profile."""
    bus.setPageIsolated.side_effect = RuntimeError('Timeout')
    with mock.patch.object(viewer, 'current_browser_isolated', False):
        viewer.view_webpage('https://kiosk.example', interactive=True)
        assert viewer.current_browser_url is None
    bus.loadPage.assert_not_called()
    bus.setInteractive.assert_called_once_with(False)


def test_gate_stays_closed_when_allowed_sites_fail(bus: mock.Mock) -> None:
    bus.setAllowedSites.side_effect = RuntimeError('Timeout')
    viewer.view_webpage(
        'https://kiosk.example',
        interactive=True,
        allowed_sites=['booking.example.com'],
    )
    bus.loadPage.assert_called_once()
    bus.setInteractive.assert_called_once_with(False)


def test_missing_slots_latch_off(bus: mock.Mock) -> None:
    bus.setInteractive.side_effect = RuntimeError(
        'org.freedesktop.DBus.Error.UnknownMethod: No such method'
    )
    viewer.view_image('https://example.com/a.png')
    assert viewer._webview_supports_interactive is False
    viewer.view_image('https://example.com/b.png')
    assert bus.setInteractive.call_count == 1


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


def _run_wait(
    readings: list[int],
    duration: float,
    idle_timeout_s: int,
    skip_at: int | None = None,
    reset_fails: bool = False,
) -> tuple[mock.Mock, int]:
    """Drive ``_wait_interactive`` with a scripted ``msSinceInput``
    sequence; each skip_event.wait advances the clock by its timeout."""
    clock = _Clock()
    bus = mock.Mock()
    bus.msSinceInput.side_effect = readings
    if reset_fails:
        bus.resetSession.side_effect = RuntimeError('Transient reset failure')
    waits = {'n': 0}

    def fake_wait(timeout: float) -> bool:
        waits['n'] += 1
        clock.now += timeout
        return skip_at is not None and waits['n'] == skip_at

    event = mock.Mock()
    event.wait.side_effect = fake_wait
    with (
        mock.patch.object(viewer, 'browser_bus', bus),
        mock.patch.object(viewer, '_webview_supports_interactive', True),
        mock.patch.object(viewer, 'monotonic', clock.monotonic),
        mock.patch.object(viewer, 'get_skip_event', return_value=event),
    ):
        viewer._wait_interactive(clock.now + duration, idle_timeout_s)
    return bus, waits['n']


def test_untouched_page_leaves_at_deadline() -> None:
    bus, waits = _run_wait([-1] * 10, duration=3, idle_timeout_s=60)
    assert waits == 3
    bus.resetSession.assert_not_called()


def test_touch_holds_rotation_then_resets_after_idle() -> None:
    # Touched at once; still in use well past the 2 s deadline; then
    # idle long enough; after the reset nobody touches it again and the
    # deadline has passed, so it leaves.
    readings = [0, 500, 1500, 3000, 9000, 10000]
    bus, _ = _run_wait(readings, duration=2, idle_timeout_s=10)
    bus.resetSession.assert_called_once_with()
    assert bus.msSinceInput.call_count == len(readings)


def test_reset_page_plays_out_the_rest_of_its_slot() -> None:
    readings = [0, 10000, -1, -1, -1, -1]
    bus, waits = _run_wait(readings, duration=4, idle_timeout_s=10)
    bus.resetSession.assert_called_once_with()
    assert waits == 4


def test_skip_while_in_use_resets_first() -> None:
    bus, _ = _run_wait([0, 100], duration=60, idle_timeout_s=10, skip_at=2)
    bus.resetSession.assert_called_once_with()


def test_skip_on_untouched_page_does_not_reset() -> None:
    bus, _ = _run_wait([-1, -1], duration=60, idle_timeout_s=10, skip_at=1)
    bus.resetSession.assert_not_called()


def test_unsupported_webview_falls_back_to_timed_wait() -> None:
    clock = _Clock()
    event = mock.Mock()
    event.wait.return_value = False
    with (
        mock.patch.object(viewer, '_webview_supports_interactive', False),
        mock.patch.object(viewer, 'monotonic', clock.monotonic),
        mock.patch.object(viewer, 'get_skip_event', return_value=event),
    ):
        viewer._wait_interactive(clock.now + 30, 60)
    event.wait.assert_called_once_with(timeout=30)


# --- touch telemetry -------------------------------------------------------


def _sessions(readings: list[int], **kwargs: Any) -> list[float]:
    with mock.patch.object(viewer, '_record_touch_session') as record:
        _run_wait(readings, **kwargs)
    return [c.args[0] for c in record.call_args_list]


def test_session_runs_from_first_to_last_touch() -> None:
    # Touched at 1000, again at 1001, then idle until the reset.
    assert _sessions([0, 0, 1000, 10000], duration=2, idle_timeout_s=10) == [
        1.0
    ]


def test_session_ends_when_skipped() -> None:
    assert _sessions([0, 100], duration=60, idle_timeout_s=10, skip_at=2) == [
        pytest.approx(0.9)
    ]


def test_two_visitors_are_two_sessions() -> None:
    # One visitor, reset, then a second one who also walks away.
    readings = [0, 10000, -1, 0, 0, 10000] + [-1] * 10
    assert _sessions(readings, duration=10, idle_timeout_s=10) == [0.0, 1.0]


def test_untouched_page_has_no_session() -> None:
    assert _sessions([-1] * 10, duration=3, idle_timeout_s=60) == []


def test_failed_reset_does_not_count_a_session() -> None:
    assert (
        _sessions(
            [60000, 61000],
            duration=0,
            idle_timeout_s=60,
            skip_at=2,
            reset_fails=True,
        )
        == []
    )


@pytest.mark.parametrize('opted_out', [False, True])
def test_session_stats_respect_analytics_opt_out(opted_out: bool) -> None:
    with (
        mock.patch.dict(device_settings, {'analytics_opt_out': opted_out}),
        mock.patch.object(touch_stats, 'record_session') as record,
    ):
        viewer._record_touch_session(12.0)
    assert record.called is not opted_out


def test_touchscreen_state_is_published() -> None:
    with (
        mock.patch.object(viewer, '_touchscreen_attached', return_value=True),
        mock.patch.object(touch_stats, 'set_touchscreen_attached') as publish,
    ):
        viewer._publish_touchscreen_attached()
    publish.assert_called_once_with(viewer.r, True)


# --- touch rotation --------------------------------------------------------


def test_touchscreen_attached_reads_copied_udev_entries(tmp_path: Any) -> None:
    (tmp_path / 'c13:64').write_text('E:ID_INPUT=1\nE:ID_INPUT_KEY=1\n')
    with mock.patch.object(viewer, 'TOUCH_UDEV_GLOB', str(tmp_path / 'c13:*')):
        assert viewer._touchscreen_attached() is False
        (tmp_path / 'c13:65').write_text(
            'E:ID_INPUT=1\nE:ID_INPUT_TOUCHSCREEN=1\n'
        )
        assert viewer._touchscreen_attached() is True


def test_rotation_change_with_touchscreen_restarts_viewer() -> None:
    event = mock.Mock()
    with (
        mock.patch.object(viewer, '_touchscreen_attached', return_value=True),
        mock.patch.object(viewer, '_rotation_value', return_value=90),
        mock.patch.object(viewer, '_last_applied_rotation', 0),
        mock.patch.object(viewer, '_touch_rotation_restart_pending', False),
        mock.patch.object(viewer, '_apply_wlr_transform') as m_wlr,
        mock.patch.object(viewer, 'get_skip_event', return_value=event),
    ):
        viewer._maybe_reapply_rotation()
        assert viewer._touch_rotation_restart_pending is True
        event.set.assert_called_once_with()
        m_wlr.assert_not_called()
        with pytest.raises(SystemExit):
            viewer._consume_touch_rotation_restart()


def test_no_restart_without_pending_flag() -> None:
    with mock.patch.object(viewer, '_touch_rotation_restart_pending', False):
        viewer._consume_touch_rotation_restart()


@pytest.mark.parametrize('duration', [0, 300])
def test_failed_idle_reset_waits_and_accepts_skip(duration: float) -> None:
    # A failing reset leaves msSinceInput above the idle threshold.
    # This used to retry without waiting, ignoring skips entirely.
    bus, waits = _run_wait(
        [60000, 61000],
        duration=duration,
        idle_timeout_s=60,
        skip_at=2,
        reset_fails=True,
    )
    assert waits == 2
    assert bus.msSinceInput.call_count == 2
    # Two paced retries, then a final best-effort reset on skip.
    assert bus.resetSession.call_count == 3


# --- asset list chip -------------------------------------------------------


@pytest.mark.django_db
def test_asset_list_marks_interactive_pages(
    client: Client, web_asset: Asset
) -> None:
    page = client.get(reverse('anthias_app:home'))
    assert 'ti-hand-finger' not in page.content.decode()
    web_asset.metadata = {'interactive': True}
    web_asset.save()
    page = client.get(reverse('anthias_app:home'))
    assert 'ti-hand-finger' in page.content.decode()


def test_is_interactive_asset_filter_is_strict() -> None:
    from anthias_server.app.templatetags.asset_filters import (
        is_interactive_asset,
    )

    assert is_interactive_asset(Asset(metadata={'interactive': True}))
    assert not is_interactive_asset(Asset(metadata={'interactive': 'true'}))
    assert not is_interactive_asset(Asset(metadata={}))


# --- allowed sites ---------------------------------------------------------


@pytest.mark.parametrize(
    ('raw', 'expected'),
    [
        ('Booking.Example.com', 'booking.example.com'),
        ('*.example.com', '*.example.com'),
        (
            'https://Pay.example.com:8443/checkout',
            'https://pay.example.com:8443',
        ),
        ('http://example.com/', 'http://example.com'),
        ('http://example.com:0', 'http://example.com:0'),
        ('192.168.8.22', '192.168.8.22'),
        ('localhost', 'localhost'),
        ('ftp://example.com', None),
        ('https://user:pw@example.com', None),
        ('exa mple.com', None),
        ('-bad.example.com', None),
        ('*.', None),
        ('[::1]', None),
        ('', None),
        (42, None),
    ],
)
def test_normalize_allowed_site(raw: Any, expected: str | None) -> None:
    from anthias_server.app.models import normalize_allowed_site

    assert normalize_allowed_site(raw) == expected


def test_allowed_sites_parsing_and_validation() -> None:
    from anthias_server.app.models import (
        MAX_ALLOWED_SITES,
        normalize_allowed_sites,
        parse_allowed_sites_lines,
        validate_allowed_sites,
    )

    assert parse_allowed_sites_lines(
        'a.example.com\nb.example.com, a.example.com  not!valid\n'
    ) == ['a.example.com', 'b.example.com']
    assert validate_allowed_sites(['a.com', 'bad bad']) == (
        ['a.com'],
        ['bad bad'],
    )
    assert validate_allowed_sites('a.com')[1]
    assert normalize_allowed_sites('a.com') == []
    many = [f's{i}.example.com' for i in range(MAX_ALLOWED_SITES + 5)]
    assert len(normalize_allowed_sites(many)) == MAX_ALLOWED_SITES


@pytest.mark.django_db
def test_form_saves_allowed_sites(client: Client, web_asset: Asset) -> None:
    _post_update(
        client,
        web_asset,
        interactive='true',
        idle_timeout_s='60',
        allowed_sites='Booking.example.com\n*.cdn.example.org\nnot valid!',
    )
    web_asset.refresh_from_db()
    assert web_asset.metadata['allowed_sites'] == [
        'booking.example.com',
        '*.cdn.example.org',
    ]
    _post_update(
        client,
        web_asset,
        interactive='true',
        idle_timeout_s='60',
        allowed_sites='',
    )
    web_asset.refresh_from_db()
    assert 'allowed_sites' not in web_asset.metadata


@pytest.mark.django_db
def test_manifest_carries_allowed_sites(web_asset: Asset) -> None:
    web_asset.metadata = {
        'interactive': True,
        'allowed_sites': ['booking.example.com', 'not valid!'],
    }
    web_asset.save()
    (item,) = mirror.build_manifest().items
    assert item.spec['allowed_sites'] == ['booking.example.com']


def test_viewer_sends_allowed_sites_before_opening_gate(
    bus: mock.Mock,
) -> None:
    import json

    viewer.view_webpage(
        'https://kiosk.example',
        interactive=True,
        allowed_sites=['booking.example.com'],
    )
    calls = [
        c[0]
        for c in bus.mock_calls
        if c[0] in ('loadPage', 'setAllowedSites', 'setInteractive')
    ]
    assert calls == ['loadPage', 'setAllowedSites', 'setInteractive']
    bus.setAllowedSites.assert_called_once_with(
        json.dumps(['booking.example.com'])
    )


# --- isolated profile for interactive pages ---------------------------------


def test_interactive_page_loads_isolated(bus: mock.Mock) -> None:
    with mock.patch.object(viewer, 'current_browser_isolated', False):
        viewer.view_webpage('https://kiosk.example', interactive=True)
        assert viewer.current_browser_isolated is True
    calls = [
        c[0] for c in bus.mock_calls if c[0] in ('setPageIsolated', 'loadPage')
    ]
    assert calls == ['setPageIsolated', 'loadPage']
    bus.setPageIsolated.assert_called_once_with(True)


def test_same_url_reloads_when_isolation_changes(bus: mock.Mock) -> None:
    """The same URL used by an ordinary asset and an interactive one must
    still be reloaded, into the right profile."""
    with (
        mock.patch.object(
            viewer, 'current_browser_url', 'https://same.example'
        ),
        mock.patch.object(viewer, 'current_browser_isolated', False),
    ):
        viewer.view_webpage('https://same.example', interactive=True)
    bus.loadPage.assert_called_once()
    bus.setPageIsolated.assert_called_once_with(True)


@pytest.mark.django_db
@pytest.mark.parametrize(
    'serializer_name',
    ['CreateAssetSerializerV2', 'UpdateAssetSerializerV2'],
)
def test_api_rejects_non_string_allowed_sites(serializer_name: str) -> None:
    """A number must be rejected, not coerced to ``'42'`` and accepted."""
    from anthias_server.api.serializers import v2

    cls = getattr(v2, serializer_name)
    bad = cls(data={'allowed_sites': [42]}, partial=True)
    bad.is_valid()
    assert 'allowed_sites' in bad.errors
    serializer = cls()
    raw = serializer.fields['allowed_sites'].run_validation(
        ['Booking.example.com']
    )
    assert serializer.validate_allowed_sites(raw) == ['booking.example.com']


def test_admin_cannot_write_touch_home_directly() -> None:
    """The admin form must not bypass set_touch_home()."""
    from django.contrib import admin as django_admin

    model_admin = django_admin.site._registry[Asset]
    assert 'touch_home' in model_admin.get_readonly_fields(mock.Mock())
