"""Telling a closed session bus apart from a dead webview.

Lives in its own module so both ``anthias_viewer`` and
``anthias_viewer.media_player`` can use it: the package imports the
media player, so the media player can't import the package back.
"""

# What GDBus says when the viewer's *own* connection to the session bus
# is gone, as opposed to the webview at the other end of it:
#
#   * ``The connection is closed`` — G_IO_ERROR_CLOSED, raised by every
#     call on a GDBusConnection after it closed (Sentry ANTHIAS-7K,
#     ANTHIAS-7M). It is the message of a plain GError, with no D-Bus
#     error name in front of it.
#   * ``org.freedesktop.DBus.Error.Disconnected`` — the same state
#     reported as a D-Bus error name.
#
# Matched by substring on ``str(exc)``, like the webview-gone codes in
# ``anthias_viewer``: the tests stub ``gi``, so GLib.GError can't be
# imported for an isinstance check.
_SESSION_BUS_CLOSED_MARKERS = (
    'The connection is closed',
    'org.freedesktop.DBus.Error.Disconnected',
)


class SessionBusClosedError(RuntimeError):
    """The viewer's session bus connection is closed for good.

    A closed GDBusConnection never reopens, and the viewer has no other
    route to the webview. When the bus daemon itself went away, which
    is the usual way to get here, a respawned webview would have no bus
    to register on either. Only a fresh ``dbus-run-session``, so a
    container restart, can recover. Raised instead of the raw GError so
    callers that swallow D-Bus failures (the media player) can let this
    one through, and so the report says what happened.
    """


def is_session_bus_closed_error(exc: BaseException) -> bool:
    if isinstance(exc, SessionBusClosedError):
        return True
    message = str(exc)
    return any(marker in message for marker in _SESSION_BUS_CLOSED_MARKERS)
