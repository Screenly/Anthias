"""LG TVs and signage displays, over LG's RS-232C external control.

LG's TVs, monitors and signage displays (2006 on) take the two-letter
ASCII protocol from the "External Control Device Setup" section of
their manuals on an RS-232C port: a DE-9, a phone jack, or USB through
a PL2303 converter, at 9600 baud, 8N1. Power (``ka``) is the same on
every profile. The protocol lives in Rust (``Screenly-Labs/lg-rs``,
exposed as ``anthias_native.lg``); ``vendor_display`` is the Anthias
side.

LG documents no general LAN control protocol for these displays, so
this backend is serial only. Over a USB serial converter some TVs stop
answering in standby, which leaves them unable to be turned back on
from here; use the RS-232C port where the model has one.

Configuration (``anthias.conf``, ``[main]``):

* ``display_control`` — ``lg`` forces this backend; ``auto`` uses it
  when a display answers at the configured target. See
  ``display_backend``.
* ``lg_display_target`` — the serial device (``/dev/ttyUSB0``).
* ``lg_set_id`` — the display's Set ID, 1-99 (default 1).
"""

from anthias_server.lib.vendor_display import (
    DisplayBusyError,
    DisplayConfigurationError,
    DisplayNotConfiguredError,
    VendorDisplay,
)


class LgBusyError(DisplayBusyError):
    """Another command was on the wire; nothing was sent."""


class LgNotConfiguredError(DisplayNotConfiguredError):
    """``lg_display_target`` is empty."""


class LgConfigurationError(DisplayConfigurationError):
    """Invalid LG configuration."""


#: Lock wait, then one request and its reply, which share one timeout:
#: lg-rs does not retry.
MAX_OPERATION_S = 5 + 2

display = VendorDisplay(
    name='lg',
    label='LG',
    native_module='lg',
    target_key='lg_display_target',
    id_key='lg_set_id',
    id_kwarg='set_id',
    id_range=range(1, 100),
    default_id=1,
    max_operation_s=MAX_OPERATION_S,
    busy=LgBusyError,
    not_configured=LgNotConfiguredError,
    configuration=LgConfigurationError,
)

errors = display.errors
target = display.target
display_id = display.display_id
probe = display.probe
power_status = display.power_status
set_power = display.set_power
diagnostics = display.diagnostics


if __name__ == '__main__':
    raise SystemExit(display.main())
