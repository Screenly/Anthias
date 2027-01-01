from typing import Literal

class SamsungError(Exception):
    operation: str
    command: str | None
    code: int | None

class SamsungTimeoutError(SamsungError): ...
class SamsungNotSupportedError(SamsungError): ...
class SamsungTransportError(SamsungError): ...
class SamsungProtocolError(SamsungError): ...
class SamsungPanicError(SamsungError): ...

SAMSUNG_RS_VERSION: str

type PowerStatusName = Literal[
    'on',
    'standby',
    'transitioning',
    'no-peer',
    'no-link',
    'no-adapter',
    'unknown',
    'error',
]

def display_power_status(
    target: str, *, display_id: int = 0, timeout_ms: int = 2000
) -> PowerStatusName: ...
def display_set_power(
    target: str, on: bool, *, display_id: int = 0, timeout_ms: int = 2000
) -> tuple[int, int]: ...
def diagnostics(
    target: str, *, display_id: int = 0, timeout_ms: int = 2000
) -> str: ...
