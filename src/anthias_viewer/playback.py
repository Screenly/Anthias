import threading
from typing import Any

# Global event for instant asset switching
skip_event = threading.Event()


def skip_asset(scheduler: Any, back: bool = False) -> None:
    if back is True:
        scheduler.reverse = True
    skip_event.set()


def navigate_to_asset(
    scheduler: Any, asset_id: str, *, from_playlist: bool = False
) -> None:
    """Queue ``asset_id`` to play next. ``from_playlist`` makes the jump
    conditional: it only happens if the asset is still in the active
    playlist (enabled, inside its schedule) when it is about to play,
    instead of the unconditional jump an operator asks for."""
    scheduler.extra_asset = asset_id
    scheduler.extra_asset_from_playlist = from_playlist
    skip_event.set()


def stop_loop(scheduler: Any) -> bool:
    skip_asset(scheduler)
    return True


def play_loop() -> bool:
    return False
