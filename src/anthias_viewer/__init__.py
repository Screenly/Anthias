import ipaddress
import json
import logging
import os
import socket
import subprocess
import sys
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from errno import ENOSYS
from functools import partial
from glob import glob
from os import getenv, path
from signal import (
    SIGALRM,
    SIGKILL,
    SIGTERM,
    Signals,
    pidfd_send_signal,
    signal,
)
from threading import Event, Lock, Thread
from time import monotonic, sleep, time
from typing import Any
from urllib.parse import urlparse, urlunparse

import django
import pydbus
import redis.exceptions
import requests
import sh as sh

from anthias_common import display_stats, smart, storage_health, touch_stats
from anthias_common.board import is_low_ram_device
from anthias_common.http import get_anthias_product_token
from anthias_server.lib import (
    cec,
    cec_client,
    display_backend,
    display_clock,
    display_config,
    display_errors,
    display_telemetry,
)
from anthias_server.settings import LISTEN, PORT, ReplySender, settings
from anthias_viewer import display_mirroring
from anthias_viewer import media_player as _media_player_module
from anthias_viewer.constants import BLACK_SCREEN as BLACK_SCREEN
from anthias_viewer.constants import (
    BOOT_SPLASH_WIFI_CHECK_S as BOOT_SPLASH_WIFI_CHECK_S,
)
from anthias_viewer.constants import EMPTY_PL_DELAY as EMPTY_PL_DELAY
from anthias_viewer.constants import HOTSPOT_PAGE_URL as HOTSPOT_PAGE_URL
from anthias_viewer.constants import (
    NETWORK_IP_ADDRESSES_URL as NETWORK_IP_ADDRESSES_URL,
)
from anthias_viewer.constants import (
    POST_WIFI_SETUP_ADDRESS_POLL_S as POST_WIFI_SETUP_ADDRESS_POLL_S,
)
from anthias_viewer.constants import (
    POST_WIFI_SETUP_ADDRESS_TIMEOUT_S as POST_WIFI_SETUP_ADDRESS_TIMEOUT_S,
)
from anthias_viewer.constants import (
    REACHABILITY_STALE_AFTER_S as REACHABILITY_STALE_AFTER_S,
)
from anthias_viewer.constants import SERVER_WAIT_TIMEOUT as SERVER_WAIT_TIMEOUT
from anthias_viewer.constants import SPLASH_DELAY as SPLASH_DELAY
from anthias_viewer.constants import (
    SPLASH_PAGE_IP_POLL_WINDOW_S as SPLASH_PAGE_IP_POLL_WINDOW_S,
)
from anthias_viewer.constants import SPLASH_PAGE_URL as SPLASH_PAGE_URL
from anthias_viewer.constants import STANDBY_SCREEN as STANDBY_SCREEN
from anthias_viewer.constants import (
    WIFI_SETUP_BOOT_POLL_INTERVAL_S as WIFI_SETUP_BOOT_POLL_INTERVAL_S,
)
from anthias_viewer.constants import (
    WIFI_SETUP_BOOT_POLL_WINDOW_S as WIFI_SETUP_BOOT_POLL_WINDOW_S,
)
from anthias_viewer.constants import (
    WIFI_SETUP_POLL_INTERVAL_S as WIFI_SETUP_POLL_INTERVAL_S,
)
from anthias_viewer.constants import (
    WIFI_SETUP_STATUS_URL as WIFI_SETUP_STATUS_URL,
)
from anthias_viewer.dbus_errors import (
    SessionBusClosedError,
    is_session_bus_closed_error,
)
from anthias_viewer.media_player import MediaPlayerProxy
from anthias_viewer.playback import (
    navigate_to_asset,
    play_loop,
    skip_asset,
    stop_loop,
)
from anthias_viewer.utils import (
    command_not_found,
    get_skip_event,
    sigalrm,
    wait_for_db_schema,
    wait_for_server,
    watchdog,
)

django.setup()

# Place imports that uses Django in this block.

from django.utils import timezone

from anthias_common.internal_auth import (
    INTERNAL_AUTH_HEADER,
    internal_auth_token,
)
from anthias_common.utils import (
    clamp_screen_rotation,
    connect_to_redis,
    detect_screen_resolution,
    string_to_bool,
)
from anthias_server.app.models import (
    Asset,
    clamp_duration,
    clamp_idle_timeout,
    clamp_refresh_interval,
    is_interactive,
    normalize_allowed_sites,
    normalize_asset_headers,
)
from anthias_server.django_project.settings import (
    resolve_time_zone,
)
from anthias_viewer.messaging import ViewerSubscriber
from anthias_viewer.scheduling import Scheduler

logger = logging.getLogger(__name__)

__author__ = 'Screenly, Inc'
__copyright__ = 'Copyright 2012-2026, Screenly, Inc'
__license__ = 'Dual License: GPLv2 and Commercial License'


current_browser_url: str | None = None
# The per-asset "skip SSL verification" flag last sent to the webview,
# tracked alongside ``current_browser_url`` so toggling the flag on the
# currently-displayed asset (URI unchanged) still re-issues the load
# with the new policy instead of being swallowed by the URI dedup.
current_browser_skip_ssl: bool = False
# Whether the page on screen was loaded in the webview's isolated
# (interactive) profile, SIRI-2498. Part of the reload key in
# view_webpage, like the skip-SSL flag.
current_browser_isolated: bool = False
# Latched True->False on the first failure of ``setReloadInterval`` —
# version skew between the running viewer and the AnthiasViewer
# binary persists for the lifetime of the viewer process, so once we
# know the slot isn't there we don't need to keep paying the D-Bus
# round-trip or flooding journald with warnings every rotation.
# An operator who upgrades the webview package should restart the
# viewer anyway; that resets the cache.
_webview_supports_set_reload_interval: bool = True
# Custom request headers currently applied to the webview (#2215). Held
# so view_webpage can force a fresh load when only the headers change on
# an asset whose URL is unchanged. Reset to {} on every (re)spawn along
# with ``current_browser_url``.
current_browser_headers: dict[str, str] = {}
# Same version-skew latch as ``_webview_supports_set_reload_interval`` but
# for the ``setRequestHeaders`` slot: an AnthiasViewer binary that
# predates it raises UnknownMethod once, after which we stop paying the
# D-Bus round-trip until the viewer restarts.
_webview_supports_set_request_headers: bool = True
# Same latch for the interactive (touch) slots added for SIRI-2498:
# ``setInteractive`` / ``msSinceInput`` / ``resetSession``. An older
# AnthiasViewer has no input gate at all, so interactive assets simply
# play as ordinary webpages until the webview restarts.
_webview_supports_interactive: bool = True
# Same, for the ``blockedTapCount`` slot touch to start reads.
_webview_supports_tap_count: bool = True
# How often the viewer asks the webview how long ago the page was last
# touched while an interactive asset is on screen.
INTERACTIVE_POLL_S = 1.0
# How often the viewer checks for a touch on a non-interactive asset when
# a touch home asset is set (touch to start). Short, so the jump feels
# immediate; the D-Bus call is a cheap counter read.
TOUCH_WAKE_POLL_S = 0.5
# Set by the subscriber thread when the rotation changes on a screen with
# a touchscreen; consumed at the top of asset_loop (SIRI-2498).
_touch_rotation_restart_pending: bool = False
# udev entries the start script copied into the container
# (bin/lib/viewer/common.sh viewer_setup_touch_input).
TOUCH_UDEV_GLOB = '/run/udev/data/c13:*'
# Version-skew latch for the ``skipSslVerify`` argument added to the
# ``loadPage`` / ``loadImage`` slots in this release. An AnthiasViewer
# binary that predates it exposes only the 1-arg slots, so the 2-arg
# call fails; once that's confirmed we fall back to the legacy 1-arg
# call and skip the doomed 2-arg attempt. Reset on every (re)spawn (a
# respawn may pick up a newer binary that supports it).
_webview_supports_ssl_arg: bool = True
browser: Any = None
# Bounded sink for the current AnthiasViewer's merged stdout+stderr. See
# _BoundedWebviewOutput / _spawn_webview_once (issue #3138). Mirrors
# ``browser``: replaced on every (re)spawn, so it always refers to the
# live process's output.
_webview_output: Any = None
loop_is_stopped: bool = False
# Set by the ``blank`` command: pauses the asset loop (via
# loop_is_stopped) and signals the main thread to paint a black screen.
# Cleared by ``unblank``. See blank_display()/unblank_display().
display_blanked: bool = False
browser_bus: Any = None
r = connect_to_redis()
reply_sender = ReplySender(r)

HOME: str | None = None

scheduler: Any = None

# Rotation last applied to the display, in degrees (0/90/180/270). On
# linuxfb boards this is what we baked into QT_QPA_PLATFORM the last
# time AnthiasViewer launched; on Wayland boards it's the wlr-randr
# transform we last pushed. ``_handle_reload`` compares this to the
# freshly-loaded ``settings['screen_rotation']`` to decide whether the
# operator changed rotation from the UI and we need to re-apply.
_last_applied_rotation: int = 0

# Whether the webview currently running was launched with "Prefer dark
# mode" on. ``_maybe_reapply_dark_mode`` compares this to the freshly
# loaded ``settings['prefer_dark_mode']`` after a ``reload`` to decide
# whether the operator toggled the setting and the webview needs to be
# respawned to pick up the new ANTHIAS_PREFER_DARK_MODE env var. Latched
# at each spawn in ``load_browser``.
_last_applied_dark_mode: bool = False

# Display mirroring on Wayland boards (see display_mirroring). Cage has
# to be launched in ``-m extend`` for it, so the mode is fixed per
# compositor run: ``_mirror_applied`` tracks whether the overlapping
# layout has been pushed to this cage yet (retried every asset_loop
# tick until it lands), and ``_compositor_restart_pending`` is the
# subscriber -> main-thread handoff when the operator toggles the
# setting and cage must be relaunched in the other mode.
_mirror_applied: bool = False
_compositor_restart_pending: bool = False

# Cross-thread handoff for the linuxfb rotation-change path. The
# subscriber thread (ViewerSubscriber) runs _handle_reload when a
# `reload` arrives on Redis pub/sub, but ``browser`` and
# ``current_browser_url`` are owned by the main asset_loop thread —
# touching them from the subscriber would race a concurrent
# view_image()/view_webpage() mid-D-Bus call. Instead, the subscriber
# sets this flag and the main thread consumes it at the top of
# asset_loop via _consume_pending_rotation_bounce().
_rotation_bounce_pending: bool = False

# Monotonic timestamp of when the Wayland output watchdog first observed
# the "wedge" state — cage running with zero wl_outputs while the kernel
# reports a connector *connected*. None whenever the display is healthy
# (cage owns an output) or genuinely headless (nothing connected). Once
# the wedge persists past WAYLAND_OUTPUT_GRACE_S the watchdog exits
# non-zero so Docker recreates the container and cage re-enumerates DRM.
# See _wayland_output_watchdog().
_headless_wedge_since: float | None = None

# Grace window for the Wayland output self-heal watchdog. Cage binds a
# connected display within ~1-2s of process start, so 60s is comfortably
# long enough to never fire on a display that's merely slow to sync (HDMI
# handshake / AVR passthrough) while still recovering a headless-boot
# wedge within a single restart.
WAYLAND_OUTPUT_GRACE_S = 60

# Hard cap on how many times the watchdog will restart the container to
# recover a wedge *within one device boot*. A real display binds on the
# first restart and resets the count; a connector we can never bind (dead
# cable, a display that asserts hotplug but never delivers EDID) would
# otherwise restart-loop forever. After the cap we give up and stay quiet
# for the rest of the boot — a failed display must not keep the container
# churning (and the SoC warm) for an unattended 8h overnight. The count is
# boot-scoped (keyed on /proc/.../boot_id) so a real reboot always starts
# fresh, and it is cleared the moment a display binds or goes away.
WAYLAND_MAX_RECOVERY_RESTARTS = 3

# Set once we've hit the cap so the "giving up" line is logged a single
# time per wedge episode rather than every asset_loop tick. Cleared
# whenever the wedge does — see _wayland_output_watchdog().
_recovery_gave_up_logged: bool = False

# Same one-shot latch for "could not persist the recovery counter", which
# the watchdog would otherwise hit on every tick of a wedge.
_recovery_persist_failed_logged: bool = False

# One-shot latch so the empty-playlist notice is logged on the edge
# rather than every poll. See the asset_loop() comment for why the
# volume matters in production (GH #3268).
_empty_playlist_logged: bool = False

# Which asset we last reported as unavailable, so the 0.5s retry arm
# logs once per offender instead of ~2 lines/second. Holds
# "<asset_id>:<uri>" so a changed URI on the same row still reports.
_unavailable_asset_logged: str | None = None

# Set by the wifi-setup reporter thread, read by asset_loop. A plain
# bool rather than a lock-guarded structure: CPython writes it
# atomically, a tick that reads the previous value simply shows the
# right screen one tick later, and the alternative -- the display
# thread blocking on a lock held across an HTTP call -- is worse than
# anything it would prevent.
_wifi_setup_active: bool = False

# Edge latch for the log line, so a portal left up for its full
# 15-minute window writes two lines instead of ~180.
_wifi_setup_logged: bool = False

# Armed by the reporter when a portal run ends, consumed once by
# asset_loop. A device that just joined a network from the setup
# portal has never shown its address: the boot splash ran minutes
# earlier, while the only interface up was the device's own access
# point, so the one screen carrying the admin URL went past before
# there was an address to put on it (GH #3411). This replays it.
_wifi_setup_splash_pending: bool = False
_wifi_setup_splash_showing: bool = False
_wifi_setup_splash_lock = Lock()

# The setup portal's own address, from the last answer that said a
# portal was up. Once the portal ends nothing strips it from the
# address list any more, and the resolvers behind that list are caches
# that can lag the interface by a few seconds -- so without this the
# address the device just stopped being reachable on would end the
# wait for one it is.
_wifi_setup_portal_gateway: str | None = None


def _rotation_value() -> int:
    """Coerce settings['screen_rotation'] to a known cardinal angle.

    Thin wrapper around the shared clamp_screen_rotation() helper —
    keeps the viewer's call sites short while ensuring the allowed
    set (0/90/180/270) lives in exactly one place.
    """
    try:
        raw = settings['screen_rotation']
    except KeyError:
        return 0
    return clamp_screen_rotation(raw)


def _is_wayland_board() -> bool:
    """True when the viewer runs under cage + Wayland (x86, arm64, pi5),
    where the compositor owns the transform and rotation is applied via
    ``wlr-randr`` in ``_apply_wlr_transform()`` rather than through a Qt
    plugin option.

    Keyed off ``QT_QPA_PLATFORM`` — the same signal the
    docker/Dockerfile.viewer.j2 split sets (``wayland`` for those three
    boards, ``eglfs``/``linuxfb`` elsewhere) — so it stays correct
    without a per-board allowlist to maintain. Gating on DEVICE_TYPE=='x86'
    alone misfired on Pi 5 (and generic arm64): rotation became a no-op
    because neither the linuxfb ``:rotation=`` option nor the wlr-randr
    path ran (issue #3044)."""
    return os.environ.get('QT_QPA_PLATFORM', '').startswith('wayland')


# Qt's own words when the QPA plugin has no screen to draw on. Matched by
# substring against the failed launch's captured output. Kept narrow on
# purpose: a false positive here would abandon a retry budget that would
# otherwise have succeeded.
_NO_SCREEN_SIGNATURES = (
    'Unable to figure out framebuffer device',
    'linuxfb: Failed to initialize screen',
    'no screens available',
    # Emitted when the node exists but cannot be opened. Observed on the
    # armhf testbed while deliberately probing for false positives; the
    # list is a sample of Qt's phrasings, not an exhaustive set, which is
    # why the device check below is the load-bearing condition.
    'Failed to open framebuffer',
)


def _linuxfb_device() -> str:
    """The framebuffer node this board's Qt platform will actually open.

    ``linuxfb`` accepts ``fb=/dev/fbN``, so a board configured onto
    ``fb1`` must not be judged by ``/dev/fb0``'s presence. Falls back to
    ``/dev/fb0``, which is both Qt's default and what every current
    board uses.

    Parsed the same way as ``_set_qpa_rotation``: the Qt QPA syntax is
    ``<plugin>[:opt1=val1,opt2=val2,...]`` — a *single* colon, then
    **comma-separated** options. Splitting the options on ``:`` instead
    would return ``/dev/fb1,rotation=90`` as the device path for
    ``linuxfb:fb=/dev/fb1,rotation=90``, so ``os.path.exists`` would say
    False and the caller would abandon a retry budget that should have
    been spent — a false positive in exactly the guard this feeds
    (Copilot review of #3266).
    """
    platform = os.environ.get('QT_QPA_PLATFORM', 'linuxfb')
    _, _, options_str = platform.partition(':')
    for option in options_str.split(','):
        key, _, value = option.strip().partition('=')
        if key == 'fb' and value:
            return value
    return '/dev/fb0'


def _display_device_vanished(failure_text: str) -> bool:
    """True when a launch failed because the display device is gone.

    The container's ``/dev`` is a **start-time snapshot**, and
    ``wait_for_framebuffer`` (``bin/lib/viewer/platform_linuxfb.sh``)
    only runs once, at container start. So a linuxfb board whose display
    disappears *after* that point keeps a stale view of ``/dev``: the
    already-running webview is fine, but a newly spawned one cannot open
    the framebuffer and dies before its D-Bus handshake.

    Retrying cannot fix that — no amount of backoff re-snapshots
    ``/dev`` — so burning the whole attempt budget just delays the only
    real recovery (container restart) by ~6.5 min on the 30-attempt
    startup path, or ~21 min if each attempt instead runs its timeout
    out. Reproduced deterministically on the armhf/Qt5/linuxfb testbed
    for GH #3266.

    Deliberately conservative: it requires *both* one of Qt's own
    no-screen messages **and** the framebuffer device actually being
    absent, so a transient Qt init crash still gets its full retry
    budget. The device check is the load-bearing half — verified on the
    armhf testbed by replacing ``/dev/fb0`` with an unopenable node, so
    that Qt emitted two of the three signatures while the device still
    existed: the guard correctly declined and spent its full budget.
    Wayland and eglfs boards are excluded — they do not consume a
    framebuffer node, and the equivalent Wayland wedge already has its
    own bounded-restart watchdog.

    Note this cannot fire on the *handshake-timeout* flavour of
    ``WebviewLaunchError``, whose message carries no Qt output to match.
    An absent framebuffer makes Qt exit in about a second, so in
    practice the crash flavour is the one that occurs here.
    """
    if _is_wayland_board():
        return False
    if os.environ.get('QT_QPA_PLATFORM', 'linuxfb').startswith('eglfs'):
        return False
    if not any(sig in failure_text for sig in _NO_SCREEN_SIGNATURES):
        return False
    return not os.path.exists(_linuxfb_device())


def _eglfs_display_absent(failure_text: str) -> bool:
    """True when an eglfs launch failed because no display is attached.

    eglfs_kms aborts the webview (SIGABRT from Qt's "Cannot create
    window: no screens available") when no DRM connector has a mode to
    drive. ``start_viewer.sh`` waits for a display before the first
    launch, but the retry loop here runs long after that: a screen that
    is switched off or unplugged later makes every respawn abort the
    same way, and the 30-attempt startup budget then ends in a crash
    report for what is an unplugged cable (Sentry ANTHIAS-6W, Pi 4).

    Same shape as ``_display_device_vanished``: Qt's own no-screen
    message *and* the kernel agreeing that no connector is bindable. The
    kernel check is the load-bearing half, so a transient Qt crash on a
    board with a working display keeps its full retry budget. It uses
    the same "present and has modes" rule as ``eglfs_has_display`` in
    ``bin/lib/viewer/platform_eglfs.sh``; if the two disagreed, the
    container restart that follows would not wait and would loop.

    Qt also logs 'No modes available for output "HDMI2"' for an unused
    second port on a healthy single-display board, which is why that
    line is not a signature here.
    """
    if _is_wayland_board():
        return False
    if not os.environ.get('QT_QPA_PLATFORM', '').startswith('eglfs'):
        return False
    if 'no screens available' not in failure_text:
        return False
    return not _kernel_has_bindable_display()


def _set_qpa_rotation(qpa: str, rotation: int) -> str:
    """Return ``qpa`` with its ``rotation=`` option set to ``rotation``
    (or removed entirely when ``rotation`` is 0).

    The Qt QPA syntax is ``<plugin>[:opt1=val1,opt2=val2,...]`` — the
    options are comma-separated *after* a single colon. A naive
    ``split(':', 1)[0]`` would discard every other option an operator
    might have set (e.g. ``linuxfb:fb=/dev/fb1,tty=/dev/tty1``), so
    parse the option list and only touch the ``rotation`` entry.

    Doing this unconditionally (even when ``rotation`` is 0) lets the
    operator dial rotation back to 0 from a non-zero setting without
    a leftover ``rotation=N`` suffix from a prior launch sticking
    around — Copilot review of #2882.
    """
    plugin, _, options_str = qpa.partition(':')
    options = [
        opt.strip()
        for opt in options_str.split(',')
        if opt.strip() and not opt.strip().startswith('rotation=')
    ]
    if rotation:
        options.append(f'rotation={rotation}')
    if not options:
        return plugin
    return f'{plugin}:{",".join(options)}'


def _build_webview_env() -> dict[str, str]:
    """Compose the env to pass when spawning AnthiasViewer.

    Rotation is applied differently per platform plugin:

    * Wayland (x86 under cage): the compositor owns transforms, so the
      env is left alone and ``_apply_wlr_transform`` handles rotation
      with ``wlr-randr`` separately.

    * eglfs (pi4-64, pi3-64): the linuxfb ``:rotation=N`` plugin option is NOT
      understood by eglfs (it's silently ignored — issue #2882's
      original code wrongly assumed Pi 4 was still linuxfb, which is
      why the rotation menu was a no-op there). eglfs reads
      ``QT_QPA_EGLFS_ROTATION`` at QPA init and applies the transform
      to every top-level window through its QOpenGLCompositor;
      AnthiasViewer is a QWidget app, so webpages, images and video
      all rotate uniformly — no per-content rotation needed (and the
      old ``video-rotate`` path in media_player must stay off here or
      the video double-rotates). Exception: on pi3-64 the HW overlay-
      plane video path (kmssink on a vc4 DRM plane) is scanned out
      independently of the QOpenGLCompositor, so QT_QPA_EGLFS_ROTATION
      does NOT rotate it (forum 6730). The vc4 plane can HW-rotate
      0°/180° only, so the overlay is kept for 0°/180° (VideoView sets
      the plane rotation for 180°) and dropped for 90°/270° in favour
      of the raster path — see the pi3-64 block below.

    * linuxfb (pi2/pi3, Qt5): the plugin reads ``:rotation=N`` from
      QT_QPA_PLATFORM once at QPA init and rotates the framebuffer for
      us at no perf cost.
    """
    env = dict(os.environ)

    # Pass the Anthias product token ("Anthias/<version>") to the C++
    # webview, which appends it to QtWebEngine's User-Agent (see the
    # profile setup in src/anthias_webview/src/view.cpp). Composed by the
    # canonical get_anthias_product_token() helper so the format lives in
    # one place. Set unconditionally — before the board-specific early
    # returns below — so every platform plugin gets it and any stale
    # inherited value is overwritten.
    env['ANTHIAS_UA_TOKEN'] = get_anthias_product_token()

    # Boards with ~1 GB RAM (Pi 3, plus 1 GB Pi 4 / Pi 5 SKUs) have no
    # swap head-room, so QtWebEngine's default multi-process Chromium —
    # tuned for desktops — slowly grows past what the board can hold when
    # a web-page asset stays up or cycles for hours (forum #6731: black
    # screen / thrash after long uptime). Chromium only auto-enables its
    # low-memory profile below ~512 MB, so a ~1 GB board never gets it.
    # Force it on, cap the per-renderer V8 old-space heap, and collapse to
    # a single renderer to bound steady-state footprint. Reuse the shared
    # ``is_low_ram_device`` gate (anthias_common.board) that already drives
    # the video 1080p cap and the system-info Low-RAM badge, so the viewer,
    # asset processor and UI all agree on which boards are constrained
    # rather than each hard-coding a threshold. Each flag is added only
    # when its switch isn't already present, so an inherited value on a
    # respawn isn't duplicated and a switch the device set on purpose
    # (say a different --js-flags) is neither overridden nor doubled —
    # Chromium keeps only the last occurrence of a switch. The ones we do
    # add are prepended, so the device's own flags and the dark-mode
    # --blink-settings switch main.cpp appends still take effect.
    if is_low_ram_device():
        # (switch key, full flag). The key identifies an already-present
        # switch: the ``--name=`` prefix for a valued flag, the whole
        # token for a bare one.
        low_mem_flags = (
            ('--enable-low-end-device-mode', '--enable-low-end-device-mode'),
            ('--js-flags=', '--js-flags=--max-old-space-size=64'),
            ('--renderer-process-limit=', '--renderer-process-limit=1'),
            ('--process-per-site', '--process-per-site'),
            ('--disable-dev-shm-usage', '--disable-dev-shm-usage'),
        )
        existing = env.get('QTWEBENGINE_CHROMIUM_FLAGS', '')
        existing_tokens = existing.split()
        to_add = [
            flag
            for key, flag in low_mem_flags
            if not any(
                token == key or token.startswith(key)
                for token in existing_tokens
            )
        ]
        if to_add:
            env['QTWEBENGINE_CHROMIUM_FLAGS'] = (
                f'{" ".join(to_add)} {existing}'.strip()
            )

    # "Prefer dark mode" applies to every board (the C++ webview turns
    # this into a Chromium blink flag at launch — see applyDarkModePreference
    # in src/anthias_webview/src/main.cpp), so set it before the
    # board-specific rotation branches below. Pop a stale value so dialling
    # the setting back off actually drops the flag on the respawned process.
    if settings['prefer_dark_mode']:
        env['ANTHIAS_PREFER_DARK_MODE'] = '1'
    else:
        env.pop('ANTHIAS_PREFER_DARK_MODE', None)

    # pi3-64 (Raspberry Pi 3, VideoCore IV / vc4, GLES2-only) can't
    # present the QML VideoOutput RHI video path: the scene renders but
    # the QQuickWidget FBO never reaches the eglfs scanout, so every
    # video black-screens (issue #3084) while images and webpages —
    # which composite through the widget backing store — render fine.
    # Route ONLY this board to the C++ non-VideoOutput presenter: the
    # GStreamer vc4 overlay-plane path (preferred, ANTHIAS_VIDEO_OVERLAY),
    # falling back to the CPU-raster blit (QVideoFrame::toImage() →
    # paintEvent, the same backing-store path images use). Pi 4 (V3D 4.2)
    # and Pi 5 (V3D 7.x) keep the fast on-GPU VideoOutput path. Gated on the authoritative baked
    # DEVICE_TYPE (get_device_type() returns 'pi3' on both Pi 3 streams,
    # so the model string alone can't tell 64-bit from armhf — same
    # reason media_player.force_mpv keys off DEVICE_TYPE). Pop a stale
    # value so a re-imaged/re-typed device drops the flag on respawn.
    rotation = _rotation_value()
    if os.environ.get('DEVICE_TYPE') == 'pi3-64':
        env['ANTHIAS_VIDEO_RASTER'] = '1'
        # The hardware overlay-plane path (v4l2h264dec → kmssink on a vc4
        # overlay plane, HW-composited with the eglfs UI plane) gives
        # full-rate 30 fps video (#3164) — but that plane is scanned out
        # independently of the eglfs QOpenGLCompositor, so
        # QT_QPA_EGLFS_ROTATION does not rotate it: the UI turns while the
        # video stays landscape (forum 6730). The vc4 plane hardware only
        # supports 0°/180° rotation (measured: it advertises rotate-0 and
        # rotate-180 only — no 90/270), so:
        #   * 0° / 180° — keep the overlay. VideoView sets the plane's
        #     rotation=180 property for 180° (a free scanout transform:
        #     measured full 30 fps at ~7% CPU, no thermal cost).
        #   * 90° / 270° — no HW plane rotation exists, so drop the
        #     overlay and let VideoView fall back to the eglfs-composited
        #     CPU-raster blit (QVideoFrame::toImage() → paintEvent), which
        #     inherits the transform like images/webpages. That path is
        #     software-bound (~9 fps at 1080p on this SoC) — the only
        #     option for 90/270 short of a Pi 4/5.
        if rotation in (0, 180):
            env['ANTHIAS_VIDEO_OVERLAY'] = '1'
        else:
            env.pop('ANTHIAS_VIDEO_OVERLAY', None)
    else:
        env.pop('ANTHIAS_VIDEO_RASTER', None)
        env.pop('ANTHIAS_VIDEO_OVERLAY', None)

    if _is_wayland_board():
        return env
    qpa = env.get('QT_QPA_PLATFORM', 'linuxfb')
    if qpa.partition(':')[0] == 'eglfs':
        if rotation:
            # ``screen_rotation`` is defined CLOCKWISE — that's the
            # direction the linuxfb (paintEvent / injected CSS) and the
            # GStreamer ``videoflip`` paths turn. A raw
            # ``QT_QPA_EGLFS_ROTATION=N`` turns the QOpenGLCompositor the
            # OTHER way (anticlockwise), so screen_rotation=90 came out
            # 90° anticlockwise on eglfs boards while a Pi 2 turned it
            # clockwise — opposite orientation for the same setting.
            # Negate so every display stack agrees. eglfs only understands
            # 180, 90 and -90 — a literal 270 hits the "Invalid rotation"
            # default branch in QEglFSScreen::geometry() (the compositor
            # still rotates but the geometry never swaps to portrait, so
            # the window lays out landscape and renders stretched, issue
            # #2970) — so 90° CW is spelled -90 and 270° CW is spelled 90.
            env['QT_QPA_EGLFS_ROTATION'] = str(
                {90: -90, 180: 180, 270: 90}[rotation]
            )
        else:
            # Drop a stale value so dialling back to 0 actually
            # un-rotates on the respawned process.
            env.pop('QT_QPA_EGLFS_ROTATION', None)
        return env
    env['QT_QPA_PLATFORM'] = _set_qpa_rotation(qpa, rotation)
    return env


def _wlr_transform_value(rotation_deg: int) -> str:
    # wlr-randr transforms turn the output ANTICLOCKWISE, the opposite of
    # screen_rotation's clockwise convention (linuxfb + videoflip). Map a
    # 90° clockwise turn to wlr transform '270' and 270° CW to '90' so
    # wayland boards rotate the same way as every other display stack.
    return {0: 'normal', 90: '270', 180: '180', 270: '90'}.get(
        rotation_deg, 'normal'
    )


def _wlr_output_names(include_disabled: bool = False) -> list[str]:
    """List connector names known to the wlroots compositor.

    By default only *enabled* outputs are returned. Pass
    ``include_disabled=True`` to list every connector regardless of its
    ``Enabled:`` state — the display-power path needs disabled outputs
    too so it can turn a blanked screen back on.

    ``wlr-randr`` with no args prints one block per output. Each block
    looks like::

        HDMI-A-1 "Foo Display"
          Enabled: yes
          Modes:
            ...
        HDMI-A-2 "Bar"
          Enabled: no
          ...

    The connector name is the first non-whitespace token on the
    block's first line; whether the output is currently active is
    indicated by an indented ``Enabled: yes|no`` line within the
    block. We skip ``Enabled: no`` outputs because ``wlr-randr
    --output X --transform ...`` on a disabled connector fails with a
    warning that adds noise to the journal without changing behaviour
    (Copilot review of #2882). Empty list means nothing connected and
    enabled (or cage isn't running yet) — callers treat that as "no
    rotation to apply" rather than an error.
    """
    try:
        result = subprocess.run(
            ['wlr-randr'],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (FileNotFoundError, subprocess.SubprocessError) as exc:
        logger.debug('wlr-randr unavailable: %s', exc)
        return []
    if result.returncode != 0:
        logger.debug('wlr-randr exit %d: %s', result.returncode, result.stderr)
        return []
    names: list[str] = []
    current: str | None = None
    current_enabled: bool | None = None
    for line in result.stdout.splitlines():
        if not line:
            continue
        if not line[0].isspace():
            # New output block. Commit the previous one (if it was
            # enabled — None means we never saw an explicit Enabled:
            # line, which on modern wlr-randr versions means the
            # output is implicitly enabled, so include it as a
            # conservative default).
            if current is not None and (
                include_disabled or current_enabled is not False
            ):
                names.append(current)
            current = line.split()[0]
            current_enabled = None
        else:
            stripped = line.strip()
            if stripped.startswith('Enabled:'):
                _, _, value = stripped.partition(':')
                current_enabled = value.strip().lower() == 'yes'
    if current is not None and (
        include_disabled or current_enabled is not False
    ):
        names.append(current)
    return names


def _apply_wlr_transform(rotation_deg: int) -> bool:
    """Push the requested transform to every wlroots output.

    Returns:
        * True on non-Wayland boards (no-op — the linuxfb path handles
          rotation through QT_QPA_PLATFORM instead, so the caller is
          safe to latch ``_last_applied_rotation``).
        * True on Wayland when at least one output was successfully
          rotated (a partial success — e.g. one output rotated, one
          rejected — still counts so we don't loop forever on a
          malfunctioning secondary connector).
        * False on Wayland when no outputs were listed (cage / the
          wayland socket not ready yet) or every wlr-randr invocation
          failed. Callers must NOT latch ``_last_applied_rotation``
          in that case so the next ``reload`` retries.
    """
    if not _is_wayland_board():
        return True
    transform = _wlr_transform_value(rotation_deg)
    names = _wlr_output_names()
    if not names:
        return False
    any_success = False
    for name in names:
        try:
            result = subprocess.run(
                ['wlr-randr', '--output', name, '--transform', transform],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (FileNotFoundError, subprocess.SubprocessError) as exc:
            logger.warning(
                'wlr-randr --transform failed for %s: %s', name, exc
            )
            continue
        # Don't blanket-log "Applied" on every invocation: cage may not
        # be ready yet at viewer startup, an EDID-renamed output can
        # vanish between list and apply, or wlroots can reject the
        # transform for an output that doesn't support it. Treat
        # returncode==0 as success and surface stderr on failure so a
        # silently-broken rotation is debuggable from journald.
        if result.returncode == 0:
            logger.info(
                'Applied wlroots transform %s to output %s', transform, name
            )
            any_success = True
        else:
            logger.warning(
                'wlr-randr --transform %s on %s exited %d: %s',
                transform,
                name,
                result.returncode,
                (result.stderr or '').strip(),
            )
    return any_success


def _apply_wlr_power(on: bool) -> bool:
    """Turn every wlroots output on or off via ``wlr-randr``.

    This is the Wayland half of display blanking: the compositor owns
    the connector, so ``wlr-randr --output X --off`` puts the monitor
    into DPMS power-off (no signal). No-op / False on non-Wayland boards
    — eglfs/linuxfb can't be powered off externally (the Qt app holds
    the DRM master), so the blank path paints a black screen there
    instead. Toggling an already-on/off output is harmless, so we target
    every connector including disabled ones (needed to turn a blanked
    screen back on).
    """
    if not _is_wayland_board():
        return False
    names = _wlr_output_names(include_disabled=True)
    if not names:
        return False
    flag = '--on' if on else '--off'
    any_success = False
    for name in names:
        try:
            result = subprocess.run(
                ['wlr-randr', '--output', name, flag],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (FileNotFoundError, subprocess.SubprocessError) as exc:
            logger.warning('wlr-randr %s failed for %s: %s', flag, name, exc)
            continue
        if result.returncode == 0:
            logger.info('Set output %s %s', name, flag)
            any_success = True
        else:
            logger.warning(
                'wlr-randr %s on %s exited %d: %s',
                flag,
                name,
                result.returncode,
                (result.stderr or '').strip(),
            )
    return any_success


def send_current_asset_id_to_server(correlation_id: str | None) -> None:
    if not correlation_id:
        logger.warning(
            'current_asset_id command received without a correlation ID; '
            'dropping reply.'
        )
        return

    # `subscriber.start()` runs before `scheduler = Scheduler()` in
    # main(), so a `current_asset_id` command arriving during the
    # `wait_for_server` window would `AttributeError` on
    # `scheduler.current_asset_id`. Reply with `None` instead — the v1
    # endpoint already treats a falsy id as "no current asset" and
    # returns `[]`, which is the correct answer pre-scheduler-init.
    if scheduler is None:
        logger.info(
            'current_asset_id requested before scheduler was ready; '
            'replying with no current asset.'
        )
        reply_sender.send(correlation_id, {'current_asset_id': None})
        return

    reply_sender.send(
        correlation_id, {'current_asset_id': scheduler.current_asset_id}
    )


#: Set by ``main()`` before the command subscriber starts and cleared
#: once ``_select_display_backend()`` has finished. In between, the
#: active backend is still the CEC default, so display commands are
#: refused (``_DISPLAY_CONTROL_STARTING``) rather than run through what
#: may be the wrong backend.
_display_backend_selecting = Event()

_DISPLAY_CONTROL_STARTING = str(display_errors.Cause.STARTING)

#: One backend selection at a time: at startup, after a settings change
#: and for a connection test.
_display_selection_lock = Lock()
#: Selections running or waiting; the backend is settled at zero.
#: Guarded by ``_display_pending_lock``.
_display_selections_pending = 0
_display_pending_lock = Lock()
#: ``display_config.current()`` as the last selection read it, or
#: ``None`` before the first.
_display_config_applied: tuple[str, ...] | None = None


def _begin_display_selection() -> None:
    """Refuse display commands until ``_end_display_selection()``."""
    global _display_selections_pending
    with _display_pending_lock:
        _display_selections_pending += 1
        _display_backend_selecting.set()


def _end_display_selection() -> None:
    global _display_selections_pending
    with _display_pending_lock:
        _display_selections_pending = max(0, _display_selections_pending - 1)
        if not _display_selections_pending:
            _display_backend_selecting.clear()


def _reselect_display_backend(
    then: Callable[[], None] | None = None,
) -> bool:
    """Pick the display backend again on a thread of its own, as
    probing a silent display takes seconds the command subscriber
    can't spare. ``then`` runs after it, before another selection can
    start. Returns whether the thread started."""

    def run() -> None:
        try:
            with _display_selection_lock:
                try:
                    _select_display_backend_once()
                finally:
                    _end_display_selection()
                if then is not None:
                    then()
        except Exception:
            logger.exception('Could not apply the display settings')

    _begin_display_selection()
    try:
        Thread(target=run, name='display-selection', daemon=True).start()
    except RuntimeError:
        _end_display_selection()
        logger.exception('Could not start the display selection')
        return False
    return True


def _maybe_reselect_display_backend() -> None:
    """Apply the display control settings if they changed, so saving
    them needs no viewer restart. Before the first selection there is
    nothing to redo: it reads the current settings itself."""
    if _display_config_applied in (None, display_config.current(settings)):
        return
    logger.info('Display control settings changed; selecting again')
    _reselect_display_backend()


def _display_test_result() -> dict[str, Any]:
    """What the connection test shows: the backend in use, the power
    state it reads and why anything failed."""
    backend = display_backend.active()
    result: dict[str, Any] = {
        'mode': display_config.mode_of(settings),
        'backend': backend.name,
        'unanswered': display_backend.unanswered(),
    }
    try:
        status = backend.power_status()
    except backend.errors() as exc:
        logger.warning(
            '%s connection test failed: %s',
            backend.name,
            display_errors.redact(exc),
        )
        display_telemetry.report(exc, operation='test', backend=backend.name)
        result.update(display_errors.failure(backend.name, exc))
    else:
        result.update(_power_reading(backend, status))
    return result


def _power_reading(
    backend: display_backend.DisplayBackend, status: cec.PowerStatus
) -> dict[str, Any]:
    reading: dict[str, Any] = {'status': str(status)}
    if status is cec.PowerStatus.NO_PEER:
        reading.update(backend.no_answer())
    return reading


def _start_display_test(correlation_id: str | None) -> None:
    """Answer ``display_test``: pick the backend again with the settings
    on disk, then ask the display for its power state."""
    if not correlation_id:
        logger.warning(
            'display_test received without a correlation ID; dropping reply.'
        )
        return
    load_settings()

    def reply() -> None:
        try:
            payload = _display_test_result()
        except Exception:
            logger.exception('Display connection test failed')
            payload = {'error': str(display_errors.Cause.UNKNOWN)}
        reply_sender.send(correlation_id, payload)

    if not _reselect_display_backend(then=reply):
        reply_sender.send(
            correlation_id, {'error': str(display_errors.Cause.UNKNOWN)}
        )


def _reply_cec_status(correlation_id: str | None) -> None:
    """Answer a ``display_power_status`` request.

    The viewer owns display control because it is the only container
    that can reach ``/dev/cec*`` and the Compute Module's UART on every
    board and every deployment — see ``anthias_server.lib.cec_client``
    for why the server cannot. Whichever backend is active answers
    (``anthias_server.lib.display_backend``).
    """
    if not correlation_id:
        logger.warning(
            'display_power_status received without a correlation ID; '
            'dropping reply.'
        )
        return
    if _display_backend_selecting.is_set():
        reply_sender.send(
            correlation_id,
            {
                'status': str(cec.PowerStatus.ERROR),
                'error': _DISPLAY_CONTROL_STARTING,
            },
        )
        return
    backend = display_backend.active()
    # The subscriber starts diagnostics and handles status polls in order.
    # Defer here, before a poll can cancel the snapshot or block the
    # subscriber waiting for the wire. Power commands still go straight
    # through and can interrupt the snapshot.
    if backend.name == 'nec' and _display_diagnostics_lock.locked():
        reply_sender.send(
            correlation_id,
            {'status': str(cec.PowerStatus.UNKNOWN), 'deferred': True},
        )
        return
    try:
        status = backend.power_status()
    except backend.errors() as exc:
        logger.warning(
            '%s power query failed: %s',
            backend.name,
            display_errors.redact(exc),
        )
        display_telemetry.report(
            exc, operation='power_status', backend=backend.name
        )
        payload = {
            'status': str(cec.PowerStatus.ERROR),
            **display_errors.failure(backend.name, exc),
        }
    else:
        payload = _power_reading(backend, status)
    reply_sender.send(correlation_id, payload)


def _reply_cec_set_power(correlation_id: str | None, on: bool) -> None:
    """Answer a ``display_on`` / ``display_off`` request.

    ``busy`` tells the caller nothing was transmitted, so a scheduler
    retries rather than latching a command that never went out.
    """
    if not correlation_id:
        logger.warning(
            'display power command received without a correlation ID; '
            'dropping reply.'
        )
        return
    if _display_backend_selecting.is_set():
        # Nothing was sent: ``busy`` makes the scheduler retry.
        reply_sender.send(
            correlation_id, {'busy': True, 'acknowledged': 0, 'attempted': 0}
        )
        return
    backend = display_backend.active()
    payload: dict[str, Any]
    try:
        acknowledged, attempted = backend.set_power(on)
        payload = {'acknowledged': acknowledged, 'attempted': attempted}
        if attempted:
            display_telemetry.record_power(acknowledged > 0)
    except backend.busy_errors() as exc:
        display_telemetry.report(
            exc, operation='set_power', backend=backend.name
        )
        payload = {'busy': True, 'acknowledged': 0, 'attempted': 0}
    except backend.errors() as exc:
        logger.warning(
            '%s power command failed: %s',
            backend.name,
            display_errors.redact(exc),
        )
        display_telemetry.report(
            exc, operation='set_power', backend=backend.name
        )
        display_telemetry.record_power(False)
        payload = {
            'acknowledged': 0,
            'attempted': 0,
            **display_errors.failure(backend.name, exc),
        }
    reply_sender.send(correlation_id, payload)


def _reply_display_command(
    correlation_id: str | None,
    operation: str,
    run: Callable[[display_backend.DisplayBackend], tuple[int, int]],
) -> None:
    """Answer a display command that is not power: a remote key
    (``display_key_<key>``) or ``display_input``.

    Same reply shape as ``display_on``/``display_off``. ``unsupported``
    marks a backend that cannot do it, so the server can say so rather
    than report a fault.
    """
    if not correlation_id:
        logger.warning(
            'display %s command received without a correlation ID; '
            'dropping reply.',
            operation,
        )
        return
    if _display_backend_selecting.is_set():
        reply_sender.send(
            correlation_id, {'busy': True, 'acknowledged': 0, 'attempted': 0}
        )
        return
    backend = display_backend.active()
    payload: dict[str, Any]
    try:
        acknowledged, attempted = run(backend)
        payload = {'acknowledged': acknowledged, 'attempted': attempted}
    except display_backend.UnsupportedOperationError as exc:
        payload = {
            'acknowledged': 0,
            'attempted': 0,
            'error': str(exc),
            'unsupported': True,
        }
    except backend.busy_errors() as exc:
        display_telemetry.report(
            exc, operation=operation, backend=backend.name
        )
        payload = {'busy': True, 'acknowledged': 0, 'attempted': 0}
    except backend.errors() as exc:
        logger.warning(
            '%s %s failed: %s',
            backend.name,
            operation,
            display_errors.redact(exc),
        )
        display_telemetry.report(
            exc, operation=operation, backend=backend.name
        )
        payload = {
            'acknowledged': 0,
            'attempted': 0,
            **display_errors.failure(backend.name, exc),
        }
    reply_sender.send(correlation_id, payload)


def _reply_display_key(correlation_id: str | None, key: cec.RemoteKey) -> None:
    """Answer a ``display_key_<key>`` request (volume or channel)."""
    _reply_display_command(
        correlation_id, 'press_key', lambda backend: backend.press_key(key)
    )


def _reply_display_input(correlation_id: str | None) -> None:
    """Answer ``display_input``: switch the display to Anthias."""
    _reply_display_command(
        correlation_id,
        'switch_input',
        lambda backend: backend.switch_input(),
    )


def _reply_display_diagnostics(correlation_id: str | None) -> None:
    """Answer a ``display_diagnostics`` request with the active
    backend's health report (``display_backend.DisplayBackend``)."""
    if not correlation_id:
        logger.warning(
            'display_diagnostics received without a correlation ID; '
            'dropping reply.'
        )
        return
    backend = display_backend.active()
    if _display_backend_selecting.is_set():
        reply_sender.send(
            correlation_id,
            {'backend': backend.name, 'error': _DISPLAY_CONTROL_STARTING},
        )
        return
    payload: dict[str, Any] = {'backend': backend.name}
    try:
        data = backend.diagnostics()
    except backend.preempted_errors() as exc:
        logger.info('%s diagnostics yielded to a power request', backend.name)
        display_telemetry.report(
            exc, operation='diagnostics', backend=backend.name
        )
        display_telemetry.record_snapshot(display_stats.SNAP_PREEMPTED)
        payload['preempted'] = True
    except backend.errors() as exc:
        logger.warning(
            '%s diagnostics failed: %s',
            backend.name,
            display_errors.redact(exc),
        )
        display_telemetry.report(
            exc, operation='diagnostics', backend=backend.name
        )
        display_telemetry.record_snapshot(display_stats.SNAP_FAILED)
        payload.update(display_errors.failure(backend.name, exc))
    else:
        payload['data'] = data
        display_telemetry.record_snapshot(
            display_stats.SNAP_DEADLINE
            if 'incomplete' in data
            else display_stats.SNAP_OK,
            data,
        )
    reply_sender.send(correlation_id, payload)


_display_diagnostics_lock = Lock()


def _start_display_diagnostics(correlation_id: str | None) -> None:
    """Keep display polling off the command subscriber and allow one snapshot."""
    if not correlation_id:
        return
    if not _display_diagnostics_lock.acquire(blocking=False):
        reply_sender.send(
            correlation_id,
            {
                'backend': display_backend.active().name,
                'error': str(display_errors.Cause.BUSY),
            },
        )
        return

    def collect() -> None:
        try:
            _reply_display_diagnostics(correlation_id)
        except Exception:
            logger.exception('Could not collect or send display diagnostics')
        finally:
            _display_diagnostics_lock.release()

    try:
        Thread(target=collect, name='display-diagnostics', daemon=True).start()
    except RuntimeError:
        _display_diagnostics_lock.release()
        logger.exception('Could not start display diagnostics worker')
        reply_sender.send(
            correlation_id,
            {
                'backend': display_backend.active().name,
                'error': str(display_errors.Cause.UNKNOWN),
            },
        )


def blank_display() -> None:
    """Handle the ``blank`` command: darken the screen and pause playback.

    Wayland boards DPMS-off via wlr-randr (true monitor power-off).
    eglfs/linuxfb boards can't be powered off externally — the Qt app
    owns the DRM master — so the asset loop paints BLACK_SCREEN there
    instead (see start_loop). The wlr-randr call is an out-of-process
    IPC that's safe from this subscriber thread; the webview repaint is
    deferred to the main loop thread via the ``display_blanked`` flag.
    """
    global display_blanked, loop_is_stopped
    display_blanked = True
    loop_is_stopped = True
    if _is_wayland_board():
        _apply_wlr_power(False)
    # Wake the main thread out of any in-progress asset sleep so it
    # reaches the blanked branch (and the black repaint) promptly.
    get_skip_event().set()


def unblank_display() -> None:
    """Handle the ``unblank`` command: power the display back on and resume."""
    global display_blanked, loop_is_stopped, _mirror_applied
    if _is_wayland_board():
        _apply_wlr_power(True)
        # --on restores preferred modes, which may differ from the common
        # mode selected for mirroring. Reapply on the main thread.
        _mirror_applied = False
    display_blanked = False
    loop_is_stopped = False
    get_skip_event().set()


def stop_playback() -> None:
    """Handle the ``stop`` command: pause the asset loop on the current
    frame. Sets the module-level ``loop_is_stopped`` that ``start_loop``
    actually reads — the previous ``setattr(__main__, ...)`` wrote to a
    different namespace under ``python -m anthias_viewer`` and never took
    effect (surfaced by the blank/unblank work; Copilot)."""
    global loop_is_stopped
    loop_is_stopped = stop_loop(scheduler)


def play_playback() -> None:
    """Handle the ``play`` command: resume the asset loop. If the display
    is currently blanked, ``play`` implies ``unblank`` (power the
    connector back on and clear the black paint) so we never end up
    stopped-but-looking-live or repaint black on a later ``stop``."""
    global loop_is_stopped
    if display_blanked:
        unblank_display()
        return
    loop_is_stopped = play_loop()


def _skip_previous() -> None:
    """Handle the ``previous`` command.

    Like ``current_asset_id``, this can arrive in the window where the
    subscriber is already running but ``main()`` has not built the
    Scheduler yet (``wait_for_server`` / ``wait_for_db_schema``). There
    is no rotation to step back through then, so the command is dropped
    instead of raising on ``None.reverse``.
    """
    if scheduler is None:
        logger.info('previous requested before scheduler was ready; ignored.')
        return
    skip_asset(scheduler, back=True)


def _navigate_to_requested_asset(asset_id: str | None) -> None:
    """Handle the ``asset`` command (play this asset next).

    Dropped, with a log line, before the Scheduler exists: see
    ``_skip_previous``. Raising there killed the subscriber's handler
    with an AttributeError on ``None.extra_asset`` (ANTHIAS-24). An
    ``asset`` command with no asset id names nothing to play, so it is
    dropped too.
    """
    if not asset_id:
        logger.info('asset requested without an asset id; ignored.')
        return
    if scheduler is None:
        logger.info(
            'asset %s requested before scheduler was ready; ignored.',
            asset_id,
        )
        return
    navigate_to_asset(scheduler, asset_id)


commands: dict[str, Callable[[str | None], Any]] = {
    'next': lambda _: skip_asset(scheduler),
    'previous': lambda _: _skip_previous(),
    'asset': _navigate_to_requested_asset,
    'reload': lambda _: _handle_reload(),
    'stop': lambda _: stop_playback(),
    'play': lambda _: play_playback(),
    'blank': lambda _: blank_display(),
    'unblank': lambda _: unblank_display(),
    'unknown': lambda _: command_not_found(),
    'current_asset_id': lambda corr: send_current_asset_id_to_server(corr),
    # Display control (HDMI-CEC or Sharp/NEC, see
    # anthias_server.lib.display_backend). Handled here rather than in
    # anthias-server because the viewer is the only container with
    # access to /dev/cec* and the UART on every board and every
    # deployment (privileged: true in all three compose templates,
    # balena included).
    'display_power_status': lambda corr: _reply_cec_status(corr),
    'display_on': lambda corr: _reply_cec_set_power(corr, True),
    'display_off': lambda corr: _reply_cec_set_power(corr, False),
    'display_input': _reply_display_input,
    **{
        f'display_key_{key}': partial(_reply_display_key, key=key)
        for key in cec.RemoteKey
    },
    'display_diagnostics': _start_display_diagnostics,
    'display_test': _start_display_test,
}


BROWSER_STARTUP_TIMEOUT_SECONDS = 30
BROWSER_HANDSHAKE_LINE = 'Anthias service start'

# AnthiasViewer can abort during Qt/WebEngine initialization and die
# before the D-Bus handshake. The worst offender is the 32-bit (armv7)
# Qt5 build on Raspberry Pi 2/3: Chromium's init intermittently corrupts
# the heap (`malloc(): unaligned tcache chunk detected`), crashing the
# process. The fault is heap-layout-dependent and every spawn is a fresh
# OS process, so a later launch clears it ~10-25% of the time — we retry
# the spawn so a flaky board self-heals within a few attempts instead of
# the exception escaping main() into a tight container restart loop
# (which floods journald and makes no faster progress).
#
# Two budgets, because load_browser() runs in two very different places:
#   * AT STARTUP (setup): nothing is on screen yet, so spend a generous
#     budget bringing the webview up.
#   * MID-PLAYBACK (view_image / view_webpage respawn): this runs on the
#     single asset_loop thread, so a long retry here would FREEZE the
#     whole viewer — no rotations, no skips, no standby, and watchdog()
#     starved (risking a hardware-watchdog reboot). Keep it short and let
#     a persistent failure raise: the container restart then re-rolls
#     from a clean process. Documented in docs/board-enablement.md.
BROWSER_SPAWN_MAX_ATTEMPTS = 30
BROWSER_SPAWN_BACKOFF_CAP_SECONDS = 15
BROWSER_SPAWN_INLINE_MAX_ATTEMPTS = 3
BROWSER_SPAWN_INLINE_BACKOFF_CAP_SECONDS = 2
BROWSER_SPAWN_INLINE_TIMEOUT_SECONDS = 10
# A cold Qt6 WebEngine start on a ~1 GB board (Pi 3 B+ on the 64-bit
# image above all) regularly takes longer than 10s, especially while
# the page cache is being refilled after the previous process died.
# Sentry ANTHIAS-6R caught webviews printing the handshake *after* the
# 10s inline deadline — the viewer killed a process that was about to
# succeed and then failed the same way twice more. Those boards get
# a longer per-attempt budget; the attempt count stays at three, so a
# webview that really is wedged still raises in bounded time.
BROWSER_SPAWN_INLINE_LOW_RAM_TIMEOUT_SECONDS = 25

# Poll cadence while waiting for a just-spawned process to handshake or
# die. Sub-second so an init crash (which is what we're retrying past) is
# noticed promptly rather than after a full second spent sleeping on an
# already-dead process.
BROWSER_POLL_INTERVAL_SECONDS = 0.25
# Grace period to let a SIGTERM'd webview exit before we SIGKILL it.
BROWSER_TERMINATE_GRACE_SECONDS = 3
# Cap on the Wayland readiness probe's connect(). A unix-domain connect
# to a live listener returns immediately, so this only bounds the
# pathological case (a compositor wedged with a full accept backlog)
# and keeps the probe well inside one BROWSER_POLL_INTERVAL_SECONDS
# tick of the spawn budget it shares.
WAYLAND_SOCKET_PROBE_TIMEOUT_SECONDS = 0.2
# Bounds on the post-mortem drain of a dead webview's output. sh feeds
# the ``_out`` sink from its own reader thread, so the tail of a crash
# can still be in flight at the moment ``is_alive()`` flips — see
# ``_drain_webview_output``.
WEBVIEW_OUTPUT_DRAIN_TIMEOUT_SECONDS = 1.0
WEBVIEW_OUTPUT_DRAIN_POLL_SECONDS = 0.05

# How much of a hung webview's output the handshake-timeout error
# quotes. Sentry cuts long messages off at the end, which is exactly
# where the useful lines are, so stay well under its limit.
WEBVIEW_TIMEOUT_TAIL_CHARS = 2000

# The well-known bus name AnthiasViewer registers on the session bus.
# Must stay in lockstep with registerService("anthias.viewer") in
# src/anthias_webview/src/main.cpp.
WEBVIEW_DBUS_NAME = 'anthias.viewer'
# Bound on clearing a stale owner of that name before a spawn. Covers
# both signals, and is itself clamped by the attempt's own deadline, so
# the inline (asset_loop) respawn budget still holds.
WEBVIEW_NAME_RECLAIM_TIMEOUT_SECONDS = 5.0


class WebviewLaunchError(RuntimeError):
    """A single AnthiasViewer launch exited or never handshook.

    Subclasses ``RuntimeError`` so existing callers (and tests) that
    catch ``RuntimeError`` keep working after the retry wrapper landed.
    """


class WebviewNoDisplayError(WebviewLaunchError):
    """AnthiasViewer cannot start because no display is attached.

    Not a fault in the viewer: the screen is unplugged or switched off.
    ``__main__`` exits on it without reporting an error, and the
    container restart hands over to ``start_viewer.sh``, which waits
    quietly for a display (``wait_for_eglfs_display``).
    """


class WebviewBinaryMissingError(WebviewLaunchError):
    """AnthiasViewer is not on PATH.

    A permanent failure (bad image build / packaging regression), so the
    retry loop must NOT burn its backoff budget on it — surface it at
    once instead of hiding it behind minutes of silence.
    """


def _wait_for_webview_exit(proc: Any) -> bool:
    """Poll ``proc`` for up to ``BROWSER_TERMINATE_GRACE_SECONDS``.

    True as soon as it is gone, False if it outlived the grace window.

    The status check is at the top of the loop and the deadline test is
    below it, so the process is always polled once more after the final
    sleep. Checking the clock first instead would misreport a process
    that exited during that last interval as still alive, which costs a
    needless SIGKILL in ``_terminate_webview`` and logs a warning about
    a process that is already gone.
    """
    deadline = monotonic() + BROWSER_TERMINATE_GRACE_SECONDS
    while True:
        if not proc.is_alive():
            return True
        if monotonic() >= deadline:
            return False
        sleep(BROWSER_POLL_INTERVAL_SECONDS)


def _terminate_webview(proc: Any) -> bool:
    """Best-effort: stop an AnthiasViewer process and confirm it's gone.

    SIGTERM, wait up to ``BROWSER_TERMINATE_GRACE_SECONDS``, then SIGKILL
    and wait again. Reaping before a retry matters so the old process has
    released the framebuffer and the ``anthias.viewer`` D-Bus name before
    the next one starts — otherwise the retry contends with a zombie and
    times out too. Never raises; returns whether the process is
    confirmed gone.

    Both waits are load-bearing, and neither used to be complete:

    * A raising ``terminate()`` used to return here, skipping SIGKILL
      entirely. ``sh`` signals with a bare ``os.kill``, so the raise
      splits in two. ``ProcessLookupError`` means the PID is already
      gone and reaped — success, reported as such, and deliberately not
      escalated: re-signalling a PID we no longer own risks SIGKILLing
      whatever the kernel has since reused it for. Any other failure
      means the SIGTERM may never have landed, so the process could
      still be alive and still own ``anthias.viewer``; those fall
      through to SIGKILL rather than returning.
    * SIGKILL used to be fire-and-forget. The signal is immediate for
      the kernel, but the name is not released until the process is torn
      down and sh's background thread reaps it, so confirm rather than
      assume — the next spawn starts the moment we return.
    """
    try:
        proc.terminate()
    except ProcessLookupError:
        # The PID is already gone and reaped, which is the outcome this
        # function exists to produce. Escalating would re-signal a
        # numeric PID we no longer own — harmless today, but the kernel
        # is free to reuse it, and SIGKILL to an unrelated process is
        # not a risk worth running for a process already confirmed dead.
        logger.debug('AnthiasViewer was already gone', exc_info=True)
        return True
    except Exception:
        # Any *other* failure means the SIGTERM may never have landed,
        # so the process could still be alive and still own the name.
        logger.debug('Could not SIGTERM AnthiasViewer', exc_info=True)
    else:
        if _wait_for_webview_exit(proc):
            return True
    # Check before escalating. The SIGTERM may have raised for a reason
    # that still left the process dying, or it may have landed and been
    # missed; either way sh signals the saved numeric pid, so SIGKILLing
    # a child that has already been reaped aims at a number the kernel
    # may have handed to someone else.
    if not proc.is_alive():
        return True
    try:
        proc.kill()
    except ProcessLookupError:
        logger.debug('AnthiasViewer was already gone', exc_info=True)
        return True
    except Exception:
        logger.debug('Could not SIGKILL AnthiasViewer', exc_info=True)
    if _wait_for_webview_exit(proc):
        return True
    # "attempting" because kill() may itself have raised just above: the
    # process outlasting a signal and the signal never landing are
    # different faults with different fixes, and this line is what an
    # operator reads first.
    logger.warning(
        'AnthiasViewer is still alive %gs after attempting SIGKILL; the '
        'next spawn may collide with it over the %s D-Bus name.',
        BROWSER_TERMINATE_GRACE_SECONDS,
        WEBVIEW_DBUS_NAME,
    )
    return False


def _webview_name_owner_pid() -> int | None:
    """PID owning ``anthias.viewer`` on our session bus, or ``None``.

    The viewer's bus is private — ``start_viewer.sh`` launches the whole
    Python process under ``dbus-run-session`` — so the only thing that
    can ever own this name is an AnthiasViewer *we* spawned.

    ``None`` on any failure, including a bus we cannot reach. That keeps
    this strictly an optimisation: a viewer that cannot introspect the
    bus spawns exactly as it did before.
    """
    try:
        dbus = pydbus.SessionBus().get('.DBus')
        if not dbus.NameHasOwner(WEBVIEW_DBUS_NAME):
            return None
        return int(
            dbus.GetConnectionUnixProcessID(
                dbus.GetNameOwner(WEBVIEW_DBUS_NAME)
            )
        )
    except Exception:
        logger.debug(
            'Could not read the %s D-Bus name owner',
            WEBVIEW_DBUS_NAME,
            exc_info=True,
        )
        return None


@contextmanager
def _signal_target(pid: int) -> Iterator[Callable[[int], None]]:
    """Yield a callable that signals ``pid``, pinned against PID reuse.

    The SIGKILL here can follow the SIGTERM by seconds, and a bare
    number is not a stable handle across that gap: once the kernel has
    reaped the original process it is free to hand the same number to
    something else, and this container's other Python processes are
    exactly what the second signal would then land on. A pidfd refers to
    the process itself, so a signal sent through it either reaches the
    process we meant or fails — it can never hit a stranger.

    The numeric fallback is reserved for kernels that genuinely have no
    pidfd (before 5.3), where it is exactly the previous behaviour. A
    failure to open the fd is emphatically *not* a reason to reach for
    it: ``ProcessLookupError`` means this pid is already gone, and
    signalling a number nobody owns is the very race the fd exists to
    close. Nothing is sent in that case — the caller still polls for the
    bus name, which can lag the exit.
    """
    fd = None
    send_nothing = False
    try:
        fd = os.pidfd_open(pid)
    except AttributeError:
        # Python without the pidfd API at all.
        logger.debug('No pidfd API; using the numeric pid', exc_info=True)
    except ProcessLookupError:
        logger.debug('pid %d is already gone', pid, exc_info=True)
        send_nothing = True
    except OSError as exc:
        if exc.errno == ENOSYS:
            logger.debug('Kernel has no pidfd', exc_info=True)
        else:
            # EMFILE / ENFILE / ENOMEM and friends: the process is
            # probably alive, we simply could not pin it. Dropping to the
            # bare number here would reopen the reuse race for a reason
            # that has nothing to do with kernel support, so decline to
            # signal and let the reclaim fail — the caller retries.
            logger.debug('Could not pin pid %d', pid, exc_info=True)
            send_nothing = True
    try:
        if send_nothing:
            yield lambda _sig: None
        elif fd is None:
            yield lambda sig: os.kill(pid, sig)
        else:
            yield lambda sig: pidfd_send_signal(fd, sig)
    finally:
        if fd is not None:
            os.close(fd)


def _reclaim_webview_dbus_name(deadline: float) -> bool:
    """Make sure nothing owns ``anthias.viewer`` before we spawn.

    A leftover owner is not a transient the retry loop can outlast: Qt's
    ``registerService`` fails the moment the name is taken, main()
    returns 1, and *every* remaining attempt dies the same way about
    half a second in. On the startup budget that is 30 identical
    failures — ~6.5 min of black screen — against a condition one bus
    call detects. Measured on a Pi 5 (2026-10-02): the colliding spawn
    dies in 0.509s having printed nothing but Qt's locale/Vulkan
    boilerplate, which is the undiagnosable shape of Sentry ANTHIAS-D.

    Reclaiming is safe because ``load_browser`` has already dropped its
    handle (``browser = None``) by the time we get here, so an owner at
    this point is by definition an orphan nobody is tracking — from an
    earlier attempt in this same process that outlived its
    ``_terminate_webview``.

    Returns whether the name is free. Bounded by both
    ``WEBVIEW_NAME_RECLAIM_TIMEOUT_SECONDS`` and the attempt's own
    ``deadline``, so the inline respawn can't stall the asset_loop
    thread.
    """
    pid = _webview_name_owner_pid()
    if pid is None:
        return True
    logger.warning(
        'A previous AnthiasViewer (pid %d) still owns the %s D-Bus name; '
        'reclaiming it so this spawn is not refused.',
        pid,
        WEBVIEW_DBUS_NAME,
    )
    budget = min(deadline, monotonic() + WEBVIEW_NAME_RECLAIM_TIMEOUT_SECONDS)
    signals = (
        (SIGTERM, min(budget, monotonic() + BROWSER_TERMINATE_GRACE_SECONDS)),
        (SIGKILL, budget),
    )
    with _signal_target(pid) as send_signal:
        # The pid was read before the fd existed, so the owner could have
        # exited in between and the kernel handed its number to someone
        # else — in which case the fd now pins a stranger and the SIGTERM
        # below would kill them. Confirm the name still resolves to the
        # same pid before signalling anything; from here the open fd
        # keeps that number from being recycled underneath us.
        owner = _webview_name_owner_pid()
        if owner != pid:
            return owner is None
        for sig, until in signals:
            try:
                send_signal(sig)
            except OSError:
                # Already gone — but the bus may not have processed the
                # disconnect yet, so still wait for the name itself.
                logger.debug('Could not signal pid %d', pid, exc_info=True)
            # Owner check first, deadline second, so each phase polls the
            # bus once more after its final sleep: an owner that let go
            # during that last interval would otherwise be escalated from
            # SIGTERM to SIGKILL for nothing, and a name freed in the
            # SIGKILL phase's last interval would be reported as still
            # taken. The check below is also what the loop exits on, so
            # no trailing bus call is needed once both phases are spent.
            while True:
                if _webview_name_owner_pid() is None:
                    return True
                if monotonic() >= until:
                    break
                sleep(BROWSER_POLL_INTERVAL_SECONDS)
    return False


def _wayland_socket_path() -> str | None:
    """Path to cage's Wayland socket, or ``None`` if the env doesn't
    name one.

    cage exports both ``XDG_RUNTIME_DIR`` and ``WAYLAND_DISPLAY`` to
    the viewer before exec'ing it; the socket lives at their join.
    This env signal — not ``_is_wayland_board()`` — is what gates the
    wait: cage sets WAYLAND_DISPLAY and nothing else does, on x86,
    arm64 AND pi5 alike, whereas ``_is_wayland_board()`` is x86-only
    and would skip the wait on exactly the Pi 5 where ANTHIAS-19
    fired. ``WAYLAND_DISPLAY`` may itself be an absolute path (rare),
    used verbatim then. Returns ``None`` when either piece is missing
    — a non-cage (linuxfb/eglfs) board with no socket to wait for.
    """
    wayland_display = getenv('WAYLAND_DISPLAY')
    if not wayland_display:
        return None
    if os.path.isabs(wayland_display):
        return wayland_display
    runtime_dir = getenv('XDG_RUNTIME_DIR')
    if not runtime_dir:
        return None
    return os.path.join(runtime_dir, wayland_display)


def _wayland_socket_ready(socket_path: str) -> bool:
    """True when cage is actually *listening* on ``socket_path``.

    Existence is not readiness. When cage dies or is restarting it
    leaves its socket inode behind, and a spawn against that stale
    path dies instantly with ``Failed to create wl_display (Connection
    refused)`` — ``connect(2)`` finding nothing bound, as opposed to
    ``No such file or directory`` when the path is genuinely absent.
    An ``os.path.exists`` probe cannot tell the two apart, so the
    ANTHIAS-19 wait returned at once and the whole retry budget burned
    against a compositor that was seconds away from coming back
    (Sentry ANTHIAS-1W).

    Deliberately conservative — only ``ECONNREFUSED`` and the absent
    path count as "not ready". Any other error means we cannot tell (a
    permissions-restricted socket answering ``EACCES``, a path the
    kernel rejects outright), and blocking the spawn on a probe we do
    not understand would be worse than the race it guards: those report
    ready and let the launch proceed exactly as before.

    Note Linux answers ``ECONNREFUSED`` — not ``ENOTSOCK`` — for a
    regular file at ``socket_path``, so a non-socket there is waited
    out like a stale one. That is the right call for the real
    deployment (nothing but cage ever writes this path) and it is why
    the tests bind actual unix sockets rather than touching files.
    """
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.settimeout(WAYLAND_SOCKET_PROBE_TIMEOUT_SECONDS)
        probe.connect(socket_path)
    except (FileNotFoundError, ConnectionRefusedError):
        return False
    except OSError:
        return True
    finally:
        probe.close()
    return True


def _wait_for_wayland_socket(deadline: float) -> str | None:
    """Block until cage's Wayland socket accepts a connection, until
    ``deadline`` (a ``monotonic()`` timestamp).

    Returns ``None`` when the spawn can go ahead, or the socket path
    when it still refused connections at the deadline.

    No-op on non-cage boards (the env names no socket) and when the
    socket is already up — the common case, returns at once.
    ``deadline`` is the *shared* spawn-attempt budget, so this wait
    and the D-Bus handshake wait that follows together can't exceed
    ``startup_timeout``; a compositor that never returns makes the
    attempt fail rather than hanging the asset_loop thread.

    Readiness is a ``connect()``, not an ``os.path.exists`` — see
    ``_wayland_socket_ready`` for why a stale socket left by a dying
    cage otherwise sails straight through this gate.
    """
    socket_path = _wayland_socket_path()
    if socket_path is None or _wayland_socket_ready(socket_path):
        return None
    logger.warning(
        'Wayland socket %s not accepting connections yet; waiting '
        '(within the spawn budget) before launching the webview',
        socket_path,
    )
    while monotonic() < deadline:
        if _wayland_socket_ready(socket_path):
            return None
        sleep(BROWSER_POLL_INTERVAL_SECONDS)
    # One last look: the socket may have come up during the final sleep.
    if _wayland_socket_ready(socket_path):
        return None
    return socket_path


# Upper bound on the AnthiasViewer output we retain in memory. sh
# otherwise keeps the whole stdout+stderr stream for the life of the
# background process (issue #3138); we keep only the most recent slice —
# large enough that the startup handshake and any crash tail fall inside
# the window, small enough to never pressure a 1-2 GB board.
WEBVIEW_OUTPUT_BUFFER_CHARS = 64 * 1024


class _BoundedWebviewOutput:
    """``_out`` sink that retains only the tail of AnthiasViewer's output.

    Passed as ``_out`` to the background ``sh`` command so sh streams each
    chunk here instead of aggregating the entire merged stdout+stderr in
    the viewer process's RAM for the whole session. Without it, a chatty
    decoder — e.g. ffmpeg's AAC path spamming ``channel element 0.0
    duplicate`` on every audio frame for certain files — grows the
    viewer's RSS without bound until a low-memory board (the 2 GB Pi4 in
    issue #3138) swaps itself to a standstill and the screen sits blank
    for minutes between assets.

    We keep the last ``maxlen`` characters: the handshake line is emitted
    early (well inside the window) and a crash tail is the most recent
    output, so both survive while everything older is dropped.

    Retention is a deque of raw chunks, not a growing-then-sliced string:
    a chatty decoder can call ``__call__`` per audio frame for the life of
    the process, and ``buf += chunk`` + slice would re-copy ~``maxlen``
    characters on *every* such call once the window is full — steady CPU
    burn on a weak Pi, against the spirit of this fix. Appending a chunk
    and dropping whole oldest chunks is amortized O(1); the join to a
    single string happens only in ``text()``, which is read rarely (the
    startup handshake poll, where the buffer is still small, and
    ``WEBVIEW_DEBUG``). sh invokes ``__call__`` from its stdout reader
    thread, so access is lock-guarded.
    """

    def __init__(self, maxlen: int = WEBVIEW_OUTPUT_BUFFER_CHARS) -> None:
        self._maxlen = maxlen
        self._chunks: deque[str] = deque()
        self._size = 0
        self._lock = Lock()

    def __call__(self, chunk: str | bytes) -> None:
        # sh decodes to ``str`` for an ``_out`` callback under the default
        # encoding (verified with the shipped sh 2.3.0 on a Pi4), but
        # coerce defensively so an ``_encoding=None`` / raw-bytes
        # configuration can never turn ``str + bytes`` into a TypeError
        # that would silently break the handshake scan.
        if isinstance(chunk, bytes):
            chunk = chunk.decode('utf-8', errors='replace')
        # A single chunk larger than the window (a big unbuffered write
        # from the child) can't add more than the tail we'd keep anyway,
        # so slice it up front — bounds both the stored chunk and the
        # transient at ``maxlen``.
        if len(chunk) > self._maxlen:
            chunk = chunk[-self._maxlen :]
        with self._lock:
            self._chunks.append(chunk)
            self._size += len(chunk)
            # Drop whole oldest chunks while the remainder still covers
            # the window, so retained size stays within [maxlen,
            # maxlen + newest-dropped-chunk) < 2x maxlen — without ever
            # re-copying the kept data.
            while (
                self._chunks
                and self._size - len(self._chunks[0]) >= self._maxlen
            ):
                self._size -= len(self._chunks.popleft())

    def text(self) -> str:
        with self._lock:
            joined = ''.join(self._chunks)
        # Trim to the exact tail: the front chunk may push the join a
        # little over ``maxlen`` (see the drop condition above).
        return joined[-self._maxlen :]


def _drain_webview_output(output: _BoundedWebviewOutput) -> str:
    """Return the dead webview's output once sh has finished feeding it.

    ``candidate.is_alive()`` flips as soon as the child is reaped, but
    sh delivers that child's stdout on a *separate* reader thread. Read
    the sink at that instant and the last chunks — the ones carrying
    the actual fatal message — can still be in flight, so the
    ``WebviewLaunchError`` we raise (and ship to Sentry) would carry
    only the benign warnings Qt printed earlier.

    This keeps a crash tail that *exists* from being cut off. It is not
    on its own enough to explain Sentry ANTHIAS-D: those reports end on
    a complete line of locale/Vulkan chatter, and the race could not be
    reproduced on a Pi 5 (40 spawn-and-die trials against the shipped
    sh 2.4.0, none lost the tail). A webview killed by a signal prints
    no tail to drain at all, which is why the launch error also names
    the exit status — see ``_describe_webview_exit``.

    Poll until the sink stops growing, bounded by
    ``WEBVIEW_OUTPUT_DRAIN_TIMEOUT_SECONDS`` so a still-streaming
    orphan cannot stall the retry loop (or the asset_loop thread the
    inline respawn runs on). The common case — nothing left to flush —
    costs a single poll interval.
    """
    deadline = monotonic() + WEBVIEW_OUTPUT_DRAIN_TIMEOUT_SECONDS
    text = output.text()
    while monotonic() < deadline:
        sleep(WEBVIEW_OUTPUT_DRAIN_POLL_SECONDS)
        settled = output.text()
        if settled == text:
            return settled
        text = settled
    return text


def _describe_webview_exit(candidate: Any) -> str:
    """Name *how* the dead webview process ended, for the launch error.

    Draining the output (above) recovers a crash tail when there is one
    to recover. Often there is not: a webview killed by a signal — Qt or
    Chromium aborting on a GPU/driver fault is the common one — writes
    nothing on its way out, so the captured stdout simply stops after
    whatever benign warning happened to be last and names no cause at
    all. Every one of Sentry ANTHIAS-D's reports has that shape, ending
    mid-chatter on the locale/Vulkan warnings; reproducing a
    signal-killed child on a Pi 5 produces a byte-identical ending. The
    exit status is then the *only* surviving record of what happened,
    and sh has it all along — negative values carry the signal number.

    Read it off ``candidate.process``. Not ``candidate.exit_code``:
    that property re-raises the exit as ``SignalException_SIGSEGV``
    even under ``_bg_exc=False`` (verified against the shipped sh
    2.4.0), which would throw a brand-new exception out of the very
    path trying to report the failure. Everything here is defensive for
    the same reason — a launch failure must still be reportable even if
    sh changes shape underneath us.
    """
    process = getattr(candidate, 'process', None)
    code = getattr(process, 'exit_code', None)
    if not isinstance(code, int):
        return 'exit status unavailable'
    if code >= 0:
        return f'exit code {code}'
    try:
        return f'killed by {Signals(-code).name} ({code})'
    except ValueError:
        # A signal number this platform's enum doesn't know. The raw
        # number still identifies it; don't lose the whole diagnostic
        # to a lookup failure.
        return f'killed by signal {-code} ({code})'


# How much of a dead webview's output to quote in a log line. The full
# 64 KiB sink would not survive as a Sentry breadcrumb; the cause of an
# init death is in its last few lines.
WEBVIEW_DEATH_TAIL_CHARS = 2000


def _describe_dead_webview() -> str:
    """Exit status and output tail of the webview ``setup()`` lost.

    ``_spawn_webview_once`` names both when the webview dies *before*
    the handshake. A death *after* it — between the handshake and
    ``setup()``'s ``bus.get`` — surfaces only as a D-Bus
    ``ServiceUnknown`` / ``NoReply``, which says that the process went
    away but never why. On a board that dies there on every spawn (an
    x86 VM in Sentry ANTHIAS-3, ~1 spawn/s) those GErrors were the whole
    record, so whether it is a GL-context failure, a signal or a clean
    refusal could only be guessed at. Never raises: it runs on the path
    that is already reporting a failure.
    """
    try:
        candidate = browser
        if candidate is None:
            return 'no webview process recorded'
        if candidate.is_alive():
            status = 'process still running'
        else:
            status = _describe_webview_exit(candidate)
        output = _webview_output
        if output is None:
            return status
        tail = _drain_webview_output(output)[-WEBVIEW_DEATH_TAIL_CHARS:]
        return f'{status}; output tail: {tail.strip() or "<empty>"}'
    except Exception as exc:
        return f'webview state unavailable: {exc!r}'


def _spawn_webview_once(startup_timeout: float) -> Any:
    """Spawn AnthiasViewer once and block until it registers on D-Bus.

    Returns the live ``sh`` background command on success. Raises
    ``WebviewBinaryMissingError`` (permanent) if the binary is absent, or
    ``WebviewLaunchError`` (retry-worthy) if the ``anthias.viewer`` name
    cannot be reclaimed, or if the process exits before the handshake or
    fails to emit it within ``startup_timeout``. The matched string must
    stay in lockstep with ``qInfo() << "Anthias service start"`` in
    src/anthias_webview/src/main.cpp.

    ``startup_timeout`` is the total budget for the attempt: on a cage
    board one shared deadline covers the wait for the Wayland socket,
    the D-Bus name reclaim and the handshake, so they can't pile on top
    of ``startup_timeout``.
    """
    global _webview_output
    deadline = monotonic() + startup_timeout
    # On cage boards, don't race the Wayland socket — a spawn before
    # it exists dies instantly with "Failed to create wl_display" and
    # wastes a retry attempt (Sentry ANTHIAS-19). No-op elsewhere and
    # when the socket is already up (the common case).
    #
    # If cage is still not listening when the budget runs out, fail the
    # attempt here. The wait used up the whole budget, so a webview
    # spawned now would be killed before its first handshake poll and
    # reported as a webview that "printed no output" within the budget
    # (Sentry ANTHIAS-M / ANTHIAS-S), hiding that the compositor is the
    # part that is down.
    dead_socket = _wait_for_wayland_socket(deadline)
    if dead_socket is not None:
        raise WebviewLaunchError(
            f'cage is not accepting connections on its Wayland socket '
            f'{dead_socket} after {startup_timeout:g}s, so AnthiasViewer '
            'was not launched; the compositor has exited or is restarting'
        )
    # Same shape of guard for the other precondition a spawn silently
    # needs: an unowned ``anthias.viewer``. Normally free (one bus
    # call), and when it isn't, clearing it here is the difference
    # between one recovered attempt and thirty identical failures.
    if not _reclaim_webview_dbus_name(deadline):
        # Deliberately retry-worthy rather than fatal: a process that
        # outlived SIGKILL for this window was most likely uninterruptible
        # for a moment, and the next attempt reclaims again. The point is
        # that the failure now says so instead of arriving as Qt
        # boilerplate with an empty D-Bus error behind it.
        # Say only what is actually known. Reclaim also returns False
        # when the owner could not be pinned (EMFILE/ENOMEM) or changed
        # hands mid-flight, and in those cases nothing was signalled at
        # all — "did not exit when signalled" would be a fabricated
        # detail in exactly the reports this group exists to read.
        raise WebviewLaunchError(
            f'Another AnthiasViewer still owns the {WEBVIEW_DBUS_NAME} '
            'D-Bus name and could not be cleared; a spawn now would be '
            'refused registration and exit immediately.'
        )
    # Bounded ``_out`` sink instead of sh's default: sh would otherwise
    # retain the process's entire stdout+stderr in RAM forever, and a
    # chatty decoder then leaks the viewer to death on a low-memory board
    # (issue #3138). With an ``_out`` handler sh stops aggregating
    # ``.process.stdout`` (it stays empty), so the handshake scan and the
    # failure message below read the sink instead.
    #
    # Publish the sink now, before the spawn: ``_webview_output`` then
    # mirrors ``browser`` for the live attempt, so a WEBVIEW_DEBUG read
    # during launch/retry can't surface a previous process's stale tail.
    output = _BoundedWebviewOutput()
    _webview_output = output
    try:
        # _bg_exc=False: with the default (True), sh re-raises the exit
        # error (e.g. SignalException_SIGABRT on a Qt init crash, or
        # SIGTERM from our own _terminate_webview) inside its daemon
        # monitor thread, where nothing can catch it — Sentry then
        # reports an unhandled error for a failure the handshake watch
        # below already detects and the caller's retry loop already
        # handles. We never call .wait(), so no exception is deferred.
        candidate = sh.Command('AnthiasViewer')(
            _bg=True,
            _bg_exc=False,
            _err_to_out=True,
            _out=output,
            _env=_build_webview_env(),
        )
    except sh.CommandNotFound as exc:
        raise WebviewBinaryMissingError(
            f'AnthiasViewer binary not found: {exc}'
        ) from exc

    # Reuse the same ``deadline`` the Wayland-socket wait above shares,
    # so the whole attempt — socket wait plus handshake — is bounded by
    # ``startup_timeout`` rather than the two stacking.
    while monotonic() < deadline:
        if BROWSER_HANDSHAKE_LINE in output.text():
            return candidate
        if not candidate.is_alive():
            # Name the exit status *and* let sh's reader thread finish
            # flushing before we quote the output: between them they are
            # the whole diagnostic value of this message (ANTHIAS-D),
            # and a signal death leaves the status as the only evidence.
            raise WebviewLaunchError(
                'AnthiasViewer exited before emitting D-Bus handshake '
                f'({_describe_webview_exit(candidate)}); '
                'stdout: ' + _drain_webview_output(output)
            )
        sleep(BROWSER_POLL_INTERVAL_SECONDS)

    # The loop can exit with the handshake already in the sink: it was
    # written during the last sleep. Killing a webview that has just
    # come up throws away the slowest part of the launch, so look once
    # more before treating this as a timeout.
    if BROWSER_HANDSHAKE_LINE in output.text():
        return candidate

    # Timed out waiting for the handshake. Tear the half-started process
    # down AND confirm it is gone so a retry can't leave two AnthiasViewers
    # contending for the framebuffer / the ``anthias.viewer`` D-Bus name.
    #
    # A survivor that never registered the bus name is invisible to the
    # name probe on the next attempt, so it would be spawned over in
    # silence. Say so in the error instead: this message is what reaches
    # Sentry, and "two viewers are fighting over the framebuffer" and
    # "the viewer will not start" are otherwise indistinguishable there.
    survived = not _terminate_webview(candidate)
    drained = _drain_webview_output(output)
    raise WebviewLaunchError(
        f'AnthiasViewer did not emit "{BROWSER_HANDSHAKE_LINE}" within '
        f'{startup_timeout:g}s'
        + (
            # It did emit it, just too late: the budget is too tight for
            # this board, which is a different fix from a hung Qt init.
            ' (it arrived after the deadline, while being stopped)'
            if BROWSER_HANDSHAKE_LINE in drained
            else ''
        )
        + (
            '; it also outlasted an attempted SIGKILL, so it may still '
            'hold the display'
            if survived
            else ''
        )
        + '; '
        + _webview_output_tail(drained)
    )


def _inline_startup_timeout() -> float:
    """Per-attempt handshake budget for a mid-playback respawn.

    Low-RAM boards get ``BROWSER_SPAWN_INLINE_LOW_RAM_TIMEOUT_SECONDS``
    (see the rationale beside it); everything else keeps the short
    budget so the asset_loop thread is not held up longer than needed.
    """
    if is_low_ram_device():
        return BROWSER_SPAWN_INLINE_LOW_RAM_TIMEOUT_SECONDS
    return BROWSER_SPAWN_INLINE_TIMEOUT_SECONDS


def _webview_output_tail(text: str) -> str:
    """Quote the end of a hung webview's output for the launch error.

    A webview that never handshakes is otherwise reported with no
    evidence at all, so a stall in Qt platform init, a wait on the
    compositor and a hang in WebEngine startup all read the same in
    Sentry. The tail is where Qt stopped, and keeping only the tail
    stops a chatty launch from pushing it past Sentry's message cap.
    An empty sink is named too: a process that printed nothing never
    reached Qt at all.
    """
    if not text.strip():
        return 'it printed no output'
    if len(text) <= WEBVIEW_TIMEOUT_TAIL_CHARS:
        return 'stdout: ' + text
    return 'stdout tail: ...' + text[-WEBVIEW_TIMEOUT_TAIL_CHARS:]


def load_browser(
    max_attempts: int | None = None,
    backoff_cap: int | None = None,
    startup_timeout: float | None = None,
) -> None:
    """Launch AnthiasViewer, retrying the spawn past the flaky init crash.

    Defaults use the generous startup budget. Mid-playback respawns
    (view_image / view_webpage) pass the smaller inline budget so a
    persistent failure can't freeze the asset_loop thread for minutes.
    """
    global browser, _webview_supports_set_reload_interval
    global _webview_supports_set_request_headers, _webview_supports_ssl_arg
    global _webview_supports_interactive, _webview_supports_tap_count
    global _last_applied_rotation, current_browser_url, current_browser_headers
    global _last_applied_dark_mode, current_browser_skip_ssl
    logger.info('Loading browser...')

    # Latch the dark-mode preference the spawned process is about to be
    # launched with (via _build_webview_env), so a later ``reload`` only
    # bounces the webview when the operator actually changed the setting.
    _last_applied_dark_mode = bool(settings['prefer_dark_mode'])

    if max_attempts is None:
        max_attempts = BROWSER_SPAWN_MAX_ATTEMPTS
    if backoff_cap is None:
        backoff_cap = BROWSER_SPAWN_BACKOFF_CAP_SECONDS
    if startup_timeout is None:
        startup_timeout = BROWSER_STARTUP_TIMEOUT_SECONDS
    # Always make at least one real spawn attempt — a non-positive
    # max_attempts would otherwise skip the loop entirely and raise a
    # confusing "0 attempts; last error: None".
    max_attempts = max(1, max_attempts)
    # Keep the backoff sane for any call site: a cap below 1s would
    # devolve into a tight retry loop, and a negative one would turn
    # ``backoff`` negative on the second retry, making ``sleep()`` raise
    # ValueError and mask the real launch error. A negative timeout is
    # clamped to 0 (an immediate-timeout attempt, same as passing 0).
    backoff_cap = max(1, backoff_cap)
    startup_timeout = max(0.0, startup_timeout)

    # Re-probe the setReloadInterval capability against the freshly
    # launched binary. The flag latches OFF on UnknownMethod, but a
    # webview crash + restart (or an in-place upgrade then process
    # bounce) might bring up a binary that *does* support the slot —
    # we don't want to leave auto-refresh disabled forever in that
    # case. Resetting on every launch keeps the latch tied to the
    # actual running process, not the viewer's lifetime.
    _webview_supports_set_reload_interval = True
    # Same re-probe for the custom-headers slot (#2215): a webview
    # restart may bring up a binary that now supports setRequestHeaders.
    _webview_supports_set_request_headers = True
    # Same for the interactive (touch) slots (SIRI-2498).
    _webview_supports_interactive = True
    _webview_supports_tap_count = True
    # And the same re-probe for the loadPage/loadImage skipSslVerify arg.
    _webview_supports_ssl_arg = True

    # Apply screen rotation *before* the webview starts so it picks up
    # the rotated geometry on first frame: the wlroots compositor
    # needs the transform set before Qt queries the output size, and
    # the linuxfb plugin reads ``:rotation=N`` once at QPA init. On
    # linuxfb the env-var path is synchronous (the QPA reads it on
    # construction) so we can latch unconditionally. On Wayland, only
    # latch when at least one output rotation actually succeeded —
    # otherwise an early-boot cage-not-ready failure would silently
    # stick at the unrotated state until a setting change.
    _ensure_display_mirroring()
    rotation = _rotation_value()
    if _is_wayland_board():
        if _apply_wlr_transform(rotation):
            _last_applied_rotation = rotation
        else:
            # Reset to a sentinel that doesn't match any valid angle
            # so the next asset_loop tick (via
            # _retry_wayland_rotation_if_pending) or the next server
            # `reload` retries the apply. -1 is safe because
            # _rotation_value() only returns cardinals.
            _last_applied_rotation = -1
    else:
        _last_applied_rotation = rotation

    # Drop any stale handle from a previous (now-dead) webview so callers
    # and diagnostics never see a live-looking ``browser`` while we are
    # between processes; it is reassigned on a successful spawn below.
    browser = None
    # A freshly spawned webview displays nothing, so whatever URL the
    # *previous* process was showing must not short-circuit the next
    # view_image/view_webpage value comparison — otherwise a webview
    # that crashed mid-asset respawns to a blank screen and (with an
    # unchanged URL, e.g. a single-asset playlist) never gets the
    # loadImage/loadPage re-sent.
    current_browser_url = None
    # Likewise drop the applied-headers cache so the next view_webpage
    # re-sends them to the fresh process (whose interceptor starts empty).
    current_browser_headers = {}
    # And drop the skip-SSL cache: a fresh webview defaults to verifying
    # certificates, so the next view_image/view_webpage must re-assert
    # the flag rather than assume the previous process's policy carried
    # over.
    current_browser_skip_ssl = False
    global current_browser_isolated
    current_browser_isolated = False

    # Retry the spawn with capped exponential backoff so a board that
    # intermittently crashes during Qt/WebEngine init self-heals on a
    # later launch instead of propagating out into a restart loop.
    # Bounded, throttled logging — the first failure logs its full reason
    # and each retry logs a one-liner (capped by max_attempts), not a
    # per-second flood. A missing binary is permanent and short-circuits.
    last_error: WebviewLaunchError | None = None
    backoff = 1
    for attempt in range(1, max_attempts + 1):
        try:
            browser = _spawn_webview_once(startup_timeout)
        except WebviewBinaryMissingError:
            raise
        except WebviewLaunchError as exc:
            last_error = exc
            if _display_device_vanished(str(exc)):
                # No retry can re-snapshot the container's /dev, so stop
                # immediately rather than spend the budget (GH #3266).
                # The distinct message also stops this grouping with
                # genuine Qt init crashes in Sentry.
                raise WebviewLaunchError(
                    'AnthiasViewer cannot start: the display device is '
                    f'gone ({_linuxfb_device()} absent inside the '
                    'container, and Qt reports no usable screen). The '
                    'container needs to restart to re-enumerate /dev; '
                    f'retrying in-process cannot help. Last error: {exc}'
                ) from exc
            if _eglfs_display_absent(str(exc)):
                # No display to start on, and none will appear by
                # retrying. Stop here; __main__ exits without an error
                # report and start_viewer.sh waits for a display.
                raise WebviewNoDisplayError(
                    'AnthiasViewer cannot start: no display is connected '
                    '(no DRM connector has a mode, and Qt reports no '
                    'usable screen). Exiting so the container restarts '
                    'and waits for a display.'
                ) from exc
            if attempt == 1:
                logger.warning(
                    'AnthiasViewer failed to start (attempt %d/%d): %s',
                    attempt,
                    max_attempts,
                    exc,
                )
            if attempt < max_attempts:
                logger.warning(
                    'Retrying AnthiasViewer in %ds (attempt %d/%d)',
                    backoff,
                    attempt,
                    max_attempts,
                )
                sleep(backoff)
                backoff = min(backoff * 2, backoff_cap)
            continue

        if attempt > 1:
            logger.info(
                'AnthiasViewer started on attempt %d/%d',
                attempt,
                max_attempts,
            )
        return

    # Every attempt failed — surface the last error (the caller, and the
    # container restart as a last resort, react to it). Reached only after
    # the backoff budget is spent, so this is slow, not a tight loop.
    raise WebviewLaunchError(
        f'AnthiasViewer did not start after {max_attempts} attempts; '
        f'last error: {last_error}'
    ) from last_error


# D-Bus error codes that mean "the AnthiasViewer process is gone", as
# opposed to a method-level failure from a live process. Matched by
# substring on the exception message — the same convention as the
# UnknownMethod handling in view_webpage — because pydbus surfaces
# GDBus errors as GLib.GError whose .message carries the code, and the
# test environment stubs ``gi`` so the class itself can't be imported
# here for an isinstance check.
#
#   * NoReply — the peer died WHILE our call was in flight ("Message
#     recipient disconnected from message bus without replying"). This
#     is what the post-handshake armv7 heap-corruption crash looks
#     like from the caller's side (Sentry 58040ab3).
#   * ServiceUnknown / NameHasNoOwner — the peer died BEFORE the call
#     and already released the ``anthias.viewer`` name.
#
# Deliberately NOT included: ``Disconnected`` (it means *our* session
# bus connection dropped, e.g. dbus-daemon died — respawning the
# webview can't fix that, so let it escape and have the container
# restart bring up a whole fresh bus). ``_raise_if_session_bus_closed``
# turns it into ``SessionBusClosedError`` (see
# ``anthias_viewer.dbus_errors``).
_WEBVIEW_GONE_DBUS_ERRORS = (
    'org.freedesktop.DBus.Error.NoReply',
    'org.freedesktop.DBus.Error.ServiceUnknown',
    'org.freedesktop.DBus.Error.NameHasNoOwner',
)


def _is_webview_gone_error(exc: Exception) -> bool:
    message = str(exc)
    return any(code in message for code in _WEBVIEW_GONE_DBUS_ERRORS)


def _raise_if_session_bus_closed(exc: Exception) -> None:
    """Re-raise ``exc`` as ``SessionBusClosedError`` if it says our own
    session bus connection is closed; return otherwise.

    For every handler that treats a failed ``browser_bus`` call as
    transient or as version skew. Our own bus connection being gone is
    neither: nothing in this process can reopen it, so each later call
    fails the same way while the screen sits on a stale asset or a
    deferred navigation (Sentry ANTHIAS-7K/7M). Raising it in a form the
    media player won't swallow ends the viewer, and the container
    restart brings up a fresh bus and webview.
    """
    if isinstance(exc, SessionBusClosedError):
        raise exc
    if is_session_bus_closed_error(exc):
        raise SessionBusClosedError(
            'The viewer lost its D-Bus session bus connection; '
            'exiting so the container restarts with a fresh bus: '
            f'{exc}'
        ) from exc


def _send_to_webview(send: Callable[[], Any]) -> None:
    """Run a ``browser_bus`` call, respawning the webview if it died
    mid-call.

    The flaky armv7 Qt5 init crash that load_browser() retries past can
    also strike *after* the D-Bus handshake — then the death surfaces
    not as ``browser.is_alive() == False`` (which view_image /
    view_webpage already handle) but as a GError raised out of the
    in-flight ``call_sync``. Without this wrapper that exception
    escapes main(), turning a one-process crash into a container
    restart loop and defeating the spawn-retry machinery entirely.

    On a webview-gone error: reap the dead process, respawn with the
    short inline budget (this runs on the asset_loop thread — see the
    budget rationale above BROWSER_SPAWN_MAX_ATTEMPTS), and retry the
    call once. The pydbus proxy targets the well-known
    ``anthias.viewer`` name, not the dead peer's unique name, so it
    routes to the respawned process without being rebuilt (the same
    assumption the rotation-bounce respawn relies on). A failure of
    the respawn or the retried call still raises — the container
    restart stays the last resort, it just stops being the first.
    """
    try:
        send()
        return
    except Exception as exc:
        _raise_if_session_bus_closed(exc)
        if not _is_webview_gone_error(exc):
            raise
        logger.warning(
            'AnthiasViewer died mid D-Bus call; respawning and retrying '
            'once: %s',
            exc,
        )
    # Reap the dead process before respawning so it has released the
    # framebuffer and the ``anthias.viewer`` bus name (no-op if it is
    # already fully gone; never raises).
    if browser is not None:
        _terminate_webview(browser)
    load_browser(
        max_attempts=BROWSER_SPAWN_INLINE_MAX_ATTEMPTS,
        backoff_cap=BROWSER_SPAWN_INLINE_BACKOFF_CAP_SECONDS,
        startup_timeout=_inline_startup_timeout(),
    )
    send()


def _load_via_webview(
    load_with_skip: Callable[[], Any],
    load_without_skip: Callable[[], Any],
) -> None:
    """Issue a ``loadPage`` / ``loadImage`` that tolerates a
    version-skewed webview.

    The ``skipSslVerify`` parameter was added to the loadPage/loadImage
    D-Bus slots in this release. A webview process still running the
    previous binary (fleet rollout mid-flight: the viewer container has
    rotated to a newer image but the separate webview process hasn't
    restarted yet) exposes only the 1-arg slots, so the 2-arg call
    fails — as ``UnknownMethod`` from QtDBus, or as a pydbus argument
    marshalling error, depending on when the proxy was introspected.

    Rather than pattern-match the exception (fragile across pydbus/Qt
    versions), confirm the skew empirically: if the legacy 1-arg call
    (``load_without_skip``) succeeds where the 2-arg one failed, it was
    a skew — latch the capability off so the rest of the process skips
    the doomed 2-arg attempt, and let the asset display (it loses only
    the per-asset SSL-skip, which that older webview couldn't honour
    anyway). If the fallback *also* fails, the extra argument wasn't the
    problem, so re-raise the original error. A webview-gone error is
    left to ``_send_to_webview``'s respawn-and-retry. The latch is reset
    on every (re)spawn in ``load_browser``, mirroring the
    ``setReloadInterval`` / ``setRequestHeaders`` handling.
    """
    global _webview_supports_ssl_arg
    if _webview_supports_ssl_arg:
        try:
            _send_to_webview(load_with_skip)
            return
        except Exception as exc:
            if isinstance(
                exc, SessionBusClosedError
            ) or _is_webview_gone_error(exc):
                raise
            try:
                _send_to_webview(load_without_skip)
            except Exception:
                # The 1-arg call failed too — not a signature skew.
                # Re-raise the original 2-arg failure. ``from None`` drops
                # the fallback exception from the context so the traceback
                # points at the real cause instead of a confusing "during
                # handling of the above exception" chain, while ``exc``
                # keeps its own original traceback.
                raise exc from None
            _webview_supports_ssl_arg = False
            logger.warning(
                'webview predates the loadPage/loadImage skipSslVerify '
                'argument (version skew?); per-asset SSL-skip disabled '
                'until the webview restarts: %s',
                exc,
            )
            return
    _send_to_webview(load_without_skip)


def _cache_busted_url(uri: str) -> str:
    """Append a unique query parameter so a ``nocache`` webpage is
    refetched fresh on every rotation.

    Two things otherwise serve stale content for a ``nocache`` asset:
    QtWebEngine's in-memory HTTP cache (which honours the response's
    own cache-control headers, so a page that ships a long max-age is
    reused for the whole session), and view_webpage's unchanged-URL
    short-circuit (which skips the loadPage D-Bus call entirely when the
    asset comes back around in the loop). A distinct URL per display
    defeats both. This restores the per-asset nocache behaviour (refs
    #11) that the Uzbl→webview migration silently dropped.

    The token is wall-clock milliseconds, matching the original
    implementation; the key is namespaced so it can't clobber a query
    parameter the page itself relies on. The existing query string is
    appended to verbatim — NOT decoded and re-encoded — so a signed or
    pre-encoded URL (presigned S3, dashboard auth tokens, ``%20`` vs
    ``+`` distinctions) reaches the origin byte-for-byte as stored.
    """
    parts = urlparse(uri)
    token = f'_anthias_nc={int(time() * 1000)}'
    new_query = f'{parts.query}&{token}' if parts.query else token
    return urlunparse(parts._replace(query=new_query))


def _apply_request_headers(headers: dict[str, str]) -> bool:
    """Push the current webpage asset's custom request headers to the
    webview over D-Bus (#2215). Returns whether the headers are now in
    effect on the webview.

    The payload is a JSON object string rather than a D-Bus ``a{sv}`` map
    — passing JSON keeps the marshaling trivial across pydbus versions
    and matches how the C++ side (``setRequestHeaders``) parses it. Sent
    on every webpage tick (cheap, idempotent); the C++ interceptor only
    attaches them to same-origin requests (scheme+host+port).

    Version-skew tolerant, mirroring ``setReloadInterval``: an older
    AnthiasViewer that predates the slot raises UnknownMethod, which
    latches the capability off for this viewer process so we don't flood
    journald or keep paying the round-trip.

    Returns ``True`` when the call succeeded *or* the slot is
    unsupported (nothing left to retry), and ``False`` on a transient
    failure. The caller keys navigation off this: on ``False`` it must
    NOT issue ``loadPage``, because the C++ side still holds the previous
    asset's staged headers and would scope them to the new asset's origin
    (a cross-asset credential leak). It instead defers and retries next
    tick, leaving the URL/header mismatch in place. Observed on real
    hardware: the very first ``setRequestHeaders`` can lose the race
    against a just-spawned webview's D-Bus registration.
    """
    global _webview_supports_set_request_headers
    if not _webview_supports_set_request_headers:
        return True
    payload = json.dumps(headers or {})
    try:
        browser_bus.setRequestHeaders(payload)
        return True
    except Exception as exc:
        # Before the transient branch: a closed bus would otherwise
        # defer navigation on every tick, forever.
        _raise_if_session_bus_closed(exc)
        method_missing = _dbus_method_missing(exc)
        if method_missing:
            _webview_supports_set_request_headers = False
            logger.warning(
                'setRequestHeaders not supported by webview (version '
                'skew?); custom headers disabled until viewer restart: %s',
                exc,
            )
            return True
        logger.debug(
            'Transient setRequestHeaders failure (will retry next '
            'rotation): %s',
            exc,
        )
        return False


def _dbus_method_missing(exc: Exception) -> bool:
    message = str(exc)
    return 'UnknownMethod' in message or 'no such method' in message.lower()


def _interactive_call(name: str, *args: Any) -> tuple[bool, Any]:
    """Call one of the interactive (touch) webview slots (SIRI-2498).

    Returns ``(ok, result)``. Version-skew tolerant like
    ``setRequestHeaders``: a webview that predates the slots latches
    the capability off until it is respawned; any other failure is
    transient and reported as ``ok=False`` without latching.
    """
    global _webview_supports_interactive
    if not _webview_supports_interactive:
        return False, None
    try:
        return True, getattr(browser_bus, name)(*args)
    except Exception as exc:
        _raise_if_session_bus_closed(exc)
        if _dbus_method_missing(exc):
            _webview_supports_interactive = False
            logger.warning(
                'Interactive (touch) assets not supported by webview '
                '(version skew?); disabled until it restarts: %s',
                exc,
            )
        else:
            logger.debug('Transient %s failure: %s', name, exc)
        return False, None


def _set_webview_interactive(enabled: bool) -> None:
    """Open (``True``) or close the webview's input gate. Closed means
    every touch, click and key press is dropped, which is what every
    non-interactive asset gets."""
    _interactive_call('setInteractive', bool(enabled))


def _webview_ms_since_input() -> int | None:
    """Milliseconds since the page was last touched, ``-1`` when nobody
    has touched it since it loaded (or was reset), ``None`` when the
    webview can't tell us."""
    ok, result = _interactive_call('msSinceInput')
    if not ok:
        return None
    try:
        return int(result)
    except (TypeError, ValueError):
        return None


def _interactive_next_wait(since: int, remaining: float) -> float | None:
    """One poll of ``_wait_interactive`` on a page that isn't due for an
    idle reset: how long to wait before polling again, or ``None`` when
    an untouched page's slot is over."""
    if since >= 0:
        return INTERACTIVE_POLL_S
    if remaining <= 0:
        return None
    return min(INTERACTIVE_POLL_S, remaining)


def _interactive_touched(since: int, was_touched: bool) -> bool:
    """Whether the page is in use, logging the moment it starts being."""
    touched = since >= 0
    if touched and not was_touched:
        logger.info('Interactive asset in use; holding rotation')
    return touched


def _reset_idle_interactive(idle_timeout_s: int, deadline: float) -> bool:
    """Reset an interactive page left idle; ``True`` when its slot is
    already over, so the page should leave now."""
    logger.info('Interactive asset idle for %ss; resetting', idle_timeout_s)
    ok, _ = _interactive_call('resetSession')
    return ok and _seconds_until(deadline) <= 0


def _touch_home_target(*, refresh: bool = False) -> str | None:
    """The asset a touch should jump to right now (touch to start), or
    ``None``. That is the playlist's ``touch_home`` asset (the database
    allows only one), provided it is in the active playlist (enabled and
    inside its schedule), still interactive, playable (the same check the
    rotation uses) and not already on screen."""
    if scheduler is None:
        return None
    if refresh:
        # A playback wait can outlive schedule boundaries and DB edits.
        # Rebuild on a wake tap, not on every poll, so the explicit-jump
        # path never relies on the playlist snapshot from the slot start.
        scheduler.update_playlist()
    for asset in getattr(scheduler, 'assets', None) or []:
        if not asset.get('touch_home'):
            continue
        home = asset.get('asset_id')
        if not home or getattr(scheduler, 'current_asset_id', None) == home:
            return None
        eligible = (
            'web' in (asset.get('mimetype') or '')
            and not asset.get('is_processing')
            and is_interactive(asset.get('metadata'))
            and _asset_is_displayable(asset)
        )
        return str(home) if eligible else None
    return None


def _blocked_tap_count() -> int | None:
    """Presses the closed input gate has swallowed (monotonic), or
    ``None`` when the webview can't say. Latched separately from the
    other interactive slots: a webview that has those but predates this
    one must keep its interactive pages working."""
    global _webview_supports_tap_count
    if not (_webview_supports_interactive and _webview_supports_tap_count):
        return None
    try:
        result = browser_bus.blockedTapCount()
    except Exception as exc:
        _raise_if_session_bus_closed(exc)
        if _dbus_method_missing(exc):
            _webview_supports_tap_count = False
            logger.warning(
                'Touch to start not supported by webview (version skew?); '
                'disabled until it restarts: %s',
                exc,
            )
        else:
            logger.debug('Transient blockedTapCount failure: %s', exc)
        return None
    try:
        return int(result)
    except (TypeError, ValueError):
        return None


def _wait_or_wake(timeout: float) -> bool:
    """``skip_event.wait(timeout)`` for a non-interactive asset, that
    also jumps to the touch home asset when someone touches the screen.

    Returns ``True`` when the wait was cut short (a skip, or a touch that
    queued the home asset via ``navigate_to_asset``). The touch itself
    never reaches the page: the closed input gate swallows it, so the
    first tap only wakes the screen. Without a home asset (or with a
    webview that can't count taps) this is exactly the plain wait.
    """
    skip_event = get_skip_event()
    home = _touch_home_target()
    counting = not settings['analytics_opt_out']
    baseline = _blocked_tap_count() if home or counting else None
    if home is None or baseline is None:
        woke = skip_event.wait(timeout=timeout)
        _count_ignored_taps(baseline)
        return woke
    give_up = monotonic() + timeout
    while True:
        remaining = give_up - monotonic()
        if remaining <= 0:
            return False
        if skip_event.wait(timeout=min(TOUCH_WAKE_POLL_S, remaining)):
            _count_ignored_taps(baseline)
            return True
        taps = _blocked_tap_count()
        if taps is not None and taps > baseline:
            home = _touch_home_target(refresh=True)
            if home is None:
                _record_touch_stat(touch_stats.IGNORED_TAPS, taps - baseline)
                baseline = taps
                continue
            baseline = taps
            logger.info('Screen touched; showing the touch home asset')
            _record_touch_stat(touch_stats.HOME_WAKES)
            _skip_home_turn_if_next(home)
            navigate_to_asset(scheduler, home, from_playlist=True)
            return True


def _count_ignored_taps(baseline: int | None) -> None:
    """Count, for telemetry, touches the closed input gate swallowed
    since ``baseline`` without waking anything: someone tried to use a
    screen that had no interactive page up."""
    if baseline is None:
        return
    taps = _blocked_tap_count()
    if taps is not None and taps > baseline:
        _record_touch_stat(touch_stats.IGNORED_TAPS, taps - baseline)


def _skip_home_turn_if_next(home: str) -> None:
    """After a jump to the home asset the playlist resumes where it was;
    if the home asset was the very next asset anyway, step past its turn
    so it doesn't play twice in a row."""
    assets = getattr(scheduler, 'assets', None) or []
    if not assets:
        return
    index = int(getattr(scheduler, 'index', 0)) % len(assets)
    if assets[index].get('asset_id') == home:
        scheduler.index = (index + 1) % len(assets)


class _TouchSession:
    """One visitor's use of an interactive page, for telemetry: from
    the first touch to the last one before the page goes idle or
    leaves the screen."""

    def __init__(self) -> None:
        self._first: float | None = None
        self._last: float | None = None

    def observe(self, since_ms: int) -> None:
        if since_ms < 0:
            return
        last = monotonic() - since_ms / 1000
        if self._first is None:
            self._first = last
        self._last = last

    def end(self) -> None:
        if self._first is not None and self._last is not None:
            _record_touch_session(self._last - self._first)
        self._first = self._last = None


def _wait_interactive(deadline: float, idle_timeout_s: int) -> None:
    """Wait out an interactive webpage's slot in the rotation.

    Untouched, it behaves like any webpage: it leaves at ``deadline``.
    Once someone touches it, rotation holds for as long as they keep
    using it. After ``idle_timeout_s`` without a touch the page's session
    is reset (cookies, cache, Web Storage, back to the asset's URL) and
    the page carries on as an untouched one until ``deadline`` (or
    leaves at once if that has passed). A skip still moves on straight
    away, resetting first if the page was in use.
    """
    skip_event = get_skip_event()
    skip_event.clear()
    idle_ms = idle_timeout_s * 1000
    touched = False
    session = _TouchSession()
    while True:
        since = _webview_ms_since_input()
        if since is None:
            # The webview can't report input (version skew, or it is
            # restarting): fall back to the plain timed wait.
            skip_event.wait(timeout=_seconds_until(deadline))
            break
        touched = _interactive_touched(since, touched)
        if since >= idle_ms:
            session.end()
            if _reset_idle_interactive(idle_timeout_s, deadline):
                return
            # Reset may fail, or still be completing asynchronously.
            # Retry at the normal poll cadence and keep skips usable.
            if skip_event.wait(timeout=INTERACTIVE_POLL_S):
                break
            continue
        session.observe(since)
        timeout = _interactive_next_wait(since, _seconds_until(deadline))
        if timeout is None:
            return
        if skip_event.wait(timeout=timeout):
            logger.info('Skip detected, moving to next asset immediately')
            break
    session.end()
    if touched:
        _interactive_call('resetSession')


def view_webpage(
    uri: str,
    reload_interval_s: int = 0,
    nocache: bool = False,
    headers: dict[str, str] | None = None,
    skip_ssl_verify: bool = False,
    interactive: bool = False,
    allowed_sites: list[str] | None = None,
) -> None:
    """Display a webpage and arm its per-asset auto-refresh timer.

    ``interactive`` (SIRI-2498) opens the webview's input gate once this
    page is the one loaded; every other page gets the gate closed before
    it loads, so a touch never lands on a non-interactive asset.

    ``reload_interval_s`` mirrors ``Asset.metadata['refresh_interval_s']``:
    0 (the default, and the value used for splash / fallback URLs)
    leaves the existing webview without a reload timer; a positive value
    reloads the visible page on that cadence so dashboards / status
    pages stay current. We always re-send setReloadInterval — even
    when the URL is unchanged from the previous tick — so an edit that
    only flips the interval (no URI change) takes effect on the next
    asset_loop iteration.

    ``nocache`` mirrors ``Asset.nocache``: when set, the URL is
    cache-busted (see _cache_busted_url) so the page is fetched fresh
    each time the asset is shown rather than served from QtWebEngine's
    HTTP cache or skipped by the unchanged-URL short-circuit below.
    """
    global current_browser_url, current_browser_headers
    global current_browser_skip_ssl, current_browser_isolated

    headers = headers or {}

    if nocache:
        uri = _cache_busted_url(uri)

    if browser is None or not browser.is_alive():
        # Mid-playback respawn on the asset_loop thread: small, short
        # budget so a persistent crash can't freeze the loop for minutes
        # — let it raise and have the container restart re-roll instead.
        load_browser(
            max_attempts=BROWSER_SPAWN_INLINE_MAX_ATTEMPTS,
            backoff_cap=BROWSER_SPAWN_INLINE_BACKOFF_CAP_SECONDS,
            startup_timeout=_inline_startup_timeout(),
        )
    # Hand the per-asset headers to the webview BEFORE loadPage so the
    # C++ interceptor has them when the navigation fires. Always sent
    # (empty {} for header-less assets) so switching away from a
    # header-carrying asset clears the previous asset's headers.
    headers_applied = _apply_request_headers(headers)
    if not interactive:
        _set_webview_interactive(False)
    # ``!=`` (value comparison): an ``is not`` identity check would
    # only short-circuit when the asset_loop happens to pass the same
    # str object on consecutive ticks, which a JSON-reconstructed URL
    # would defeat. Reload when the headers or the skip-SSL flag change
    # too — a header-only edit must still refetch so the new headers
    # reach the main document (not just later same-origin XHR), and
    # flipping skip-SSL on the current page must re-load immediately.
    # Whether this asset's page (URL, headers, skip-SSL and profile) is
    # the one up once this call is done; a deferred load leaves it False.
    page_staged = (
        current_browser_url == uri
        and current_browser_headers == headers
        and current_browser_skip_ssl == skip_ssl_verify
        and current_browser_isolated == interactive
    )
    if not page_staged:
        # An interactive page loads in its own off-the-record profile so
        # a reset can discard everything a visitor left on every site; an
        # ordinary page in the persistent default profile. A transient
        # setPageIsolated failure defers the load like a header failure,
        # so a visitor's data never lands in the wrong profile. A webview
        # without the slot (latched off) has only the default profile.
        isolation_applied = headers_applied and (
            _interactive_call('setPageIsolated', bool(interactive))[0]
            or not _webview_supports_interactive
        )
        if isolation_applied:
            _load_via_webview(
                lambda: browser_bus.loadPage(uri, skip_ssl_verify),
                lambda: browser_bus.loadPage(uri),
            )
            current_browser_url = uri
            # Store a copy, not the caller's dict: aliasing it would let a
            # later in-place mutation of that dict silently change the
            # cached value, making the next ``!=`` compare equal and skip
            # a needed reload. The asset_loop currently hands us a fresh
            # dict each tick, but the copy keeps that a non-assumption.
            current_browser_headers = dict(headers)
            current_browser_skip_ssl = skip_ssl_verify
            current_browser_isolated = interactive
            page_staged = True
        else:
            # setRequestHeaders (or setPageIsolated) failed transiently,
            # so the webview still
            # holds the PREVIOUS asset's staged headers. Issuing loadPage
            # now would make the C++ interceptor scope those stale headers
            # to THIS asset's origin — a cross-asset credential leak (e.g.
            # the prior asset's Authorization reaching the next asset's
            # host). Defer navigation and leave current_browser_url /
            # current_browser_headers / current_browser_skip_ssl stale so
            # the next tick retries once the D-Bus call succeeds. A
            # single-asset playlist self-heals the same way (the mismatch
            # persists until the send lands).
            logger.debug(
                'Deferring loadPage until request headers and page '
                'isolation apply (transient D-Bus failure)'
            )
    if interactive:
        # Only once this asset's page is the one requested (every reload
        # key, not just the URL): opening the gate while a deferred load
        # leaves the previous page up would make that page touchable. The
        # page's extra allowed sites go first, so the navigation guard is
        # complete the moment the gate opens; if they don't land, the
        # gate stays closed rather than open with a stale allow-list, and
        # the next tick retries.
        sites_ok = (
            page_staged
            and _interactive_call(
                'setAllowedSites', json.dumps(allowed_sites or [])
            )[0]
        )
        _set_webview_interactive(sites_ok)
    # ``setReloadInterval`` is a new D-Bus method. A viewer running
    # against an older AnthiasViewer (version skew across a fleet
    # rollout, where the viewer container has rotated to a newer image
    # but the webview process hasn't been restarted yet) would raise
    # here and abort the asset loop, taking the screen down.
    # Latch the capability flag *only* for "the method doesn't exist"
    # — transient D-Bus failures (timeout, race during a webview
    # restart) are logged at debug and retried next rotation so they
    # don't permanently disable auto-refresh on a webview that actually
    # supports it. Our own session bus being closed is not transient and
    # ends the viewer (see ``_raise_if_session_bus_closed``).
    global _webview_supports_set_reload_interval
    if _webview_supports_set_reload_interval:
        try:
            browser_bus.setReloadInterval(int(reload_interval_s))
        except Exception as exc:
            _raise_if_session_bus_closed(exc)
            # pydbus surfaces missing-slot errors with the D-Bus error
            # code 'org.freedesktop.DBus.Error.UnknownMethod' in the
            # exception message. Match either the code or the human
            # phrasing so we don't miss it across pydbus versions.
            method_missing = _dbus_method_missing(exc)
            if method_missing:
                _webview_supports_set_reload_interval = False
                logger.warning(
                    'setReloadInterval not supported by webview '
                    '(version skew?); auto-refresh disabled until '
                    'viewer restart: %s',
                    exc,
                )
            else:
                logger.debug(
                    'Transient setReloadInterval failure (will retry '
                    'next rotation): %s',
                    exc,
                )
    # debug, not info: this fires on every rotation tick — including the
    # standby image while the playlist is empty — and in production feeds
    # a ~15 MB volatile journal shared with every other container. The
    # URL is still available at debug level when diagnosing rotation
    # (GH #3268).
    logger.debug(f'Current url is {current_browser_url}')


def view_image(uri: str, skip_ssl_verify: bool = False) -> None:
    global current_browser_url, current_browser_skip_ssl

    if browser is None or not browser.is_alive():
        # Mid-playback respawn on the asset_loop thread: small, short
        # budget so a persistent crash can't freeze the loop for minutes
        # — let it raise and have the container restart re-roll instead.
        load_browser(
            max_attempts=BROWSER_SPAWN_INLINE_MAX_ATTEMPTS,
            backoff_cap=BROWSER_SPAWN_INLINE_BACKOFF_CAP_SECONDS,
            startup_timeout=_inline_startup_timeout(),
        )
    # Images (and the blank behind a video) are never interactive.
    _set_webview_interactive(False)
    # Value comparison (matches view_webpage): an ``is not`` identity
    # check would only short-circuit when the asset_loop happens to
    # pass the same str object on consecutive ticks, which a JSON-
    # reconstructed URL would defeat. The skip-SSL flag is part of the
    # key so flipping it on the current asset re-fetches immediately.
    if (
        current_browser_url != uri
        or current_browser_skip_ssl != skip_ssl_verify
    ):
        _load_via_webview(
            lambda: browser_bus.loadImage(uri, skip_ssl_verify),
            lambda: browser_bus.loadImage(uri),
        )
        current_browser_url = uri
        current_browser_skip_ssl = skip_ssl_verify
    # debug, not info: this fires on every rotation tick — including the
    # standby image while the playlist is empty — and in production feeds
    # a ~15 MB volatile journal shared with every other container. The
    # URL is still available at debug level when diagnosing rotation
    # (GH #3268).
    logger.debug(f'Current url is {current_browser_url}')

    if string_to_bool(getenv('WEBVIEW_DEBUG', '0')) and _webview_output:
        logger.info(_webview_output.text())


def _seconds_until(deadline: float) -> float:
    """Wait budget for the asset shown this tick.

    ``deadline`` is ``tick_start + duration`` from ``asset_loop``. The
    wait used to be a flat ``duration`` on top of everything the tick
    did first (scheduler refresh, DB reads, the D-Bus load call), so
    every rotation ran ``duration`` plus a device-specific overhead and
    co-located players cycling the same playlist drifted apart by
    seconds within hours (GH #3319). Anchoring on the tick start makes
    the rotation take exactly ``duration``. Clamped at zero: a mid-tick
    browser respawn or a stalled display probe can outlast a short
    duration, and then the asset just moves on. Not logged on its own;
    both callers log the computed wait next to the configured duration,
    and a zero-duration asset would otherwise warn on every tick.
    """
    return max(0.0, deadline - monotonic())


def view_video(uri: str, duration: int, deadline: float) -> None:
    logger.debug('Displaying video %s for %s ', uri, duration)
    media_player = MediaPlayerProxy.get_instance()

    # Close the input gate before playback starts, not only in the
    # view_image('null') sweep after play(): starting the player can
    # take a while (an external gst_fbdev_player spawn on Qt 5), and a
    # previous interactive page must not take touches meanwhile.
    _set_webview_interactive(False)
    media_player.set_asset(uri, duration)
    media_player.play()

    view_image('null')

    try:
        timeout = _seconds_until(deadline)
        logger.info('Playing video for %.1f of %ss', timeout, duration)
        skip_event = get_skip_event()
        skip_event.clear()
        if _wait_or_wake(timeout):
            logger.info('Skip detected during video playback, stopping video')
            media_player.stop()
        else:
            pass
    except sh.ErrorReturnCode_1:
        logger.info(
            'Resource URI is not correct, remote host is not responding or '
            'request was rejected.'
        )

    media_player.stop()


def load_settings() -> None:
    """
    Load settings and set the log level.
    """
    settings.load()
    logging.getLogger().setLevel(
        logging.DEBUG if settings['debug_logging'] else logging.INFO
    )
    # Activate the operator-selected timezone so the scheduler's
    # timezone.localtime() day-of-week / time-of-day windowing matches
    # the server. Called at startup and on every `reload`, so a Settings
    # change reschedules without restarting the viewer.
    try:
        timezone.activate(resolve_time_zone())
    except Exception:
        timezone.deactivate()


def _catch_up_settings() -> None:
    """Re-read settings once the command subscription is live.

    ``setup()`` loads settings, then spends seconds starting the webview
    before ``main()`` subscribes to the viewer channel; a ``reload``
    published in that window (or while Redis is reconnecting) is dropped
    by pub/sub, and the viewer kept the old settings until the next
    change. Re-reading from disk right after subscribing closes the gap:
    anything saved before is picked up here, anything after arrives as a
    ``reload``. Runs on the subscriber thread, like ``_handle_reload``.
    """
    load_settings()
    _maybe_reapply_rotation()
    _maybe_reapply_dark_mode()
    _maybe_reselect_display_backend()


def _handle_reload() -> None:
    """Process a ``reload`` message from the server.

    Reloads settings (so a settings.patch() change takes effect
    immediately), re-applies the screen rotation if it changed
    (issue #2856), and then signals a skip when the currently-displayed
    asset has been deleted or deactivated — issue #2430.
    """
    load_settings()
    _maybe_restart_for_mirroring()
    _maybe_reapply_rotation()
    _maybe_reapply_dark_mode()
    _maybe_reselect_display_backend()
    _maybe_wake_display_clock()
    _skip_if_current_asset_inactive()


def _maybe_reapply_rotation() -> None:
    """Re-apply ``screen_rotation`` when the operator changed it in the UI.

    Two distinct paths because the rotation primitive is platform-
    specific (see issue #2856):

    * Wayland (x86 under cage): push the new transform with
      ``wlr-randr``. The compositor sends a resize event to its
      surfaces; Qt's wayland QPA picks it up and re-lays out the
      webview in-place. No process restart needed.

    * linuxfb (every Pi board): the Qt linuxfb plugin only reads
      ``QT_QPA_PLATFORM=linuxfb:rotation=N`` at QPA init, so a live
      angle change requires a fresh AnthiasViewer process. Terminate
      it; the next ``asset_loop`` tick sees ``browser.is_alive()`` as
      false and calls ``load_browser()``, which spawns it with the
      updated env.

    No-op when the on-disk angle matches what we last applied, so
    unrelated ``reload`` traffic (asset edits, etc.) doesn't blank
    the screen.
    """
    global _last_applied_rotation, _rotation_bounce_pending
    global _touch_rotation_restart_pending
    rotation = _rotation_value()
    if rotation == _last_applied_rotation:
        return

    logger.info(
        'Screen rotation changed: %d -> %d',
        _last_applied_rotation,
        rotation,
    )

    # Touch is turned with the screen by a libinput calibration matrix
    # the start script writes into the touchscreen's udev entry, and
    # libinput only reads it when the device is added. Restart the
    # viewer so the start script rewrites it for the new angle (the
    # rotation itself is applied on the way back up). Handed to the
    # main thread like the linuxfb bounce below.
    if _touchscreen_attached():
        _last_applied_rotation = rotation
        _touch_rotation_restart_pending = True
        get_skip_event().set()
        return

    # Drop the cached media player on linuxfb only — VLC bakes the
    # transform filter into the instance at construction, so the new
    # angle only takes effect after we re-init.
    #
    # On Wayland (x86) we explicitly DO NOT call reset(): mpv's
    # wayland VO inherits the compositor transform from cage, so the
    # currently-playing video doesn't need to be restarted to honour
    # the new rotation. Calling reset() here would kill mpv mid-play
    # and the main thread's view_video() would sit blocked on the
    # asset's original ``duration`` skip_event with the screen on
    # the 'null' black image (Copilot review of #2882). VLC isn't
    # used on x86 at all (MediaPlayerProxy routes pi4-64/pi5/x86 to
    # MPVMediaPlayer), so there's no transform-filter rebuild reason
    # to reset() on Wayland either.
    if not _is_wayland_board():
        MediaPlayerProxy.reset()

    if _is_wayland_board():
        # Apply via wlr-randr from the subscriber thread directly:
        # wlr-randr is an out-of-process IPC call that doesn't touch
        # any state shared with the main thread. Only latch on
        # success so a transient failure (cage not ready, transient
        # wayland-socket hiccup) leaves us in "still needs to retry"
        # state — the next asset_loop tick (via
        # _retry_wayland_rotation_if_pending) or the next ``reload``
        # (asset edit, recheck, etc.) will see the mismatch and
        # retry. Without this guard a startup race could latch the
        # unrotated state permanently and only a user re-toggle
        # would recover.
        if _apply_wlr_transform(rotation):
            _last_applied_rotation = rotation
        else:
            logger.warning(
                'wlr-randr could not apply rotation %d on any output; '
                'will retry on the next asset_loop tick.',
                rotation,
            )
        return

    # linuxfb path — the webview needs to be respawned with the new
    # QT_QPA_PLATFORM env. browser.terminate() and current_browser_url
    # are owned by the main asset_loop thread (view_image/view_webpage
    # mutate them mid-D-Bus call), so we MUST NOT touch them from this
    # subscriber thread. Instead, latch the new rotation and raise a
    # ``_rotation_bounce_pending`` flag that the main thread consumes
    # via _consume_pending_rotation_bounce() at the top of asset_loop.
    # The skip_event wakes the main thread out of its current sleep so
    # the bounce happens promptly rather than after the current
    # asset's full duration elapses.
    _last_applied_rotation = rotation
    _rotation_bounce_pending = True
    get_skip_event().set()


def _maybe_reapply_dark_mode() -> None:
    """Respawn the webview when the operator toggled "Prefer dark mode".

    The preference is realised by the C++ webview reading the
    ANTHIAS_PREFER_DARK_MODE env var at launch and setting a Chromium
    blink flag before QtWebEngine initialises (see
    applyDarkModePreference in src/anthias_webview/src/main.cpp), so a
    live toggle only takes effect on a fresh process. Unlike rotation
    this applies to every board (linuxfb, eglfs and Wayland alike), so
    there's no platform branch: latch the new value and request a webview
    respawn that the main asset_loop thread performs.

    We piggy-back on ``_rotation_bounce_pending`` — despite the name it
    is simply the cross-thread "the main thread must terminate the webview
    so it respawns with fresh env" handoff, which is exactly what a
    dark-mode change needs too. ``_handle_reload`` runs on the subscriber
    thread, which must not touch ``browser`` directly (see
    _maybe_reapply_rotation), so the flag + skip_event is the only safe
    path.

    No-op when the on-disk value matches what the running webview was
    launched with, so unrelated ``reload`` traffic doesn't blank the
    screen.
    """
    global _last_applied_dark_mode, _rotation_bounce_pending
    prefer_dark = bool(settings['prefer_dark_mode'])
    if prefer_dark == _last_applied_dark_mode:
        return

    logger.info(
        'Prefer-dark-mode changed: %s -> %s',
        _last_applied_dark_mode,
        prefer_dark,
    )
    _last_applied_dark_mode = prefer_dark
    _rotation_bounce_pending = True
    get_skip_event().set()


def _cage_mirroring() -> bool:
    """Whether cage was launched for mirroring (``-m extend``)."""
    return os.environ.get(display_mirroring.CAGE_MIRRORING_ENV) == '1'


def _ensure_display_mirroring() -> None:
    """Overlay every output once per cage run when mirroring is on.

    Main thread only (load_browser and each asset_loop tick). Cheap
    once applied; until then it retries, since cage may not be
    answering wlr-randr yet at viewer startup.
    """
    global _mirror_applied
    if _mirror_applied or not _is_wayland_board() or not _cage_mirroring():
        return
    _mirror_applied = display_mirroring.apply_mirror()


def _maybe_restart_for_mirroring() -> None:
    """Relaunch cage when the operator toggled display mirroring.

    Cage picks which outputs it drives (``-m last`` or ``-m extend``)
    only at startup, so the setting can't be applied live. Runs on the
    subscriber thread, so it only raises the flag that
    ``_consume_pending_compositor_restart`` acts on in start_loop.
    """
    global _compositor_restart_pending
    if not _is_wayland_board():
        return
    if bool(settings['display_mirroring']) == _cage_mirroring():
        return
    _compositor_restart_pending = True
    get_skip_event().set()


def _consume_pending_compositor_restart() -> None:
    """Exit so the container restarts cage in the new mirroring mode.

    The viewer is cage's child, so its exit ends cage and the
    container's ``restart: always`` policy runs start_viewer.sh again,
    which reads the new setting before launching cage.
    """
    if not _compositor_restart_pending:
        return
    logger.warning(
        'Display mirroring turned %s; restarting the compositor to apply.',
        'on' if settings['display_mirroring'] else 'off',
    )
    sys.exit(0)


def _retry_wayland_rotation_if_pending() -> None:
    """Main-thread retry for an unsuccessful Wayland rotation apply.

    load_browser() at viewer startup tries to push the wlr-randr
    transform before AnthiasViewer spawns, but cage may not have
    fully come up at that point — its wayland socket can be missing
    or its compositor not yet listing outputs. The first apply
    returns False, load_browser() latches ``_last_applied_rotation
    = -1`` (sentinel for "needs retry"), and without this helper the
    display would stay unrotated until the operator next changed the
    setting and triggered a `reload` (Copilot review of #2882).

    Called from asset_loop on every tick. The early-return guard
    means once the rotation has actually taken effect we drop back
    to zero overhead. Linuxfb is unaffected (env-var path is
    synchronous at QPA init, so it can't fail half-applied).
    """
    if not _is_wayland_board():
        return
    global _last_applied_rotation
    rotation = _rotation_value()
    if rotation == _last_applied_rotation:
        return
    if _apply_wlr_transform(rotation):
        _last_applied_rotation = rotation


def _kernel_has_connected_display() -> bool:
    """True when a DRM connector reports a strictly ``connected`` status.

    Broader than ``_kernel_has_bindable_display``: it does NOT require a
    populated ``modes`` list. The headless-boot wedge leaves a real,
    plugged-in display ``connected`` with an *empty* mode list — cage
    holds the output disabled so the kernel never re-read its EDID
    (validated on the Pi 5, issue 3239). A container restart makes cage
    re-enumerate DRM and the EDID then gets read, so a connected display
    is worth one recovery restart even before its modes appear.

    Matched as strict ``connected`` (not the looser "not disconnected"
    used for bindability) so the ``Writeback`` connector — ``unknown``
    status, always modeless — never counts as a display to recover.
    """
    for status_path in glob('/sys/class/drm/*/status'):
        try:
            with open(status_path) as status_file:
                if status_file.read().strip() == 'connected':
                    return True
        except OSError:
            continue
    return False


def _recovery_state_path() -> str:
    return path.join(settings.get_configdir(), '.wayland_recovery')


def _current_boot_id() -> str:
    """A value stable within a boot and different across reboots.

    Prefers the kernel's per-boot UUID. If that's unreadable, falls back
    to ``btime`` (boot time in epoch seconds) from ``/proc/stat``, which
    also changes on every reboot — so the per-boot restart cap still
    resets on a real reboot rather than a stale '' persisting and pinning
    a give-up forever. '' only if nothing identifying can be read.
    """
    try:
        with open('/proc/sys/kernel/random/boot_id') as boot_id_file:
            boot_id = boot_id_file.read().strip()
        if boot_id:
            return boot_id
    except OSError:
        pass
    try:
        with open('/proc/stat') as stat_file:
            for line in stat_file:
                if line.startswith('btime '):
                    return 'btime:' + line.split()[1]
    except (OSError, IndexError):
        pass
    return ''


def _recovery_restarts_this_boot() -> int:
    """Recovery restarts recorded for the *current* boot, else 0.

    A boot_id mismatch (real reboot), a missing/corrupt file, or any read
    error all read as 0 — fail toward allowing a recovery, never toward a
    permanently dark screen.
    """
    try:
        with open(_recovery_state_path()) as state_file:
            state = json.load(state_file)
        if state.get('boot_id') == _current_boot_id():
            return int(state.get('restarts', 0))
    except (OSError, ValueError, TypeError):
        pass
    return 0


def _record_recovery_restart() -> bool:
    """Persist an incremented boot-scoped restart count.

    Returns False if it could not be written — the caller then must NOT
    restart, so a filesystem we cannot record against can never become an
    unbounded restart loop.
    """
    state = {
        'boot_id': _current_boot_id(),
        'restarts': _recovery_restarts_this_boot() + 1,
    }
    try:
        with open(_recovery_state_path(), 'w') as state_file:
            json.dump(state, state_file)
        return True
    except OSError as exc:
        # WARNING, once per episode. The viewer keeps running; it only
        # loses this one self-heal, and the watchdog asks again on every
        # tick, so an ERROR here filed a Sentry event every ~30s for a
        # config dir the viewer user could not write (ANTHIAS-70). The
        # ownership itself is fixed in start_viewer.sh.
        global _recovery_persist_failed_logged
        if not _recovery_persist_failed_logged:
            logger.warning(
                'could not persist wayland recovery counter, so not '
                'restarting to recover the display: %s',
                exc,
            )
            _recovery_persist_failed_logged = True
        return False


def _reset_recovery_restarts() -> None:
    """Clear the recovery budget once the wedge is gone (a display bound,
    or nothing connected). Only writes when there is something to clear,
    to avoid churning the file every healthy tick."""
    global _recovery_gave_up_logged, _recovery_persist_failed_logged
    _recovery_gave_up_logged = False
    _recovery_persist_failed_logged = False
    if _recovery_restarts_this_boot() == 0:
        return
    try:
        with open(_recovery_state_path(), 'w') as state_file:
            json.dump(
                {'boot_id': _current_boot_id(), 'restarts': 0}, state_file
            )
    except OSError as exc:
        logger.debug('could not clear wayland recovery counter: %s', exc)


def _kernel_has_bindable_display() -> bool:
    """True when the kernel exposes a display the compositor could bind.

    A DRM connector is *bindable* when its ``status`` is anything other
    than ``disconnected`` (or empty/unreadable) AND it has a non-empty
    ``modes`` list — a display is attached and EDID was read, so cage has
    a mode to drive. Both are kernel DRM sysfs files under
    ``/sys/class/drm/<connector>/`` (the viewer container shares the host
    sysfs, so they're visible in-container).

    Status is matched as "not disconnected" rather than "== connected"
    on purpose: some HDMI bridges report ``unknown`` for a real display,
    and bin/start_viewer.sh's own ``eglfs_has_display`` already treats
    ``unknown`` as present. Keying off ``connected`` alone would miss
    those and prevent the watchdog from ever self-healing. The mode-list
    check is what actually gates bindability, so the looser status match
    is safe.

    A connector present with an *empty* mode list is handled separately,
    by the watchdog, via ``_kernel_has_connected_display`` plus a bounded
    restart: on a Wayland board that empty list is usually the wedge
    itself (cage blocked the EDID re-read), and the restart re-reads it.
    This function stays the strict "EDID modes are readable right now"
    check — the watchdog treats that as bindable without spending recovery
    budget. The ``Writeback`` connector (``unknown`` status, always empty
    modes) fails both checks and is left alone.
    """
    for status_path in glob('/sys/class/drm/*/status'):
        try:
            with open(status_path) as status_file:
                status = status_file.read().strip()
        except OSError:
            continue
        if status in ('disconnected', ''):
            continue
        modes_path = path.join(path.dirname(status_path), 'modes')
        try:
            with open(modes_path) as modes_file:
                if modes_file.read().strip():
                    return True
        except OSError:
            continue
    return False


def _cage_output_probe() -> str:
    """Probe whether cage currently owns any output.

    Returns one of:
      * ``'has-output'`` — cage lists at least one connector (bound,
        enabled or not).
      * ``'no-output'`` — wlr-randr ran cleanly and listed nothing, i.e.
        cage genuinely has zero outputs.
      * ``'unknown'`` — wlr-randr itself could not be run: missing binary,
        nonzero exit, or the 5s timeout (e.g. under sustained QtWebEngine
        GPU load). The caller MUST treat this as "can't tell", never as
        "no output" — escalating a tooling failure to a container restart
        would blank a healthy, displaying board.

    Deliberately separate from ``_wlr_output_names``, which collapses both
    the ``'no-output'`` and ``'unknown'`` cases to ``[]``. That's fine for
    the rotation/power callers (they only ever degrade to a no-op) but
    wrong for the watchdog, which restarts the container on the
    difference.
    """
    try:
        result = subprocess.run(
            ['wlr-randr'],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (FileNotFoundError, subprocess.SubprocessError) as exc:
        logger.debug('wlr-randr unavailable for output probe: %s', exc)
        return 'unknown'
    if result.returncode != 0:
        logger.debug(
            'wlr-randr output probe exit %d: %s',
            result.returncode,
            result.stderr,
        )
        return 'unknown'
    for line in result.stdout.splitlines():
        # A connector block's first line starts at column 0; indented
        # lines are that connector's properties (see _wlr_output_names).
        if line and not line[0].isspace():
            return 'has-output'
    return 'no-output'


def _wayland_output_watchdog() -> None:
    """Self-heal a headless-boot display wedge on Wayland (cage) boards.

    Cage enumerates DRM connectors once at startup. Boot it with no
    connected+enabled output (display off / unplugged / slow to sync)
    and it binds zero wl_outputs — then never recovers when the display
    later appears, because the viewer container has no udev to deliver
    the hotplug uevent to wlroots. Validated on the Pi 5 testbed: after
    a headless boot the kernel reports HDMI ``connected`` (with EDID
    modes) but cage still has no output and the screen stays black until
    the container is restarted.

    eglfs/linuxfb boards get this recovery for free — Qt exits non-zero
    when there's no framebuffer and Docker's ``restart: always`` policy
    recreates the process, which re-enumerates the display. Cage does
    NOT exit on zero output; it runs headless forever. So replicate the
    eglfs behaviour explicitly: when a Wayland board has no wl_output
    while a display is connected, and that state persists past
    WAYLAND_OUTPUT_GRACE_S, exit non-zero so the container restarts and
    cage re-enumerates the now-present display. The restart is also what
    forces the kernel to re-read EDID, so a display that powered on after
    a headless boot — ``connected`` but with an empty mode list, because
    cage held the output disabled — recovers too (issue 3239).

    Crash-loop safety is the load-bearing part. Restarts are capped per
    boot at WAYLAND_MAX_RECOVERY_RESTARTS: a real display binds on the
    first restart and clears the count, but a connector we can never bind
    (dead cable, a display asserting hotplug but never delivering EDID)
    would otherwise churn forever. After the cap we log once and stay
    quiet for the rest of the boot, so a failed display can't keep the
    SoC warm through an unattended 8h. The budget is boot-scoped (a real
    reboot starts fresh) and cleared the moment a display binds or nothing
    is connected. Three further guards avoid spurious restarts: the
    ``Writeback`` connector never counts (it's ``unknown`` + modeless);
    ``_cage_output_probe`` returning ``'unknown'`` (wlr-randr missing /
    nonzero / 5s timeout under GPU load) is a no-op, never a restart; and
    the grace window rides out cage's brief startup socket race.
    """
    global _headless_wedge_since, _recovery_gave_up_logged
    if not _is_wayland_board():
        return

    # Cheap sysfs check first (before the wlr-randr subprocess): is there
    # a display worth recovering at all? Either a bindable connector
    # (EDID modes readable now) or a strictly-``connected`` one whose
    # modes are still empty — the headless-boot wedge. Nothing connected
    # is a headless unit: clear the timer AND the recovery budget so a
    # display plugged in later gets a fresh set of attempts.
    if not (_kernel_has_bindable_display() or _kernel_has_connected_display()):
        _headless_wedge_since = None
        _reset_recovery_restarts()
        return

    # A display is present — did cage actually bind it? Only a definitive
    # "cage lists zero outputs" is a wedge. 'has-output' is healthy;
    # 'unknown' means wlr-randr itself failed — treat as "can't tell" and
    # no-op rather than restarting a display that is probably fine. Either
    # non-wedge reading ends the episode: clear the timer and the budget.
    if _cage_output_probe() != 'no-output':
        _headless_wedge_since = None
        _reset_recovery_restarts()
        return

    # Wedge: a display is present but cage bound no output. Start (or
    # continue) the grace timer; act only once it's clear cage will not
    # bind the output on its own.
    now = monotonic()
    if _headless_wedge_since is None:
        _headless_wedge_since = now
        logger.warning(
            'Display present but cage has no wl_output; will restart to '
            're-enumerate if this persists past %ss.',
            WAYLAND_OUTPUT_GRACE_S,
        )
        return
    if now - _headless_wedge_since < WAYLAND_OUTPUT_GRACE_S:
        return

    # Persisted past the grace. Restart to recover — but only up to the
    # per-boot cap, so a connector we can never bind can't loop.
    restarts = _recovery_restarts_this_boot()
    if restarts >= WAYLAND_MAX_RECOVERY_RESTARTS:
        if not _recovery_gave_up_logged:
            logger.error(
                'Display still not bound after %d recovery restarts this '
                'boot; giving up until it binds, is unplugged, or the '
                'device reboots — not restarting further, to avoid a loop.',
                restarts,
            )
            _recovery_gave_up_logged = True
        return
    if not _record_recovery_restart():
        # The restart count could not be persisted (unwritable counter),
        # so the per-boot cap can't be enforced — refuse to restart rather
        # than risk an unbounded loop.
        return
    # WARNING, not ERROR: this is the recovery *working*. The Sentry
    # logging integration promotes ERROR records to events, so logging a
    # successful self-heal at ERROR filed a Sentry issue on every
    # recovery and made designed behaviour indistinguishable from a
    # failure (GH #3265). The give-up-after-cap branch above stays at
    # ERROR — that is the point where recovery has failed and a human is
    # genuinely needed.
    logger.warning(
        'Cage has had no wl_output for %.0fs while a display is connected '
        '(headless-boot wedge). Exiting so the container restarts and '
        're-enumerates the display (recovery restart %d/%d).',
        now - _headless_wedge_since,
        restarts + 1,
        WAYLAND_MAX_RECOVERY_RESTARTS,
    )
    sys.exit(1)


def _touchscreen_attached() -> bool:
    """True when the start script found a touchscreen (SIRI-2498)."""
    for entry in glob(TOUCH_UDEV_GLOB):
        try:
            with open(entry) as fh:
                if 'E:ID_INPUT_TOUCHSCREEN=1' in fh.read().splitlines():
                    return True
        except OSError:
            continue
    return False


def _publish_touchscreen_attached() -> None:
    """Tell telemetry whether this screen has a touchscreen."""
    try:
        touch_stats.set_touchscreen_attached(r, _touchscreen_attached())
    except Exception as exc:
        logger.debug('Could not publish touchscreen state: %s', exc)


def _record_touch_stat(field: str, amount: int = 1) -> None:
    """Count a touch event for telemetry, unless it is opted out."""
    if settings['analytics_opt_out']:
        return
    try:
        touch_stats.record(r, field, amount)
    except Exception as exc:
        logger.debug('Could not record touch stat %s: %s', field, exc)


def _record_touch_session(seconds: float) -> None:
    """Count one visitor's use of an interactive page for telemetry."""
    if settings['analytics_opt_out']:
        return
    try:
        touch_stats.record_session(r, seconds)
    except Exception as exc:
        logger.debug('Could not record touch session: %s', exc)


def _consume_touch_rotation_restart() -> None:
    """Main-thread half of the touch-rotation handoff: exit so the
    container restarts and the start script re-calibrates touch for the
    new rotation. ``restart: always`` brings the viewer straight back."""
    if not _touch_rotation_restart_pending:
        return
    logger.info(
        'Rotation changed with a touchscreen attached; restarting the '
        'viewer so touch turns with the screen.'
    )
    sys.exit(0)


def _consume_pending_rotation_bounce() -> None:
    """Main-thread half of the linuxfb rotation handoff.

    Called from ``asset_loop`` at the top of each tick. If the
    subscriber set ``_rotation_bounce_pending``, terminate the
    AnthiasViewer process here — on the same thread that owns it —
    so the next view_image/view_webpage sees ``browser.is_alive()``
    return false and respawns it via ``load_browser()`` with the
    updated rotation env. Clearing ``current_browser_url`` defeats
    the value-comparison short-circuit so the fresh webview actually
    gets a loadPage/loadImage on its first asset.

    The wait inside ``_terminate_webview`` is what makes that handoff
    work, and a bare ``terminate()`` here used to skip it. SIGTERM only
    *requests* the exit: measured on a Pi 5, AnthiasViewer takes ~16 ms
    to go, while the gap to the first view_*() is a flag check, a cheap
    no-op watchdog and one ``stat`` of the asset DB — well under a
    millisecond. So ``is_alive()`` still answered True, no respawn
    happened, and the loadImage went out over D-Bus to a process on its
    way down. It came back as the NoReply that ``_send_to_webview``
    catches, which does recover — but only after blocking the asset_loop
    thread, and starving ``watchdog()``, for however long the dying peer
    takes to drop off the bus. The spawn budget is the same either way
    (``view_image`` / ``view_webpage`` pass the same inline limits that
    the error path uses); what waiting buys is skipping the round trip
    to a doomed peer and the stall behind it. Every operator rotation
    and dark-mode change took that route.

    Waiting also puts a SIGKILL behind the SIGTERM. A webview wedged
    badly enough to ignore SIGTERM previously kept the name
    ``anthias.viewer`` with the flag already cleared — the setting then
    never applied at all, and the orphan is precisely the stale owner
    that refuses the next spawn registration.
    """
    global _rotation_bounce_pending, current_browser_url
    if not _rotation_bounce_pending:
        return
    _rotation_bounce_pending = False
    logger.info('Consuming pending rotation bounce on main thread')
    if browser is not None:
        # Never raises, and bounded by BROWSER_TERMINATE_GRACE_SECONDS —
        # the same call _send_to_webview already makes on this thread.
        _terminate_webview(browser)
    current_browser_url = None


def _skip_if_current_asset_inactive() -> None:
    """Cut short the current rotation if the displayed asset is gone.

    Issue #2430: deleting or deactivating an asset that's currently on
    screen would only take effect after its full ``duration`` elapsed —
    a 1-hour image kept showing for the rest of the hour. The server
    publishes ``reload`` on every mutation; here we check whether the
    asset we're displaying is still active, and pop the ``skip_event``
    if not so ``asset_loop`` advances on the next tick. Playlist
    refresh itself happens inside ``get_next_asset`` via the existing
    ``get_db_mtime`` short-circuit, so we don't touch ``scheduler``
    state from the subscriber thread — we only signal.

    Two cases, deliberately not treated the same:

    * The row is **gone**. ``delete_asset_with_file`` unlinks the media
      alongside the row, so whatever is on screen is already detached
      from anything the operator can still manage. Always skip.

    * The row still exists but is no longer active — disabled, removed
      from the playlist, or outside its date / day / time window. The
      content is still valid, so whether cutting the rotation short is
      right depends on how the operator curates the playlist. Honour
      ``settings['skip_deactivated_asset']``: on (default, the #2430
      behaviour) skips immediately; off lets the asset finish the
      rotation it already started and simply not come round again,
      which is what the playlist stays consistent with either way —
      ``get_next_asset`` rebuilds from the DB on the next tick.
    """
    if scheduler is None:
        return
    current_id = scheduler.current_asset_id
    if not current_id:
        return
    try:
        asset = Asset.objects.filter(asset_id=current_id).first()
    except Exception:
        logger.exception(
            'reload: failed to check current asset %s; skipping skip-decision',
            current_id,
        )
        return

    if asset is None:
        logger.info(
            'Current asset %s was deleted; signalling skip', current_id
        )
        get_skip_event().set()
        return

    if asset.is_active():
        return

    if not settings['skip_deactivated_asset']:
        logger.info(
            'Current asset %s left the playlist; letting it finish its '
            'rotation (skip_deactivated_asset is off)',
            current_id,
        )
        return

    logger.info(
        'Current asset %s is no longer active; signalling skip',
        current_id,
    )
    get_skip_event().set()


def _asset_is_displayable(asset: dict[str, Any]) -> bool:
    """Decide whether to play an asset this rotation.

    The reachability of remote URLs is owned by the server (a celery
    beat task refreshes ``Asset.is_reachable`` on a 15-min cadence and
    the ``/api/v2/assets/<id>/recheck`` endpoint covers on-demand
    re-validation). The viewer used to call ``url_fails`` itself on
    every play, but ffprobe on streams blocks the loop for up to 15s
    per rotation — so we trust the field instead and let the server
    own that work.

    Local files still get a filesystem check: the asset row's
    ``is_reachable`` is set against the celery worker's view of the
    filesystem, but assetdir is shared by volume so the answer is the
    same. Cheap, no roundtrip, mirrors prior behavior for local files.
    """
    if asset.get('skip_asset_check'):
        return True
    uri = asset.get('uri') or ''
    if _asset_is_local_file(asset):
        return path.isfile(uri)
    # Default to True so a row written before this field existed
    # (or by an older serializer that doesn't set it) doesn't get
    # silently skipped.
    if bool(asset.get('is_reachable', True)):
        return True
    # An "unreachable" verdict is only evidence for as long as
    # something is still producing verdicts. Both refresh paths are
    # celery tasks -- the beat sweep and the recheck we ask for below
    # -- so a celery container that is down or crash-looping freezes
    # this field at False, and the asset is skipped for the rest of
    # the device's uptime even once the network is long back. The
    # device looks healthy throughout: the web UI still answers, and
    # the only trace is a single line in the viewer log. Reported from
    # the field, reproduced on the testbed (GH #3424).
    #
    # So fail open once the verdict goes stale, which is the same
    # choice the default above already makes when there is no verdict
    # at all. A page that fails to load is on the screen where someone
    # can see it; a page that never appears is not.
    return _reachability_verdict_is_stale(asset)


def _reachability_verdict_is_stale(asset: dict[str, Any]) -> bool:
    """True if nothing has re-probed this asset in a long time.

    ``last_reachability_check`` is written by the same celery tasks
    that write ``is_reachable``, so its age is a direct measure of
    whether those tasks are still running. A row that has never been
    probed carries no timestamp and counts as stale: there is no
    verdict to trust in that case either.
    """
    checked_at = asset.get('last_reachability_check')
    if checked_at is None:
        return True
    try:
        age = (timezone.now() - checked_at).total_seconds()
    except TypeError:
        # A hand-crafted row could hold a naive datetime, which can't
        # be subtracted from an aware one. Treat an unusable timestamp
        # as no timestamp rather than letting it take the screen down.
        logger.warning(
            'Unusable last_reachability_check on asset %s; '
            'treating its reachability verdict as stale',
            asset.get('asset_id'),
        )
        return True
    return bool(age > REACHABILITY_STALE_AFTER_S)


def _asset_is_local_file(asset: dict[str, Any]) -> bool:
    uri = asset.get('uri') or ''
    return uri.startswith('/')


def _trigger_asset_recheck(asset_id: str | None) -> None:
    """Ask the server to re-probe an asset we couldn't display.

    Best-effort: a failure here just means the asset stays marked
    unreachable until the next periodic sweep, which is acceptable.
    The server-side task rate-limits per asset, so spamming this on
    every rotation through an unreachable asset is safe.
    """
    if not asset_id:
        return
    token = internal_auth_token(settings)
    if not token:
        logger.debug(
            'Skipping recheck for %s: internal token unavailable', asset_id
        )
        return
    try:
        # NOSONAR (S5332): viewer talks to anthias-server over plain
        # HTTP per CLAUDE.md (TLS is opt-in via the Caddy sidecar that
        # bin/enable_ssl.sh installs as a compose override). The
        # production compose templates set LISTEN=anthias-server in the
        # viewer container's environment, so this resolves to the
        # in-stack service hostname; the settings.py default of
        # 127.0.0.1 only kicks in for non-compose deployments. Either
        # way the URL never crosses a network boundary on a default
        # deploy.
        response = requests.post(
            f'http://{LISTEN}:{PORT}/api/v2/assets/{asset_id}/recheck',  # NOSONAR
            timeout=2,
            allow_redirects=False,
            headers={INTERNAL_AUTH_HEADER: token},
        )
    except requests.RequestException as e:
        logger.debug('Failed to trigger recheck for %s: %s', asset_id, e)
        return

    if response.status_code != 202:
        # 404 means the row was deleted between scheduler refresh and
        # this call — the recheck is moot. Anything else (a 5xx, or a
        # 401/302 if the endpoint ever gets re-decorated with @authorized)
        # means the recheck didn't actually enqueue. Log at debug so the
        # operator can see the chain is silently broken without spamming
        # the loop on every rotation past the unreachable asset.
        logger.debug(
            'Recheck request for %s returned unexpected status %s',
            asset_id,
            response.status_code,
        )


def asset_loop(scheduler: Any) -> None:
    global _empty_playlist_logged, _unavailable_asset_logged
    # Anchor for the per-asset wait; see ``_seconds_until``. It must be
    # the first thing in the tick so the wait absorbs everything below.
    tick_start = monotonic()
    # Issue #2856 — consume any pending rotation bounce queued by the
    # subscriber thread BEFORE we do anything else this tick. The
    # subscriber can only set the flag (it doesn't own ``browser`` or
    # ``current_browser_url``); the actual terminate + URL reset have
    # to happen on this thread so they don't race a concurrent
    # view_image / view_webpage mid-D-Bus call. The next view_*
    # invocation below will see browser.is_alive()==False and
    # respawn via load_browser() with the updated rotation env.
    _consume_pending_rotation_bounce()
    _consume_touch_rotation_restart()

    # Push the mirrored layout if the attempt in load_browser() raced
    # cage's startup. No-op once applied or when mirroring is off.
    _ensure_display_mirroring()

    # Issue #2856 — and retry the Wayland rotation if the boot-time
    # attempt in load_browser() raced cage's wayland-socket setup.
    # Cheap early-return when nothing's pending.
    _retry_wayland_rotation_if_pending()

    # Self-heal a headless-boot display wedge (Wayland/cage): if cage
    # came up with no output but a display is now connected, restart so
    # it re-enumerates the display. Cheap no-op on healthy/non-Wayland
    # boards. See _wayland_output_watchdog().
    _wayland_output_watchdog()

    # The WiFi setup portal outranks the playlist. A device showing
    # this screen has no network, so whatever it would otherwise play
    # is either a local file nobody can change or a URL that will not
    # load -- and the passphrase for the setup access point exists
    # nowhere else a user can reach. Checked here rather than handled
    # as a viewer command because the trigger is on the host, outside
    # any container that can publish to Redis.
    if _wifi_setup_active:
        _show_wifi_setup_screen()
        sleep(EMPTY_PL_DELAY)
        return

    # The portal has just come down, which on the path this exists for
    # means someone picked a network on their phone and the device
    # joined it. Show them where it landed. See
    # ``_wifi_setup_splash_pending``.
    if _wifi_setup_splash_pending:
        _show_post_wifi_setup_splash()
        return

    asset = scheduler.get_next_asset()

    if asset is None:
        # Log the *transition* into an empty playlist, not every tick.
        # In production the docker journald driver feeds a volatile
        # journal capped at ~10% of /run — about 15 MB on an 800 MB
        # board — and this line plus its sibling below emitted ~1250
        # lines/hour on a wholly idle device, evicting crash
        # diagnostics inside ~8 hours (GH #3268). The steady state
        # carries no information; the edges do.
        if not _empty_playlist_logged:
            logger.info(
                'Playlist is empty. Sleeping for %s seconds between '
                'checks; will log again when an asset appears.',
                EMPTY_PL_DELAY,
            )
            _empty_playlist_logged = True
        view_image(STANDBY_SCREEN)
        skip_event = get_skip_event()
        skip_event.clear()
        if skip_event.wait(timeout=EMPTY_PL_DELAY):
            # Skip was triggered, continue immediately to next iteration
            logger.info('Skip detected during empty playlist wait, continuing')
        else:
            # Duration elapsed normally, continue to next iteration
            pass

    elif _asset_is_displayable(asset):
        if _empty_playlist_logged:
            logger.info('Playlist is no longer empty; resuming rotation.')
            _empty_playlist_logged = False
        # A playable asset means whatever was unavailable is no longer the
        # thing blocking rotation, so let the next failure speak up again.
        _unavailable_asset_logged = None
        name, mime, uri = asset['name'], asset['mimetype'], asset['uri']
        interactive = False
        # Both waits below feed this into ``threading.Event.wait``,
        # where an out-of-range timeout raises OverflowError and
        # crash-loops the whole viewer (Sentry ANTHIAS-3E). The API
        # rejects such values on write, but a pre-existing row must
        # not take the screen down.
        duration = clamp_duration(asset['duration'])
        deadline = tick_start + duration
        logger.info('Showing asset %s (%s)', name, mime)
        logger.debug('Asset URI %s', uri)
        watchdog()

        # Effective SSL policy for this asset: the C++ webview should
        # skip certificate verification when the operator disabled it
        # device-wide (settings['verify_ssl'] off) OR opted this asset
        # out (Asset.skip_ssl_verify). Only images and web pages route
        # through the webview's cert-verifying stacks
        # (QNetworkAccessManager / QWebEngine); video plays via FFmpeg,
        # which doesn't verify self-signed certs, so it needs no flag.
        skip_ssl = (not settings['verify_ssl']) or bool(
            asset.get('skip_ssl_verify')
        )

        if 'image' in mime:
            view_image(uri, skip_ssl_verify=skip_ssl)
        elif 'web' in mime:
            # Per-asset auto-refresh — feature #2813. ``metadata`` is a
            # JSONField (defaults to {}); the column was historically
            # nullable so be defensive. Anything non-int / out-of-range
            # is rejected on write by the v2 serializer + the page-form
            # handler, but a hand-crafted DB row could still slip a
            # garbage value through, so clamp on read here too via the
            # shared helper. The C++ webview's setReloadInterval also
            # clamps, but doing it here means we don't pay the D-Bus
            # round-trip for an obviously bogus value.
            metadata = asset.get('metadata') or {}
            interval = clamp_refresh_interval(
                metadata.get('refresh_interval_s')
            )
            # Per-asset custom request headers (#2215). Sanitised on read
            # for the same reason as the interval: a hand-crafted DB row
            # could hold junk, and the C++ interceptor trusts what it's
            # handed, so this is the last gate before the wire.
            headers = normalize_asset_headers(metadata.get('headers'))
            interactive = is_interactive(metadata)
            allowed_sites = normalize_allowed_sites(
                metadata.get('allowed_sites')
            )
            view_webpage(
                uri,
                reload_interval_s=interval,
                nocache=bool(asset.get('nocache')),
                headers=headers,
                skip_ssl_verify=skip_ssl,
                interactive=interactive,
                allowed_sites=allowed_sites,
            )
        elif 'video' in mime or 'streaming' in mime:
            # ``'video' or 'streaming' in mime`` parses as ``'video'
            # or ('streaming' in mime)`` — the truthy literal short-
            # circuits and the branch runs for every mimetype, making
            # the ``else: Unknown MimeType`` arm below unreachable.
            view_video(uri, duration, deadline)
        else:
            logger.error('Unknown MimeType %s', mime)

        if interactive:
            _wait_interactive(
                deadline,
                clamp_idle_timeout(
                    (asset.get('metadata') or {}).get('idle_timeout_s')
                ),
            )
        elif 'image' in mime or 'web' in mime:
            timeout = _seconds_until(deadline)
            logger.info('Sleeping for %.1f of %ss', timeout, duration)
            skip_event = get_skip_event()
            skip_event.clear()
            if _wait_or_wake(timeout):
                # Skip was triggered, continue immediately to next iteration
                logger.info('Skip detected, moving to next asset immediately')
            else:
                # Duration elapsed normally, continue to next asset
                pass

    else:
        # Same journal-budget problem as the empty-playlist arm above, but
        # worse: this one loops on a 0.5s wait, so a single unreachable
        # asset emitted ~7180 lines/hour (measured on the arm64 testbed) —
        # roughly 5x the idle-playlist rate this change set out to fix, and
        # enough on its own to evict crash diagnostics from the ~15 MB
        # volatile journal. Log once per distinct asset, then stay quiet
        # until the offender changes (GH #3268).
        # The playlist is NOT empty here — there is an asset, it just
        # isn't displayable — so clear the empty-playlist latch. Without
        # this, "empty -> unavailable asset appears -> empty again" left
        # the latch stuck and the notice was never logged again: exactly
        # the permanently-silent failure the latch is supposed to avoid.
        # Caught on the armhf testbed.
        _empty_playlist_logged = False
        asset_key = f'{asset.get("asset_id")}:{asset["uri"]}'
        if _unavailable_asset_logged != asset_key:
            logger.info(
                'Asset %s at %s is not available, skipping. Will stay quiet '
                'about this one until a different asset is unavailable.',
                asset['name'],
                asset['uri'],
            )
            _unavailable_asset_logged = asset_key
        if not _asset_is_local_file(asset):
            _trigger_asset_recheck(asset.get('asset_id'))
        skip_event = get_skip_event()
        skip_event.clear()
        if skip_event.wait(timeout=0.5):
            # Skip was triggered, continue immediately to next iteration
            logger.info(
                'Skip detected during asset unavailability wait, continuing'
            )
        else:
            # Duration elapsed normally, continue to next iteration
            pass


def setup() -> None:
    global HOME, browser_bus
    HOME = getenv('HOME')
    if not HOME:
        logger.error('No HOME variable')

        # Alternatively, we can raise an Exception using a custom message,
        # or we can create a new class that extends Exception.
        sys.exit(1)

    # Skip event is now handled via threading instead of signals
    signal(SIGALRM, sigalrm)

    load_settings()
    load_browser()

    bus = pydbus.SessionBus()
    try:
        browser_bus = bus.get('anthias.viewer', '/Anthias')
    except Exception as exc:
        # The flaky armv7 Qt5 init crash can strike in the gap between
        # the D-Bus handshake (which made load_browser() return) and
        # this bus.get — the name is already released again, pydbus
        # raises ServiceUnknown, and without this handler the GError
        # escapes main() and turns one process crash into a container
        # restart loop (Sentry ANTHIAS-3). Same webview-gone detection
        # and respawn-then-retry-once contract as _send_to_webview;
        # we're still at startup, so spend the generous budget.
        if not _is_webview_gone_error(exc):
            raise
        logger.warning(
            'AnthiasViewer died between handshake and bus.get (%s); '
            'respawning and retrying once: %s',
            _describe_dead_webview(),
            exc,
        )
        if browser is not None:
            _terminate_webview(browser)
        load_browser()
        try:
            browser_bus = bus.get('anthias.viewer', '/Anthias')
        except Exception as retry_exc:
            # The retry budget is spent and the GError is about to
            # escape main(). It names only the D-Bus symptom, so leave
            # the respawned webview's own account of how it died next
            # to it — otherwise the container restarts with no record
            # of the cause (Sentry ANTHIAS-3).
            if _is_webview_gone_error(retry_exc):
                logger.warning(
                    'Respawned AnthiasViewer also died before bus.get (%s)',
                    _describe_dead_webview(),
                )
            raise
    # MPVMediaPlayer calls AnthiasViewer's playVideo / stopVideo
    # slots via this same proxy now that video lives in-process
    # (issue #2904). Inject after load_browser so the proxy is
    # already bound to the running AnthiasViewer; load_browser
    # would otherwise race the D-Bus name registration.
    _media_player_module.set_browser_bus(browser_bus)
    # Give the media player the same webview-gone respawn wrapper the
    # image/page paths use, so a video-play D-Bus call hitting a
    # crashed webview self-heals instead of logging ERROR and leaving
    # the screen dark (#3027 / Sentry ANTHIAS-1A).
    _media_player_module.set_send_to_webview(_send_to_webview)


def start_loop() -> None:

    logger.debug('Entering infinite loop.')
    while True:
        # Settings changes must restart cage even while playback is paused
        # or blanked, when asset_loop is not called.
        _consume_pending_compositor_restart()
        if loop_is_stopped:
            # Paint black once from the main thread (the owner of the
            # webview / current_browser_url). Guard on the URL so we
            # don't re-call view_image() — and re-log "Current url ..."
            # at INFO — on every 0.1s tick while blanked (Copilot).
            if display_blanked and current_browser_url != BLACK_SCREEN:
                view_image(BLACK_SCREEN)
            sleep(0.1)
            continue

        asset_loop(scheduler)


DISPLAY_RESOLUTION_KEY = 'viewer:display_resolution'
DISPLAY_RESOLUTION_INTERVAL_S = 60
DISPLAY_RESOLUTION_TTL_S = 180

# SMART sampling cadence. Hourly because none of it moves faster than
# that -- wear is a months-long trend and power-on hours tick once an
# hour by definition -- and because each sample is an ATA/NVMe command
# to a device that may already be struggling. Comfortably inside
# smart.TTL_S so an ordinary slow sample never expires the fact.
SMART_INTERVAL_S = 3600


def _publish_display_resolution_once() -> None:
    """One reporter tick — detect the resolution and write it to Redis.

    Never raises: the reporter thread must survive any single failed
    tick and try again on the next one.
    """
    try:
        value = detect_screen_resolution()
        if value:
            r.set(
                DISPLAY_RESOLUTION_KEY,
                value,
                ex=DISPLAY_RESOLUTION_TTL_S,
            )
    except redis.exceptions.ConnectionError as exc:
        # Redis being briefly unreachable (container recycle, compose
        # startup before its DNS name resolves) is an expected state,
        # not a crash — the next tick retries and the key's TTL
        # semantics already make the System Info card fall back
        # gracefully. Warning, not exception: an ERROR-level log with
        # a traceback would land in Sentry (ANTHIAS-M / ANTHIAS-H).
        logger.warning(
            'publish_display_resolution skipped, redis unreachable '
            '(will retry): %s',
            exc,
        )
    except Exception:
        logger.exception('publish_display_resolution failed')


def _publish_display_resolution_loop() -> None:
    """Background reporter — write the active display resolution to
    Redis on a 1-minute cadence with a 3-minute TTL.

    The TTL serves as a liveness signal: if the viewer crashes or the
    HDMI output goes away, the key expires and the System Info card
    automatically falls back to the operator-configured resolution
    from anthias.conf rather than showing stale data.
    """
    import threading

    def tick() -> None:
        while True:
            _publish_display_resolution_once()
            sleep(DISPLAY_RESOLUTION_INTERVAL_S)

    t = threading.Thread(
        target=tick, name='display-resolution-reporter', daemon=True
    )
    t.start()


def _publish_smart_loop() -> None:
    """Background reporter -- sample SMART and publish it for the server.

    anthias-server renders the storage card but cannot read SMART: the
    ioctl needs privilege it deliberately does not have, and on Balena
    it cannot be handed the device node at all. This container is
    ``privileged: true`` everywhere, so it does the reading. Same
    division of labour as CEC (see anthias_server/lib/cec_client.py),
    but published as a plain Redis fact rather than answered over the
    request-reply bus, because SMART moves over hours and the server
    reads it during a page render.

    The disk is whichever one backs the data directory, resolved the
    same way the server resolves it, so the two cannot disagree about
    which device they are describing.
    """
    import threading

    def tick() -> None:
        while True:
            try:
                # settings.get_configdir() rather than letting probe()
                # fall back to $HOME. HOME is /data in every compose
                # template and survives start_viewer.sh's `sudo -E -u
                # viewer` (verified on the x86 testbed), so the two
                # agree today -- but resolving the disk the server
                # reports on must not hinge on an env var surviving a
                # shell script. anthias-celery passes the same thing
                # to the storage watcher for the same reason.
                facts = storage_health.probe(settings.get_configdir())
                disk = facts.get('disk')
                # Only ever a real answer on SATA/NVMe. SD and eMMC
                # have their own registers and smartctl has nothing to
                # say about them, so most of the fleet skips this.
                if disk and facts['media']['kind'] == 'disk':
                    smart.publish(r, smart.collect(f'/dev/{disk}'))
            except Exception:
                # A diagnostic must never take the viewer down; the
                # display pipeline matters more.
                logger.warning('Could not sample SMART', exc_info=True)
            sleep(SMART_INTERVAL_S)

    t = threading.Thread(target=tick, name='smart-reporter', daemon=True)
    t.start()


#: Set to check the display clock now rather than at the next tick:
#: after a backend selection, or when ``nec_clock_sync`` changes.
_display_clock_wake = Event()
#: ``nec_clock_sync`` as the clock loop last saw it.
_display_clock_enabled: bool | None = None


def _display_clock_due() -> bool:
    """Whether the clock loop has a Sharp/NEC display to keep in step."""
    return (
        bool(settings['nec_clock_sync'])
        and not _display_backend_selecting.is_set()
        and display_backend.active().name == 'nec'
    )


def _display_clock_tick() -> float:
    """One clock check, if due. Returns seconds until the next one."""
    global _display_clock_enabled
    _display_clock_enabled = bool(settings['nec_clock_sync'])
    if not _display_clock_due():
        return display_clock.INTERVAL_S
    try:
        outcome = display_clock.sync(
            # A wake (switch turned off, a new selection) cuts the wait
            # for the minute boundary short and cancels the correction.
            sleep=_display_clock_wake.wait,
            still_due=lambda: (
                not _display_clock_wake.is_set() and _display_clock_due()
            ),
        )
        return display_clock.next_delay(outcome)
    except Exception:
        # The display pipeline matters more than the display's clock.
        logger.exception('Could not check the display clock')
        return display_clock.INTERVAL_S


def _display_clock_step() -> None:
    """One check, then the wait for the next.

    The wake is cleared before the check, not after the wait: one that
    lands while a check runs stays set, so the wait returns at once and
    the next check sees what changed.
    """
    _display_clock_wake.clear()
    delay = _display_clock_tick()
    _display_clock_wake.wait(delay)


def _display_clock_loop() -> None:
    """Background thread keeping a Sharp/NEC display's clock in step
    (``lib/display_clock``): at startup, then about hourly, and right
    away when a selection or a settings change asks for it."""

    def run() -> None:
        while True:
            _display_clock_step()

    Thread(target=run, name='display-clock', daemon=True).start()


def _maybe_wake_display_clock() -> None:
    """Check the clock now when ``nec_clock_sync`` was just turned on or
    off; other reloads (asset edits...) leave the line alone."""
    if (
        _display_clock_enabled is not None
        and bool(settings['nec_clock_sync']) != _display_clock_enabled
    ):
        _display_clock_wake.set()


def _show_wifi_setup_screen() -> None:
    """Put the WiFi setup page on the display.

    ``view_webpage`` short-circuits on an unchanged URL, so calling
    this on every tick of the setup loop costs nothing after the first
    one -- which is what lets asset_loop stay a plain top-of-tick
    check with no state of its own to get out of step.
    """
    global _wifi_setup_logged

    if not _wifi_setup_logged:
        logger.info(
            'WiFi setup portal is up; showing the setup screen until it '
            'comes down.'
        )
        _wifi_setup_logged = True

    view_webpage(HOTSPOT_PAGE_URL)


def _show_post_wifi_setup_splash() -> None:
    """Consume one replay and coalesce portal cycles while it is visible."""
    global _wifi_setup_splash_pending, _wifi_setup_splash_showing

    with _wifi_setup_splash_lock:
        _wifi_setup_splash_showing = True
        _wifi_setup_splash_pending = False
    try:
        get_skip_event().clear()
        if loop_is_stopped or _wifi_setup_active:
            return
        _hold_post_wifi_setup_splash()
    finally:
        with _wifi_setup_splash_lock:
            _wifi_setup_splash_showing = False


def _wait_post_wifi_setup_splash(seconds: float) -> bool:
    """Wait for the splash, yielding promptly to playback commands or setup."""
    deadline = monotonic() + seconds
    while True:
        if loop_is_stopped or _wifi_setup_active:
            return False
        remaining = deadline - monotonic()
        if remaining <= 0:
            return True
        if get_skip_event().wait(
            timeout=min(remaining, POST_WIFI_SETUP_ADDRESS_POLL_S)
        ):
            return False


def _hold_post_wifi_setup_splash() -> None:
    """Replay the boot splash once, after a setup portal has ended.

    The portal going down is not the device being online: it still
    has to join the chosen network and get a lease, and a fixed
    ``SPLASH_DELAY`` started here spent most of itself on "Detecting
    network" (GH #3411). So the page goes up at once, is held until an
    address the user can reach the device on appears, and the full
    ``SPLASH_DELAY`` starts from there. The wait is capped at
    ``POST_WIFI_SETUP_ADDRESS_TIMEOUT_S``, and ends early if the portal
    comes back up -- which is what a failed join looks like -- so the
    setup screen is never held off by it.
    """
    if not settings['show_splash']:
        return

    logger.info(
        "WiFi setup finished; showing the splash page so the device's "
        'address is visible.'
    )
    view_webpage(SPLASH_PAGE_URL)
    shown_at = monotonic()

    while not _post_wifi_setup_addresses():
        if _wifi_setup_active:
            logger.info(
                'WiFi setup portal is back up before the device got an '
                'address; returning to the setup screen.'
            )
            return
        if monotonic() - shown_at >= POST_WIFI_SETUP_ADDRESS_TIMEOUT_S:
            logger.warning(
                'No address %ss after WiFi setup finished; leaving the '
                'splash page.',
                POST_WIFI_SETUP_ADDRESS_TIMEOUT_S,
            )
            return
        if not _wait_post_wifi_setup_splash(POST_WIFI_SETUP_ADDRESS_POLL_S):
            return

    # The page stops polling for addresses on its own after a while.
    # An address that turned up near or after that point would never be
    # painted, so load the page again; nocache is what gets it past
    # view_webpage's unchanged-URL short-circuit.
    if (
        monotonic() - shown_at
        >= SPLASH_PAGE_IP_POLL_WINDOW_S - 2 * POST_WIFI_SETUP_ADDRESS_POLL_S
    ):
        view_webpage(SPLASH_PAGE_URL, nocache=True)

    logger.info(
        'Device has an address after WiFi setup; showing it for %ss.',
        SPLASH_DELAY,
    )
    _wait_post_wifi_setup_splash(SPLASH_DELAY)
    # No explicit repaint here: returning hands the display straight to
    # the next asset_loop tick, which paints the playlist or standby as
    # it finds them. main()'s trailing view_image() exists because it is
    # covering the gap before the loop starts; there is no such gap here.


def _post_wifi_setup_addresses() -> list[str]:
    """Addresses the device can be reached on, as the splash shows them.

    Asks the endpoint the splash page itself polls rather than reading
    interfaces from here: it is what decides which addresses the page
    will paint, it already drops link-local ones and anything that is
    not on a wired or wireless interface, and this container cannot see
    the host's interfaces on balena anyway. What it cannot know once
    the portal is gone is the portal's own address, still lingering in
    a lagging cache, so that is dropped here; loopback and unspecified
    addresses are dropped for the same reason -- nobody can reach the
    device on them.

    Empty on any failure: the caller keeps waiting, bounded by its cap.
    """
    try:
        response = requests.get(NETWORK_IP_ADDRESSES_URL, timeout=5)
        response.raise_for_status()
        payload = response.json()
    except (requests.exceptions.RequestException, ValueError):
        return []

    urls = payload.get('ip_addresses') if isinstance(payload, dict) else None
    if not isinstance(urls, list):
        return []

    reachable = []
    for url in urls:
        if not isinstance(url, str):
            continue
        host = urlparse(url).hostname
        try:
            address = ipaddress.ip_address(host or '')
        except ValueError:
            continue
        if (
            address.is_loopback
            or address.is_link_local
            or address.is_unspecified
            or host == _wifi_setup_portal_gateway
        ):
            continue
        reachable.append(url)
    return reachable


def _poll_wifi_setup_once() -> None:
    """One tick of the wifi-setup reporter. Never raises."""
    global _wifi_setup_active, _wifi_setup_logged
    global _wifi_setup_splash_pending

    answered = True

    try:
        response = requests.get(WIFI_SETUP_STATUS_URL, timeout=5)
        response.raise_for_status()
        payload = response.json()
        # Not `payload.get(...)` directly: a 200 carrying a list or a
        # bare string parses fine and then raises AttributeError on
        # .get, which escapes this handler and leaves the previous
        # value in place — stranding the display on a setup screen,
        # the one outcome this function exists to prevent.
        active = isinstance(payload, dict) and bool(payload.get('active'))
        if active:
            _remember_portal_gateway(payload)
    except (requests.exceptions.RequestException, ValueError):
        # A server that is restarting, or a body that isn't JSON,
        # must not strand the display on a setup screen for a portal
        # that is long gone. Treating an unanswered question as "no
        # portal" fails towards playing content, which is the job.
        active = False
        answered = False

    if _wifi_setup_active and not active:
        logger.info('WiFi setup portal is down; resuming normal playback.')
        _wifi_setup_logged = False
        # Only on an answer. An unreachable server drops the setup
        # screen (above, deliberately) but says nothing about a portal
        # having finished — and the splash it would queue is served by
        # the very server that just failed to answer, so a restart
        # would trade the setup screen for a blank page.
        if answered:
            with _wifi_setup_splash_lock:
                if not _wifi_setup_splash_showing:
                    _wifi_setup_splash_pending = True

    _wifi_setup_active = active


def _remember_portal_gateway(payload: dict[str, Any]) -> None:
    """Keep the live portal's address for after it has gone.

    See ``_wifi_setup_portal_gateway``. A server too old to report it
    leaves the last known value alone.
    """
    global _wifi_setup_portal_gateway

    gateway = payload.get('gateway')
    if isinstance(gateway, str) and gateway:
        _wifi_setup_portal_gateway = gateway


def _wifi_setup_poll_interval(since_start: float) -> float:
    """Seconds until the reporter next asks whether the portal is up.

    Quick for the first few minutes after the viewer starts, which is
    when a first boot with no network raises the portal and somebody is
    waiting at the screen for the passphrase; the idle pace after that.
    See ``WIFI_SETUP_BOOT_POLL_INTERVAL_S``.
    """
    if since_start < WIFI_SETUP_BOOT_POLL_WINDOW_S:
        return WIFI_SETUP_BOOT_POLL_INTERVAL_S
    return WIFI_SETUP_POLL_INTERVAL_S


def _hold_boot_splash() -> None:
    """Show the boot splash for ``SPLASH_DELAY``, unless setup is needed.

    The boot splash used to be a plain ``sleep(SPLASH_DELAY)``, and
    asset_loop -- the only thing that puts the WiFi setup screen up --
    does not run until it is over. On a first boot with no network the
    portal is typically up well inside that minute, so the person who
    just plugged the screen in watched "Detecting network" with the
    passphrase they needed already generated and nowhere to be seen.
    Every viewer restart during first boot paid it again.

    The splash has nothing to offer such a device anyway: with no
    network it has no address to show. So hand over as soon as the
    portal is up; the reporter thread sets the flag this reads.
    """
    deadline = monotonic() + SPLASH_DELAY
    while not _wifi_setup_active:
        remaining = deadline - monotonic()
        if remaining <= 0:
            return
        sleep(min(remaining, BOOT_SPLASH_WIFI_CHECK_S))
    logger.info(
        'WiFi setup portal came up during the boot splash; cutting the '
        'splash short to show the setup screen.'
    )


def _wifi_setup_watch_loop() -> None:
    """Background reporter -- track whether the WiFi setup portal is up.

    The portal is Screenly-Labs/wifi-connect running in its own
    host-networked container (see the compose templates). Nothing about
    it is visible from in here: it has no API this process could call,
    it writes its QR to a volume whose contents say nothing about
    whether the access point is currently broadcasting, and the address
    that does say so is on a host interface this container cannot see.
    anthias-server can answer the question -- it already resolves the
    host's addresses for the splash page -- so this asks it.

    Polled rather than pushed because both ends of a push would have to
    be invented: wifi-connect has no hook to fire and the host has no
    Anthias process in the path on balena.
    """
    import threading

    started_at = monotonic()

    def tick() -> None:
        while True:
            try:
                _poll_wifi_setup_once()
            except Exception:
                # A reporter must never take the viewer down.
                logger.warning(
                    'Could not read WiFi setup status', exc_info=True
                )
            sleep(_wifi_setup_poll_interval(monotonic() - started_at))

    t = threading.Thread(target=tick, name='wifi-setup-reporter', daemon=True)
    t.start()


def _publish_cec_availability() -> None:
    """Tell anthias-server whether this device has a CEC adapter.

    The server gates its settings UI and its display-power endpoint on
    this, and cannot answer it itself — it has no CEC device nodes. It is
    published as a Redis fact rather than answered over the request-reply
    bus because it gates a page render and must stay cheap; enumerating
    costs 0.0-0.1 ms per adapter, so doing it once at startup is ample.
    """
    try:
        adapters = cec.CecAdapter.enumerate()
        cec_client.publish_availability(bool(adapters))
        logger.info(
            'CEC: %d adapter(s) present: %s',
            len(adapters),
            ', '.join(f'{a.node} ({a.physical_address_str})' for a in adapters)
            or 'none',
        )
    except Exception:
        # Never let a CEC probe stop the viewer starting — it is a
        # peripheral feature and the display pipeline matters more.
        logger.warning('Could not publish CEC availability', exc_info=True)


def _select_display_backend() -> None:
    """Pick CEC or Sharp/NEC and tell anthias-server which.

    Runs after the CEC enumeration so ``none`` can be published when
    neither is usable. Never raises: display control is a peripheral
    feature and the display pipeline matters more. Lets display
    commands through once it is done, whatever it chose.
    """
    try:
        with _display_selection_lock:
            _select_display_backend_once()
    finally:
        _end_display_selection()


def _withdraw_display_backend() -> None:
    """Drop the previous run's published backend before commands arrive.

    Until ``_select_display_backend()`` publishes this run's choice, the
    server must not act on the last one (a stale ``nec`` would route
    power commands through the CEC default). A missing key reads as
    "not reported yet". Never raises.
    """
    try:
        display_backend.withdraw()
    except Exception:
        logger.warning('Could not withdraw the display backend', exc_info=True)


def _select_display_backend_once() -> None:
    global _display_config_applied
    # Noted first: a change that lands while this runs then still
    # differs, and is applied by the reload that announced it.
    _display_config_applied = display_config.current(settings)
    try:
        backend = display_backend.select()
        name = backend.name
        adapters = len(cec.CecAdapter.enumerate()) if name == 'cec' else 0
        if name == 'cec' and not adapters:
            # Publish ``none`` so the UI and REST hide CEC controls, but
            # keep CecBackend active: with no adapters it answers power
            # commands with (0, 0), so the scheduler still blanks the
            # screen locally. UnavailableBackend would make every
            # scheduled change on a plain monitor fail and retry.
            name = 'none'
        display_backend.publish(name)
    except Exception as exc:
        logger.warning('Could not select a display backend', exc_info=True)
        display_telemetry.report(
            exc, operation='select_backend', expected=False
        )
        display_telemetry.record_selection(
            {'backend': 'none', 'detection': 'failed'}
        )
        # Refuse commands rather than run them through whatever backend
        # was active before (the CEC default), which Redis would no
        # longer advertise.
        display_backend.set_unavailable()
        # Not applied, so the next reload tries again. Not ``None``,
        # which means the first selection is still to come.
        _display_config_applied = ()
        try:
            display_backend.publish('none')
        except Exception:
            logger.warning(
                'Could not clear display backend availability', exc_info=True
            )
        return
    # A newly chosen Sharp/NEC display gets its clock checked now.
    _display_clock_wake.set()
    # Logging only: a failure here must not change the published
    # backend or the one that answers commands.
    try:
        display_backend.log_selection(name, adapters)
    except Exception:
        logger.warning('Could not log the display selection', exc_info=True)
    if name == 'cec':
        # Claim now rather than at the next watcher tick.
        _cec_announce_wake.set()


#: How often the CEC announce watcher looks for an adapter to claim on.
#: Short, so a link that comes up is claimed within about this long: a
#: look is one enumeration (a few ioctls per adapter) and nothing else
#: when every adapter is already claimed.
CEC_ANNOUNCE_INTERVAL_S = 2.0

#: How soon the watcher looks again while a backend selection runs.
CEC_ANNOUNCE_DEFER_S = 0.5

#: Wakes the watcher early: set when CEC is (re)selected.
_cec_announce_wake = Event()


def _cec_announce_step(announced: dict[str, int]) -> bool:
    """Claim a CEC logical address as Anthias on each adapter that has
    gained a link since it was last claimed, so the TV can name this
    input.

    A TV builds its source list by asking each device for its name
    (``<Give OSD Name>``), and a Samsung does so after every power-on.
    Only a claimed address can answer. Once claimed, the kernel keeps
    the address and claims it again after the TV's hot-plug cycle on
    its own, so each adapter needs this once per physical address.

    ``announced`` maps a node to the physical address it was claimed
    at. Adapters are claimed one at a time, and only those that need
    it, so retrying one that fails never clears another's claim while
    its TV may be asking. An adapter whose link is down at startup is
    claimed when the link comes up; a busy bus or a failed claim is
    retried at the next step. A link that drops is not forgotten: the
    kernel restores that claim itself, and claiming again then would
    briefly drop the address just as the TV starts asking. An adapter
    that disappears altogether (a USB dongle unplugged, a driver
    reload) is forgotten, as its replacement comes up with no address
    claimed.

    Returns ``True`` when a backend selection is under way and the step
    should run again shortly, so the wake that selection sends is not
    spent on a step that could not act. Never raises: a TV without CEC
    is the normal case for plain monitors.
    """
    try:
        if _display_backend_selecting.is_set():
            return True
        if display_backend.active().name != 'cec':
            announced.clear()
            return False
        adapters = cec.CecAdapter.enumerate()
    except Exception as exc:
        logger.warning('Could not list CEC adapters; will retry: %s', exc)
        return False
    present = {a.node for a in adapters}
    for node in [n for n in announced if n not in present]:
        del announced[node]
    for adapter in adapters:
        node, address = adapter.node, adapter.physical_address
        if not adapter.has_link or announced.get(node) == address:
            continue
        try:
            claimed = cec.announce(node)
        except (cec.CecBusyError, TimeoutError) as exc:
            # The bus lock is process-wide, and a stalled ioctl keeps
            # holding it, so the remaining adapters would only wait out
            # the lock and fail the same way. Try them all next step.
            logger.info('CEC bus unavailable; will retry: %s', exc)
            break
        except Exception as exc:
            logger.warning(
                'Could not announce on CEC %s; will retry: %s', node, exc
            )
            continue
        if claimed:
            announced[node] = address
            logger.info(
                'CEC: announced as Anthias on %s (%s)',
                node,
                adapter.physical_address_str,
            )
        else:
            logger.info('CEC: could not claim on %s; will retry', node)
    return False


def _cec_announce_loop() -> None:
    """Background thread running ``_cec_announce_step``: when CEC is
    selected, then every ``CEC_ANNOUNCE_INTERVAL_S`` (every
    ``CEC_ANNOUNCE_DEFER_S`` while a selection is still running)."""
    announced: dict[str, int] = {}

    def run() -> None:
        while True:
            # Cleared before the step, so a wake sent while it runs
            # starts the next one at once rather than being lost.
            _cec_announce_wake.clear()
            deferred = _cec_announce_step(announced)
            _cec_announce_wake.wait(
                CEC_ANNOUNCE_DEFER_S if deferred else CEC_ANNOUNCE_INTERVAL_S
            )

    Thread(target=run, name='cec-announce', daemon=True).start()


def main() -> None:
    global scheduler

    setup()

    # Display commands wait for this run's backend; see
    # _display_backend_selecting.
    _begin_display_selection()
    _withdraw_display_backend()

    subscriber = ViewerSubscriber(
        r, commands, on_subscribed=_catch_up_settings
    )
    subscriber.daemon = True
    subscriber.start()

    _publish_cec_availability()

    _select_display_backend()

    _cec_announce_loop()

    _publish_touchscreen_attached()

    _publish_display_resolution_loop()

    _publish_smart_loop()

    _display_clock_loop()

    _wifi_setup_watch_loop()

    # This will prevent white screen from happening before showing the
    # splash screen with IP addresses.
    view_image(STANDBY_SCREEN)

    wait_for_server(SERVER_WAIT_TIMEOUT)

    # Scheduler() queries the asset table on construction, so the table
    # has to exist by now. wait_for_server() above does not establish
    # that — see wait_for_db_schema().
    wait_for_db_schema()

    scheduler = Scheduler()

    if settings['show_splash']:
        view_webpage(SPLASH_PAGE_URL)
        _hold_boot_splash()

    # We don't want to show splash page if there are active assets but all of
    # them are not available. Not when the setup portal is up, though:
    # asset_loop's first tick paints the setup screen, and a standby
    # frame in between is only a flash of the wrong thing.
    if not _wifi_setup_active:
        view_image(STANDBY_SCREEN)
        sleep(0.5)

    start_loop()
