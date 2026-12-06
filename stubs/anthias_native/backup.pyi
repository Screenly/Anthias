from collections.abc import Callable
from os import PathLike

CONFIG_DIRS: tuple[str, ...]
ASSET_DIRS: tuple[str, ...]
CONFIG_FILES: tuple[str, ...]
CONFIG_SUBTREES: tuple[str, ...]
DB_FILES: tuple[str, ...]
DB_SIDECAR_SUFFIXES: tuple[str, ...]

class ArchiveError(Exception): ...

def is_runtime_member(name: str, /) -> bool: ...
def is_safe_member_name(name: str, /) -> bool: ...
def is_db_file(name: str, /) -> bool: ...
def is_db_sidecar(name: str, /) -> bool: ...
def is_asset_member(name: str, /) -> bool: ...
def scan(
    archive: str | PathLike[str],
    wanted: dict[str, int],
    present: list[str],
    /,
) -> tuple[list[str], dict[str, bytes | None]]: ...
def extract(
    archive: str | PathLike[str],
    home: str | PathLike[str],
    /,
    *,
    skip: list[str],
    disk_reserve: int,
    on_skip: Callable[[str, str, str], None],
    on_database: Callable[[str, bytes, bytes], bool],
) -> dict[str, int]: ...
