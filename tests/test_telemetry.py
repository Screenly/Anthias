import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from redis.exceptions import ConnectionError as RedisConnectionError
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import HTTPError, Timeout

from anthias_common import touch_stats
from anthias_server.app.models import Asset, DeviceIdentity
from anthias_server.lib import telemetry

pytestmark = pytest.mark.django_db


@pytest.fixture
def redis_data() -> dict[str, str]:
    return {}


@pytest.fixture
def settings_data() -> dict[str, Any]:
    return {
        'analytics_opt_out': False,
        'resolution': '1920x1080',
        'audio_output': 'hdmi',
        'use_ssl': False,
    }


@pytest.fixture
def fake_redis(redis_data: dict[str, str]) -> MagicMock:
    fake = MagicMock()
    fake.get.side_effect = redis_data.get
    fake.set.side_effect = lambda key, value, ex=None: redis_data.__setitem__(
        key, value
    )
    fake.expire.side_effect = lambda key, _ttl: None
    return fake


@pytest.fixture
def telemetry_env(
    fake_redis: MagicMock,
    settings_data: dict[str, Any],
) -> Iterator[None]:
    patches = [
        patch.object(telemetry, 'r', fake_redis),
        patch.object(telemetry, 'is_ci', return_value=False),
        patch.object(telemetry, 'is_balena_app', return_value=False),
        patch.object(telemetry, 'get_git_branch', return_value='master'),
        patch.object(telemetry, 'get_git_short_hash', return_value='abc1234'),
        patch.object(
            telemetry, 'parse_cpu_info', return_value={'model': 'Pi 4'}
        ),
    ]
    settings_patch = patch.object(telemetry, 'settings')
    mock_settings = settings_patch.start()
    mock_settings.__getitem__.side_effect = settings_data.__getitem__
    for p in patches:
        p.start()
    try:
        yield
    finally:
        settings_patch.stop()
        for p in patches:
            p.stop()


@patch.object(telemetry, 'requests_post')
def test_sends_event_when_no_cooldown(
    mock_post: Any, telemetry_env: None
) -> None:
    with patch.dict('os.environ', {'DEVICE_TYPE': 'pi4-64'}):
        assert telemetry.send_telemetry() is True

    mock_post.assert_called_once()
    call_args = mock_post.call_args
    url = call_args.args[0]
    assert 'measurement_id=' in url
    assert 'api_secret=' in url

    payload = json.loads(call_args.kwargs['data'])
    assert len(payload['client_id']) == 15
    event = payload['events'][0]
    assert event['name'] == 'device_active'
    params = event['params']
    assert params['branch'] == 'master'
    assert params['commit_short'] == 'abc1234'
    assert params['device_type'] == 'pi4-64'
    assert params['hardware_model'] == 'Pi 4'
    # NOOBS is gone.
    assert 'is_noobs' not in params
    assert 'NOOBS' not in params
    # Asset counts always present even when DB is empty.
    assert 'asset_count' in params
    assert 'asset_image_count' in params
    assert 'asset_video_count' in params
    assert 'asset_webpage_count' in params
    # Display + TLS adoption.
    assert params['resolution'] == '1920x1080'
    assert params['audio_output'] == 'hdmi'
    assert params['tls_enabled'] is False
    # The released CalVer, which GA4's "Version distribution" report
    # reads via its version_name dimension. Never sent before, so that
    # report showed ~3,700 devices as "(not reported)".
    assert params['version_name']
    assert params['version_name'] != 'unknown'


@patch.object(telemetry, 'requests_post')
def test_passes_timeout(mock_post: Any, telemetry_env: None) -> None:
    telemetry.send_telemetry()
    assert mock_post.call_args.kwargs['timeout'] == telemetry.ANALYTICS_TIMEOUT


@patch.object(telemetry, 'requests_post')
def test_skips_when_cooldown_set(
    mock_post: Any,
    telemetry_env: None,
    redis_data: dict[str, str],
) -> None:
    redis_data[telemetry.TELEMETRY_COOLDOWN_KEY] = '1'
    assert telemetry.send_telemetry() is False
    mock_post.assert_not_called()


@patch.object(telemetry, 'requests_post')
def test_skips_when_opted_out(
    mock_post: Any,
    telemetry_env: None,
    settings_data: dict[str, Any],
) -> None:
    settings_data['analytics_opt_out'] = True
    assert telemetry.send_telemetry() is False
    mock_post.assert_not_called()


@patch.object(telemetry, 'requests_post')
def test_skips_in_ci(mock_post: Any, telemetry_env: None) -> None:
    with patch.object(telemetry, 'is_ci', return_value=True):
        assert telemetry.send_telemetry() is False
    mock_post.assert_not_called()


@patch.object(telemetry, 'requests_post', side_effect=RequestsConnectionError)
def test_swallows_connection_error_and_skips_cooldown(
    _mock_post: Any,
    telemetry_env: None,
    redis_data: dict[str, str],
) -> None:
    assert telemetry.send_telemetry() is False
    # No cooldown set — next tick retries.
    assert telemetry.TELEMETRY_COOLDOWN_KEY not in redis_data


@patch.object(telemetry, 'requests_post', side_effect=Timeout)
def test_swallows_timeout(
    _mock_post: Any,
    telemetry_env: None,
    redis_data: dict[str, str],
) -> None:
    assert telemetry.send_telemetry() is False
    assert telemetry.TELEMETRY_COOLDOWN_KEY not in redis_data


@patch.object(telemetry, 'requests_post')
def test_sets_cooldown_after_success(
    _mock_post: Any,
    telemetry_env: None,
    redis_data: dict[str, str],
    fake_redis: MagicMock,
) -> None:
    telemetry.send_telemetry()
    assert telemetry.TELEMETRY_COOLDOWN_KEY in redis_data
    # Value and TTL are written in a single atomic SET so a soft time
    # limit can't strand the cooldown key without an expiry.
    fake_redis.set.assert_any_call(
        telemetry.TELEMETRY_COOLDOWN_KEY,
        '1',
        ex=telemetry.TELEMETRY_COOLDOWN_TTL,
    )


@patch.object(telemetry, 'requests_post')
def test_reuses_the_device_id_in_the_database(
    mock_post: Any,
    telemetry_env: None,
    redis_data: dict[str, str],
) -> None:
    DeviceIdentity.objects.create(
        pk=DeviceIdentity.SINGLETON_PK, device_id='persisted-id-123'
    )
    redis_data[telemetry.LEGACY_DEVICE_ID_KEY] = 'stale-redis-id'
    telemetry.send_telemetry()
    payload = json.loads(mock_post.call_args.kwargs['data'])
    assert payload['client_id'] == 'persisted-id-123'
    # The database wins, and the legacy key is brought in step.
    assert redis_data[telemetry.LEGACY_DEVICE_ID_KEY] == 'persisted-id-123'


@patch.object(telemetry, 'requests_post')
def test_generates_and_stores_a_new_device_id_in_the_database(
    mock_post: Any,
    telemetry_env: None,
    redis_data: dict[str, str],
) -> None:
    telemetry.send_telemetry()
    row = DeviceIdentity.objects.get()
    assert row.pk == DeviceIdentity.SINGLETON_PK
    assert len(row.device_id) == telemetry.DEVICE_ID_LENGTH
    payload = json.loads(mock_post.call_args.kwargs['data'])
    assert payload['client_id'] == row.device_id
    # Mirrored to the legacy key, so a rollback keeps reporting it.
    assert redis_data[telemetry.LEGACY_DEVICE_ID_KEY] == row.device_id
    # And the next send reuses it.
    assert telemetry.get_device_id() == row.device_id


@patch.object(telemetry, 'requests_post')
def test_carries_the_redis_device_id_over_to_the_database(
    mock_post: Any,
    telemetry_env: None,
    redis_data: dict[str, str],
) -> None:
    """A device upgraded from an image that kept the id in Redis keeps
    it, so GA4 doesn't count it as a new device. The Redis key stays
    for a rollback to that image."""
    redis_data[telemetry.LEGACY_DEVICE_ID_KEY] = 'legacy-id-12345'
    telemetry.send_telemetry()
    assert DeviceIdentity.objects.get().device_id == 'legacy-id-12345'
    payload = json.loads(mock_post.call_args.kwargs['data'])
    assert payload['client_id'] == 'legacy-id-12345'
    assert redis_data[telemetry.LEGACY_DEVICE_ID_KEY] == 'legacy-id-12345'


def test_generates_a_device_id_when_redis_is_unreachable(
    telemetry_env: None,
    fake_redis: MagicMock,
) -> None:
    fake_redis.get.side_effect = RedisConnectionError
    fake_redis.set.side_effect = RedisConnectionError
    device_id = telemetry.get_device_id()
    assert len(device_id) == telemetry.DEVICE_ID_LENGTH
    assert DeviceIdentity.objects.get().device_id == device_id


@patch.object(telemetry, 'requests_post')
def test_version_name_carries_the_released_calver(
    mock_post: Any, telemetry_env: None
) -> None:
    """GA4's "Version distribution" report keys on `version_name`, and
    nothing ever sent it — not this payload, and not the pre-#2798 one
    either, whose `Pi_Version` was the *hardware* model. So the report
    could only ever show "(not reported)".

    Sourced from get_anthias_release() (pyproject.toml, shipped in the
    image) rather than an env var, because env vars are the known
    failure mode for telemetry params."""
    with patch.object(
        telemetry, 'get_anthias_release', return_value='2026.8.0'
    ):
        assert telemetry.send_telemetry() is True
    params = json.loads(mock_post.call_args.kwargs['data'])['events'][0][
        'params'
    ]
    assert params['version_name'] == '2026.8.0'


@patch.object(telemetry, 'requests_post')
def test_version_name_falls_back_to_an_explicit_bucket(
    mock_post: Any, telemetry_env: None
) -> None:
    """get_anthias_release() returns '' when both its sources fail. Send
    'unknown' rather than the empty string, so such a device shows up as
    its own bucket in GA4 instead of silently rejoining the
    "(not reported)" pile that hid this bug in the first place."""
    with patch.object(telemetry, 'get_anthias_release', return_value=''):
        assert telemetry.send_telemetry() is True
    params = json.loads(mock_post.call_args.kwargs['data'])['events'][0][
        'params'
    ]
    assert params['version_name'] == 'unknown'


def test_asset_counts_let_a_soft_time_limit_through() -> None:
    """The blanket "degrade to zeros" arm must not eat celery's one
    soft-limit delivery: swallowing it here left
    ``send_telemetry_task``'s handler unreachable and the pool child to
    be SIGKILLed at the 60s hard limit (Sentry ANTHIAS-A / 9 / B)."""
    with (
        patch.object(
            Asset.objects,
            'filter',
            side_effect=SoftTimeLimitExceeded(),
        ),
        pytest.raises(SoftTimeLimitExceeded),
    ):
        telemetry._get_asset_counts()


def test_asset_counts_still_degrade_to_zeros_on_a_db_fault() -> None:
    with patch.object(Asset.objects, 'filter', side_effect=OSError('no db')):
        assert telemetry._get_asset_counts()['asset_count'] == 0


@patch.object(telemetry, 'requests_post')
def test_device_active_reports_multi_screen_role(
    mock_post: Any, telemetry_env: None
) -> None:
    with patch.object(
        telemetry, '_multi_screen_role', return_value=(False, True)
    ):
        assert telemetry.send_telemetry() is True
    payload = json.loads(mock_post.call_args.kwargs['data'])
    assert [e['name'] for e in payload['events']] == ['device_active']
    params = payload['events'][0]['params']
    assert params['is_controller'] is False
    assert params['is_managed'] is True
    # GA4 drops events with more than 25 parameters.
    assert len(params) <= 25


@patch.object(telemetry, 'requests_post')
def test_controller_adds_an_anonymous_controller_health_event(
    mock_post: Any, telemetry_env: None
) -> None:
    counts = {'screens_total': 3, 'screens_online': 2, 'screens_low_disk': 1}
    with (
        patch.object(
            telemetry, '_multi_screen_role', return_value=(True, False)
        ),
        patch(
            'anthias_server.controller.health.cluster_summary',
            return_value=counts,
        ),
        patch('anthias_server.controller.models.Node.objects'),
    ):
        assert telemetry.send_telemetry() is True
    payload = json.loads(mock_post.call_args.kwargs['data'])
    names = [e['name'] for e in payload['events']]
    assert names == ['device_active', 'controller_health']
    assert payload['events'][0]['params']['is_controller'] is True
    assert payload['events'][1]['params'] == counts


@patch.object(telemetry, 'requests_post')
def test_controller_health_failure_still_sends_device_active(
    mock_post: Any, telemetry_env: None
) -> None:
    with (
        patch.object(
            telemetry, '_multi_screen_role', return_value=(True, False)
        ),
        patch(
            'anthias_server.controller.health.cluster_summary',
            side_effect=RuntimeError('db gone'),
        ),
        patch('anthias_server.controller.models.Node.objects'),
    ):
        assert telemetry.send_telemetry() is True
    payload = json.loads(mock_post.call_args.kwargs['data'])
    assert [e['name'] for e in payload['events']] == ['device_active']


@patch.object(telemetry, 'requests_post')
def test_opt_out_sends_no_controller_health_either(
    mock_post: Any, telemetry_env: None, settings_data: dict[str, Any]
) -> None:
    settings_data['analytics_opt_out'] = True
    with patch.object(
        telemetry, '_multi_screen_role', return_value=(True, False)
    ):
        assert telemetry.send_telemetry() is False
    mock_post.assert_not_called()


def test_multi_screen_role_degrades_to_false_on_a_fault() -> None:
    with patch(
        'anthias_server.lib.management.is_managed',
        side_effect=RuntimeError('db gone'),
    ):
        assert telemetry._multi_screen_role() == (False, False)


def test_multi_screen_role_lets_a_soft_time_limit_through() -> None:
    with (
        patch(
            'anthias_server.lib.management.is_managed',
            side_effect=SoftTimeLimitExceeded(),
        ),
        pytest.raises(SoftTimeLimitExceeded),
    ):
        telemetry._multi_screen_role()


@pytest.mark.django_db
def test_controller_health_event_reads_stored_readings() -> None:
    from django.utils import timezone

    from anthias_server.controller import health
    from anthias_server.controller.models import Node, NodeStatus

    Node.objects.create(
        name='Lobby',
        host='lobby.lan',
        fingerprint='a' * 64,
        token_ciphertext='x',
        status=NodeStatus.ONLINE,
        health=health.health_from_info(
            {'free_space': '200.0\xa0MB', 'storage': {'status': 'ok'}}
        ),
        health_at=timezone.now(),
    )
    event = telemetry._controller_health_event()
    assert event is not None
    params = event['params']
    assert isinstance(params, dict)
    assert params['screens_total'] == 1
    assert params['screens_low_disk'] == 1
    # Counts only: nothing that identifies a screen.
    assert all(isinstance(v, int) for v in params.values())
    assert 'lobby' not in json.dumps(event).lower()


# --- touch (SIRI-2498) ------------------------------------------------------


@pytest.mark.django_db
def test_touch_setup_counts_only_enabled_interactive_pages() -> None:
    common = {'duration': 10, 'is_processing': False}
    Asset.objects.create(
        name='kiosk',
        uri='https://example.com',
        mimetype='webpage',
        is_enabled=True,
        metadata={'interactive': True},
        touch_home=True,
        **common,
    )
    Asset.objects.create(
        name='off',
        uri='https://example.org',
        mimetype='webpage',
        is_enabled=False,
        metadata={'interactive': True},
        **common,
    )
    Asset.objects.create(
        name='plain',
        uri='https://example.net',
        mimetype='webpage',
        is_enabled=True,
        metadata={'interactive': 'true'},
        **common,
    )
    with patch.object(touch_stats, 'touchscreen_attached', return_value=True):
        assert telemetry._touch_setup() == {
            'asset_interactive_count': 1,
            'touchscreen_attached': True,
            'touch_home_set': True,
        }


def test_touch_setup_degrades_on_faults() -> None:
    with (
        patch.object(Asset.objects, 'filter', side_effect=OSError),
        patch.object(touch_stats, 'touchscreen_attached', side_effect=OSError),
    ):
        assert telemetry._touch_setup() == {
            'asset_interactive_count': 0,
            'touchscreen_attached': False,
            'touch_home_set': False,
        }


_TOUCH_STATS = {
    'sessions': 3,
    'session_seconds': 95,
    'sessions_lt10s': 1,
    'sessions_10_60s': 1,
    'sessions_1_5m': 1,
    'sessions_gt5m': 0,
}


@patch.object(telemetry, 'requests_post')
def test_touch_activity_event_is_sent_and_consumed(
    mock_post: Any, telemetry_env: None
) -> None:
    with (
        patch.object(touch_stats, 'snapshot', return_value=_TOUCH_STATS),
        patch.object(touch_stats, 'consume') as consume,
    ):
        assert telemetry.send_telemetry() is True
    payload = json.loads(mock_post.call_args.kwargs['data'])
    names = [e['name'] for e in payload['events']]
    assert names == ['device_active', 'touch_activity']
    device = payload['events'][0]['params']
    assert 'asset_interactive_count' in device
    assert 'touchscreen_attached' in device
    assert len(device) <= 25
    assert payload['events'][1]['params'] == {
        'touch_sessions': 3,
        'touch_session_seconds': 95,
        'touch_sessions_lt10s': 1,
        'touch_sessions_10_60s': 1,
        'touch_sessions_1_5m': 1,
        'touch_sessions_gt5m': 0,
    }
    consume.assert_called_once_with(telemetry.r, _TOUCH_STATS)


@patch.object(telemetry, 'requests_post')
def test_no_touch_activity_event_without_activity(
    mock_post: Any, telemetry_env: None
) -> None:
    idle = dict.fromkeys(_TOUCH_STATS, 0)
    with (
        patch.object(touch_stats, 'snapshot', return_value=idle),
        patch.object(touch_stats, 'consume') as consume,
    ):
        assert telemetry.send_telemetry() is True
    payload = json.loads(mock_post.call_args.kwargs['data'])
    assert [e['name'] for e in payload['events']] == ['device_active']
    consume.assert_not_called()


@patch.object(telemetry, 'requests_post', side_effect=Timeout)
def test_failed_send_keeps_touch_stats(
    _mock_post: Any, telemetry_env: None
) -> None:
    with (
        patch.object(touch_stats, 'snapshot', return_value=_TOUCH_STATS),
        patch.object(touch_stats, 'consume') as consume,
    ):
        assert telemetry.send_telemetry() is False
    consume.assert_not_called()


@patch.object(telemetry, 'requests_post')
def test_rejected_send_keeps_touch_stats_and_cooldown(
    mock_post: Any, telemetry_env: None, redis_data: dict[str, str]
) -> None:
    mock_post.return_value.raise_for_status.side_effect = HTTPError('500')
    with (
        patch.object(touch_stats, 'snapshot', return_value=_TOUCH_STATS),
        patch.object(touch_stats, 'consume') as consume,
    ):
        assert telemetry.send_telemetry() is False
    consume.assert_not_called()
    assert telemetry.TELEMETRY_COOLDOWN_KEY not in redis_data
