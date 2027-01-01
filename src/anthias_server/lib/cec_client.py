"""Server-side client for display control, which the viewer executes.

The viewer answers with whichever backend is active — HDMI-CEC or a
Sharp/NEC display's own control protocol (``display_backend``). The
reasoning below was written for CEC and applies unchanged to the
Compute Module UART a Sharp/NEC display is driven over: that too is
reachable only from the privileged viewer.

Why the viewer owns the hardware
--------------------------------
``/dev/cec*`` is reachable from the **viewer** container on every board
and every deployment, because it is ``privileged: true`` in all three
compose templates — including both balena ones. anthias-server and
anthias-celery are not privileged and are handed no CEC devices.

Passing the nodes into those two containers works on the plain
docker-compose install (an on-device step can enumerate the host's
``/dev/cec*`` before ``up``), but **cannot** be made to work on balena:
the compose file is baked into the release from a workstation, nothing
on-device can enumerate the host, and a statically listed node that
turns out to be absent stops the container from starting at all. Since
balena support is a requirement, the hardware access lives in the one
container that already has it everywhere.

Measured consequences, all to the good:

  * **No device passthrough anywhere.** The compose templates need no
    ``devices:`` entries for server/celery, so there is no OTA upgrade
    risk and no board-specific casing.
  * **The Pi 2 works.** Verified on the testbed: server and celery see
    no CEC node at all, while the viewer sees ``/dev/cec0`` with a live
    physical address (1.0.0.0) and transmits in 465 ms. That board could
    never have worked through the server.
  * server and celery stay unprivileged and gain no device access.

The cost is that CEC depends on the viewer being up. That is already
true of the local blank/unblank fallback, and a wedged viewer is a
much louder problem than display power.

Transport is the existing request-reply bus: publish
``<command>&<correlation-id>`` on the ``anthias.viewer`` channel and
BLPOP the reply — the same mechanism the v1 ``current_asset_id``
endpoint uses.
"""

import logging
import uuid
from typing import Any

import redis.exceptions

from anthias_common.errors import ReplyTimeoutError
from anthias_common.utils import connect_to_redis
from anthias_server.lib import cec, display_errors, lg, necpd, samsung
from anthias_server.lib.cec import PowerStatus, RemoteKey
from anthias_server.settings import ReplyCollector, ViewerPublisher

logger = logging.getLogger(__name__)

#: Redis key the viewer writes at startup describing whether this device
#: has any CEC adapter. Read directly rather than round-tripped, because
#: ``available()`` gates a settings-page render and must stay cheap.
CEC_AVAILABLE_KEY = 'cec:available'

#: Slack over the viewer's worst case, to cover the two Redis hops.
_BUS_SLACK_S = 3

#: Reply budget, derived from the viewer's own worst case rather than
#: guessed. Giving up while the viewer is still working would surface a
#: fault that is not one — the exact conflation this feature exists to
#: remove — so this must always exceed ``cec.MAX_OPERATION_S``.
#:
#: Typical is nowhere near it: 79 ms on a board with no live link,
#: 430 ms for a real transmit, 3.2 s for the slowest measured query
#: (Pi 2, Cortex-A7). The budget only bites when an adapter wedges.
#:
#: This is a real bound only because ``ReplyCollector`` carries the pop
#: on a connection sized for it. On redis-py's defaults the same 15s
#: budget took 58.0s — see ``settings.ReplyCollector._blocking_connection``
#: for how that ran ``get_display_power`` into its hard time limit.
REPLY_TIMEOUT_MS = int(
    (
        max(
            cec.MAX_OPERATION_S,
            necpd.MAX_OPERATION_S,
            samsung.MAX_OPERATION_S,
            lg.MAX_OPERATION_S,
        )
        + _BUS_SLACK_S
    )
    * 1000
)

# Queries and commands share a budget: both fan out across every live
# adapter under the same per-adapter guard, so their worst cases are
# identical even though a command's typical case is much faster.
QUERY_TIMEOUT_MS = REPLY_TIMEOUT_MS
COMMAND_TIMEOUT_MS = REPLY_TIMEOUT_MS

#: Redis key the viewer writes at startup naming the active backend
#: (``display_backend.BACKEND_KEY``; repeated here so the server does
#: not import the viewer-side module).
BACKEND_KEY = 'display_control:backend'

#: A Sharp/NEC snapshot is ~40 commands at 9600 baud. Each normally
#: answers in tens of milliseconds; a display that stops answering
#: halfway costs one command timeout, as the snapshot stops there.
#: Covers the wire-lock wait plus the snapshot deadline
#: (``necpd._LOCK_WAIT_S + necpd.SNAPSHOT_TIMEOUT_S``), and stays below
#: ``settings.REPLY_TTL_S`` so the reply outlives the wait.
DIAGNOSTICS_TIMEOUT_MS = 60_000


class ViewerUnavailableError(Exception):
    """The viewer did not answer, so nothing was done.

    Deliberately distinct from "the display did not answer": callers
    that latch state must retry rather than record a command as
    delivered.
    """

    #: For ``display_errors.describe``. The exception's own text is for
    #: the log.
    cause = display_errors.Cause.VIEWER

    def message(self) -> str:
        """What to tell the operator."""
        return str(display_errors.describe('', self.cause))


class ViewerBusyError(ViewerUnavailableError):
    """The viewer answered, but was already using the display. Nothing
    was sent."""

    cause = display_errors.Cause.BUSY


class UnsupportedOperationError(Exception):
    """The active display backend cannot do this (remote keys, input
    switching)."""


class DisplayCommandError(Exception):
    """The viewer answered, but the display backend reported an error.

    Nothing is known to have reached the display (for Sharp/NEC: the
    port would not open, the display did not answer, or the
    configuration is invalid). Like ``ViewerUnavailableError``, callers
    that latch state must retry rather than record the command as
    delivered. ``reply`` is the viewer's, naming the cause.
    """

    def __init__(self, reply: dict[str, Any]) -> None:
        self.reply = reply
        super().__init__(f'the viewer reported {reply.get("error")}')

    def message(self) -> str:
        """What to tell the operator."""
        return str(
            display_errors.from_reply(self.reply)
            or display_errors.describe('', '')
        )


def _read_key(key: str) -> str | None:
    # Scoped to redis faults rather than a blanket ``except Exception``.
    # This GET is the *first* thing ``get_display_power`` does, under a
    # 30s soft limit and a later hard one, and celery delivers the soft
    # signal once — as a plain ``Exception`` subclass. A blanket arm
    # swallowed it here, so the task's own
    # ``except SoftTimeLimitExceeded`` never ran, the task carried on
    # into its next redis call, and the hard limit SIGKILLed the pool
    # child. That is why #3063's soft limit never actually stopped the
    # ANTHIAS-A / 9 / B / 1Q quartet: the handler it added could not be
    # reached. The window is not theoretical — redis-py 8.1's defaults
    # (socket_timeout=5, Retry(retries=10)) put a blackholed redis at
    # ~59s for this single GET, measured on the x86 testbed.
    #
    # Matched by exception type rather than by re-raising celery's,
    # because the viewer imports this module and its image ships no
    # celery (the ``viewer`` dependency group in pyproject.toml).
    # ``RedisError`` covers every redis-py failure including the
    # connection/timeout pair, and ``OSError`` covers a socket error
    # raised before redis-py wraps it.
    try:
        raw = connect_to_redis().get(key)
    except (redis.exceptions.RedisError, OSError) as exc:
        logger.warning('Could not read %s: %s', key, exc)
        return None
    if raw is None:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode('utf-8', errors='replace')
    return str(raw)


def backend() -> str | None:
    """The viewer's display-control backend: ``cec``, ``nec``,
    ``samsung``, ``lg``, ``none``, or ``None`` when it has not reported
    (older viewer, still starting).
    """
    return _read_key(BACKEND_KEY)


def available() -> bool:
    """Whether this device has any way to control its display.

    Reads the facts the viewer publishes at startup instead of asking
    it, because this gates the settings-page render. A missing key means
    "the viewer has not reported yet" and is treated as unavailable —
    the controls appear once it has.

    True for a Sharp/NEC, Samsung or LG display the viewer found, or
    for any CEC adapter. The backend key decides when it is set: the viewer
    publishes ``cec`` only after finding an adapter, and ``none`` when
    there is no display control or selection failed, so a left-over
    ``cec:available`` can neither hide nor show the controls against
    it. That key is only consulted when the backend key is missing, for
    viewers that predate it.
    """
    active = backend()
    if active in ('nec', 'samsung', 'lg', 'cec'):
        return True
    if active == 'none':
        return False
    return _read_key(CEC_AVAILABLE_KEY) == '1'


def _ask(command: str, timeout_ms: int) -> dict[str, Any]:
    """Send a request-reply command to the viewer and return its reply."""
    correlation_id = uuid.uuid4().hex
    try:
        ViewerPublisher.get_instance().send_to_viewer(
            f'{command}&{correlation_id}'
        )
        reply = ReplyCollector.get_instance().recv_json(
            correlation_id, timeout_ms
        )
    except ReplyTimeoutError as exc:
        raise ViewerUnavailableError(
            f'viewer did not answer {command} within {timeout_ms}ms'
        ) from exc
    if not isinstance(reply, dict):
        raise ViewerUnavailableError(
            f'malformed reply to {command}: {reply!r}'
        )
    return reply


def power_reading() -> tuple[PowerStatus, dict[str, Any]]:
    """Ask the viewer for the aggregated display power state. Returns
    it with the whole reply, whose ``error`` says why there is none."""
    reply = _ask('display_power_status', QUERY_TIMEOUT_MS)
    raw = reply.get('status')
    try:
        return PowerStatus(str(raw)), reply
    except ValueError:
        logger.warning('Viewer reported unknown CEC status %r', raw)
        return PowerStatus.ERROR, reply


def power_status() -> PowerStatus:
    """The aggregated display power state."""
    return power_reading()[0]


def set_power(on: bool) -> tuple[int, int]:
    """Ask the viewer to drive every live adapter on or off.

    Returns ``(acknowledged, attempted)``, matching the device-layer
    contract so callers do not care where the work happened. Raises
    ``ViewerUnavailableError`` when nothing was attempted (no reply, or
    the bus was busy) and ``DisplayCommandError`` when the backend
    reported an error.
    """
    command = 'display_on' if on else 'display_off'
    return _command_result(_ask(command, COMMAND_TIMEOUT_MS))


def press_key(key: RemoteKey) -> tuple[int, int]:
    """Ask the viewer to press a remote key on every live adapter.

    Returns and raises like ``set_power``, plus ``UnsupportedOperationError``
    when the backend has no remote keys.
    """
    reply = _ask(f'display_key_{RemoteKey(key)}', COMMAND_TIMEOUT_MS)
    if reply.get('unsupported'):
        raise UnsupportedOperationError(str(reply.get('error') or ''))
    return _command_result(reply)


def switch_input() -> tuple[int, int]:
    """Ask the viewer to switch every display to this device's input.

    Returns and raises like ``press_key``.
    """
    reply = _ask('display_input', COMMAND_TIMEOUT_MS)
    if reply.get('unsupported'):
        raise UnsupportedOperationError(str(reply.get('error') or ''))
    return _command_result(reply)


def _command_result(reply: dict[str, Any]) -> tuple[int, int]:
    if reply.get('busy'):
        # The viewer had another display operation in flight, on
        # whichever backend is active, and skipped this one. Nothing
        # was transmitted.
        raise ViewerBusyError('display control was busy; nothing was sent')
    if reply.get('error'):
        # The backend failed. Reporting ``(0, 0)`` here would read as
        # "no display attached", which a scheduler may latch.
        raise DisplayCommandError(reply)
    return int(reply.get('acknowledged', 0)), int(reply.get('attempted', 0))


def diagnostics() -> dict[str, Any]:
    """Ask the viewer for the active backend's health report.

    ``{'backend': 'nec', 'data': {...}}`` on success; ``error`` replaces
    ``data`` when the backend could not be read, and ``preempted: True``
    when a power request cancelled the snapshot.
    """
    return _ask('display_diagnostics', DIAGNOSTICS_TIMEOUT_MS)


#: Longest a connection test takes: a probe of every backend in turn,
#: then one query to the one it settled on, behind another test.
TEST_TIMEOUT_S = 80


def start_test() -> str:
    """Have the viewer pick its backend again, with the saved settings,
    and query the display. Returns the ID to poll ``test_result`` with."""
    correlation_id = uuid.uuid4().hex
    ViewerPublisher.get_instance().send_to_viewer(
        f'display_test&{correlation_id}'
    )
    return correlation_id


def test_result(correlation_id: str) -> dict[str, Any] | None:
    """The outcome of a test, once, or ``None`` until there is one."""
    try:
        reply = ReplyCollector.get_instance().recv_json(correlation_id, 0)
    except ReplyTimeoutError:
        return None
    if not isinstance(reply, dict):
        raise ViewerUnavailableError(
            f'malformed reply to display_test: {reply!r}'
        )
    return reply


def publish_availability(value: bool) -> None:
    """Record whether this device has a CEC adapter. Called by the viewer.

    No TTL: it is a hardware fact for the life of the container, and the
    viewer rewrites it on every start.
    """
    connect_to_redis().set(CEC_AVAILABLE_KEY, '1' if value else '0')
