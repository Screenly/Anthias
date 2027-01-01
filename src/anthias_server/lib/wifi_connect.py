"""Reading the state of the wifi-connect setup portal.

The portal itself is Screenly-Labs/wifi-connect running as the
``anthias-wifi-connect`` container (see the compose templates). It
publishes what a host application needs through ``--state-file``: one
atomic JSON write on the shared ``resin-data`` volume, mounted at
``/data`` here, carrying the SSID actually on the air, the per-run
passphrase, the join payload and the portal's address.

**``portal_active: true`` is the liveness signal.** wifi-connect writes
such a file once a run has committed to raising the access point and
removes it when the run ends, on every exit. (Since schema 2 the file
can also exist with ``portal_active: false`` and an ``unavailable``
reason, on a device that can never host a portal; see
``read_setup_unavailable``.) The ``--qr-output`` files are not used for
this: before 2026.12.0 they were written *before* the portal's own
preflight decided whether a portal was needed, so a device that turned
out to be online had them too. Newer releases publish them only once
the portal is going up and clean up stale ones, but a QR left behind by
an older image or a crash must still never put a setup screen on a
healthy device, so the state file stays the signal.

Two further signals, because a portal can stop without saying so.

``portal_is_up`` corroborates with something the kernel owns: the
portal runs with ``ipv4.method=manual``, so NetworkManager holds the
portal's gateway on the WiFi interface for as long as the access point
is up, and the server already resolves the host's addresses for the
splash page.

That resolver is host_agent on bare metal and the balena supervisor on
balena, and the two had to be confirmed separately. Measured on
balenaOS 2.83.18 in QEMU: with the address on an interface named
``wlan0`` the supervisor's ``/v1/device`` goes from ``10.0.2.15`` to
``10.0.2.15 192.168.42.1`` within about twelve seconds, and it filters
balena's own bridges (``balena0``, ``supervisor0``, ``resin-dns``) out
of that list. It is also a lagging cache -- it kept reporting the
address after the interface was deleted -- which is why it only ever
corroborates, and the state file below is the authority.

The file's **heartbeat** covers what that cannot. A portal killed with
``SIGKILL`` removes neither its state file nor its access point --
nothing tore anything down, so NetworkManager keeps holding the
gateway and the radio keeps broadcasting, and every signal outside the
file says a healthy portal is running. Measured on a Pi 5.
wifi-connect refreshes ``heartbeat_unix`` every
``heartbeat_interval_s`` while it runs, and one that has stopped
beating is a portal that has stopped running.

Anthias does not probe the portal's HTTP listener, and nothing here
should start: it is bound to the gateway address scoped to the
wireless device, specifically so that a setup portal cannot answer
over a customer's wired LAN. A packet from the Docker bridge arrives
on the wrong interface and is refused — measured on a Pi 5 as 200 from
the host and a connection failure from this container. That is why the
state file exists.
"""

import base64
import json
import logging
import time
from pathlib import Path
from typing import NamedTuple

logger = logging.getLogger(__name__)

# Where the portal is, when nothing has said otherwise.
#
# NOT the authority: --portal-gateway and --portal-listening-port are
# configurable, and wifi-connect publishes what it actually used in its
# state file. These are upstream's defaults, used only to describe a
# portal whose state file has not been read -- a device that has never
# raised one, or one running an image older than the field. Anything
# deciding about a LIVE portal takes the address from
# ``read_portal_state``.
#
# NOSONAR (S1313): upstream's default setup-AP address, not a
# deployment endpoint; it only exists while the device is its own AP.
DEFAULT_PORTAL_GATEWAY = '192.168.42.1'  # NOSONAR
DEFAULT_PORTAL_PORT = 8000
QR_DIRECTORY = Path('/data/hotspot')

QR_SVG_FILENAME = 'wifi-connect-qr.svg'
STATE_FILENAME = 'state.json'

PORTAL_URL = f'http://{DEFAULT_PORTAL_GATEWAY}:{DEFAULT_PORTAL_PORT}/'  # NOSONAR (S5332)

# The schema this code was written against. Upstream bumps it only for a
# removed field or one that changes meaning, and promises that added
# fields will not, so a higher number is read rather than refused: a
# screen that shows the passphrase is worth more than one that is
# correct about a version. 2 added the ``portal_active: false`` file
# read by ``read_setup_unavailable``; ``read_portal_state`` already
# refused it.
STATE_SCHEMA = 2

# How many missed beats before a state file is a leftover rather than a
# live portal. The interval itself comes from the file, so upstream can
# change its cadence without this going wrong; two spare beats is slack
# for a loaded device, and still notices a dead portal inside a minute.
_HEARTBEAT_GRACE_BEATS = 3

# Used only when a state file predates the heartbeat or omits it.
_DEFAULT_HEARTBEAT_INTERVAL_S = 15

# Cap on the state file we will read. It is ~400 bytes; this exists so a
# truncated or substituted file cannot be parsed into memory unbounded.
_MAX_STATE_BYTES = 64 * 1024

_MAX_SVG_BYTES = 256 * 1024

# What to tell the person in front of the screen, per wifi-connect
# ``code``. Phrased for the splash page, which is what a device in this
# state shows forever: it says what is wrong and the one thing they can
# do about it. An unknown code falls back to wifi-connect's own message.
_UNAVAILABLE_HINTS = {
    'ap-unsupported': (
        "This screen's WiFi adapter{adapter} can't create a setup network, "
        'so WiFi setup is not available. Connect an Ethernet cable, or use '
        'a WiFi adapter that supports access-point mode.'
    ),
    'no-wifi-device': (
        'No WiFi adapter was found, so WiFi setup is not available. '
        'Connect an Ethernet cable, or plug in a supported WiFi adapter.'
    ),
    'radio-blocked': (
        'WiFi is switched off on this device (rfkill or a hardware switch), '
        'so WiFi setup is not available. Unblock it, or connect an '
        'Ethernet cable.'
    ),
    'unmanaged': (
        'The WiFi adapter{adapter} is not managed by NetworkManager, so '
        'WiFi setup is not available. Connect an Ethernet cable.'
    ),
}


class PortalState(NamedTuple):
    """One portal run, as wifi-connect reported it."""

    ssid: str
    passphrase: str
    portal_url: str
    #: The address the portal is actually on, and the interface it is on
    #: there. Both come from the portal rather than from a constant here,
    #: because ``--portal-gateway`` and ``--portal-interface`` are the
    #: operator's to change -- and because the number alone does not
    #: identify it: ``192.168.42.1`` is an ordinary LAN address too.
    gateway: str
    interface: str


def _read_state_document(path: Path) -> dict[str, object] | None:
    """wifi-connect's state file as a JSON object, or ``None``.

    Shared by ``read_portal_state`` and ``read_setup_unavailable``: the
    same file answers both, told apart by ``portal_active``. Never
    raises; a missing file is the ordinary case.
    """
    try:
        # One bounded read rather than stat-then-read: the cap applies to
        # the bytes actually parsed, even if the file is replaced in
        # between (wifi-connect rewrites it atomically every heartbeat).
        with path.open('rb') as handle:
            raw = handle.read(_MAX_STATE_BYTES + 1)
        if len(raw) > _MAX_STATE_BYTES:
            logger.warning(
                'Ignoring %s: more than %s bytes is far larger than a '
                'portal state file.',
                path,
                _MAX_STATE_BYTES,
            )
            return None
        document = json.loads(raw.decode('utf-8'))
    except OSError:
        return None
    except ValueError:
        logger.warning('Could not parse %s as JSON.', path, exc_info=True)
        return None

    if not isinstance(document, dict):
        logger.warning('%s is not a JSON object.', path)
        return None
    return document


def read_portal_state(directory: Path | None = None) -> PortalState | None:
    """Read wifi-connect's state file.

    ``None`` when no portal run is live: either the file was never
    written (a device that has not been offline since the volume was
    created) or the run that wrote it has ended and removed it.

    Never raises. A missing file is the ordinary case, and a malformed
    one is worth a log line and a setup screen without credentials
    rather than a 500 on the only page a stranded device can show.
    """
    path = (directory or QR_DIRECTORY) / STATE_FILENAME
    document = _read_state_document(path)
    if document is None:
        return None

    # The field exists so that a partial or substituted file fails
    # closed: parsing is not the same as a portal being up.
    if document.get('portal_active') is not True:
        return None

    ssid = document.get('ssid')
    if not isinstance(ssid, str) or not ssid:
        logger.warning('%s carries no SSID.', path)
        return None

    # Null on an open access point, where there is nothing to show.
    passphrase = document.get('passphrase')
    if not isinstance(passphrase, str):
        passphrase = ''

    url = document.get('portal_url')
    if not isinstance(url, str) or not url:
        url = PORTAL_URL

    gateway = document.get('gateway')
    if not isinstance(gateway, str) or not gateway:
        gateway = DEFAULT_PORTAL_GATEWAY

    # Published since wifi-connect 2026.10.10. An older portal leaves it
    # empty, which callers read as "do not match on the interface".
    interface = document.get('interface')
    if not isinstance(interface, str):
        interface = ''

    if _heartbeat_is_stale(document):
        logger.warning(
            'Ignoring %s: the portal stopped refreshing its heartbeat, so '
            'the run that wrote it is gone.',
            path,
        )
        return None

    return PortalState(
        ssid=ssid,
        passphrase=passphrase,
        portal_url=url,
        gateway=gateway,
        interface=interface,
    )


class SetupUnavailable(NamedTuple):
    """Why wifi-connect cannot raise a setup portal on this device."""

    #: wifi-connect's stable identifier: ``ap-unsupported``,
    #: ``no-wifi-device``, ``unmanaged``, ``radio-blocked``, or one added
    #: later.
    code: str
    #: wifi-connect's own one-line English explanation, for logs.
    message: str
    interface: str | None
    driver: str | None
    #: What to show the person in front of the screen.
    hint: str

    def as_dict(self) -> dict[str, str | None]:
        return dict(self._asdict())


def read_setup_unavailable(
    directory: Path | None = None,
) -> SetupUnavailable | None:
    """Read wifi-connect's state file: is setup impossible here?

    The counterpart to ``read_portal_state`` for the runs that never
    get that far. An adapter whose driver cannot run as an access point
    (rtl8xxxu, Screenly-Labs/wifi-connect WIFI-CONNECT-C), no adapter,
    an unmanaged one or a blocked radio ends wifi-connect in preflight
    with exit 3 or 4. Since state file schema 2, that run writes the
    state file with ``portal_active: false`` and an ``unavailable``
    object saying why -- without it, the splash page promises WiFi
    setup instructions that never come.

    That file is left in place after the run: it describes the
    hardware, not a process, and wifi-connect removes or replaces it as
    soon as a run finds a radio able to host a portal. So there is no
    heartbeat to check.

    ``None`` when the file is absent, describes a portal, or is
    unusable -- and on every wifi-connect older than the field, which
    never writes it. Never raises, for the same reason as
    ``read_portal_state``.
    """
    path = (directory or QR_DIRECTORY) / STATE_FILENAME
    document = _read_state_document(path)
    if document is None:
        return None

    # A live portal's file says ``true`` here; anything but an explicit
    # ``false`` is not a claim that setup is impossible.
    if document.get('portal_active') is not False:
        return None

    unavailable = document.get('unavailable')
    if not isinstance(unavailable, dict):
        logger.warning('%s says no portal is up but not why.', path)
        return None

    code = unavailable.get('code')
    if not isinstance(code, str) or not code:
        logger.warning('%s carries no unavailable code.', path)
        return None

    def _text(key: str) -> str | None:
        value = unavailable.get(key)
        return value if isinstance(value, str) and value else None

    message = _text('message') or 'WiFi setup is not available.'
    interface = _text('interface')
    driver = _text('driver')

    return SetupUnavailable(
        code=code,
        message=message,
        interface=interface,
        driver=driver,
        hint=_hint(code, message, interface, driver),
    )


def _hint(
    code: str, message: str, interface: str | None, driver: str | None
) -> str:
    template = _UNAVAILABLE_HINTS.get(code)
    if template is None:
        # A code newer than this module: wifi-connect's sentence is
        # still better than a generic one.
        first = message[:1].upper() + message[1:]
        return f'{first.rstrip(".")}. Connect an Ethernet cable to continue.'

    details = ', '.join(
        part
        for part in (interface, f'driver {driver}' if driver else None)
        if part
    )
    return template.format(adapter=f' ({details})' if details else '')


def _heartbeat_is_stale(document: dict[str, object]) -> bool:
    """Has the portal that wrote this file stopped running?

    A portal killed hard enough cannot remove its own state file, and
    on that path NetworkManager is left holding the access point -- so
    the radio, the gateway address and the file all still say a portal
    is up while nothing serves the page. The heartbeat is the only
    thing that separates the two.

    A file with no heartbeat at all is trusted: it was written by a
    wifi-connect older than the field, where presence was the whole
    contract, and refusing it would blank the setup screen on a device
    whose portal is running perfectly well.
    """
    beat = document.get('heartbeat_unix')
    if not isinstance(beat, int):
        return False

    interval = document.get('heartbeat_interval_s')
    if not isinstance(interval, int) or interval <= 0:
        interval = _DEFAULT_HEARTBEAT_INTERVAL_S

    # A clock that jumped forward (NTP landing on a device that booted
    # with no RTC -- every Pi) makes a live beat look ancient. Nothing
    # here can tell that from a dead portal, and the address check is
    # the backstop for the one tick it takes the next beat to land.
    return time.time() - beat > interval * _HEARTBEAT_GRACE_BEATS


def read_qr_svg(directory: Path | None = None) -> str | None:
    """Read the rendered join QR, for inlining into the setup page.

    Inlined rather than served as a file so the page is one request:
    the viewer renders it on a device that by definition has no network
    worth waiting on, and a second round trip to the same container is
    a second chance to show a broken-image icon.
    """
    path = (directory or QR_DIRECTORY) / QR_SVG_FILENAME
    try:
        if path.stat().st_size > _MAX_SVG_BYTES:
            logger.warning(
                'Ignoring %s: %s bytes is far larger than a join QR.',
                path,
                path.stat().st_size,
            )
            return None
        return path.read_text(encoding='utf-8')
    except OSError:
        return None


def read_qr_data_uri(directory: Path | None = None) -> str | None:
    """The join QR as a ``data:`` URI, for an ``<img src>``.

    Still one request, but the SVG is drawn as an image rather than
    parsed into the page, so anything other than paths and rects in the
    file (a script, a handler, a link) has nothing to run in.
    """
    svg = read_qr_svg(directory)
    if svg is None:
        return None
    encoded = base64.b64encode(svg.encode('utf-8')).decode('ascii')
    return f'data:image/svg+xml;base64,{encoded}'


def portal_is_up(node_ip: str, gateway: str) -> bool:
    """Is the setup access point live right now?

    Takes the raw whitespace-separated address string host_agent and
    the balena supervisor both publish, plus the address the portal
    says it is on. NetworkManager adds it when the access point goes up
    and removes it when it comes down, so this follows the portal
    exactly with no timeout to tune.

    ``gateway`` is passed in rather than read from a constant because
    ``--portal-gateway`` is the operator's to change; it comes from the
    portal's own state file.
    """
    return bool(gateway) and gateway in node_ip.split()


def strip_portal_gateway(node_ip: str, gateway: str | None) -> str:
    """Drop the setup access point's address from a host address list.

    While the portal is up, its gateway is a real address on this host
    and every address resolver reports it. It is not an address anyone
    should be told to manage the device on, though: it exists only for
    the duration of the setup flow and disappears the moment the device
    joins a network. The splash page's "open this on your phone" list is
    strictly worse for carrying it.

    ``gateway`` is ``None`` when no portal run is live, and then nothing
    is stripped. That matters more than it looks: the address is only
    special while a portal owns it. ``192.168.42.1`` is an ordinary LAN
    address otherwise, and a device sitting on a 192.168.42.0/24 network
    that happened to be handed ``.1`` would have hidden its real address
    from its own operator -- on a network where nothing was wrong.
    """
    if not gateway:
        return node_ip

    return ' '.join(token for token in node_ip.split() if token != gateway)
