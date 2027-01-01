from os import PathLike
from typing import Literal, TypedDict

class UnsupportedImageError(Exception): ...
class ImageTooLargeError(ValueError): ...
class ImageDecodeError(ValueError): ...

class ProbeInfo(TypedDict):
    format: str
    source_size: tuple[int, int]
    orientation: int
    display_size: tuple[int, int]

class NormaliseInfo(ProbeInfo):
    size: tuple[int, int]

def probe(path: str | PathLike[str]) -> ProbeInfo: ...
def normalise(
    input: str | PathLike[str],
    output: str | PathLike[str],
    *,
    target: Literal['webp', 'source'],
    max_pixels: int,
    fit_pixels: int | None = None,
) -> NormaliseInfo: ...
