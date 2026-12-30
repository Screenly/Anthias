"""HDMI-CEC input switching (One Touch Play) and volume and channel keys,
from the native binding to the API.

The wire-level behaviour (which logical address gets each key, the
press/release pair, falling back from the audio system to the TV for
volume) is covered by the Rust tests in
``rust/anthias_display/src/cec.rs``.
"""

import json
from typing import Any
from unittest import mock

import pytest
from django.test import Client
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from anthias_server.lib import (
    cec,
    cec_client,
    diagnostics,
    display_backend,
    display_telemetry,
    necpd,
)


@pytest.fixture
def api_client() -> APIClient:
    return APIClient()


@pytest.fixture
def client() -> Client:
    return Client()


# ---------------------------------------------------------------------------
# Native binding
# ---------------------------------------------------------------------------


def _native() -> Any:
    native = pytest.importorskip('anthias_native.cec')
    if not hasattr(native, 'press_key'):
        pytest.skip('installed anthias_native predates press_key')
    return native


@pytest.mark.parametrize('key', list(cec.RemoteKey))
def test_press_key_forwards_the_key_name(key: cec.RemoteKey) -> None:
    native = _native()
    with mock.patch.object(
        native, 'press_key', return_value=(1, 1)
    ) as command:
        assert cec.press_key(key) == (1, 1)
    command.assert_called_once_with(key.value)


def test_press_key_busy_bus_raises_for_retry() -> None:
    native = _native()
    with (
        mock.patch.object(native, 'press_key', return_value=None),
        pytest.raises(cec.CecBusyError),
    ):
        cec.press_key(cec.RemoteKey.VOLUME_UP)


def test_native_binding_knows_every_python_key() -> None:
    """The Python enum and the Rust parser must agree on key names; a
    name only one side knows would surface as a ValueError at press
    time. Without ``/dev/cec*`` each press is a no-op ``(0, 0)``; a host
    with an adapter is skipped so the test never presses real keys."""
    native = _native()
    if cec.CecAdapter.enumerate():
        pytest.skip('this host has a CEC adapter; not touching the bus')
    for key in cec.RemoteKey:
        try:
            assert native.press_key(key.value) == (0, 0)
        except ValueError:
            pytest.fail(f'native press_key rejects {key.value!r}')


def test_native_binding_rejects_unknown_keys() -> None:
    """Rejected while parsing, before any adapter is touched, so this
    is safe on any host."""
    native = _native()
    with pytest.raises(ValueError, match='louder'):
        native.press_key('louder')


def test_action_maps_cover_every_key_once() -> None:
    keys = [*cec.VOLUME_ACTIONS.values(), *cec.CHANNEL_ACTIONS.values()]
    assert sorted(keys) == sorted(cec.RemoteKey)


# ---------------------------------------------------------------------------
# Backends
# ---------------------------------------------------------------------------


def test_cec_backend_presses_the_key() -> None:
    with mock.patch.object(cec, 'press_key', return_value=(1, 1)) as press:
        assert display_backend.CecBackend().press_key(
            cec.RemoteKey.CHANNEL_UP
        ) == (1, 1)
    press.assert_called_once_with(cec.RemoteKey.CHANNEL_UP)


@pytest.mark.parametrize(
    'key', [cec.RemoteKey.CHANNEL_UP, cec.RemoteKey.CHANNEL_DOWN]
)
def test_nec_backend_has_no_channel_keys(key: cec.RemoteKey) -> None:
    with pytest.raises(display_backend.UnsupportedOperationError):
        display_backend.NecBackend().press_key(key)


@pytest.mark.parametrize(
    ('key', 'call'),
    [
        (cec.RemoteKey.VOLUME_UP, ('step_volume', {'up': True})),
        (cec.RemoteKey.VOLUME_DOWN, ('step_volume', {'up': False})),
        (cec.RemoteKey.MUTE, ('toggle_mute', {})),
    ],
)
def test_nec_backend_sets_volume_and_mute(
    key: cec.RemoteKey, call: tuple[str, dict[str, bool]]
) -> None:
    name, kwargs = call
    with mock.patch.object(necpd, name, return_value=(1, 1)) as command:
        assert display_backend.NecBackend().press_key(key) == (1, 1)
    command.assert_called_once_with(**kwargs)


def test_unavailable_backend_refuses_remote_keys() -> None:
    with pytest.raises(display_backend.DisplayUnavailableError):
        display_backend.UnavailableBackend().press_key(cec.RemoteKey.MUTE)


# ---------------------------------------------------------------------------
# Viewer handler
# ---------------------------------------------------------------------------


def _viewer_reply(backend: Any, key: cec.RemoteKey) -> dict[str, Any]:
    import anthias_viewer as viewer

    with (
        mock.patch.object(display_backend, 'active', return_value=backend),
        mock.patch.object(viewer, 'reply_sender') as sender,
        mock.patch.object(display_telemetry, 'report') as report,
    ):
        viewer._reply_display_key('corr', key)
    sender.send.assert_called_once()
    correlation_id, payload = sender.send.call_args.args
    assert correlation_id == 'corr'
    return {**payload, '_reported': report.call_count}


def test_viewer_replies_with_the_counts() -> None:
    backend = display_backend.CecBackend()
    with mock.patch.object(cec, 'press_key', return_value=(1, 2)) as press:
        payload = _viewer_reply(backend, cec.RemoteKey.VOLUME_DOWN)
    press.assert_called_once_with(cec.RemoteKey.VOLUME_DOWN)
    assert payload == {'acknowledged': 1, 'attempted': 2, '_reported': 0}


def test_viewer_reports_busy_without_an_error() -> None:
    backend = display_backend.CecBackend()
    with mock.patch.object(
        cec, 'press_key', side_effect=cec.CecBusyError('busy')
    ):
        payload = _viewer_reply(backend, cec.RemoteKey.VOLUME_UP)
    assert payload['busy'] is True
    assert 'error' not in payload


def test_viewer_reports_a_failed_key_press() -> None:
    backend = display_backend.CecBackend()
    with mock.patch.object(
        cec, 'press_key', side_effect=TimeoutError('adapter stalled')
    ):
        payload = _viewer_reply(backend, cec.RemoteKey.CHANNEL_DOWN)
    assert payload['error'] == 'no-reply'
    assert payload['_reported'] == 1


def test_viewer_marks_unsupported_backends() -> None:
    payload = _viewer_reply(
        display_backend.NecBackend(), cec.RemoteKey.CHANNEL_UP
    )
    assert payload['unsupported'] is True
    assert 'Sharp/NEC' in payload['error']
    assert payload['_reported'] == 0


def test_viewer_refuses_while_selecting_a_backend() -> None:
    import anthias_viewer as viewer

    with (
        mock.patch.object(viewer, '_display_backend_selecting') as selecting,
        mock.patch.object(viewer, 'reply_sender') as sender,
    ):
        selecting.is_set.return_value = True
        viewer._reply_display_key('corr', cec.RemoteKey.VOLUME_UP)
    assert sender.send.call_args.args[1]['busy'] is True


@pytest.mark.parametrize('key', list(cec.RemoteKey))
def test_viewer_routes_each_key_command(key: cec.RemoteKey) -> None:
    import anthias_viewer as viewer

    handler = viewer.commands[f'display_key_{key}']
    with (
        mock.patch.object(display_backend, 'active') as active,
        mock.patch.object(viewer, 'reply_sender'),
    ):
        active.return_value.press_key.return_value = (1, 1)
        active.return_value.busy_errors.return_value = ()
        active.return_value.errors.return_value = ()
        handler('corr')
    active.return_value.press_key.assert_called_once_with(key)


# ---------------------------------------------------------------------------
# Server -> viewer client
# ---------------------------------------------------------------------------


def _client_bus(reply: dict[str, Any]) -> tuple[Any, Any]:
    collector = mock.MagicMock()
    collector.recv_json.return_value = reply
    return (
        mock.patch(
            'anthias_server.lib.cec_client.ViewerPublisher.get_instance'
        ),
        mock.patch(
            'anthias_server.lib.cec_client.ReplyCollector.get_instance',
            return_value=collector,
        ),
    )


@pytest.mark.parametrize('key', list(cec.RemoteKey))
def test_client_sends_the_key_command(key: cec.RemoteKey) -> None:
    p1, p2 = _client_bus({'acknowledged': 1, 'attempted': 1})
    with p1 as publisher, p2:
        assert cec_client.press_key(key) == (1, 1)
    sent = publisher.return_value.send_to_viewer.call_args.args[0]
    assert sent.startswith(f'display_key_{key.value}&')


@pytest.mark.parametrize(
    ('reply', 'error'),
    [
        ({'busy': True}, cec_client.ViewerUnavailableError),
        ({'error': 'stalled'}, cec_client.DisplayCommandError),
        (
            {'error': 'no keys', 'unsupported': True},
            cec_client.UnsupportedOperationError,
        ),
    ],
)
def test_client_maps_failed_replies(
    reply: dict[str, Any], error: type[Exception]
) -> None:
    p1, p2 = _client_bus(reply)
    with p1, p2, pytest.raises(error):
        cec_client.press_key(cec.RemoteKey.VOLUME_UP)


# ---------------------------------------------------------------------------
# Operator-facing message
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ('key', 'counts', 'ok', 'fragment'),
    [
        (cec.RemoteKey.VOLUME_UP, (1, 1), True, 'turned up on 1 display'),
        (cec.RemoteKey.CHANNEL_UP, (2, 2), True, 'changed channel on 2'),
        (cec.RemoteKey.MUTE, (1, 2), True, '1 of 2'),
        (cec.RemoteKey.VOLUME_DOWN, (0, 1), False, 'not acknowledged'),
        (cec.RemoteKey.CHANNEL_DOWN, (0, 0), False, 'no CEC link'),
    ],
)
def test_press_display_key_messages(
    key: cec.RemoteKey, counts: tuple[int, int], ok: bool, fragment: str
) -> None:
    with mock.patch.object(cec_client, 'press_key', return_value=counts):
        result, message = diagnostics.press_display_key(key)
    assert result is ok
    assert fragment in message


@pytest.mark.parametrize(
    'error',
    [
        cec_client.ViewerUnavailableError('viewer did not answer'),
        cec_client.DisplayCommandError({'error': 'viewer did not answer'}),
        cec_client.UnsupportedOperationError('viewer did not answer'),
    ],
)
def test_press_display_key_surfaces_failures(error: Exception) -> None:
    with mock.patch.object(cec_client, 'press_key', side_effect=error):
        ok, message = diagnostics.press_display_key(cec.RemoteKey.MUTE)
    assert ok is False
    assert message.startswith('Mute failed')
    assert 'viewer did not answer' not in message


# ---------------------------------------------------------------------------
# REST API (v2)
# ---------------------------------------------------------------------------

_MIXINS = 'anthias_server.api.views.mixins.diagnostics'

_ROUTES = [
    ('api:display_volume_v2', 'up', cec.RemoteKey.VOLUME_UP),
    ('api:display_volume_v2', 'down', cec.RemoteKey.VOLUME_DOWN),
    ('api:display_volume_v2', 'mute', cec.RemoteKey.MUTE),
    ('api:display_channel_v2', 'up', cec.RemoteKey.CHANNEL_UP),
    ('api:display_channel_v2', 'down', cec.RemoteKey.CHANNEL_DOWN),
]


def _post(api_client: APIClient, route: str, action: str) -> Any:
    return api_client.post(reverse(route, kwargs={'action': action}))


@pytest.mark.django_db
@pytest.mark.parametrize(('route', 'action', 'key'), _ROUTES)
def test_api_presses_the_key(
    api_client: APIClient, route: str, action: str, key: cec.RemoteKey
) -> None:
    with (
        mock.patch(f'{_MIXINS}.cec_available', return_value=True),
        mock.patch(f'{_MIXINS}.display_control_backend', return_value='cec'),
        mock.patch(
            f'{_MIXINS}.press_display_key', return_value=(True, 'sent')
        ) as press,
    ):
        response = _post(api_client, route, action)
    assert response.status_code == status.HTTP_200_OK
    assert response.data == {'message': 'sent'}
    press.assert_called_once_with(key)


@pytest.mark.django_db
def test_api_failure_returns_502(api_client: APIClient) -> None:
    with (
        mock.patch(f'{_MIXINS}.cec_available', return_value=True),
        mock.patch(f'{_MIXINS}.display_control_backend', return_value='cec'),
        mock.patch(
            f'{_MIXINS}.press_display_key',
            return_value=(False, 'Mute was not acknowledged.'),
        ),
    ):
        response = _post(api_client, 'api:display_volume_v2', 'mute')
    assert response.status_code == status.HTTP_502_BAD_GATEWAY


@pytest.mark.django_db
@pytest.mark.parametrize(
    ('route', 'action'),
    [
        ('api:display_volume_v2', 'louder'),
        # Mute is a volume key, not a channel one.
        ('api:display_channel_v2', 'mute'),
    ],
)
def test_api_rejects_unknown_actions(
    api_client: APIClient, route: str, action: str
) -> None:
    with mock.patch(f'{_MIXINS}.press_display_key') as press:
        response = _post(api_client, route, action)
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    press.assert_not_called()


@pytest.mark.django_db
def test_api_returns_503_without_display_control(
    api_client: APIClient,
) -> None:
    with (
        mock.patch(f'{_MIXINS}.cec_available', return_value=False),
        mock.patch(f'{_MIXINS}.press_display_key') as press,
    ):
        response = _post(api_client, 'api:display_channel_v2', 'up')
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    press.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize('action', ['up', 'down'])
def test_api_channel_keys_return_409_for_sharp_nec(
    api_client: APIClient, action: str
) -> None:
    with (
        mock.patch(f'{_MIXINS}.cec_available', return_value=True),
        mock.patch(f'{_MIXINS}.display_control_backend', return_value='nec'),
        mock.patch(f'{_MIXINS}.press_display_key') as press,
    ):
        response = _post(api_client, 'api:display_channel_v2', action)
    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.data == {'message': diagnostics.NO_REMOTE_KEYS_MESSAGE}
    press.assert_not_called()


@pytest.mark.django_db
def test_api_input_returns_409_for_sharp_nec(api_client: APIClient) -> None:
    with (
        mock.patch(f'{_MIXINS}.cec_available', return_value=True),
        mock.patch(f'{_MIXINS}.display_control_backend', return_value='nec'),
        mock.patch(f'{_MIXINS}.switch_display_input') as switch,
    ):
        response = api_client.post(reverse('api:display_input_v2'))
    assert response.status_code == status.HTTP_409_CONFLICT
    switch.assert_not_called()


_VOLUME_ROUTES = [r for r in _ROUTES if r[0] == 'api:display_volume_v2']


@pytest.mark.django_db
@pytest.mark.parametrize('backend', ['cec', 'nec'])
@pytest.mark.parametrize(('route', 'action', 'key'), _VOLUME_ROUTES)
def test_api_volume_goes_through_the_active_backend(
    api_client: APIClient,
    backend: str,
    route: str,
    action: str,
    key: cec.RemoteKey,
) -> None:
    """CEC and Sharp/NEC share the route, the viewer round trip and
    the response: only the viewer's backend differs."""
    with (
        mock.patch(f'{_MIXINS}.cec_available', return_value=True),
        mock.patch(f'{_MIXINS}.display_control_backend', return_value=backend),
        mock.patch.object(
            cec_client, 'press_key', return_value=(1, 1)
        ) as press,
    ):
        response = _post(api_client, route, action)
    assert response.status_code == status.HTTP_200_OK
    label, done = diagnostics._KEY_WORDING[key]
    assert response.data == {'message': f'{label}: {done} on 1 display.'}
    press.assert_called_once_with(key)


@pytest.mark.django_db
@pytest.mark.parametrize('backend', ['samsung', 'lg'])
@pytest.mark.parametrize('action', ['up', 'down', 'mute'])
def test_api_volume_returns_409_for_samsung_and_lg(
    api_client: APIClient, backend: str, action: str
) -> None:
    with (
        mock.patch(f'{_MIXINS}.cec_available', return_value=True),
        mock.patch(f'{_MIXINS}.display_control_backend', return_value=backend),
        mock.patch(f'{_MIXINS}.press_display_key') as press,
    ):
        response = _post(api_client, 'api:display_volume_v2', action)
    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.data == {'message': diagnostics.NO_VOLUME_KEYS_MESSAGE}
    press.assert_not_called()


@pytest.mark.django_db
def test_power_route_still_matches_on_and_off(api_client: APIClient) -> None:
    """The key routes sit beside ``display/<state>``; they must not
    shadow it."""
    with (
        mock.patch(f'{_MIXINS}.cec_available', return_value=True),
        mock.patch(
            f'{_MIXINS}.set_display_power', return_value=(True, 'sent')
        ) as power,
    ):
        response = api_client.post(
            reverse('api:display_power_v2', kwargs={'state': 'on'})
        )
    assert response.status_code == status.HTTP_200_OK
    power.assert_called_once_with(on=True)


# ---------------------------------------------------------------------------
# Settings page
# ---------------------------------------------------------------------------

_VIEWS = 'anthias_server.app.views.diagnostics'


@pytest.mark.django_db
@pytest.mark.parametrize(
    ('route', 'action', 'key'),
    [
        ('anthias_app:settings_display_volume', 'down', 'volume_down'),
        ('anthias_app:settings_display_channel', 'up', 'channel_up'),
    ],
)
def test_settings_button_presses_the_key(
    client: Client, route: str, action: str, key: str
) -> None:
    from django.contrib.messages import get_messages

    with (
        mock.patch(f'{_VIEWS}.cec_available', return_value=True),
        mock.patch(f'{_VIEWS}.display_control_backend', return_value='cec'),
        mock.patch(
            f'{_VIEWS}.press_display_key', return_value=(True, 'key sent')
        ) as press,
    ):
        response = client.post(reverse(route, kwargs={'action': action}))
    assert response.status_code == 302
    press.assert_called_once_with(cec.RemoteKey(key))
    assert str(next(iter(get_messages(response.wsgi_request)))) == 'key sent'


@pytest.mark.django_db
@pytest.mark.parametrize(
    ('action', 'available', 'backend'),
    [
        ('louder', True, 'cec'),
        ('up', False, 'cec'),
        ('up', True, 'samsung'),
        ('mute', True, 'lg'),
    ],
)
def test_settings_key_is_refused(
    client: Client, action: str, available: bool, backend: str
) -> None:
    with (
        mock.patch(f'{_VIEWS}.cec_available', return_value=available),
        mock.patch(f'{_VIEWS}.display_control_backend', return_value=backend),
        mock.patch(f'{_VIEWS}.press_display_key') as press,
    ):
        response = client.post(
            reverse(
                'anthias_app:settings_display_volume',
                kwargs={'action': action},
            )
        )
    assert response.status_code == 302
    press.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize('backend', ['cec', 'nec'])
@pytest.mark.parametrize(
    ('route', 'action', 'key'),
    [
        ('anthias_app:settings_display_volume', 'up', 'volume_up'),
        ('anthias_app:settings_display_volume', 'mute', 'mute'),
    ],
)
def test_settings_volume_buttons_work_for_cec_and_nec(
    client: Client, backend: str, route: str, action: str, key: str
) -> None:
    from django.contrib.messages import get_messages

    with (
        mock.patch(f'{_VIEWS}.cec_available', return_value=True),
        mock.patch(f'{_VIEWS}.display_control_backend', return_value=backend),
        mock.patch.object(
            cec_client, 'press_key', return_value=(1, 1)
        ) as press,
    ):
        response = client.post(reverse(route, kwargs={'action': action}))
    assert response.status_code == 302
    press.assert_called_once_with(cec.RemoteKey(key))
    label, done = diagnostics._KEY_WORDING[cec.RemoteKey(key)]
    assert [str(m) for m in get_messages(response.wsgi_request)] == [
        f'{label}: {done} on 1 display.'
    ]


@pytest.mark.django_db
@pytest.mark.parametrize('backend', ['cec', 'nec'])
@pytest.mark.parametrize(
    ('result', 'kind'),
    [
        ((True, 'Mute: toggled mute on 1 display.'), 'success'),
        ((False, 'Mute was not acknowledged.'), 'error'),
    ],
)
def test_settings_key_over_htmx_answers_with_a_toast_and_no_content(
    client: Client, backend: str, result: tuple[bool, str], kind: str
) -> None:
    """The buttons post over htmx: no redirect or page reload, so
    focus stays on the button, and the outcome comes back as a toast,
    the same for both backends."""
    with (
        mock.patch(f'{_VIEWS}.cec_available', return_value=True),
        mock.patch(f'{_VIEWS}.display_control_backend', return_value=backend),
        mock.patch(f'{_VIEWS}.press_display_key', return_value=result),
    ):
        response = client.post(
            reverse('anthias_app:settings_display_volume', args=['mute']),
            HTTP_HX_REQUEST='true',
        )
    assert response.status_code == 204
    assert json.loads(response['HX-Trigger']) == {
        'toast': {'kind': kind, 'message': result[1]}
    }


@pytest.mark.django_db
def test_refused_key_over_htmx_is_an_error_toast(client: Client) -> None:
    with (
        mock.patch(f'{_VIEWS}.cec_available', return_value=True),
        mock.patch(f'{_VIEWS}.display_control_backend', return_value='nec'),
        mock.patch(f'{_VIEWS}.press_display_key') as press,
    ):
        response = client.post(
            reverse('anthias_app:settings_display_channel', args=['up']),
            HTTP_HX_REQUEST='true',
        )
    assert response.status_code == 204
    assert json.loads(response['HX-Trigger'])['toast'] == {
        'kind': 'error',
        'message': diagnostics.NO_REMOTE_KEYS_MESSAGE,
    }
    press.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize('backend', ['cec', 'nec'])
def test_settings_key_buttons_post_in_place_one_at_a_time(
    client: Client, backend: str
) -> None:
    with (
        mock.patch(
            'anthias_server.app.page_context.diagnostics.cec_available',
            return_value=True,
        ),
        mock.patch(
            'anthias_server.app.page_context.diagnostics.'
            'display_control_backend',
            return_value=backend,
        ),
    ):
        body = client.get(reverse('anthias_app:settings')).content.decode()
    for action in ('up', 'down', 'mute'):
        url = reverse('anthias_app:settings_display_volume', args=[action])
        assert f'hx-post="{url}"' in body
    assert body.count('hx-sync="closest #display-keys:drop"') == (
        6 if backend == 'cec' else 3
    )
    assert 'x-data="{ busy: false }"' in body
    # Set once the request is sent (nothing can cancel it after that)
    # and cleared on after-request, which htmx fires for every sent
    # request: reply, error, abort or timeout.
    assert '@htmx:before-send="busy = true"' in body
    assert '@htmx:after-request="busy = false"' in body
    assert 'The outcome will appear as a toast' not in body
    assert 'A message shows whether each one worked.' in body


@pytest.mark.django_db
@pytest.mark.parametrize(
    ('backend', 'available', 'volume', 'cec_only'),
    [
        ('cec', True, True, True),
        ('nec', True, True, False),
        ('samsung', True, False, False),
        ('lg', True, False, False),
        ('cec', False, False, False),
        ('nec', False, False, False),
    ],
)
def test_settings_page_shows_the_controls_the_backend_has(
    client: Client, backend: str, available: bool, volume: bool, cec_only: bool
) -> None:
    with (
        mock.patch(
            'anthias_server.app.page_context.diagnostics.cec_available',
            return_value=available,
        ),
        mock.patch(
            'anthias_server.app.page_context.diagnostics.'
            'display_control_backend',
            return_value=backend,
        ),
    ):
        response = client.get(reverse('anthias_app:settings'))
    assert response.status_code == 200
    body = response.content.decode()
    for action in ('up', 'down', 'mute'):
        url = reverse('anthias_app:settings_display_volume', args=[action])
        assert (url in body) is volume
    assert ('Switch to Anthias' in body) is cec_only
    assert (
        reverse('anthias_app:settings_display_channel', args=['up']) in body
    ) is cec_only


# ---------------------------------------------------------------------------
# Switch to Anthias (One Touch Play)
# ---------------------------------------------------------------------------


def test_switch_input_forwards_the_native_counts() -> None:
    native = _native()
    with mock.patch.object(
        native, 'switch_input', return_value=(1, 2)
    ) as command:
        assert cec.switch_input() == (1, 2)
    command.assert_called_once_with()


def test_switch_input_busy_bus_raises_for_retry() -> None:
    native = _native()
    with (
        mock.patch.object(native, 'switch_input', return_value=None),
        pytest.raises(cec.CecBusyError),
    ):
        cec.switch_input()


def test_announce_forwards_the_node_and_result() -> None:
    native = _native()
    with mock.patch.object(
        native, 'announce', return_value=True, create=True
    ) as command:
        assert cec.announce('/dev/cec0') is True
    command.assert_called_once_with('/dev/cec0')


def test_announce_busy_bus_raises() -> None:
    native = _native()
    with (
        mock.patch.object(native, 'announce', return_value=None, create=True),
        pytest.raises(cec.CecBusyError),
    ):
        cec.announce('/dev/cec0')


def _adapter(node: str, physical_address: int) -> cec.CecAdapter:
    return cec.CecAdapter(
        node, 'vc4_hdmi', node, 0x31E, physical_address, 1, 35
    )


@pytest.fixture
def cec_selected() -> Any:
    import anthias_viewer as viewer

    with (
        mock.patch.object(
            display_backend,
            'active',
            return_value=display_backend.CecBackend(),
        ),
        mock.patch.object(
            viewer._display_backend_selecting, 'is_set', return_value=False
        ),
    ):
        yield viewer


def test_choosing_cec_wakes_the_announce_watcher() -> None:
    """The TV asks for the name after it powers on, before any command;
    only a claimed address can answer it, so claim at once."""
    import anthias_viewer as viewer

    viewer._cec_announce_wake.clear()
    with (
        mock.patch.object(
            display_backend,
            'select',
            return_value=display_backend.CecBackend(),
        ),
        mock.patch.object(
            cec.CecAdapter,
            'enumerate',
            return_value=[_adapter('/dev/cec0', 0x1000)],
        ),
        mock.patch.object(display_backend, 'log_selection'),
        mock.patch('anthias_common.utils.connect_to_redis'),
    ):
        viewer._select_display_backend()
    assert viewer._cec_announce_wake.is_set()
    viewer._cec_announce_wake.clear()


def test_announce_claims_once_per_link(cec_selected: Any) -> None:
    announced: dict[str, int] = {}
    adapters = [_adapter('/dev/cec0', 0x1000), _adapter('/dev/cec1', 0xFFFF)]
    with (
        mock.patch.object(cec.CecAdapter, 'enumerate', return_value=adapters),
        mock.patch.object(cec, 'announce', return_value=True) as announce,
    ):
        cec_selected._cec_announce_step(announced)
        cec_selected._cec_announce_step(announced)
    announce.assert_called_once_with('/dev/cec0')
    assert announced == {'/dev/cec0': 0x1000}


def test_announce_waits_for_the_link(cec_selected: Any) -> None:
    """Viewer started with the TV's HDMI link down: claim when it comes
    up, not only at startup."""
    announced: dict[str, int] = {}
    down = [_adapter('/dev/cec0', 0xFFFF)]
    up = [_adapter('/dev/cec0', 0x1000)]
    with (
        mock.patch.object(cec.CecAdapter, 'enumerate', side_effect=[down, up]),
        mock.patch.object(cec, 'announce', return_value=True) as announce,
    ):
        cec_selected._cec_announce_step(announced)
        announce.assert_not_called()
        cec_selected._cec_announce_step(announced)
    announce.assert_called_once_with('/dev/cec0')


def test_a_dropped_link_is_not_claimed_again(cec_selected: Any) -> None:
    """The kernel restores the claim after the TV's hot-plug cycle;
    claiming again would drop the address just as the TV asks."""
    announced = {'/dev/cec0': 0x1000}
    states = [
        [_adapter('/dev/cec0', 0xFFFF)],
        [_adapter('/dev/cec0', 0x1000)],
    ]
    with (
        mock.patch.object(cec.CecAdapter, 'enumerate', side_effect=states),
        mock.patch.object(cec, 'announce') as announce,
    ):
        cec_selected._cec_announce_step(announced)
        cec_selected._cec_announce_step(announced)
    announce.assert_not_called()


def test_only_the_failed_adapter_is_retried(cec_selected: Any) -> None:
    """Retrying one adapter must not clear and re-claim another that a
    TV may be asking for its name."""
    announced: dict[str, int] = {}
    adapters = [_adapter('/dev/cec0', 0x1000), _adapter('/dev/cec1', 0x2000)]
    with (
        mock.patch.object(cec.CecAdapter, 'enumerate', return_value=adapters),
        mock.patch.object(
            cec,
            'announce',
            side_effect=lambda node: node == '/dev/cec0',
        ) as announce,
    ):
        cec_selected._cec_announce_step(announced)
        cec_selected._cec_announce_step(announced)
    assert [c.args for c in announce.call_args_list] == [
        ('/dev/cec0',),
        ('/dev/cec1',),
        ('/dev/cec1',),
    ]
    assert announced == {'/dev/cec0': 0x1000}


@pytest.mark.parametrize(
    'error',
    [cec.CecBusyError('busy'), TimeoutError('stalled')],
    ids=['busy', 'stalled'],
)
def test_an_unavailable_bus_ends_the_step(
    cec_selected: Any, error: Exception
) -> None:
    """The bus lock is shared by every adapter: once it is busy (or held
    by a stalled ioctl) the rest would only wait and fail too."""
    announced: dict[str, int] = {}
    adapters = [_adapter('/dev/cec0', 0x1000), _adapter('/dev/cec1', 0x2000)]
    with (
        mock.patch.object(cec.CecAdapter, 'enumerate', return_value=adapters),
        mock.patch.object(
            cec, 'announce', side_effect=[error, True, True]
        ) as announce,
    ):
        cec_selected._cec_announce_step(announced)
        assert announce.call_count == 1
        cec_selected._cec_announce_step(announced)
    assert announce.call_count == 3
    assert announced == {'/dev/cec0': 0x1000, '/dev/cec1': 0x2000}


def test_a_replaced_adapter_is_claimed_again(cec_selected: Any) -> None:
    """A dongle unplugged and plugged back in comes up with no address
    claimed, even at the same node and physical address."""
    announced = {'/dev/cec0': 0x1000}
    states = [[], [_adapter('/dev/cec0', 0x1000)]]
    with (
        mock.patch.object(cec.CecAdapter, 'enumerate', side_effect=states),
        mock.patch.object(cec, 'announce', return_value=True) as announce,
    ):
        assert cec_selected._cec_announce_step(announced) is False
        assert announced == {}
        cec_selected._cec_announce_step(announced)
    announce.assert_called_once_with('/dev/cec0')
    assert announced == {'/dev/cec0': 0x1000}


def test_a_running_selection_defers_the_step() -> None:
    import anthias_viewer as viewer

    with (
        mock.patch.object(
            viewer._display_backend_selecting, 'is_set', return_value=True
        ),
        mock.patch.object(cec, 'announce') as announce,
    ):
        assert viewer._cec_announce_step({}) is True
    announce.assert_not_called()


def test_a_wake_during_a_selection_is_not_spent() -> None:
    """CEC is selected while the selection flag is still up, so the
    step that wake starts cannot act. The loop looks again shortly
    instead of waiting out the full interval."""
    import anthias_viewer as viewer

    waits: list[float] = []

    def wait(timeout: float) -> bool:
        waits.append(timeout)
        if len(waits) == 2:
            raise SystemExit  # stop the loop
        return False

    started: list[Any] = []

    def thread(target: Any, **_: Any) -> Any:
        started.append(target)
        return mock.MagicMock()

    with (
        mock.patch.object(
            viewer, '_cec_announce_step', side_effect=[True, False]
        ),
        mock.patch.object(viewer._cec_announce_wake, 'wait', side_effect=wait),
        mock.patch.object(viewer, 'Thread', side_effect=thread),
    ):
        viewer._cec_announce_loop()
        with pytest.raises(SystemExit):
            started[0]()
    assert waits == [
        viewer.CEC_ANNOUNCE_DEFER_S,
        viewer.CEC_ANNOUNCE_INTERVAL_S,
    ]


def test_a_new_physical_address_is_claimed_again(cec_selected: Any) -> None:
    announced = {'/dev/cec0': 0x1000}
    with (
        mock.patch.object(
            cec.CecAdapter,
            'enumerate',
            return_value=[_adapter('/dev/cec0', 0x2000)],
        ),
        mock.patch.object(cec, 'announce', return_value=True) as announce,
    ):
        cec_selected._cec_announce_step(announced)
    announce.assert_called_once_with('/dev/cec0')
    assert announced == {'/dev/cec0': 0x2000}


@pytest.mark.parametrize(
    'outcome',
    [cec.CecBusyError('busy'), TimeoutError('stalled'), False],
    ids=['busy', 'stalled', 'not-claimed'],
)
def test_a_failed_announce_is_retried(cec_selected: Any, outcome: Any) -> None:
    announced: dict[str, int] = {}
    effect = [outcome, True]
    with (
        mock.patch.object(
            cec.CecAdapter,
            'enumerate',
            return_value=[_adapter('/dev/cec0', 0x1000)],
        ),
        mock.patch.object(cec, 'announce', side_effect=effect) as announce,
    ):
        cec_selected._cec_announce_step(announced)
        assert announced == {}
        cec_selected._cec_announce_step(announced)
    assert announce.call_count == 2
    assert announced == {'/dev/cec0': 0x1000}


def test_other_backends_claim_no_cec_address() -> None:
    import anthias_viewer as viewer

    announced = {'/dev/cec0': 0x1000}
    with (
        mock.patch.object(
            display_backend,
            'active',
            return_value=display_backend.NecBackend(),
        ),
        mock.patch.object(
            viewer._display_backend_selecting, 'is_set', return_value=False
        ),
        mock.patch.object(cec, 'announce') as announce,
    ):
        viewer._cec_announce_step(announced)
    announce.assert_not_called()
    assert announced == {}


def test_native_switch_input_without_adapters_is_a_no_op() -> None:
    native = _native()
    if not hasattr(native, 'switch_input'):
        pytest.skip('installed anthias_native predates switch_input')
    if cec.CecAdapter.enumerate():
        pytest.skip('this host has a CEC adapter; not touching the bus')
    assert native.switch_input() == (0, 0)


def test_backends_switch_input() -> None:
    with mock.patch.object(cec, 'switch_input', return_value=(1, 1)):
        assert display_backend.CecBackend().switch_input() == (1, 1)
    with pytest.raises(display_backend.UnsupportedOperationError):
        display_backend.NecBackend().switch_input()
    with pytest.raises(display_backend.DisplayUnavailableError):
        display_backend.UnavailableBackend().switch_input()


def _viewer_input_reply(backend: Any) -> dict[str, Any]:
    import anthias_viewer as viewer

    with (
        mock.patch.object(display_backend, 'active', return_value=backend),
        mock.patch.object(viewer, 'reply_sender') as sender,
        mock.patch.object(display_telemetry, 'report') as report,
    ):
        viewer.commands['display_input']('corr')
    correlation_id, payload = sender.send.call_args.args
    assert correlation_id == 'corr'
    return {**payload, '_reported': report.call_count}


def test_viewer_switches_input() -> None:
    with mock.patch.object(cec, 'switch_input', return_value=(1, 1)):
        payload = _viewer_input_reply(display_backend.CecBackend())
    assert payload == {'acknowledged': 1, 'attempted': 1, '_reported': 0}


def test_viewer_reports_a_failed_switch() -> None:
    with mock.patch.object(
        cec, 'switch_input', side_effect=TimeoutError('adapter stalled')
    ):
        payload = _viewer_input_reply(display_backend.CecBackend())
    assert payload['error'] == 'no-reply'
    assert payload['_reported'] == 1


def test_viewer_marks_input_switching_unsupported_on_nec() -> None:
    payload = _viewer_input_reply(display_backend.NecBackend())
    assert payload['unsupported'] is True
    assert 'input switching' in payload['error']


@pytest.mark.parametrize(
    ('reply', 'expected'),
    [
        ({'acknowledged': 1, 'attempted': 1}, (1, 1)),
        ({'busy': True}, cec_client.ViewerUnavailableError),
        (
            {'error': 'x', 'unsupported': True},
            cec_client.UnsupportedOperationError,
        ),
        ({'error': 'stalled'}, cec_client.DisplayCommandError),
    ],
)
def test_client_switch_input(reply: dict[str, Any], expected: Any) -> None:
    p1, p2 = _client_bus(reply)
    with p1 as publisher, p2:
        if isinstance(expected, tuple):
            assert cec_client.switch_input() == expected
        else:
            with pytest.raises(expected):
                cec_client.switch_input()
    sent = publisher.return_value.send_to_viewer.call_args.args[0]
    assert sent.startswith('display_input&')


@pytest.mark.parametrize(
    ('counts', 'ok', 'fragment'),
    [
        ((1, 1), True, 'Switch to Anthias: switched input on 1 display.'),
        ((1, 2), True, '1 of 2'),
        ((0, 1), False, 'not acknowledged'),
        ((0, 0), False, 'no CEC link'),
    ],
)
def test_switch_display_input_messages(
    counts: tuple[int, int], ok: bool, fragment: str
) -> None:
    with mock.patch.object(cec_client, 'switch_input', return_value=counts):
        result, message = diagnostics.switch_display_input()
    assert result is ok
    assert fragment in message


def test_switch_display_input_surfaces_failures() -> None:
    with mock.patch.object(
        cec_client,
        'switch_input',
        side_effect=cec_client.ViewerUnavailableError('no viewer'),
    ):
        ok, message = diagnostics.switch_display_input()
    assert ok is False
    assert message.startswith('Switch to Anthias failed. The part of')
    assert 'no viewer' not in message


@pytest.mark.django_db
@pytest.mark.parametrize(
    ('available', 'backend', 'result', 'code'),
    [
        (True, 'cec', (True, 'switched'), status.HTTP_200_OK),
        (True, 'cec', (False, 'no ack'), status.HTTP_502_BAD_GATEWAY),
        (True, 'nec', None, status.HTTP_409_CONFLICT),
        (False, 'none', None, status.HTTP_503_SERVICE_UNAVAILABLE),
    ],
)
def test_api_switch_input(
    api_client: APIClient,
    available: bool,
    backend: str,
    result: tuple[bool, str] | None,
    code: int,
) -> None:
    with (
        mock.patch(f'{_MIXINS}.cec_available', return_value=available),
        mock.patch(f'{_MIXINS}.display_control_backend', return_value=backend),
        mock.patch(
            f'{_MIXINS}.switch_display_input', return_value=result
        ) as switch,
    ):
        response = api_client.post(reverse('api:display_input_v2'))
    assert response.status_code == code
    assert switch.called is (result is not None)
    if result is not None:
        assert response.data == {'message': result[1]}


def test_input_route_is_not_taken_by_the_power_route() -> None:
    from django.urls import resolve

    assert resolve('/api/v2/display/input').url_name == 'display_input_v2'
    assert resolve('/api/v2/display/on').url_name == 'display_power_v2'
    assert (
        resolve('/settings/display/input/').url_name
        == 'settings_display_input'
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    ('available', 'backend', 'called'),
    [(True, 'cec', True), (True, 'nec', False), (False, 'none', False)],
)
def test_settings_switch_input(
    client: Client, available: bool, backend: str, called: bool
) -> None:
    with (
        mock.patch(f'{_VIEWS}.cec_available', return_value=available),
        mock.patch(f'{_VIEWS}.display_control_backend', return_value=backend),
        mock.patch(
            f'{_VIEWS}.switch_display_input', return_value=(True, 'ok')
        ) as switch,
    ):
        response = client.post(reverse('anthias_app:settings_display_input'))
    assert response.status_code == 302
    assert switch.called is called
