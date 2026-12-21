"""The serial ports on this device a display could be connected to.

Read from ``/sys/class/tty``, which every container sees live, so the
server can list ports without asking the viewer, and an adapter plugged
in after boot shows up. The viewer container is what opens them;
``viewer_sync_serial_ports`` in ``bin/lib/viewer/common.sh`` keeps the
matching ``/dev`` nodes there in step with the same directory.
"""

import re
from dataclasses import dataclass
from pathlib import Path

SYS_CLASS_TTY = Path('/sys/class/tty')

#: USB adapters (ttyUSB, ttyACM) and board UARTs (ttyAMA, ttyS). Keep
#: in step with ``viewer_sync_serial_ports``.
_PORT_NAME = re.compile(r'tty(USB|ACM|AMA|S)(\d+)')

#: How far up from the port to look for the USB device's description.
_USB_PARENTS = 6


@dataclass(frozen=True)
class SerialPort:
    path: str
    description: str

    @property
    def label(self) -> str:
        return f'{self.path} ({self.description})'


def _read(path: Path) -> str:
    try:
        return path.read_text(errors='replace').strip()
    except OSError:
        return ''


def _usb_name(device: Path) -> str:
    """The adapter's manufacturer and product, as it reports them."""
    for parent in list(device.parents)[:_USB_PARENTS]:
        product = _read(parent / 'product')
        if product:
            maker = _read(parent / 'manufacturer')
            if maker and not product.startswith(maker):
                product = f'{maker} {product}'
            return product[:80]
    return ''


def list_ports() -> list[SerialPort]:
    """Every usable serial port, USB adapters first."""
    found: list[tuple[bool, str, int, SerialPort]] = []
    try:
        entries = list(SYS_CLASS_TTY.iterdir())
    except OSError:
        return []
    for entry in entries:
        match = _PORT_NAME.fullmatch(entry.name)
        if match is None or not (entry / 'device').exists():
            continue
        # The kernel registers spare ttyS entries with no hardware
        # behind them; their UART type is 0 (unknown).
        if _read(entry / 'type') == '0':
            continue
        kind, number = match.group(1), int(match.group(2))
        usb = kind in ('USB', 'ACM')
        if usb:
            name = _usb_name((entry / 'device').resolve())
            description = name or 'USB serial adapter'
        else:
            description = 'built-in serial port'
        found.append(
            (
                not usb,
                kind,
                number,
                SerialPort(f'/dev/{entry.name}', description),
            )
        )
    return [port for *_, port in sorted(found, key=lambda item: item[:3])]
