from typing import Any, Literal, TypedDict

class NecError(Exception):
    operation: str
    command: str | None

class NecTimeoutError(NecError): ...
class NecNotSupportedError(NecError): ...
class NecCancelledError(NecError): ...
class NecTransportError(NecError): ...
class NecProtocolError(NecError): ...
class NecPanicError(NecError): ...

NECPD_VERSION: str

class CancelToken:
    def __init__(self) -> None: ...
    def cancel(self) -> None: ...
    @property
    def cancelled(self) -> bool: ...

class Detection(TypedDict):
    model: str | None
    compute_module: str | None
    serial_port: str | None
    method: str | None
    warnings: list[str]

class Clock(TypedDict):
    year: int
    month: int
    day: int
    hour: int
    minute: int
    daylight_savings: int

class OpcodeValue(TypedDict):
    result: int
    opcode: int
    type: int
    max_value: int
    current_value: int

type PowerName = Literal['on', 'standby', 'suspend', 'off', 'error', 'unknown']

def detect() -> Detection: ...
def power_status(
    target: str, *, monitor_id: str = '1', timeout_ms: int = 2000
) -> PowerName: ...
def set_power(
    target: str, on: bool, *, monitor_id: str = '1', timeout_ms: int = 2000
) -> PowerName: ...
def diagnostics(
    target: str,
    *,
    monitor_id: str = '1',
    timeout_ms: int = 2000,
    cancel: CancelToken | None = None,
) -> dict[str, Any]: ...
def get_parameter(
    target: str, opcode: int, *, monitor_id: str = '1', timeout_ms: int = 2000
) -> OpcodeValue: ...
def set_parameter(
    target: str,
    opcode: int,
    value: int,
    *,
    monitor_id: str = '1',
    timeout_ms: int = 2000,
) -> OpcodeValue: ...
def display_power_status(
    target: str, *, monitor_id: str = '1', timeout_ms: int = 2000
) -> str: ...
def display_set_power(
    target: str, on: bool, *, monitor_id: str = '1', timeout_ms: int = 2000
) -> tuple[int, int]: ...
def step_volume(
    target: str, up: bool, *, monitor_id: str = '1', timeout_ms: int = 2000
) -> tuple[int, int]: ...
def toggle_mute(
    target: str, *, monitor_id: str = '1', timeout_ms: int = 2000
) -> bool: ...
def read_clock(
    target: str, *, monitor_id: str = '1', timeout_ms: int = 2000
) -> Clock: ...
def write_clock(
    target: str,
    year: int,
    month: int,
    day: int,
    hour: int,
    minute: int,
    daylight_savings: int,
    *,
    monitor_id: str = '1',
    timeout_ms: int = 2000,
) -> Clock: ...
