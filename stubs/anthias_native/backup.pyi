CONFIG_DIRS: tuple[str, ...]
ASSET_DIRS: tuple[str, ...]
CONFIG_FILES: tuple[str, ...]
CONFIG_SUBTREES: tuple[str, ...]

def is_runtime_member(name: str, /) -> bool: ...
def is_safe_member_name(name: str, /) -> bool: ...
