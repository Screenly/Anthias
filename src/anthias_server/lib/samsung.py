"""Samsung commercial displays, over MDC (Multiple Display Control).

Samsung's signage and hospitality displays take MDC on their
``RS232C IN`` port (9600 baud, 8N1, through a USB serial adapter or a
board UART) and on their LAN port (TCP 1515). Over it the display
reports power, input, model, serial number, firmware, hardware error
flags and panel-on time, and takes power and every other setting. The
protocol lives in Rust (``Screenly-Labs/samsung-rs``, exposed as
``anthias_native.samsung``); ``vendor_display`` is the Anthias side.

Configuration (``anthias.conf``, ``[main]``):

* ``display_control`` — ``samsung`` forces this backend; ``auto`` uses
  it when a display answers at the configured target. See
  ``display_backend``.
* ``samsung_display_target`` — a serial device (``/dev/ttyUSB0``) or a
  LAN address (``tcp://192.0.2.10``, port 1515 by default). Displays
  with "Secured Protocol" on (the default on recent models) need TLS
  with the MDC PIN, which this build does not include; turn the
  setting off or use the serial port.
* ``samsung_display_id`` — the display's ID, 0-253 (default 0). The
  display's MDC connection must be set to RS-232C for the serial port
  or RJ45 for the LAN.
"""

from anthias_server.lib.vendor_display import (
    DisplayBusyError,
    DisplayConfigurationError,
    DisplayNotConfiguredError,
    VendorDisplay,
)


class SamsungBusyError(DisplayBusyError):
    """Another command was on the wire; nothing was sent."""


class SamsungNotConfiguredError(DisplayNotConfiguredError):
    """``samsung_display_target`` is empty."""


class SamsungConfigurationError(DisplayConfigurationError):
    """Invalid Samsung configuration."""


#: Lock wait, DNS and TCP connect (each bounded by the reply timeout),
#: then one request and its reply, which share one timeout: samsung-rs
#: does not retry.
MAX_OPERATION_S = 5 + 3 * 2

display = VendorDisplay(
    name='samsung',
    label='Samsung',
    native_module='samsung',
    target_key='samsung_display_target',
    id_key='samsung_display_id',
    id_kwarg='display_id',
    # MDC v15 addresses 0-253; 0xFE is broadcast, which does not
    # identify one display's reply.
    id_range=range(254),
    default_id=0,
    max_operation_s=MAX_OPERATION_S,
    busy=SamsungBusyError,
    not_configured=SamsungNotConfiguredError,
    configuration=SamsungConfigurationError,
)

errors = display.errors
target = display.target
display_id = display.display_id
probe = display.probe
power_status = display.power_status
set_power = display.set_power
diagnostics = display.diagnostics


def version() -> str:
    """The samsung-rs crate version, if the extension is loaded."""
    import sys

    native = sys.modules.get('anthias_native.samsung')
    value = getattr(native, 'SAMSUNG_RS_VERSION', None)
    return str(value) if value else 'not-loaded'


if __name__ == '__main__':
    raise SystemExit(display.main())
