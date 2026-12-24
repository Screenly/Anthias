import ipaddress
import json
import logging
import secrets
from collections.abc import Callable
from datetime import datetime, timedelta
from os import getenv, statvfs
from platform import machine
from typing import Any

import psutil
import redis
import requests
from django.shortcuts import get_object_or_404
from django.template.defaultfilters import filesizeformat
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from anthias_common import (
    board,
    device_helper,
    journal,
    storage_health,
    undervoltage,
)
from anthias_common.internal_auth import is_internal_request
from anthias_common.utils import (
    clamp_screen_rotation,
    connect_to_redis,
    get_balena_device_info,
    get_node_ip,
    get_node_mac_address,
    is_balena_app,
    memory_cache_mib,
)
from anthias_server.api.errors import AssetCreationError
from anthias_server.api.helpers import (
    finalize_asset_update,
    persist_new_asset,
)
from anthias_server.api.serializers.v2 import (
    AssetSerializerV2,
    CreateAssetSerializerV2,
    DeviceSettingsSerializerV2,
    ImportItemSerializerV2,
    ImportValidateSerializerV2,
    IntegrationsSerializerV2,
    ScreenlyMigrateAssetSerializerV2,
    ScreenlyTokenSerializerV2,
    SystemLogsQuerySerializerV2,
    UpdateAssetSerializerV2,
    UpdateDeviceSettingsSerializerV2,
    ViewerPlaylistSerializerV2,
    ViewerSettingsSerializerV2,
)
from anthias_server.api.views.mixins import (
    AssetContentViewMixin,
    AssetsControlViewMixin,
    BackupViewMixin,
    DeleteAssetViewMixin,
    DisplayChannelViewMixin,
    DisplayInputViewMixin,
    DisplayPowerViewMixin,
    DisplayVolumeViewMixin,
    FileAssetViewMixin,
    InfoViewMixin,
    PlaylistOrderViewMixin,
    RebootViewMixin,
    RecoverViewMixin,
    ShutdownViewMixin,
)
from anthias_server.app.helpers import (
    add_default_assets,
    remove_default_assets,
)
from anthias_server.app.models import Asset
from anthias_server.lib import (
    diagnostics,
    display_config,
    management,
    system_logs,
    wifi_connect,
)
from anthias_server.lib.auth import (
    AuthSettingsError,
    apply_auth_settings,
    authorized,
    operator_username,
)
from anthias_server.lib.github import is_up_to_date
from anthias_server.lib.integrations.base import ProviderImportError
from anthias_server.lib.integrations.registry import get_provider
from anthias_server.lib.screenly_migration import (
    MIGRATION_ASSET_GROUP_TITLE,
    ScreenlyMigrationError,
    ensure_asset_group,
    migrate_asset,
    validate_token,
)
from anthias_server.lib.timezone import format_utc_offset
from anthias_server.settings import ViewerPublisher, settings

r = connect_to_redis()
logger = logging.getLogger(__name__)


# Single canonical operator-facing message for any failure to reach
# Screenly's API. Surfaced from the v2 integration endpoints in place
# of the raw RequestException text so the response body never carries
# transport-level state (resolved IPs, errno strings, proxy detail)
# — see CodeQL's information-exposure rule.
_SCREENLY_NETWORK_USER_MESSAGE = (
    "Could not reach Screenly. Check this device's internet "
    'connection and try again.'
)

# Same posture for inbound content-import providers: one canonical
# message in place of the raw transport error, so an import provider
# being unreachable never leaks socket/DNS/proxy state into a response.
_IMPORT_NETWORK_USER_MESSAGE = (
    "Could not reach the import provider. Check this device's internet "
    'connection and try again.'
)


def _import_error_body(message: str) -> dict[str, Any]:
    """Uniform error body for the import-item endpoint.

    Same keys as ``ImportOutcome.as_dict()`` plus ``error`` so every
    response from the endpoint has one shape regardless of outcome —
    easier for non-wizard clients and matches the declared schema.
    """
    return {
        'success': False,
        'asset_id': None,
        'skipped': False,
        'reason': None,
        'error': message,
    }


# Bounded HTTP timeout for the Balena supervisor lookup below. Hit by
# every poll on Balena devices, so it must stay well under the JS
# poll cadence (2s) to keep request workers free. A real supervisor
# answers in well under this; the timeout is the worst-case bound.
_BALENA_SUPERVISOR_TIMEOUT_S = 1.5

# Debounce key + window for the bare-metal cache-miss refresh. The
# splash polls every 2s; host_agent.set_ip_addresses runs an internet
# probe with a 10x1s tenacity retry, so worst-case it takes ~10s. The
# TTL covers that window with a small margin so we don't queue
# redundant refresh requests while the first one is in flight.
_IP_REFRESH_PENDING_KEY = 'splash:ip_refresh_pending'
_IP_REFRESH_DEBOUNCE_S = 12

# The WiFi-setup poll's own debounce. Separate key so the two
# refreshes can't starve each other, and a window matched to the
# viewer's 15s poll rather than the splash's 2s one: this poll runs
# for the whole life of the device, not for 60 seconds at boot.
#
# It asks host_agent for the no-probe variant. The probing one takes
# ~10s to answer on an offline device -- exactly the device this poll
# exists for -- and host_agent processes commands one at a time, so
# driving the probing refresh every 15s forever would leave reboot and
# shutdown queued behind an HTTP retry loop most of the time. It would
# also put an outbound request on every Anthias device every 15s,
# permanently, which is not something a signage appliance should do to
# answer a question about its own interfaces.
_WIFI_SETUP_REFRESH_PENDING_KEY = 'wifi_setup:ip_refresh_pending'
_WIFI_SETUP_REFRESH_DEBOUNCE_S = 14


def _node_ip_from_supervisor() -> str:
    """The Balena arm of ``_resolve_node_ip``.

    Separate because it shares nothing with the bare-metal path but the
    return type: there is no host_agent and no Redis cache on Balena, so
    the supervisor is the only source of truth and every failure mode
    here is an HTTP one. Lifted out of the resolver to keep that
    function at one job apiece.

    Reuses the shared anthias_common.utils helper so URL construction,
    auth and headers stay in one place (extending it to accept a
    timeout was the smaller change). The bounded timeout is the
    load-bearing part — without it, a slow supervisor on first boot
    would pin a request worker for longer than the JS poll cadence.

    Returns '' for every failure: the caller is a 2-second poll that
    recovers on the next tick, so there is nothing useful to raise.
    """
    try:
        response = get_balena_device_info(timeout=_BALENA_SUPERVISOR_TIMEOUT_S)
    except requests.RequestException:
        return ''

    if not response.ok:
        return ''

    try:
        return str(response.json().get('ip_address') or '')
    except ValueError:
        return ''


def _resolve_node_ip(
    refresh: Callable[[], None] | None = None,
) -> str:
    """Non-blocking IP-string resolver for the splash polling endpoint.

    ``anthias_common.utils.get_node_ip()`` is the right primitive for one-shot
    server-rendered surfaces like ``/api/v2/info``: it publishes
    ``set_ip_addresses`` to host_agent and waits up to ~80s
    (60s host_agent_ready + 20s ip_addresses_ready) for the result.
    That's catastrophic from inside a 2-second polling endpoint —
    request workers would queue behind a single slow first call and
    the splash would never populate.

    This resolver is the fast-path version. On bare metal it reads
    the cached ``ip_addresses`` key directly (host_agent populates it
    on demand) and fires a fire-and-forget ``hostcmd`` publish on a
    cache miss so the next poll (~2s later) finds something to read.
    On Balena it calls the supervisor directly with a tight HTTP
    timeout, since the supervisor is the only source of truth there
    and there's no host_agent cache to fall back on.

    ``refresh`` is how the caller asks host_agent to repopulate the
    cache; it defaults to the splash page's probing refresh. The
    WiFi-setup poll passes its own, because it needs a different
    cost/latency tradeoff — see
    ``_WIFI_SETUP_REFRESH_PENDING_KEY``.

    Returns the raw whitespace-separated IP string (or empty), shaped
    to match what ``get_node_ip()`` would have returned, so the
    formatter below can stay shared with ``InfoViewV2``.
    """
    refresh = refresh or _publish_refresh
    if is_balena_app():
        return _node_ip_from_supervisor()

    try:
        raw = r.get('ip_addresses')
    except redis.RedisError:
        # Redis is the cache backing this whole codepath; if it's
        # flaking (early boot, transient broker hiccup), return ''
        # instead of 500-ing the splash poll. The JS keeps polling
        # and recovers as soon as Redis comes back.
        raw = None
    if raw:
        try:
            ips = json.loads(raw)
        except (ValueError, TypeError):
            ips = None
        # Validate the decoded payload is a list of strings — host_agent
        # writes ``json.dumps([...])`` so that's the only shape we
        # expect here. A different producer (or a corrupted write)
        # could yield a string / int / dict; ``' '.join`` would either
        # crash on non-iterable or quietly join characters of a string,
        # both of which are wrong. Treat anything that doesn't match
        # ``list[str]`` as a cache miss and fall through to refresh.
        #
        # Empty list also falls through: host_agent's first run on a
        # still-coming-up network writes ``'[]'``, and we don't want
        # the splash to freeze on that — every subsequent poll would
        # short-circuit on the empty cached value otherwise.
        if (
            isinstance(ips, list)
            and ips
            and all(isinstance(ip, str) for ip in ips)
        ):
            # Cache hit. Also kick off a debounced background refresh
            # so the splash stays current if the device's IPs change
            # during its display window (DHCP renewal, link flap,
            # operator plugging in a different cable). Without this,
            # once the cache is populated the splash would freeze on
            # whatever IPs were valid at first poll. The refresh is
            # bounded by the same SETNX TTL as the cache-miss path,
            # so a busy poll loop won't queue redundant refreshes.
            refresh()
            return ' '.join(ips)

    # Cache miss / empty list / malformed / Redis flake: ask
    # host_agent to populate. The next poll picks it up — we don't
    # block waiting for completion. The JS keeps polling and the
    # splash shows "Detecting network…" until host_agent fills the
    # cache.
    refresh()
    return ''


def _publish_refresh(
    command: str = 'set_ip_addresses',
    pending_key: str = _IP_REFRESH_PENDING_KEY,
    debounce_s: int = _IP_REFRESH_DEBOUNCE_S,
) -> None:
    """Best-effort host_agent refresh, debounced.

    At a 2s poll cadence, host_agent's set_ip_addresses takes longer
    than one poll interval (it does an internet probe with a 10x1s
    tenacity retry). Without a debounce we'd queue many redundant
    refresh requests before the first one completes. SETNX with a
    short TTL ensures only one refresh fires per window; later polls
    no-op until the TTL expires.

    Redis errors are swallowed (with the debounce key released on
    publish failure) so a transient broker hiccup doesn't 500 the
    splash poll — the JS retries on the next poll.
    """
    try:
        acquired = r.set(
            pending_key,
            '1',
            nx=True,
            ex=debounce_s,
        )
    except redis.RedisError:
        return
    if not acquired:
        return
    try:
        r.publish('hostcmd', command)
    except redis.RedisError:
        # Drop the debounce key so the next poll can retry —
        # otherwise we'd wait out the TTL after a transient flake
        # that didn't actually queue a refresh.
        try:
            r.delete(pending_key)
        except redis.RedisError:
            pass


def _publish_wifi_setup_refresh() -> None:
    """The WiFi-setup poll's refresh: no internet probe, own debounce."""
    _publish_refresh(
        command='set_ip_addresses_fast',
        pending_key=_WIFI_SETUP_REFRESH_PENDING_KEY,
        debounce_s=_WIFI_SETUP_REFRESH_DEBOUNCE_S,
    )


def _format_ip_urls(node_ip: str) -> list[str]:
    """Format a whitespace-separated IP string into clickable URLs.

    Tolerates malformed input: callers can pass leftover sentinel
    strings (e.g. 'Unknown' from ``get_node_ip()`` on a slow Balena
    boot) and ``ipaddress.ip_address()`` raises on those. Skipping
    invalid tokens keeps a single garbage value from 500-ing the
    consuming view.
    """
    if node_ip in ('Unknown', 'Unable to retrieve IP.'):
        return []
    out: list[str] = []
    for ip in node_ip.split():
        try:
            obj = ipaddress.ip_address(ip)
        except ValueError:
            continue
        # NOSONAR (S5332): these values are part of the v2 API (the
        # info endpoint and the splash page read them), so their shape
        # stays as it was. They still work: anthias-caddy answers plain
        # HTTP on :80 and redirects the UI to HTTPS.
        if isinstance(obj, ipaddress.IPv6Address):
            out.append(f'http://[{ip}]')  # NOSONAR
        else:
            out.append(f'http://{ip}')  # NOSONAR
    return out


# OpenAPI shape of ``wifi_connect.SetupUnavailable.as_dict()``, shared by
# the two endpoints that carry it.
_WIFI_SETUP_UNAVAILABLE_SCHEMA = {
    'type': 'object',
    'nullable': True,
    'properties': {
        'code': {'type': 'string'},
        'message': {'type': 'string'},
        'interface': {'type': 'string', 'nullable': True},
        'driver': {'type': 'string', 'nullable': True},
        'hint': {'type': 'string'},
    },
}


def wifi_setup_state() -> dict[str, Any]:
    """Current state of the wifi-connect setup portal.

    Shared by ``WifiSetupViewV2`` (what the viewer polls) and the
    ``/hotspot/`` page (what it then renders), so the two can never
    disagree about whether setup is running. Lives here because
    resolving the host's addresses — the signal the whole thing turns
    on — is this module's job already.
    """
    # Two signals, because each covers the other's blind spot.
    # wifi-connect's state file says a portal run is live and carries
    # the credentials, but a SIGKILLed portal cannot remove it. The
    # address list cannot be left behind like that -- NetworkManager
    # drops the gateway when the access point goes -- but it is a
    # cache, so it can lag the other way. Requiring both is what makes
    # a stale answer in either direction read as "not running", which
    # fails towards playing content.
    portal = wifi_connect.read_portal_state()
    active = portal is not None and wifi_connect.portal_is_up(
        _resolve_node_ip(refresh=_publish_wifi_setup_refresh),
        portal.gateway,
    )
    # Only consulted when no portal is up: a live portal is proof the
    # radio can host one, whatever a leftover file says.
    unavailable = None if active else wifi_connect.read_setup_unavailable()

    return {
        'active': active,
        'ssid': portal.ssid if active and portal else None,
        'passphrase': portal.passphrase if active and portal else None,
        'portal_url': (
            portal.portal_url if active and portal else wifi_connect.PORTAL_URL
        ),
        # The portal's own address on this host. The viewer keeps it so
        # it can tell, once the portal has ended, that a lagging address
        # cache still listing it is not the device being online.
        'gateway': portal.gateway if active and portal else None,
        # Set when wifi-connect has reported that this device cannot
        # host a setup portal at all (an adapter without access-point
        # mode, no adapter, ...), so a screen waiting for setup can say
        # why it is not coming. None otherwise.
        'unavailable': unavailable.as_dict() if unavailable else None,
    }


def _safe_ip_addresses() -> list[str]:
    """Fast-path resolver+formatter for the splash polling endpoint."""
    # While the wifi-connect setup portal is up, its own gateway
    # address is a real address on this host and shows up here. It is
    # not somewhere to manage the device from — it exists only for the
    # length of the setup flow — so it is dropped rather than offered
    # as a "open this on your phone" link. WifiSetupViewV2 below is
    # where that address is surfaced, with the context that makes it
    # mean something.
    #
    # Which address that is comes from the portal, and only while one is
    # running: the setup address is configurable, and when no portal owns
    # it, it is just an address. A device on a 192.168.42.0/24 LAN that
    # was handed .1 used to have its real address hidden here.
    portal = wifi_connect.read_portal_state()
    return _format_ip_urls(
        wifi_connect.strip_portal_gateway(
            _resolve_node_ip(), portal.gateway if portal else None
        )
    )


class NetworkIpAddressesViewV2(APIView):
    """Lightweight IP-list endpoint for the splash page to poll.

    Unauth'd because the splash page itself is unauth'd and the viewer
    isn't a credentialed client. The data here is already disclosed by
    /splash-page rendering — there's no new exposure.

    Narrow on purpose: only IPs, no diagnostics. /api/v2/info covers
    the "everything about the device" case but is auth'd and does
    heavier work (psutil, statvfs, version checks) that would compound
    on a 2-second poll. Don't bolt onto this; add a sibling endpoint
    if a different unauth'd value is ever needed.

    **KNOWN LIMITATION (deferred to broader auth work).** This GET has
    a side effect — ``_resolve_node_ip`` calls ``_publish_refresh()``
    on cache miss / hit / empty-list, which publishes ``hostcmd:
    set_ip_addresses`` to host_agent. ``host_agent.set_ip_addresses``
    in turn does an internet probe (``requests.get`` to 1.1.1.1 with
    a 10×1s tenacity retry). An unauthenticated LAN client can drive
    that side effect at the debounce-bounded rate (one publish per
    ``_IP_REFRESH_DEBOUNCE_S``).

    The mitigations already in place keep blast radius bounded:

      * SETNX-debounced publishes (only one refresh per 12s window
        regardless of poll volume),
      * the response body carries no data not already disclosed by
        the splash page itself,
      * host_agent's own retry/throttle behavior caps the
        downstream cost.

    The proper fix is a shared internal-auth gate (matching the one
    on AssetRecheckViewV2) — but the splash polling endpoint is
    consumed by the viewer's webview from the device's local
    network with no way to attach BasicAuth, so internal-auth here
    needs to be designed alongside the broader auth rework. Tracked
    in the same followup as AssetRecheckViewV2's gating.
    """

    @extend_schema(
        summary='Get device IP addresses (for splash poll)',
        responses={
            200: {
                'type': 'object',
                'properties': {
                    'ip_addresses': {
                        'type': 'array',
                        'items': {'type': 'string'},
                    },
                    'wifi_setup_unavailable': _WIFI_SETUP_UNAVAILABLE_SCHEMA,
                },
            },
        },
    )
    def get(self, request: Request) -> Response:
        # The splash page's "no network yet" hint promises WiFi setup is
        # on its way; on a device whose adapter cannot host the setup
        # network, wifi-connect says so in its state file on the shared
        # volume, and the splash shows that instead. A single stat on
        # the ordinary path, so it stays within this endpoint's budget.
        unavailable = wifi_connect.read_setup_unavailable()
        return Response(
            {
                'ip_addresses': _safe_ip_addresses(),
                'wifi_setup_unavailable': (
                    unavailable.as_dict() if unavailable else None
                ),
            }
        )


class WifiSetupViewV2(APIView):
    """Is the wifi-connect setup portal up, and what joins it?

    Polled by the viewer so it can put the setup instructions on the
    screen for as long as the portal is live, and read by /hotspot to
    render them. Unauth'd for the same reason as the sibling IP
    endpoint: the consumer is the device's own webview, which has no
    credentials to present.

    The passphrase in this response is the one thing here that isn't
    already public. It is exposed only while ``active`` is true, i.e.
    while the access point it unlocks is being broadcast and shown
    full-screen on the device anyway, and it is regenerated on every
    run of the portal. A device that is online returns ``active:
    false`` and no credentials at all.
    """

    @extend_schema(
        summary='Get WiFi setup portal status',
        responses={
            200: {
                'type': 'object',
                'properties': {
                    'active': {'type': 'boolean'},
                    'ssid': {'type': 'string', 'nullable': True},
                    'passphrase': {'type': 'string', 'nullable': True},
                    'portal_url': {'type': 'string'},
                    'gateway': {'type': 'string', 'nullable': True},
                    'unavailable': _WIFI_SETUP_UNAVAILABLE_SCHEMA,
                },
            },
        },
    )
    def get(self, request: Request) -> Response:
        return Response(wifi_setup_state())


class AssetListViewV2(APIView):
    serializer_class = AssetSerializerV2

    @extend_schema(
        summary='List assets', responses={200: AssetSerializerV2(many=True)}
    )
    @authorized
    def get(self, request: Request) -> Response:
        queryset = Asset.objects.all()
        serializer = AssetSerializerV2(queryset, many=True)
        return Response(serializer.data)

    @extend_schema(
        summary='Create asset',
        request=CreateAssetSerializerV2,
        responses={201: AssetSerializerV2},
    )
    @authorized
    def post(self, request: Request) -> Response:
        try:
            serializer = CreateAssetSerializerV2(
                data=request.data, unique_name=True
            )

            if not serializer.is_valid():
                raise AssetCreationError(serializer.errors)
        except AssetCreationError as error:
            return Response(error.errors, status=status.HTTP_400_BAD_REQUEST)

        # Persist + fire the deferred download / normalise pipelines and
        # splice into the active ordering. Shared with the content
        # importer (lib.integrations) so imported and uploaded assets
        # travel exactly one create path.
        asset = persist_new_asset(serializer)

        return Response(
            AssetSerializerV2(asset).data,
            status=status.HTTP_201_CREATED,
        )


class AssetViewV2(APIView, DeleteAssetViewMixin):
    serializer_class = AssetSerializerV2

    @extend_schema(summary='Get asset')
    @authorized
    def get(self, request: Request, asset_id: str) -> Response:
        asset = get_object_or_404(Asset, asset_id=asset_id)
        serializer = self.serializer_class(asset)
        return Response(serializer.data)

    def update(
        self,
        request: Request,
        asset_id: str,
        partial: bool = False,
    ) -> Response:
        asset = get_object_or_404(Asset, asset_id=asset_id)
        serializer = UpdateAssetSerializerV2(
            asset, data=request.data, partial=partial
        )

        if serializer.is_valid():
            serializer.save()
        else:
            return Response(
                serializer.errors, status=status.HTTP_400_BAD_REQUEST
            )

        finalize_asset_update(asset)

        return Response(AssetSerializerV2(asset).data)

    @extend_schema(
        summary='Update asset',
        request=UpdateAssetSerializerV2,
        responses={200: AssetSerializerV2},
    )
    @authorized
    def patch(self, request: Request, asset_id: str) -> Response:
        return self.update(request, asset_id, partial=True)

    @extend_schema(
        summary='Update asset',
        request=UpdateAssetSerializerV2,
        responses={200: AssetSerializerV2},
    )
    @authorized
    def put(self, request: Request, asset_id: str) -> Response:
        return self.update(request, asset_id, partial=False)


class AssetRecheckViewV2(APIView):
    """On-demand reachability recheck, called from the viewer.

    The viewer cannot attach operator BasicAuth credentials, so this
    endpoint uses a lightweight internal token derived from the shared
    ``anthias.conf`` secret instead. The request still remains
    side-effect-only and rate-limited: it returns no asset data, queue
    churn is debounced here, and the Celery task enforces the longer
    per-asset probe cooldown.
    """

    @extend_schema(
        summary='Recheck asset reachability',
        responses={202: None, 403: None, 404: None},
    )
    def post(self, request: Request, asset_id: str) -> Response:
        if not is_internal_request(request, settings):
            return Response(status=status.HTTP_403_FORBIDDEN)

        # Existence check before locking — a 404 is more useful than
        # a silent 202 on an unknown id, and we don't want to acquire
        # a lock for an asset that doesn't exist.
        if not Asset.objects.filter(asset_id=asset_id).exists():
            return Response(status=status.HTTP_404_NOT_FOUND)

        # Imported here to avoid a circular import at module load:
        # anthias_server.celery_tasks imports api.* via Django's app registry, and
        # importing it at the top of this view module pulls celery into
        # the request path on every request even when not needed.
        from anthias_server.celery_tasks import (
            ASSET_RECHECK_QUEUE_DEBOUNCE_S,
            asset_recheck_queue_key,
            revalidate_asset_url,
        )

        # Atomic per-asset queue-debounce gate. Replaces a racy check
        # on ``asset.last_reachability_check`` — the timestamp only
        # updates after the probe completes, so near-simultaneous
        # endpoint hits would all read the same stale value and each
        # enqueue a task. SETNX with a short TTL gates queue churn:
        # only the first endpoint hit in the window enqueues, the
        # rest no-op. The actual cooldown (don't probe again within
        # RECHECK_COOLDOWN_S) is enforced by a separate task-side lock
        # in ``revalidate_asset_url`` — they're separate keys with
        # different TTLs because a single shared key would block the
        # task we just enqueued from acquiring its own lock. Returns
        # 202 on the no-op path because the recheck is effectively
        # up-to-date already; the viewer doesn't need to distinguish
        # "fresh" from "skipped due to debounce".
        if not r.set(
            asset_recheck_queue_key(asset_id),
            '1',
            nx=True,
            ex=ASSET_RECHECK_QUEUE_DEBOUNCE_S,
        ):
            return Response(status=status.HTTP_202_ACCEPTED)

        revalidate_asset_url.delay(asset_id)
        return Response(status=status.HTTP_202_ACCEPTED)


class BackupViewV2(BackupViewMixin):
    pass


class RecoverViewV2(RecoverViewMixin):
    pass


class RebootViewV2(RebootViewMixin):
    pass


class ShutdownViewV2(ShutdownViewMixin):
    pass


class DisplayPowerViewV2(DisplayPowerViewMixin):
    pass


class DisplayVolumeViewV2(DisplayVolumeViewMixin):
    pass


class DisplayChannelViewV2(DisplayChannelViewMixin):
    pass


class DisplayInputViewV2(DisplayInputViewMixin):
    pass


class FileAssetViewV2(FileAssetViewMixin):
    pass


class AssetContentViewV2(AssetContentViewMixin):
    pass


class PlaylistOrderViewV2(PlaylistOrderViewMixin):
    pass


class AssetsControlViewV2(AssetsControlViewMixin):
    pass


class DeviceSettingsViewV2(APIView):
    @extend_schema(
        summary='Get device settings',
        responses={200: DeviceSettingsSerializerV2},
    )
    @authorized
    def get(self, request: Request) -> Response:
        try:
            # Force reload of settings
            settings.load()
        except Exception as e:
            logger.error(f'Failed to reload settings: {e!s}')
            # Continue with existing settings if reload fails

        return Response(
            {
                'player_name': settings['player_name'],
                'audio_output': settings['audio_output'],
                'default_duration': int(settings['default_duration']),
                'default_streaming_duration': int(
                    settings['default_streaming_duration']
                ),
                'date_format': settings['date_format'],
                'timezone': settings['timezone'],
                'auth_backend': settings['auth_backend'],
                'show_splash': settings['show_splash'],
                'default_assets': settings['default_assets'],
                'shuffle_playlist': settings['shuffle_playlist'],
                'skip_deactivated_asset': settings['skip_deactivated_asset'],
                'use_24_hour_clock': settings['use_24_hour_clock'],
                'debug_logging': settings['debug_logging'],
                'prefer_dark_mode': settings['prefer_dark_mode'],
                'display_mirroring': settings['display_mirroring'],
                'verify_ssl': settings['verify_ssl'],
                # Clamp on read too — the OpenAPI schema advertises
                # an enum of {0,90,180,270}, but a hand-edited conf
                # could have a stale 45 or any other int sitting on
                # disk. Going through the shared helper guarantees
                # the API never returns a value the client wasn't
                # told to expect (Copilot review of #2882).
                'screen_rotation': clamp_screen_rotation(
                    settings['screen_rotation']
                ),
                'username': (
                    operator_username()
                    if settings['auth_backend'] == 'auth_basic'
                    else ''
                ),
                'display_power_schedule_enabled': settings[
                    'display_power_schedule_enabled'
                ],
                'display_power_on_time': settings['display_power_on_time'],
                'display_power_off_time': settings['display_power_off_time'],
                'display_power_days': settings['display_power_days'],
                'nec_clock_sync': settings['nec_clock_sync'],
                'display_control': display_config.mode_of(settings),
                **{
                    key: display_config.without_pin(settings[key])
                    for key in display_config.KEYS
                    if key != 'display_control'
                },
            }
        )

    @extend_schema(
        summary='Update device settings',
        request=UpdateDeviceSettingsSerializerV2,
        responses={
            200: {
                'type': 'object',
                'properties': {'message': {'type': 'string'}},
            },
            400: {
                'type': 'object',
                'properties': {'error': {'type': 'string'}},
            },
        },
    )
    @authorized
    def patch(self, request: Request) -> Response:
        try:
            serializer = UpdateDeviceSettingsSerializerV2(data=request.data)
            if not serializer.is_valid():
                return Response(serializer.errors, status=400)

            data = serializer.validated_data
            settings.load()

            display_settings: dict[str, str] = {}
            if any(key in data for key in display_config.KEYS):
                # Before the auth settings, which are written at once.
                try:
                    display_settings = display_config.validate(data, settings)
                except display_config.DisplayConfigError as exc:
                    return Response(
                        {key: [text] for key, text in exc.errors.items()},
                        status=400,
                    )

            current_password = data.get('current_password', '')
            auth_backend = data.get('auth_backend', settings['auth_backend'])
            prev_auth_backend = settings['auth_backend']

            auth_change = apply_auth_settings(
                request,
                new_auth_backend=auth_backend,
                current_pwd=current_password,
                new_username=data.get('username', ''),
                new_pwd=data.get('password', ''),
                new_pwd_confirm=data.get('password_2', ''),
                prev_auth_backend=prev_auth_backend,
            )
            settings['auth_backend'] = auth_backend

            # Update settings
            if 'player_name' in data:
                settings['player_name'] = data['player_name']
            if 'default_duration' in data:
                settings['default_duration'] = data['default_duration']
            if 'default_streaming_duration' in data:
                settings['default_streaming_duration'] = data[
                    'default_streaming_duration'
                ]
            if 'audio_output' in data:
                settings['audio_output'] = data['audio_output']
            if 'date_format' in data:
                settings['date_format'] = data['date_format']
            if 'timezone' in data:
                settings['timezone'] = data['timezone']
            if 'show_splash' in data:
                settings['show_splash'] = data['show_splash']
            if 'default_assets' in data:
                if data['default_assets'] and not settings['default_assets']:
                    add_default_assets()
                elif not data['default_assets'] and settings['default_assets']:
                    remove_default_assets()
                settings['default_assets'] = data['default_assets']
            if 'shuffle_playlist' in data:
                settings['shuffle_playlist'] = data['shuffle_playlist']
            if 'skip_deactivated_asset' in data:
                settings['skip_deactivated_asset'] = data[
                    'skip_deactivated_asset'
                ]
            if 'use_24_hour_clock' in data:
                settings['use_24_hour_clock'] = data['use_24_hour_clock']
            if 'debug_logging' in data:
                settings['debug_logging'] = data['debug_logging']
            if 'prefer_dark_mode' in data:
                settings['prefer_dark_mode'] = data['prefer_dark_mode']
            if 'display_mirroring' in data:
                settings['display_mirroring'] = data['display_mirroring']
            if 'verify_ssl' in data:
                settings['verify_ssl'] = data['verify_ssl']
            if 'screen_rotation' in data:
                settings['screen_rotation'] = int(data['screen_rotation'])
            if 'nec_clock_sync' in data:
                settings['nec_clock_sync'] = data['nec_clock_sync']
            # Scheduled display power. Already normalised by the
            # serializer's validators ('HH:MM', sorted weekday list), so
            # the beat can never read a value it cannot parse.
            for field in (
                'display_power_schedule_enabled',
                'display_power_on_time',
                'display_power_off_time',
                'display_power_days',
            ):
                if field in data:
                    settings[field] = data[field]
            settings.update(display_settings)

            # Narrow on purpose: it guards the conf write, which is the
            # only thing here that can fail *after* apply_auth_settings()
            # has already committed its half. A toggle is live in the
            # in-process settings dict from the assignment above — that is
            # what _is_authorized() reads — so reaping is owed whether or
            # not the write lands.
            #
            # backend_changed AND NOT credentials_rotated. A credential
            # rotation is already reaped by the User post_save receiver in
            # app/signals.py, and firing here too would fan a second
            # force_disconnect out over Redis for every password change. A
            # backend toggle writes no User row, so nothing but this sees
            # it — but one save can do both (enable auth *and* set the
            # username/password), and checking only backend_changed
            # double-reaps exactly that case: the receiver fires on the
            # User write, then this fires again, bumping the generation
            # twice for one operator action.
            try:
                settings.save()
            finally:
                if (
                    auth_change.backend_changed
                    and not auth_change.credentials_rotated
                ):
                    from anthias_server.app.consumers import disconnect_all

                    disconnect_all()
                if auth_change.backend_changed:
                    # Management needs auth: turning auth off withdraws the
                    # m2m site and the pairing code, turning it back on
                    # restores them if "Allow management" is still set.
                    management.sync_state()
            publisher = ViewerPublisher.get_instance()
            publisher.send_to_viewer('reload')

            return Response({'message': 'Settings were successfully saved.'})
        except AuthSettingsError as exc:
            # Operator input the client should have caught — mismatched
            # or incorrect password, a taken username, a too-weak
            # password. Expected and self-correcting, so log at warning
            # (no traceback) and echo the operator-friendly message
            # instead of logger.exception + a generic error: the
            # ERROR-level record is what Sentry's logging integration
            # turns into an event (ANTHIAS-3D).
            logger.warning('Settings save rejected: %s', exc)
            return Response({'error': str(exc)}, status=400)
        except Exception:
            logger.exception('Settings save failed')
            return Response(
                {'error': 'An error occurred while saving settings.'},
                status=400,
            )


# Re-evaluate windowed playlists at most this often. Day-of-week and
# time-of-day boundaries don't show up in start_date/end_date, so we
# need a polling cap to ensure transitions are picked up. Mirrors
# ``anthias_viewer.scheduling.WINDOWED_DEADLINE_CAP_SECONDS``; once
# the C++ viewer consumes /api/v2/viewer/playlist (Phase 3 of GH
# #2906) the Python copy can be deleted.
_VIEWER_WINDOWED_DEADLINE_CAP_S = 60

_viewer_sysrandom = secrets.SystemRandom()


def _evaluate_viewer_playlist(
    now: datetime,
) -> tuple[list[Asset], datetime | None]:
    """Server-side equivalent of ``generate_asset_list()`` returning
    Asset rows (so ``AssetSerializerV2`` can serialise them) instead
    of plain dicts.

    Active filter and deadline computation share a single ``now`` so
    a row can't be filtered as active here while its end_date is
    skipped as past in the deadline pass — the two would otherwise
    disagree across a midnight tick.
    """
    candidates = list(
        Asset.objects.filter(
            is_enabled=True,
            start_date__isnull=False,
            end_date__isnull=False,
        ).order_by('play_order')
    )

    active_flags = [a.is_active(now=now) for a in candidates]
    active_assets = [a for a, ok in zip(candidates, active_flags) if ok]

    if settings['shuffle_playlist']:
        _viewer_sysrandom.shuffle(active_assets)

    deadline = _compute_viewer_deadline(candidates, active_flags, now)
    return active_assets, deadline


def _compute_viewer_deadline(
    assets: list[Asset],
    active_flags: list[bool],
    now: datetime,
) -> datetime | None:
    """Soonest future moment when the playlist might need refetching.

    Mirrors ``anthias_viewer.scheduling._compute_deadline``: past
    boundaries are dropped so a long-ago start_date on a window-
    blocked asset doesn't pin the deadline to "always overdue", and
    the windowed cap only applies while the asset is in its date
    range (the window can't toggle activeness outside of it).
    """
    candidates: list[datetime] = []
    has_windowed = False

    for asset, is_active in zip(assets, active_flags):
        boundary = asset.end_date if is_active else asset.start_date
        if boundary and boundary > now:
            candidates.append(boundary)
        if (
            asset.has_window_filter()
            and asset.start_date is not None
            and asset.end_date is not None
            and asset.start_date < now < asset.end_date
        ):
            has_windowed = True

    if has_windowed:
        candidates.append(
            now + timedelta(seconds=_VIEWER_WINDOWED_DEADLINE_CAP_S)
        )

    return min(candidates) if candidates else None


class ViewerPlaylistViewV2(APIView):
    """Active assets + next deadline, evaluated against server time.

    Intended for the C++ viewer (GH #2906 Phase 3) so the viewer no
    longer needs Django ORM access or its own ``Asset.is_active()``
    re-implementation. The Python viewer keeps using
    ``anthias_viewer.scheduling.generate_asset_list()`` directly until
    Phase 3 swaps it.

    Internal-auth gated for the same reason as
    ``AssetRecheckViewV2``: the viewer can't attach operator
    BasicAuth, so it presents the shared token derived from
    ``anthias.conf``.
    """

    @extend_schema(
        summary='Get the active playlist and next re-evaluation deadline',
        responses={200: ViewerPlaylistSerializerV2, 403: None},
    )
    def get(self, request: Request) -> Response:
        if not is_internal_request(request, settings):
            return Response(status=status.HTTP_403_FORBIDDEN)

        # Re-read anthias.conf for the same reason DeviceSettingsViewV2
        # does: an operator PATCH to /api/v2/device_settings updates the
        # on-disk file, and a viewer GET arriving before the in-memory
        # cache invalidates would otherwise shuffle (or not shuffle)
        # off the stale value. The PATCH path also broadcasts a Redis
        # ``reload`` so the viewer eventually catches up via the
        # subscriber, but reloading on read avoids a one-tick lag.
        try:
            settings.load()
        except Exception:
            logger.exception('Failed to reload settings for viewer playlist')

        now = timezone.now()
        active_assets, deadline = _evaluate_viewer_playlist(now)
        return Response(
            {
                # Pass ``now`` through context so AssetSerializerV2's
                # ``is_active`` field renders against the same instant
                # the filter used — without it a row right on a window
                # boundary could be returned in ``assets`` while its
                # ``is_active`` re-evaluates to False a few ms later.
                'assets': AssetSerializerV2(
                    active_assets, many=True, context={'now': now}
                ).data,
                'deadline': deadline,
                'now': now,
            }
        )


class ViewerSettingsViewV2(APIView):
    """Viewer-relevant settings subset for the C++ viewer.

    Narrower than ``DeviceSettingsViewV2`` on purpose: only the keys
    the viewer reads at runtime are exposed, so the internal-auth
    path doesn't surface operator credential fields. Internal-auth
    gated like ``ViewerPlaylistViewV2`` above.
    """

    @extend_schema(
        summary='Get viewer-relevant device settings',
        responses={200: ViewerSettingsSerializerV2, 403: None},
    )
    def get(self, request: Request) -> Response:
        if not is_internal_request(request, settings):
            return Response(status=status.HTTP_403_FORBIDDEN)

        try:
            settings.load()
        except Exception:
            logger.exception('Failed to reload settings for viewer')

        return Response(
            {
                'shuffle_playlist': settings['shuffle_playlist'],
                'show_splash': settings['show_splash'],
                'screen_rotation': clamp_screen_rotation(
                    settings['screen_rotation']
                ),
                'audio_output': settings['audio_output'],
                'debug_logging': settings['debug_logging'],
            }
        )


class InfoViewV2(InfoViewMixin):
    def get_anthias_version(self) -> str:
        # Composed in lib.diagnostics so HTML and API ship the same
        # label string. See get_anthias_version() for the format.
        return diagnostics.get_anthias_version()

    def get_device_model(self) -> str | int | None:
        device_model = device_helper.parse_cpu_info().get('model')

        if device_model is None and machine() == 'x86_64':
            device_model = 'Generic x86_64 Device'

        if device_model is None:
            # Non-Pi SBCs write no cpuinfo Model line, so this field was
            # null on every one of them. The device tree names the
            # board; board.get_device_model reads it via the
            # host_agent's Redis key because this container can't open
            # the tree itself. Pi and x86 keep the exact strings they
            # already returned — this only fills in a field that was
            # null before.
            device_model = board.get_device_model() or None

        return device_model

    def get_uptime(self) -> dict[str, int | float]:
        system_uptime = timedelta(seconds=diagnostics.get_uptime())
        return {
            'days': system_uptime.days,
            'hours': round(system_uptime.seconds / 3600, 2),
        }

    def get_memory(self) -> dict[str, int | bool]:
        from anthias_common.board import LOW_RAM_THRESHOLD_KB

        virtual_memory = psutil.virtual_memory()
        # ``low_ram`` echoes the same gate that drives the viewer's
        # single-QWebEngineView mode and the asset processor's
        # 1080p upload cap. Exposed via /api/v2/info so external
        # clients can render a "degraded mode" badge alongside the
        # other memory fields. ``int | bool`` covers the field union;
        # ``bool`` is a subclass of ``int`` in Python so static
        # type-checkers don't flag the mixed dict.
        return {
            'total': virtual_memory.total >> 20,
            'used': virtual_memory.used >> 20,
            'free': virtual_memory.free >> 20,
            'shared': virtual_memory.shared >> 20,
            'buff': virtual_memory.buffers >> 20,
            # ``buff`` above is the kernel's raw "Buffers" line alone,
            # which is near-zero on most devices and is NOT what the
            # System Info page's "Buffers / cache" row shows. That row
            # is ``cache`` — buffers + page cache + shared. Both are
            # exposed so a client polling this endpoint can reproduce
            # the web figure instead of trying to derive it from
            # ``buff`` and coming up short. See
            # https://forums.screenly.io/t/api-memory-discrepancy/6721
            'cache': memory_cache_mib(virtual_memory),
            'available': virtual_memory.available >> 20,
            'low_ram': virtual_memory.total < LOW_RAM_THRESHOLD_KB * 1024,
        }

    def get_time(self) -> dict[str, str]:
        # The device's active timezone + wall clock. The activation
        # middleware has already set the request's timezone from the
        # operator's setting, so localtime()/get_current_timezone_name()
        # reflect it. Lets an external client detect a wrong device
        # clock or an unexpected zone (issue #1755).
        now_local = timezone.localtime(timezone.now())
        return {
            # Seconds precision (drop microseconds) to match the System
            # Info clock seed and stay parseable by any JS Date.parse().
            'iso': now_local.isoformat(timespec='seconds'),
            'timezone': timezone.get_current_timezone_name(),
            'offset': format_utc_offset(now_local),
        }

    def get_under_voltage(self) -> dict[str, Any]:
        """Power-supply health, mirroring the System Info card.

        Read from the kernel's ``rpi_volt`` hwmon sensor rather than
        ``vcgencmd get_throttled``: the hwmon driver clears the
        firmware's sticky bits every 2 seconds, so the mailbox's
        "since boot" field is not a durable record on any current
        kernel. See ``anthias_common.undervoltage`` for the detail.

        ``supported`` is false on hardware with no such sensor (x86,
        most non-Pi arm64 SBCs). Clients must check it before treating
        the other fields as meaningful: a board that cannot report
        under-voltage is indistinguishable from a healthy one on the
        remaining fields alone.

        Timestamps stay ISO-8601 strings, which is how the latch
        stores them; ``count`` and the timestamps reset on reboot.
        """
        try:
            state = undervoltage.get_state(r)
        except Exception:
            # A diagnostic must never take the info endpoint down.
            logger.exception('Could not read the under-voltage state.')
            return {
                'supported': False,
                'active': False,
                'seen_since_boot': False,
                'first_seen': None,
                'last_seen': None,
                'count': 0,
            }
        return state

    def get_storage(self) -> dict[str, Any]:
        """Storage health, mirroring the System Info card.

        SD cards have no health register, so unlike ``under_voltage``
        this is not one sensor but a verdict assembled from ext4's
        superblock error counters, a periodic write-and-read-back
        check, and the eMMC wear registers where the board has them.
        See ``anthias_common.storage_health`` for the reasoning.

        ``status`` is the field to branch on. It is one of ``ok``,
        ``wear``, ``errors``, ``full``, ``failing`` or ``unknown``,
        ordered from healthy to worst, and it is the same verdict the
        web UI renders. ``supported`` is false only when the
        filesystem behind the data directory could not be resolved at
        all; the other fields carry no information in that case.

        ``errors_count`` is cumulative over the life of the
        filesystem and deliberately survives reboots -- ext4 keeps it
        in the superblock, and a card that corrupted data last month
        is still the same card. ``errors_new`` and the write-check
        fields reset on reboot, because those are things this device
        observed rather than things the filesystem recorded.
        """
        try:
            return storage_health.get_state(r, settings.get_configdir())
        except Exception:
            # A diagnostic must never take the info endpoint down.
            logger.exception('Could not read the storage-health state.')
            return {
                'supported': False,
                'status': storage_health.STATUS_UNKNOWN,
            }

    def get_ip_addresses(self) -> list[str]:
        # /api/v2/info is auth'd and not polled, so blocking on
        # get_node_ip()'s host-readiness loop is acceptable here —
        # the formatter still tolerates 'Unknown'/'Unable to retrieve
        # IP.' sentinels via _format_ip_urls. The polling endpoint
        # (NetworkIpAddressesViewV2) uses _safe_ip_addresses() instead,
        # which never blocks.
        return _format_ip_urls(get_node_ip())

    @extend_schema(
        summary='Get system information',
        responses={
            200: {
                'type': 'object',
                'properties': {
                    'viewlog': {'type': 'string'},
                    'loadavg': {'type': 'number'},
                    'free_space': {'type': 'string'},
                    'display_power': {'type': ['string', 'null']},
                    'up_to_date': {'type': 'boolean'},
                    'anthias_version': {'type': 'string'},
                    'device_model': {'type': 'string'},
                    'uptime': {
                        'type': 'object',
                        'properties': {
                            'days': {'type': 'integer'},
                            'hours': {'type': 'number'},
                        },
                    },
                    'memory': {
                        'type': 'object',
                        'properties': {
                            'total': {'type': 'integer'},
                            'used': {'type': 'integer'},
                            'free': {'type': 'integer'},
                            'shared': {'type': 'integer'},
                            'buff': {
                                'type': 'integer',
                                'description': (
                                    'Kernel "Buffers" only, in MiB. '
                                    'Usually near zero; this is not '
                                    'the figure the System Info page '
                                    'labels "Buffers / cache" — see '
                                    '`cache`.'
                                ),
                            },
                            'cache': {
                                'type': 'integer',
                                'description': (
                                    'Reclaimable memory in MiB — '
                                    'kernel buffers + page cache + '
                                    'shared. Matches the System Info '
                                    'page\'s "Buffers / cache" row.'
                                ),
                            },
                            'available': {'type': 'integer'},
                            'low_ram': {'type': 'boolean'},
                        },
                    },
                    'under_voltage': {
                        'type': 'object',
                        'description': (
                            'Power-supply health from the kernel '
                            'rpi_volt sensor. Check `supported` first: '
                            'when it is false this device has no such '
                            'sensor and the other fields carry no '
                            'information. Counters and timestamps '
                            'reset when the device reboots.'
                        ),
                        'properties': {
                            'supported': {'type': 'boolean'},
                            'active': {'type': 'boolean'},
                            'seen_since_boot': {'type': 'boolean'},
                            'first_seen': {
                                'type': ['string', 'null'],
                                'format': 'date-time',
                            },
                            'last_seen': {
                                'type': ['string', 'null'],
                                'format': 'date-time',
                            },
                            'count': {'type': 'integer'},
                        },
                    },
                    'storage': {
                        'type': 'object',
                        'description': (
                            'Health of the filesystem this device '
                            'runs from, assembled from ext4 '
                            'superblock error counters, a periodic '
                            'write-and-read-back check, and eMMC wear '
                            'registers where present. Branch on '
                            '`status`. Check `supported` first: when '
                            'it is false the filesystem could not be '
                            'resolved and no other field carries '
                            'information. `errors_count` is '
                            'cumulative over the life of the '
                            'filesystem and survives reboots; '
                            '`errors_new` and the write-check fields '
                            'reset on reboot.'
                        ),
                        'properties': {
                            'supported': {'type': 'boolean'},
                            'status': {
                                'type': 'string',
                                'enum': [
                                    'ok',
                                    'wear',
                                    'errors',
                                    'full',
                                    'failing',
                                    'unknown',
                                ],
                            },
                            'mount_point': {'type': ['string', 'null']},
                            'fstype': {'type': ['string', 'null']},
                            'device': {'type': ['string', 'null']},
                            'disk': {'type': ['string', 'null']},
                            'read_only': {'type': 'boolean'},
                            'error_stats_supported': {'type': 'boolean'},
                            'errors_count': {'type': 'integer'},
                            'errors_new': {'type': 'integer'},
                            'errors_this_boot': {'type': 'boolean'},
                            'first_error': {
                                'type': ['string', 'null'],
                                'format': 'date-time',
                            },
                            'last_error': {
                                'type': ['string', 'null'],
                                'format': 'date-time',
                            },
                            'last_error_function': {
                                'type': ['string', 'null']
                            },
                            'lifetime_written_kb': {
                                'type': ['integer', 'null']
                            },
                            'write_ok': {'type': ['boolean', 'null']},
                            'write_reason': {'type': ['string', 'null']},
                            'write_failed_since_boot': {'type': 'boolean'},
                            'write_fail_count': {'type': 'integer'},
                            'first_write_fail': {
                                'type': ['string', 'null'],
                                'format': 'date-time',
                            },
                            'last_write_fail': {
                                'type': ['string', 'null'],
                                'format': 'date-time',
                            },
                            'last_check': {
                                'type': ['string', 'null'],
                                'format': 'date-time',
                            },
                            'fsync_ms': {'type': ['number', 'null']},
                            'media': {
                                'type': 'object',
                                'description': (
                                    'What the device is. `kind` is '
                                    '`sd`, `emmc`, `disk` or '
                                    '`unknown`; the wear fields are '
                                    'populated on eMMC only, since '
                                    'SD cards do not report health.'
                                ),
                                'properties': {
                                    'kind': {'type': 'string'},
                                    'name': {'type': ['string', 'null']},
                                    'manufacturer': {
                                        'type': ['string', 'null'],
                                        'description': (
                                            'Resolved vendor name, or '
                                            "null when the card's "
                                            'manufacturer id appears '
                                            'in no published list. '
                                            'Use `manufacturer_id` to '
                                            'identify those.'
                                        ),
                                    },
                                    'manufacturer_id': {
                                        'type': ['integer', 'null'],
                                        'description': (
                                            'Raw CID manufacturer id. '
                                            'SD and eMMC number the '
                                            'same field from separate '
                                            'namespaces, so interpret '
                                            'it against `kind`.'
                                        ),
                                    },
                                    'manufactured': {
                                        'type': ['string', 'null']
                                    },
                                    'wear_pct': {'type': ['integer', 'null']},
                                    'pre_eol': {'type': ['string', 'null']},
                                    'smart': {
                                        'type': ['object', 'null'],
                                        'description': (
                                            'SMART detail, present only '
                                            'on a SATA/NVMe device that '
                                            'reported it. `wear_pct` and '
                                            '`pre_eol` above are already '
                                            'derived from it, so most '
                                            'clients need only those. '
                                            '`wear_is_exact` is false '
                                            'when the figure came from '
                                            'an ATA vendor attribute '
                                            'rather than a defined NVMe '
                                            'field.'
                                        ),
                                        'properties': {
                                            'supported': {'type': 'boolean'},
                                            'device': {'type': 'string'},
                                            'model': {
                                                'type': ['string', 'null']
                                            },
                                            'firmware': {
                                                'type': ['string', 'null']
                                            },
                                            'passed': {
                                                'type': ['boolean', 'null']
                                            },
                                            'wear_pct': {
                                                'type': ['integer', 'null']
                                            },
                                            'wear_is_exact': {
                                                'type': 'boolean'
                                            },
                                            'power_on_hours': {
                                                'type': ['integer', 'null']
                                            },
                                            'reallocated_sectors': {
                                                'type': ['integer', 'null']
                                            },
                                            'pending_sectors': {
                                                'type': ['integer', 'null']
                                            },
                                            'media_errors': {
                                                'type': ['integer', 'null']
                                            },
                                            'temperature_c': {
                                                'type': ['integer', 'null']
                                            },
                                            'pre_eol': {
                                                'type': ['string', 'null']
                                            },
                                            'checked_at': {
                                                'type': 'string',
                                                'format': 'date-time',
                                            },
                                        },
                                    },
                                },
                            },
                        },
                    },
                    'ip_addresses': {
                        'type': 'array',
                        'items': {'type': 'string'},
                    },
                    'mac_address': {'type': 'string'},
                    'host_user': {'type': 'string'},
                    'time': {
                        'type': 'object',
                        'properties': {
                            'iso': {'type': 'string'},
                            'timezone': {'type': 'string'},
                            'offset': {'type': 'string'},
                        },
                    },
                },
            }
        },
    )
    @authorized
    def get(self, request: Request) -> Response:
        return Response(
            {
                'viewlog': 'Not yet implemented',
                **self.health_payload(),
                'up_to_date': is_up_to_date(),
                'ip_addresses': self.get_ip_addresses(),
                'mac_address': get_node_mac_address(),
                'host_user': getenv('HOST_USER'),
                'time': self.get_time(),
            }
        )

    def health_payload(self) -> dict[str, Any]:
        """The health fields of this response, without a request.

        Also what a managed screen pushes to its controller
        (``lib.push``), so both paths report the same values.
        """
        slash = statvfs('/')
        return {
            'loadavg': diagnostics.get_load_avg()['15 min'],
            'free_space': filesizeformat(slash.f_bavail * slash.f_frsize),
            'display_power': r.get('display_power'),
            'anthias_version': self.get_anthias_version(),
            'device_model': self.get_device_model(),
            'uptime': self.get_uptime(),
            'memory': self.get_memory(),
            'under_voltage': self.get_under_voltage(),
            'storage': self.get_storage(),
        }


class IntegrationsViewV2(APIView):
    serializer_class = IntegrationsSerializerV2

    @extend_schema(
        summary='Get integrations information',
        responses={200: IntegrationsSerializerV2},
    )
    @authorized
    def get(self, request: Request) -> Response:
        data: dict[str, Any] = {
            'is_balena': is_balena_app(),
        }

        if data['is_balena']:
            data.update(
                {
                    'balena_device_id': getenv('BALENA_DEVICE_UUID'),
                    'balena_app_id': getenv('BALENA_APP_ID'),
                    'balena_app_name': getenv('BALENA_APP_NAME'),
                    'balena_supervisor_version': (
                        getenv('BALENA_SUPERVISOR_VERSION')
                    ),
                    'balena_host_os_version': (
                        getenv('BALENA_HOST_OS_VERSION')
                    ),
                    'balena_device_name_at_init': (
                        getenv('BALENA_DEVICE_NAME_AT_INIT')
                    ),
                }
            )

        serializer = self.serializer_class(data=data)
        serializer.is_valid(raise_exception=True)
        return Response(serializer.data)


class ScreenlyValidateTokenViewV2(APIView):
    """Probe a Screenly v4.1 API token and reserve the migration group.

    Two steps in one round-trip because the wizard's UX is "click
    Continue → either an error or the asset picker". Validating the
    token alone would leave a follow-up call between Continue and the
    next screen, and the asset-group creation is cheap (idempotent
    get-or-create against ``/asset-groups``). The token is not stored;
    each request forwards it inline.
    """

    serializer_class = ScreenlyTokenSerializerV2

    @extend_schema(
        summary='Validate a Screenly v4.1 API token and prepare the '
        'migration asset-group',
        request=ScreenlyTokenSerializerV2,
        responses={
            200: {
                'type': 'object',
                'properties': {
                    'valid': {'type': 'boolean'},
                    'asset_group_id': {
                        'type': 'string',
                        'nullable': True,
                    },
                    'asset_group_title': {
                        'type': 'string',
                        'nullable': True,
                    },
                    'error': {'type': 'string', 'nullable': True},
                },
            },
        },
    )
    @authorized
    def post(self, request: Request) -> Response:
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        token = serializer.validated_data['token']

        try:
            valid = validate_token(token)
        except requests.RequestException:
            # Log the underlying transport error server-side for
            # diagnostics; don't echo it into the response — exception
            # detail can leak environment state (resolved hostnames,
            # proxy chain, socket-level errno text) that's not useful
            # to the operator and is flagged by CodeQL's information-
            # exposure check.
            logger.warning('Screenly token validate failed', exc_info=True)
            return Response(
                {
                    'valid': False,
                    'error': _SCREENLY_NETWORK_USER_MESSAGE,
                },
                status=status.HTTP_502_BAD_GATEWAY,
            )

        if not valid:
            return Response({'valid': False})

        # Pre-create the destination group so the per-asset path is a
        # simple POST. Surfacing the failure here (rather than on every
        # asset) gives the operator one clear error instead of N noisy
        # ones if Screenly's group endpoint is misbehaving.
        #
        # On failure we return ``valid: False`` (rather than
        # ``valid: True`` paired with an error) so the field
        # consistently means "token validated AND the wizard can
        # proceed". A client that checks only ``valid`` won't be
        # tricked into showing the asset picker when group setup
        # actually failed.
        try:
            asset_group_id = ensure_asset_group(
                token, MIGRATION_ASSET_GROUP_TITLE
            )
        except ScreenlyMigrationError as error:
            # ``ScreenlyMigrationError`` messages are crafted in
            # ``screenly_migration`` for operator display (they wrap
            # Screenly's own error string, not Python exception state),
            # so exposing the .user_message attribute is intentional.
            return Response(
                {'valid': False, 'error': error.user_message},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        except requests.RequestException:
            logger.warning('Screenly ensure_asset_group failed', exc_info=True)
            return Response(
                {
                    'valid': False,
                    'error': _SCREENLY_NETWORK_USER_MESSAGE,
                },
                status=status.HTTP_502_BAD_GATEWAY,
            )

        return Response(
            {
                'valid': True,
                'asset_group_id': asset_group_id,
                'asset_group_title': MIGRATION_ASSET_GROUP_TITLE,
            }
        )


class ScreenlyMigrateAssetViewV2(APIView):
    """Forward a single Anthias asset to the configured Screenly account.

    Per-asset rather than batch on purpose: the UI shows live progress
    and continues past individual failures, which matches the way
    operators run this (large libraries, some assets reachable, some
    not). Batching would either swallow partial failures or hand-roll
    the same loop server-side with worse feedback.
    """

    serializer_class = ScreenlyMigrateAssetSerializerV2

    @extend_schema(
        summary='Migrate one asset to Screenly v4.1',
        request=ScreenlyMigrateAssetSerializerV2,
        responses={
            200: {
                'type': 'object',
                'properties': {
                    'success': {'type': 'boolean'},
                    'screenly_asset_id': {
                        'type': 'string',
                        'nullable': True,
                    },
                    'error': {'type': 'string', 'nullable': True},
                },
            },
        },
    )
    @authorized
    def post(self, request: Request) -> Response:
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        token = serializer.validated_data['token']
        asset_id = serializer.validated_data['asset_id']
        asset_group_id = (
            serializer.validated_data.get('asset_group_id') or None
        )

        try:
            asset = Asset.objects.get(pk=asset_id)
        except Asset.DoesNotExist:
            return Response(
                {'success': False, 'error': 'Asset not found.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        try:
            screenly_payload = migrate_asset(
                token, asset, asset_group_id=asset_group_id
            )
        except ScreenlyMigrationError as error:
            # See ScreenlyValidateTokenViewV2.post — .user_message is
            # the operator-display string we constructed in
            # screenly_migration; using it (rather than str(error))
            # keeps the response free of exception state.
            return Response({'success': False, 'error': error.user_message})
        except requests.RequestException:
            logger.warning(
                'Screenly migrate_asset failed for %s',
                asset_id,
                exc_info=True,
            )
            return Response(
                {
                    'success': False,
                    'error': _SCREENLY_NETWORK_USER_MESSAGE,
                },
                status=status.HTTP_502_BAD_GATEWAY,
            )

        # Screenly's create endpoint returns a postgREST-style array
        # with a single row when ``Prefer: return=representation`` is
        # set. Unwrap to the row before reading ``id``.
        row: dict[str, Any] = {}
        if isinstance(screenly_payload, list) and screenly_payload:
            first = screenly_payload[0]
            if isinstance(first, dict):
                row = first
        elif isinstance(screenly_payload, dict):
            row = screenly_payload

        # Be defensive on the field name — we want the UI to keep
        # working if Screenly renames the id key.
        screenly_asset_id = (
            row.get('id') or row.get('asset_id') or row.get('ulid')
        )

        return Response(
            {
                'success': True,
                'screenly_asset_id': screenly_asset_id,
            }
        )


class ImportValidateViewV2(APIView):
    """Validate an import provider's token and enumerate its media.

    Inbound counterpart to ``ScreenlyValidateTokenViewV2``: validation
    and listing happen in one round-trip so the wizard's Continue button
    goes straight from the token field to the item picker. The token is
    not stored; each request forwards it inline. ``provider`` is the
    registry key from the URL (``yodeck``, later ``screencloud`` …).
    """

    serializer_class = ImportValidateSerializerV2

    @extend_schema(
        summary='Validate an import provider token and list its media',
        request=ImportValidateSerializerV2,
        responses={
            200: {
                'type': 'object',
                'properties': {
                    'valid': {'type': 'boolean'},
                    'items': {'type': 'array', 'items': {'type': 'object'}},
                    'error': {'type': 'string', 'nullable': True},
                },
            },
        },
    )
    @authorized
    def post(self, request: Request, provider: str) -> Response:
        provider_impl = get_provider(provider)
        if provider_impl is None:
            return Response(
                {'valid': False, 'error': 'Unknown import provider.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        token = serializer.validated_data['token']

        try:
            valid = provider_impl.validate_token(token)
        except requests.RequestException:
            # Log transport detail server-side only — see
            # ScreenlyValidateTokenViewV2.post for the CodeQL rationale.
            logger.warning('%s token validate failed', provider, exc_info=True)
            return Response(
                {'valid': False, 'error': _IMPORT_NETWORK_USER_MESSAGE},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        if not valid:
            return Response({'valid': False})

        try:
            items = provider_impl.list_media(token)
        except requests.RequestException:
            logger.warning('%s list_media failed', provider, exc_info=True)
            return Response(
                {'valid': False, 'error': _IMPORT_NETWORK_USER_MESSAGE},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        return Response(
            {'valid': True, 'items': [item.as_dict() for item in items]}
        )


class ImportItemViewV2(APIView):
    """Import a single remote media item as an Anthias asset.

    Per-item (not batch) for the same reason as
    ``ScreenlyMigrateAssetViewV2``: the wizard shows live progress and
    keeps going past individual failures. Known per-item failures return
    200 with ``success: False`` so the queue keeps advancing; only a
    transport failure is a 502.
    """

    serializer_class = ImportItemSerializerV2

    @extend_schema(
        summary='Import one media item from a provider',
        request=ImportItemSerializerV2,
        responses={
            200: {
                'type': 'object',
                'properties': {
                    'success': {'type': 'boolean'},
                    'asset_id': {'type': 'string', 'nullable': True},
                    'skipped': {'type': 'boolean'},
                    'reason': {'type': 'string', 'nullable': True},
                    'error': {'type': 'string', 'nullable': True},
                },
            },
        },
    )
    @authorized
    def post(self, request: Request, provider: str) -> Response:
        provider_impl = get_provider(provider)
        if provider_impl is None:
            # Keep the uniform shape (asset_id/skipped/reason/error) so a
            # client can read the same keys on every response.
            return Response(
                _import_error_body('Unknown import provider.'),
                status=status.HTTP_404_NOT_FOUND,
            )

        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        token = serializer.validated_data['token']
        remote_id = serializer.validated_data['remote_id']
        enable = serializer.validated_data.get('enable', True)

        try:
            outcome = provider_impl.import_item(
                token, remote_id, enable=enable
            )
        except ProviderImportError as error:
            # .user_message is the operator-display string we composed in
            # the provider — using it (not str(error)) keeps the response
            # free of exception state. Keep the same key shape as the
            # success path (ImportOutcome.as_dict) plus ``error`` so every
            # response is uniform for non-wizard clients.
            return Response(_import_error_body(error.user_message))
        except requests.RequestException:
            logger.warning(
                '%s import_item failed for %s',
                provider,
                remote_id,
                exc_info=True,
            )
            return Response(
                _import_error_body(_IMPORT_NETWORK_USER_MESSAGE),
                status=status.HTTP_502_BAD_GATEWAY,
            )

        return Response({**outcome.as_dict(), 'error': None})


_SYSTEM_LOGS_ENTRY_SCHEMA = {
    'type': 'object',
    'properties': {
        'timestamp': {
            'type': 'string',
            'format': 'date-time',
            'nullable': True,
        },
        'priority': {'type': 'integer', 'nullable': True},
        'unit': {'type': 'string', 'nullable': True},
        'identifier': {'type': 'string', 'nullable': True},
        'hostname': {'type': 'string', 'nullable': True},
        'container_name': {'type': 'string', 'nullable': True},
        'message': {'type': 'string'},
    },
}

_SYSTEM_LOGS_RESPONSE_SCHEMA = {
    'type': 'object',
    'properties': {
        'entries': {
            'type': 'array',
            'items': _SYSTEM_LOGS_ENTRY_SCHEMA,
        },
        'count': {'type': 'integer'},
        'source': {'type': 'string', 'enum': ['balena', 'host_agent']},
        'truncated': {'type': 'boolean'},
        'persistent': {'type': 'boolean', 'nullable': True},
        'max_count': {'type': 'integer'},
    },
}


class DisplayDiagnosticsViewV2(APIView):
    """Health of the attached display, as the display itself reports it.

    Only Sharp/NEC displays report health (``lib/necpd``, over the
    Compute Module UART or the display's control port); on CEC, Samsung,
    LG or with no display control, ``data`` is ``null``. The report is
    refreshed every five minutes by a celery task, so this never waits
    on the display.

    ``backend`` gains a value when Anthias learns to control another
    kind of display, so clients must accept values they do not know.
    """

    @extend_schema(
        summary='Get the display health report (Sharp/NEC displays)',
        responses={
            200: {
                'type': 'object',
                'properties': {
                    'backend': {
                        'type': 'string',
                        'enum': ['cec', 'nec', 'samsung', 'lg', 'none'],
                        'description': (
                            'Active display-control backend: cec '
                            '(HDMI-CEC), nec (Sharp/NEC), samsung '
                            '(Samsung MDC), lg (LG RS-232C) or none. '
                            'More values may be added in v2 as Anthias '
                            'supports more displays. Clients must '
                            'accept values they do not know, and treat '
                            'them as a backend without a health report '
                            'unless data is set.'
                        ),
                    },
                    'updated_at': {
                        'type': 'string',
                        'format': 'date-time',
                        'description': 'When the report was read.',
                    },
                    'data': {
                        'type': ['object', 'null'],
                        'description': (
                            'power, model, serial_number, firmware, '
                            'self_diagnosis, temperatures, fans, '
                            'power_on_hours, total_operating_hours, '
                            'timing, clock, lan_mac, lan_ip, settings, '
                            'compute_module. A field the display does '
                            'not support holds {"error": "..."}.'
                        ),
                    },
                    'error': {
                        'type': 'string',
                        'description': 'Why there is no report.',
                    },
                },
                'required': ['backend'],
            }
        },
    )
    @authorized
    def get(self, request: Request) -> Response:
        return Response(diagnostics.get_display_diagnostics())


class SystemLogsViewV2(APIView):
    """Host system-journal snapshot, same contract on both platforms.

    The container cannot read the host journal directly on either
    platform, so this fans out to whichever backend the device has:
    the Balena supervisor's ``/v2/journal-logs``, or the
    ``anthias-host-agent`` systemd unit over Redis. ``source`` in the
    response names which one answered.

    **Snapshot-only.** No ``follow`` parameter, by design — see
    ``anthias_server.lib.system_logs``. Clients that want a live view
    re-request with the same filters.

    ``persistent`` is the one place the platforms genuinely differ and
    it is reported rather than papered over: a bare-metal host whose
    journald is still volatile (an install predating the Ansible
    persistence task) returns ``false``, which means these entries
    are current-boot-only and a UI should say so.
    """

    serializer_class = SystemLogsQuerySerializerV2

    @extend_schema(
        summary='Get a snapshot of the host system journal',
        parameters=[SystemLogsQuerySerializerV2],
        responses={
            200: _SYSTEM_LOGS_RESPONSE_SCHEMA,
            400: None,
            502: None,
        },
    )
    @authorized
    def get(self, request: Request) -> Response:
        serializer = SystemLogsQuerySerializerV2(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        params = serializer.validated_data

        try:
            snapshot = system_logs.get_journal_snapshot(
                count=params.get('count', journal.DEFAULT_COUNT),
                unit=params.get('unit') or None,
                container=params.get('container') or None,
                since=params.get('since') or None,
                until=params.get('until') or None,
            )
        except journal.JournalRequestError as error:
            # Belt and braces: the serializer already rejects these,
            # so reaching here means the two allowlists disagreed.
            return Response(
                {'message': error.user_message},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except system_logs.JournalUnavailable as error:
            # 502, not 500: we're reporting that an upstream (the
            # supervisor, or the host agent) didn't deliver, which is
            # a condition an operator can act on.
            logger.warning('System log snapshot failed: %s', error)
            return Response(
                {'message': error.user_message},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        return Response(
            {
                'entries': snapshot.entries,
                'count': len(snapshot.entries),
                'source': snapshot.source,
                'truncated': snapshot.truncated,
                'persistent': snapshot.persistent,
                'max_count': journal.MAX_COUNT,
            }
        )
