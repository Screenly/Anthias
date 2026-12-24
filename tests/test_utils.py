import io
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock, patch

import certifi
import pytest
import requests
import sh

from anthias_common import utils
from anthias_common.utils import (
    generate_perfect_paper_password,
    handler,
    is_balena_app,
    is_ci,
    is_demo_node,
    is_docker,
    json_dump,
    memory_cache_mib,
    string_to_bool,
    template_handle_unicode,
    url_fails,
    validate_url,
)


def test_unicode_correctness_in_bottle_templates() -> None:
    assert template_handle_unicode('hello') == 'hello'
    assert template_handle_unicode('Привет') == 'Привет'


def test_json_tz() -> None:
    json_str = handler(datetime(2016, 7, 19, 12, 42, tzinfo=UTC))
    assert json_str == '2016-07-19T12:42:00+00:00'


@pytest.mark.django_db
def test_url_fails_returns_true_on_connection_error() -> None:
    with patch(
        'anthias_common.utils.requests.head',
        side_effect=requests.ConnectionError,
    ):
        assert url_fails('http://doesnotwork.example.com') is True


@pytest.mark.parametrize(
    'exc',
    [
        requests.exceptions.SSLError('untrusted certificate'),
        requests.exceptions.TooManyRedirects('redirect loop'),
        requests.exceptions.Timeout('slow origin'),
        requests.ConnectionError('connection refused'),
    ],
)
@pytest.mark.django_db
def test_url_fails_returns_true_on_any_requests_error(
    exc: Exception,
) -> None:
    """``url_fails`` is a boolean probe: every requests-level failure
    must resolve to ``True`` (unreachable) rather than escape and 500 a
    caller like asset creation. Includes a TLS/untrusted-cert
    ``SSLError`` and a ``TooManyRedirects`` redirect loop — the latter
    is a ``RequestException`` but *not* a ``ConnectionError``, so it
    guards the broadened ``except`` clause specifically."""
    with patch('anthias_common.utils.requests.head', side_effect=exc):
        # NOSONAR(S5332): mocked test URL, never fetched over the wire.
        assert url_fails('https://example.com') is True  # NOSONAR


@pytest.mark.django_db
def test_url_fails_returns_false_on_2xx_response() -> None:
    fake = MagicMock()
    fake.ok = True
    with patch('anthias_common.utils.requests.head', return_value=fake):
        assert url_fails('http://example.com') is False


@pytest.mark.parametrize(
    'verify_ssl,expected_verify',
    [
        (True, certifi.where()),
        (False, False),
    ],
)
@pytest.mark.django_db
def test_url_fails_honours_verify_ssl_toggle(
    verify_ssl: bool, expected_verify: Any
) -> None:
    """The "Verify SSL" setting must actually control TLS verification.

    Regression guard for forum #6726: turning verification off is the
    documented way to serve signage from a self-signed / private-CA
    host. The probe used to pass ``verify=True`` no matter what the
    operator chose, so a self-signed asset stayed unreachable and never
    displayed. Assert the ``verify`` kwarg handed to ``requests`` tracks
    the setting: the certifi bundle when on, ``False`` when off.
    """
    fake = MagicMock()
    fake.ok = True
    with (
        patch('anthias_common.utils.settings', {'verify_ssl': verify_ssl}),
        patch(
            'anthias_common.utils.requests.head', return_value=fake
        ) as mock_head,
    ):
        # NOSONAR(S5332): mocked test URL, never fetched over the wire.
        assert url_fails('https://self-signed.example') is False  # NOSONAR
    assert mock_head.call_args.kwargs['verify'] == expected_verify


@pytest.mark.parametrize(
    'verify_ssl_arg,expected_verify',
    [
        (True, certifi.where()),
        (False, False),
    ],
)
@pytest.mark.django_db
def test_url_fails_explicit_verify_ssl_arg_overrides_setting(
    verify_ssl_arg: bool, expected_verify: Any
) -> None:
    """An explicit ``verify_ssl`` argument wins over the device setting.

    The per-asset ``Asset.skip_ssl_verify`` override is realised by the
    reachability callers composing an effective flag and passing it here
    (``settings['verify_ssl'] and not asset.skip_ssl_verify``). Pin the
    contract: the argument, not the global setting, decides the ``verify``
    kwarg — the setting is deliberately the opposite of the argument to
    prove the argument is what's read.
    """
    fake = MagicMock()
    fake.ok = True
    with (
        patch(
            'anthias_common.utils.settings',
            {'verify_ssl': not verify_ssl_arg},
        ),
        patch(
            'anthias_common.utils.requests.head', return_value=fake
        ) as mock_head,
    ):
        # NOSONAR(S5332): mocked test URL, never fetched over the wire.
        assert (
            url_fails(  # NOSONAR
                'https://self-signed.example', verify_ssl=verify_ssl_arg
            )
            is False
        )
    assert mock_head.call_args.kwargs['verify'] == expected_verify


@pytest.mark.django_db
def test_url_fails_short_circuits_for_invalid_url() -> None:
    # validate_url() rejects schemeless paths, so url_fails should
    # return False without ever touching the network layer.
    with patch('anthias_common.utils.requests.head') as mock_head:
        assert url_fails('/home/user/file') is False
    mock_head.assert_not_called()


@pytest.mark.django_db
def test_rtsp_ffprobe_success_returns_false() -> None:
    with patch('anthias_common.utils.sh.Command') as mock_command:
        mock_command.return_value.return_value = ''
        assert not url_fails('rtsp://example.com/stream')
        mock_command.assert_called_once_with('ffprobe')


@pytest.mark.django_db
def test_rtmp_ffprobe_nonzero_exit_returns_true() -> None:
    err = sh.ErrorReturnCode_1('ffprobe', b'', b'cannot open stream')
    with patch('anthias_common.utils.sh.Command') as mock_command:
        mock_command.return_value.side_effect = err
        assert url_fails('rtmp://example.com/live')


@pytest.mark.django_db
def test_rtsp_ffprobe_timeout_returns_true() -> None:
    with patch('anthias_common.utils.sh.Command') as mock_command:
        mock_command.return_value.side_effect = sh.TimeoutException(
            124, 'ffprobe ...'
        )
        assert url_fails('rtsp://example.com/stream')


@pytest.mark.django_db
def test_rtsp_ffprobe_missing_returns_false() -> None:
    with patch('anthias_common.utils.sh.Command') as mock_command:
        mock_command.side_effect = sh.CommandNotFound('ffprobe')
        assert not url_fails('rtsp://example.com/stream')


@pytest.mark.parametrize(
    'value,expected',
    [
        ('y', True),
        ('Yes', True),
        ('t', True),
        ('TRUE', True),
        ('on', True),
        ('1', True),
        ('n', False),
        ('No', False),
        ('f', False),
        ('FALSE', False),
        ('off', False),
        ('0', False),
        (1, True),
        (0, False),
        (True, True),
        (False, False),
    ],
)
def test_string_to_bool_valid(value: Any, expected: bool) -> None:
    assert string_to_bool(value) is expected


@pytest.mark.parametrize('value', ['maybe', 'foo', '', '2'])
def test_string_to_bool_invalid_raises(value: str) -> None:
    with pytest.raises(ValueError):
        string_to_bool(value)


@pytest.mark.parametrize(
    'url,expected',
    [
        ('http://wireload.net/logo.png', True),
        ('https://wireload.net/logo.png', True),
        ('rtsp://example.com/stream', True),
        # rtmp is rejected — Qt6's QMediaPlayer can't open it, so we
        # don't let operators add a stream that renders black.
        ('rtmp://example.com/stream', False),
        ('hello', False),
        ('ftp://example.com', False),
        ('http://', False),
        ('', False),
    ],
)
def test_validate_url(url: str, expected: bool) -> None:
    assert validate_url(url) is expected


def test_is_ci_true(monkeypatch: Any) -> None:
    monkeypatch.setenv('CI', 'true')
    assert is_ci() is True


def test_is_ci_false(monkeypatch: Any) -> None:
    monkeypatch.delenv('CI', raising=False)
    assert is_ci() is False


def test_is_balena_app_true(monkeypatch: Any) -> None:
    monkeypatch.setenv('BALENA', '1')
    assert is_balena_app() is True


def test_is_balena_app_false(monkeypatch: Any) -> None:
    monkeypatch.delenv('BALENA', raising=False)
    assert is_balena_app() is False


def test_is_demo_node_true(monkeypatch: Any) -> None:
    monkeypatch.setenv('IS_DEMO_NODE', '1')
    assert is_demo_node() is True


def test_is_demo_node_false(monkeypatch: Any) -> None:
    monkeypatch.delenv('IS_DEMO_NODE', raising=False)
    assert is_demo_node() is False


def test_is_docker_uses_dockerenv_marker() -> None:
    with patch('anthias_common.utils.os.path.isfile', return_value=True):
        assert is_docker() is True
    with patch('anthias_common.utils.os.path.isfile', return_value=False):
        assert is_docker() is False


def test_generate_perfect_paper_password_length() -> None:
    pw = generate_perfect_paper_password(pw_length=12)
    assert len(pw) == 12


def test_generate_perfect_paper_password_no_symbols_excludes_punctuation() -> (
    None
):
    pw = generate_perfect_paper_password(pw_length=200, has_symbols=False)
    # !#%+ etc. removed when has_symbols=False.
    for ch in '!#%+:?@=':
        assert ch not in pw, f'Symbol {ch!r} should not appear'


def test_json_dump_serialises_datetime() -> None:
    out = json_dump({'when': datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)})
    assert '"2026-01-01T12:00:00+00:00"' in out


def test_handler_raises_for_non_serializable() -> None:
    with pytest.raises(TypeError):
        handler(object())


def test_get_balena_supervisor_api_response_uses_env(
    monkeypatch: Any,
) -> None:
    monkeypatch.setenv('BALENA_SUPERVISOR_ADDRESS', 'http://supervisor:5000')
    monkeypatch.setenv('BALENA_SUPERVISOR_API_KEY', 'k')
    fake = MagicMock()
    with patch(
        'anthias_common.utils.requests.get', return_value=fake
    ) as mock_get:
        result = utils.get_balena_supervisor_api_response('get', 'device')
    assert result is fake
    url = mock_get.call_args.args[0]
    assert 'http://supervisor:5000/v1/device?apikey=k' == url


def test_get_balena_device_info_calls_v1_device(monkeypatch: Any) -> None:
    monkeypatch.setenv('BALENA_SUPERVISOR_ADDRESS', 'http://x')
    monkeypatch.setenv('BALENA_SUPERVISOR_API_KEY', 'k')
    fake = MagicMock()
    with patch(
        'anthias_common.utils.requests.get', return_value=fake
    ) as mock_get:
        utils.get_balena_device_info()
    assert '/v1/device' in mock_get.call_args.args[0]


def test_get_node_mac_address_balena_returns_supervisor_mac(
    monkeypatch: Any,
) -> None:
    monkeypatch.setenv('BALENA', '1')
    fake = MagicMock(ok=True)
    fake.json.return_value = {'mac_address': 'aa:bb:cc:dd:ee:ff'}
    with patch(
        'anthias_common.utils.requests.get', return_value=fake
    ) as mock_get:
        assert utils.get_node_mac_address() == 'aa:bb:cc:dd:ee:ff'
    assert mock_get.call_args.kwargs['timeout'] is not None


@pytest.mark.parametrize(
    'side_effect',
    [
        requests.ConnectionError('Connection refused'),
        requests.Timeout('timed out'),
    ],
)
def test_get_node_mac_address_balena_supervisor_unreachable(
    monkeypatch: Any, side_effect: Exception
) -> None:
    # A supervisor that refuses connections must not 500 System Info.
    monkeypatch.setenv('BALENA', '1')
    with patch('anthias_common.utils.requests.get', side_effect=side_effect):
        assert utils.get_node_mac_address() == 'Unknown'


def test_get_node_mac_address_balena_bad_payload(monkeypatch: Any) -> None:
    monkeypatch.setenv('BALENA', '1')
    fake = MagicMock(ok=True)
    fake.json.side_effect = ValueError('not json')
    with patch('anthias_common.utils.requests.get', return_value=fake):
        assert utils.get_node_mac_address() == 'Unknown'


@pytest.mark.parametrize('payload', [[], None, 'x', {'ip_address': '1'}])
def test_get_node_mac_address_balena_payload_without_mac(
    monkeypatch: Any, payload: Any
) -> None:
    # Valid JSON that isn't a mapping with mac_address must not 500.
    monkeypatch.setenv('BALENA', '1')
    fake = MagicMock(ok=True)
    fake.json.return_value = payload
    with patch('anthias_common.utils.requests.get', return_value=fake):
        assert utils.get_node_mac_address() == 'Unknown'


def test_get_node_mac_address_balena_not_ok(
    monkeypatch: Any, caplog: Any
) -> None:
    monkeypatch.setenv('BALENA', '1')
    fake = MagicMock(ok=False, status_code=503)
    with (
        caplog.at_level('WARNING', logger='anthias_common.utils'),
        patch('anthias_common.utils.requests.get', return_value=fake),
    ):
        assert utils.get_node_mac_address() == 'Unknown'
    assert 'HTTP 503' in caplog.text


def test_balena_lookup_failure_does_not_log_the_api_key(
    monkeypatch: Any, caplog: Any
) -> None:
    # requests puts the URL, query string included, in its messages.
    monkeypatch.setenv('BALENA', '1')
    monkeypatch.setenv('BALENA_SUPERVISOR_ADDRESS', 'http://supervisor')
    monkeypatch.setenv('BALENA_SUPERVISOR_API_KEY', 'secret-key-123')
    url = 'http://supervisor/v1/device?apikey=secret-key-123'
    side_effect = requests.ConnectionError(f'Max retries exceeded: {url}')
    with (
        caplog.at_level('WARNING', logger='anthias_common.utils'),
        patch('anthias_common.utils.requests.get', side_effect=side_effect),
    ):
        assert utils.get_node_mac_address() == 'Unknown'
        assert utils.get_node_ip() == 'Unknown'
    assert 'ConnectionError' in caplog.text
    assert 'secret-key-123' not in caplog.text


def test_get_node_ip_balena_returns_supervisor_ip(monkeypatch: Any) -> None:
    monkeypatch.setenv('BALENA', '1')
    fake = MagicMock(ok=True)
    fake.json.return_value = {'ip_address': '10.0.0.5 192.168.1.5'}
    with patch(
        'anthias_common.utils.requests.get', return_value=fake
    ) as mock_get:
        assert utils.get_node_ip() == '10.0.0.5 192.168.1.5'
    assert mock_get.call_args.kwargs['timeout'] is not None


@pytest.mark.parametrize(
    'side_effect',
    [
        requests.ConnectionError('Connection refused'),
        requests.Timeout('timed out'),
    ],
)
def test_get_node_ip_balena_supervisor_unreachable(
    monkeypatch: Any, side_effect: Exception
) -> None:
    # /api/v2/info resolves the IP before the MAC; it must not 500 either.
    monkeypatch.setenv('BALENA', '1')
    with patch('anthias_common.utils.requests.get', side_effect=side_effect):
        assert utils.get_node_ip() == 'Unknown'


def test_reboot_via_balena_supervisor_uses_post(monkeypatch: Any) -> None:
    monkeypatch.setenv('BALENA_SUPERVISOR_ADDRESS', 'http://x')
    monkeypatch.setenv('BALENA_SUPERVISOR_API_KEY', 'k')
    fake = MagicMock()
    with patch(
        'anthias_common.utils.requests.post', return_value=fake
    ) as mock_post:
        utils.reboot_via_balena_supervisor()
    assert '/v1/reboot' in mock_post.call_args.args[0]


def test_shutdown_via_balena_supervisor_uses_post(monkeypatch: Any) -> None:
    monkeypatch.setenv('BALENA_SUPERVISOR_ADDRESS', 'http://x')
    monkeypatch.setenv('BALENA_SUPERVISOR_API_KEY', 'k')
    fake = MagicMock()
    with patch(
        'anthias_common.utils.requests.post', return_value=fake
    ) as mock_post:
        utils.shutdown_via_balena_supervisor()
    assert '/v1/shutdown' in mock_post.call_args.args[0]


def test_get_balena_supervisor_version_ok(monkeypatch: Any) -> None:
    monkeypatch.setenv('BALENA_SUPERVISOR_ADDRESS', 'http://x')
    monkeypatch.setenv('BALENA_SUPERVISOR_API_KEY', 'k')
    fake = MagicMock()
    fake.ok = True
    fake.json.return_value = {'version': '14.2.3'}
    with patch('anthias_common.utils.requests.get', return_value=fake):
        assert utils.get_balena_supervisor_version() == '14.2.3'


def test_get_balena_supervisor_version_error(monkeypatch: Any) -> None:
    monkeypatch.setenv('BALENA_SUPERVISOR_ADDRESS', 'http://x')
    monkeypatch.setenv('BALENA_SUPERVISOR_API_KEY', 'k')
    fake = MagicMock()
    fake.ok = False
    with patch('anthias_common.utils.requests.get', return_value=fake):
        assert (
            utils.get_balena_supervisor_version()
            == 'Error getting the Supervisor version'
        )


def test_template_handle_unicode_non_string() -> None:
    assert template_handle_unicode(42) == '42'
    assert template_handle_unicode(None) == 'None'


# ---------------------------------------------------------------------------
# Resolution detection — the helpers detect_screen_resolution() chains
# through. Each is pure I/O so we mock /sys readers with monkeypatch.


def test_drm_resolution_picks_first_connected_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A /sys/class/drm/card?-HDMI-A-1 dir reads as 'connected' with a
    1920x1080 mode → _drm_resolution() returns '1920x1080'."""
    from anthias_common import utils

    class FakeEntry:
        def __init__(self, name: str, path: str) -> None:
            self.name = name
            self.path = path

    monkeypatch.setattr(
        'anthias_common.utils.os.scandir',
        lambda _p: [FakeEntry('card1-HDMI-A-1', '/fake/drm/card1-HDMI-A-1')],
    )

    def fake_open(path: str, *_a: Any, **_k: Any) -> io.StringIO:
        if path.endswith('/status'):
            return io.StringIO('connected\n')
        if path.endswith('/modes'):
            return io.StringIO('1920x1080\n1280x720\n')
        raise OSError('unexpected path')

    monkeypatch.setattr('builtins.open', fake_open)
    assert utils._drm_resolution() == '1920x1080'


def test_fb_resolution_parses_comma_pair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from anthias_common import utils

    monkeypatch.setattr(
        'builtins.open', lambda *_a, **_k: io.StringIO('1920,1080\n')
    )
    assert utils._fb_resolution() == '1920x1080'


def test_fb_resolution_handles_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from anthias_common import utils

    def boom(*_a: Any, **_k: Any) -> None:
        raise OSError('no fb0')

    monkeypatch.setattr('builtins.open', boom)
    assert utils._fb_resolution() is None


# ---------------------------------------------------------------------------
# MAC interface detection — _detect_local_mac() picks default-route
# iface from /proc/net/route then reads /sys/class/net/<iface>/address.


def test_default_route_iface_picks_up_flag_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from anthias_common import utils

    sample = (
        'Iface\tDestination\tGateway\tFlags\n'
        'eth0\t00000000\t0100A8C0\t0003\t0\t0\t100\n'
        'eth0\t0000A8C0\t00000000\t0001\t0\t0\t0\n'
    )
    monkeypatch.setattr('builtins.open', lambda *_a, **_k: io.StringIO(sample))
    assert utils._default_route_iface() == 'eth0'


def test_default_route_iface_skips_down_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from anthias_common import utils

    # Same destination but RTF_UP=0 (flags=0002) — should NOT match.
    sample = (
        'Iface\tDestination\tGateway\tFlags\n'
        'eth0\t00000000\t0100A8C0\t0002\t0\t0\t100\n'
    )
    monkeypatch.setattr('builtins.open', lambda *_a, **_k: io.StringIO(sample))
    assert utils._default_route_iface() is None


def test_read_iface_mac_skips_zero_mac(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from anthias_common import utils

    monkeypatch.setattr(
        'builtins.open', lambda *_a, **_k: io.StringIO('00:00:00:00:00:00\n')
    )
    assert utils._read_iface_mac('eth0') is None


def test_read_iface_mac_returns_real_mac(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from anthias_common import utils

    monkeypatch.setattr(
        'builtins.open', lambda *_a, **_k: io.StringIO('aa:bb:cc:dd:ee:ff\n')
    )
    assert utils._read_iface_mac('eth0') == 'aa:bb:cc:dd:ee:ff'


def test_first_non_loopback_mac_skips_docker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from anthias_common import utils

    monkeypatch.setattr(
        'anthias_common.utils.os.listdir',
        lambda _p: ['lo', 'docker0', 'eth0', 'br-foo'],
    )
    monkeypatch.setattr(
        utils,
        '_read_iface_mac',
        lambda iface: 'aa:bb:cc:dd:ee:ff' if iface == 'eth0' else None,
    )
    assert utils._first_non_loopback_mac() == 'aa:bb:cc:dd:ee:ff'


def test_detect_local_mac_prefers_default_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from anthias_common import utils

    monkeypatch.setattr('anthias_common.utils.os.path.isdir', lambda _p: True)
    monkeypatch.setattr(utils, '_default_route_iface', lambda: 'wlan0')
    monkeypatch.setattr(
        utils,
        '_read_iface_mac',
        lambda iface: '11:22:33:44:55:66' if iface == 'wlan0' else None,
    )
    assert utils._detect_local_mac() == '11:22:33:44:55:66'


# ---------------------------------------------------------------------------
# LAN content — url_fails must probe a private/LAN host, not short-circuit
# on its address class. Serving signage from an intranet host, a NAS on a
# private subnet, or a sibling Docker container (which resolves to a
# private bridge address) is a first-class use case. See GH #3101.


@pytest.mark.django_db
def test_url_fails_probes_private_host_instead_of_rejecting() -> None:
    """A LAN host is probed like any other — HEAD actually fires.

    The reachable/unreachable verdict itself is already covered by
    ``test_url_fails_returns_false_on_2xx_response``; this guards the
    distinct behaviour that there is no private-address short-circuit
    (a regression guard for #3101), so it asserts the probe ran.
    """
    fake = MagicMock()
    fake.ok = True
    # NOSONAR(S5332): mocked test URL, never fetched over the wire.
    url = 'http://menu-webserver/index.html'  # NOSONAR(S5332)
    with patch(
        'anthias_common.utils.requests.head', return_value=fake
    ) as mock_head:
        assert url_fails(url) is False
    mock_head.assert_called_once()


def _vmem(total_mib: int, used_mib: int, free_mib: int) -> Any:
    return MagicMock(
        total=total_mib << 20,
        used=used_mib << 20,
        free=free_mib << 20,
    )


def test_memory_cache_mib_is_buffers_plus_cache_not_raw_buffers() -> None:
    # 8 GiB board: 3 used, 4 free, so 1 GiB is reclaimable. The raw
    # kernel "Buffers" line is deliberately set to a different value —
    # reading it instead of deriving the slice is the bug this guards
    # https://forums.screenly.io/t/api-memory-discrepancy/6721 ), and
    # it would make the figure 64 not 1024.
    vmem = _vmem(8192, 3072, 4096)
    vmem.buffers = 64 << 20
    assert memory_cache_mib(vmem) == 1024


def test_memory_cache_mib_clamps_negative_to_zero() -> None:
    # A kernel whose used + free overshoots total must not produce a
    # negative wedge in the System Info pie.
    assert memory_cache_mib(_vmem(1024, 900, 512)) == 0


def test_get_node_ip_without_host_agent_skips_second_wait(
    monkeypatch: Any, caplog: pytest.LogCaptureFixture, _mock_redis: MagicMock
) -> None:
    # The host agent never sets host_agent_ready: after the first wait, the
    # IP addresses cannot arrive, so the second wait must not run.
    monkeypatch.setenv('ENVIRONMENT', 'production')
    monkeypatch.setattr(utils, 'is_balena_app', lambda: False)
    monkeypatch.setattr(utils, 'sleep', lambda _: None)
    with caplog.at_level('INFO'):
        assert utils.get_node_ip() == 'Unable to retrieve IP.'
    keys = [c.args[0] for c in _mock_redis.get.call_args_list]
    assert 'ip_addresses_ready' not in keys
    assert 'Internet connection' not in caplog.text
    assert 'host agent' in caplog.text
    # The last addresses published by the host agent are still used.
    _mock_redis.set('ip_addresses', '["192.168.1.10"]')
    assert utils.get_node_ip() == '192.168.1.10'


def test_get_node_ip_reports_missing_ip_addresses_without_blaming_internet(
    monkeypatch: Any, caplog: pytest.LogCaptureFixture, _mock_redis: MagicMock
) -> None:
    # The host agent is ready but never publishes the IP addresses.
    monkeypatch.setenv('ENVIRONMENT', 'production')
    monkeypatch.setattr(utils, 'is_balena_app', lambda: False)
    monkeypatch.setattr('tenacity.nap.time.sleep', lambda _: None)
    _mock_redis.set('host_agent_ready', 'true')
    with caplog.at_level('INFO'):
        assert utils.get_node_ip() == 'Unable to retrieve IP.'
    assert 'Internet connection' not in caplog.text
    assert 'did not publish the IP addresses' in caplog.text
