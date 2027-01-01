"""The Rust and Pillow image pipelines must produce the same image.

``tests/test_processing.py`` runs the whole normalisation suite against
both implementations. This file is the golden-image comparison: each
case writes a generated source, normalises it once with Rust
(``anthias_native.image``) and once with Pillow, and compares the two
outputs pixel by pixel. Pillow's output is the golden image, since it is
what devices produce today.

The bar depends on what can legitimately differ:

* ``exact``: lossless source, no resize. The decoded pixels must be
  identical (premultiplied, so the colour under a fully transparent
  pixel, which libwebp is free to drop, doesn't count).
* ``close``: a JPEG source (two decoders, then a lossy re-encode) or a
  low-RAM resize (two Lanczos implementations). Dimensions must still
  match exactly.
* ``nearest``: a palette or 1-bit image resized with NEAREST, where a
  sample landing on a pixel boundary can pick the neighbour.
"""

from __future__ import annotations

import io
import struct
import zlib
from collections.abc import Callable
from os import path
from typing import Any, cast
from unittest import mock

import pytest
from anthias_native import image as native_image
from PIL import (
    Image,
    ImageChops,
    ImageDraw,
    ImageOps,
    ImageStat,
    UnidentifiedImageError,
)

from anthias_common import native
from anthias_server import processing

_LOW_RAM_SIZE = (2400, 1800)
_SMALL_SIZE = (120, 80)

_BARS = {
    # (max channel difference, mean channel difference)
    'exact': (0, 0.0),
    'close': (40, 1.0),
    'nearest': (255, 0.5),
}


def _scene(mode: str, size: tuple[int, int]) -> Image.Image:
    """Gradients that differ along each axis, so a wrong rotation or
    flip shows, plus a hard-edged block and a transparent hole."""
    across = Image.linear_gradient('L').rotate(90).resize(size)
    down = Image.linear_gradient('L').resize(size)
    diagonal = ImageChops.add(across, down, scale=2)
    alpha = ImageOps.invert(across).point(lambda v: 64 + v * 3 // 4)
    bands = {
        'L': [across],
        'LA': [across, alpha],
        'RGB': [across, down, diagonal],
        'RGBA': [across, down, diagonal, alpha],
        'CMYK': [across, down, diagonal, ImageOps.invert(alpha)],
    }[mode]
    image = Image.merge(mode, bands)
    w, h = size
    draw = ImageDraw.Draw(image)
    draw.rectangle(
        (w // 8, h // 8, w // 3, h // 2), fill=(30,) * len(image.mode)
    )
    if mode.endswith('A'):
        draw.rectangle(
            (w // 2, h // 2, w * 3 // 4, h * 7 // 8),
            fill=(0,) * len(image.mode),
        )
    return image


def _palette(size: tuple[int, int], colors: int = 200) -> Image.Image:
    return _scene('RGB', size).convert(
        'P', palette=Image.Palette.ADAPTIVE, colors=colors
    )


def _gray16(size: tuple[int, int]) -> Image.Image:
    across = Image.linear_gradient('L').rotate(90).resize(size)
    return across.convert('I').point(lambda v: v * 257).convert('I;16')


def _oriented(image: Image.Image, orientation: int) -> dict[str, Any]:
    exif = image.getexif()
    exif[0x0112] = orientation
    return {'exif': exif}


def _save_oriented(
    orientation: int, **extra: Any
) -> Callable[[Image.Image], dict[str, Any]]:
    def save(image: Image.Image) -> dict[str, Any]:
        return {**_oriented(image, orientation), **extra}

    return save


def _png16_rgb(size: tuple[int, int]) -> bytes:
    """A 16-bit RGB PNG, which Pillow can read but not write."""
    w, h = size
    rows = b''
    for y in range(h):
        row = b'\x00'
        for x in range(w):
            row += struct.pack(
                '>HHH', x * 65535 // w, y * 65535 // h, (x * y) % 65536
            )
        rows += row

    def chunk(kind: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(kind + payload) & 0xFFFFFFFF
        return (
            struct.pack('>I', len(payload))
            + kind
            + payload
            + struct.pack('>I', crc)
        )

    ihdr = struct.pack('>IIBBBBB', w, h, 16, 2, 0, 0, 0)
    return (
        b'\x89PNG\r\n\x1a\n'
        + chunk(b'IHDR', ihdr)
        + chunk(b'IDAT', zlib.compress(rows))
        + chunk(b'IEND', b'')
    )


class Case:
    def __init__(
        self,
        name: str,
        build: Callable[[], Image.Image | bytes],
        fmt: str,
        ext: str,
        target: str,
        bar: str,
        *,
        low_ram: bool = False,
        save: Callable[[Image.Image], dict[str, Any]] | None = None,
    ) -> None:
        self.name = name
        self.build = build
        self.fmt = fmt
        self.ext = ext
        self.target = target
        self.bar = bar
        self.low_ram = low_ram
        self.save = save

    def write(self, out_path: str) -> None:
        source = self.build()
        if isinstance(source, bytes):
            with open(out_path, 'wb') as handle:
                handle.write(source)
            return
        kwargs = self.save(source) if self.save else {}
        source.save(out_path, self.fmt, **kwargs)


def _cases() -> list[Case]:
    small = _SMALL_SIZE
    big = _LOW_RAM_SIZE
    cases = []
    for o in range(1, 9):
        cases += [
            Case(
                f'jpeg-orientation-{o}',
                lambda: _scene('RGB', small),
                'JPEG',
                '.jpg',
                'source',
                'close',
                save=_save_oriented(o, quality=95),
            ),
            Case(
                f'png-orientation-{o}',
                lambda: _scene('RGB', small),
                'PNG',
                '.png',
                'source',
                'exact',
                save=_save_oriented(o),
            ),
            Case(
                f'tiff-orientation-{o}',
                lambda: _scene('RGB', small),
                'TIFF',
                '.tif',
                'webp',
                'exact',
                save=_save_oriented(o),
            ),
        ]
    for o in (5, 6):
        cases += [
            Case(
                f'jpeg-orientation-{o}-low-ram',
                lambda: _scene('RGB', big),
                'JPEG',
                '.jpg',
                'source',
                'close',
                low_ram=True,
                save=_save_oriented(o, quality=92),
            ),
            Case(
                f'tiff-orientation-{o}-low-ram',
                lambda: _scene('RGB', big),
                'TIFF',
                '.tif',
                'webp',
                'close',
                low_ram=True,
                save=_save_oriented(o),
            ),
        ]
    cases += [
        # Alpha.
        Case(
            'png-rgba',
            lambda: _scene('RGBA', small),
            'PNG',
            '.png',
            'source',
            'exact',
        ),
        Case(
            'png-la',
            lambda: _scene('LA', small),
            'PNG',
            '.png',
            'source',
            'exact',
        ),
        Case(
            'tiff-rgba',
            lambda: _scene('RGBA', small),
            'TIFF',
            '.tiff',
            'webp',
            'exact',
        ),
        Case(
            'tiff-la',
            lambda: _scene('LA', small),
            'TIFF',
            '.tif',
            'webp',
            'exact',
        ),
        Case(
            'tga-rgba',
            lambda: _scene('RGBA', small),
            'TGA',
            '.tga',
            'webp',
            'exact',
        ),
        Case(
            'tga-rle',
            lambda: _scene('RGB', small),
            'TGA',
            '.tga',
            'webp',
            'exact',
            save=lambda _im: {'compression': 'tga_rle'},
        ),
        Case(
            'ico-rgba',
            lambda: _scene('RGBA', (64, 64)),
            'ICO',
            '.ico',
            'webp',
            'exact',
        ),
        Case(
            'png-rgba-low-ram',
            lambda: _scene('RGBA', big),
            'PNG',
            '.png',
            'source',
            'close',
            low_ram=True,
        ),
        # Palette.
        Case(
            'png-palette',
            lambda: _palette(small),
            'PNG',
            '.png',
            'source',
            'exact',
        ),
        Case(
            'png-palette-4bit-transparency',
            lambda: _palette(small, colors=16),
            'PNG',
            '.png',
            'source',
            'exact',
            save=lambda _im: {'bits': 4, 'transparency': 3},
        ),
        Case(
            'bmp-palette',
            lambda: _palette(small),
            'BMP',
            '.bmp',
            'webp',
            'exact',
        ),
        Case(
            'tiff-palette',
            lambda: _palette(small),
            'TIFF',
            '.tif',
            'webp',
            'exact',
        ),
        # Colour-keyed transparency (tRNS on a gray or RGB PNG): the
        # block drawn in 30s is the key, kept through a resize and
        # turned into alpha on the way to WebP.
        Case(
            'png-gray-key',
            lambda: _scene('L', small),
            'PNG',
            '.png',
            'source',
            'exact',
            save=lambda _im: {'transparency': 30},
        ),
        Case(
            'png-rgb-key',
            lambda: _scene('RGB', small),
            'PNG',
            '.png',
            'source',
            'exact',
            save=lambda _im: {'transparency': (30, 30, 30)},
        ),
        Case(
            'png-rgb-key-to-webp',
            lambda: _scene('RGB', small),
            'PNG',
            '.png',
            'webp',
            'exact',
            save=lambda _im: {'transparency': (30, 30, 30)},
        ),
        Case(
            'png-gray-key-to-webp',
            lambda: _scene('L', small),
            'PNG',
            '.png',
            'webp',
            'exact',
            save=lambda _im: {'transparency': 30},
        ),
        Case(
            'png-1bit',
            lambda: _scene('L', small).convert('1'),
            'PNG',
            '.png',
            'source',
            'exact',
        ),
        Case(
            'png-palette-low-ram',
            lambda: _palette(big),
            'PNG',
            '.png',
            'source',
            'nearest',
            low_ram=True,
        ),
        # CMYK.
        Case(
            'jpeg-cmyk',
            lambda: _scene('CMYK', small),
            'JPEG',
            '.jpg',
            'source',
            'close',
            save=lambda _im: {'quality': 95},
        ),
        Case(
            'tiff-cmyk',
            lambda: _scene('CMYK', small),
            'TIFF',
            '.tif',
            'webp',
            'close',
        ),
        # 16-bit.
        Case(
            'png-gray16',
            lambda: _gray16(small),
            'PNG',
            '.png',
            'source',
            'exact',
        ),
        Case(
            'png-gray16-low-ram',
            lambda: _gray16(big),
            'PNG',
            '.png',
            'source',
            'close',
            low_ram=True,
        ),
        Case(
            'png-rgb16',
            lambda: _png16_rgb(small),
            'PNG',
            '.png',
            'source',
            'exact',
        ),
        # Other storage variants of the converted formats.
        Case(
            'tiff-lzw',
            lambda: _scene('RGB', small),
            'TIFF',
            '.tif',
            'webp',
            'exact',
            save=lambda _im: {'compression': 'tiff_lzw'},
        ),
        Case(
            'jpeg-progressive',
            lambda: _scene('RGB', small),
            'JPEG',
            '.jpg',
            'source',
            'close',
            save=lambda _im: {'quality': 95, 'progressive': True},
        ),
        Case(
            'bmp-low-ram',
            lambda: _scene('RGB', big),
            'BMP',
            '.bmp',
            'webp',
            'close',
            low_ram=True,
        ),
    ]
    return cases


_CASES = _cases()


def _normalise(
    case: Case, src: str, out: str, *, rust: bool
) -> mock.MagicMock:
    run = (
        processing._convert_image_to_webp
        if case.target == 'webp'
        else processing._downscale_image_in_place
    )
    with (
        mock.patch.object(processing, '_use_native_image', rust),
        mock.patch.object(
            processing, 'is_low_ram_device', return_value=case.low_ram
        ),
        mock.patch.object(
            native_image, 'normalise', wraps=native_image.normalise
        ) as spy,
    ):
        run(src, out)
    return spy


def _difference(a: Image.Image, b: Image.Image) -> tuple[int, float]:
    """Largest and mean channel difference, premultiplied."""
    a = a.convert('RGBA').convert('RGBa')
    b = b.convert('RGBA').convert('RGBa')
    diff = ImageChops.difference(a, b)
    bands = cast(tuple[tuple[int, int], ...], diff.getextrema())
    largest = max(high for _low, high in bands)
    mean = sum(ImageStat.Stat(diff).mean) / 4
    return largest, mean


@pytest.mark.filterwarnings('ignore::PIL.Image.DecompressionBombWarning')
@pytest.mark.parametrize('case', _CASES, ids=[c.name for c in _CASES])
def test_rust_matches_pillow(tmp_path: Any, case: Case) -> None:
    src = path.join(tmp_path, f'source{case.ext}')
    case.write(src)
    out_ext = '.webp' if case.target == 'webp' else case.ext
    rust_out = path.join(tmp_path, f'rust{out_ext}')
    pillow_out = path.join(tmp_path, f'pillow{out_ext}')

    spy = _normalise(case, src, rust_out, rust=True)
    # The Rust pipeline handled it, rather than handing it to Pillow.
    spy.assert_called_once()
    _normalise(case, src, pillow_out, rust=False)

    with Image.open(rust_out) as rust, Image.open(pillow_out) as pillow:
        assert rust.format == pillow.format
        assert rust.size == pillow.size
        if case.target == 'source':
            # Same storage mode: a palette PNG stays a palette PNG, a
            # 16-bit gray one stays 16-bit.
            assert rust.mode == pillow.mode
        largest, mean = _difference(rust, pillow)
    max_allowed, mean_allowed = _BARS[case.bar]
    detail = (
        f'{case.name}: max {largest} (allowed {max_allowed}), '
        f'mean {mean:.3f} (allowed {mean_allowed})'
    )
    assert largest <= max_allowed, detail
    assert mean <= mean_allowed, detail


def test_gray16_tiff_keeps_its_tones(tmp_path: Any) -> None:
    """The one deliberate difference from Pillow.

    Pillow converts a 16-bit grayscale TIFF ("I;16") to RGBA by clipping
    each sample to 255, so everything above 1/256 of full scale comes
    out white and the image is lost. Rust scales 16 bits to 8 (the high
    byte), which is what the source shows. Matching Pillow here would
    mean reproducing the bug.
    """
    src = path.join(tmp_path, 'gray16.tif')
    _gray16(_SMALL_SIZE).save(src, 'TIFF')
    rust_out = path.join(tmp_path, 'rust.webp')
    pillow_out = path.join(tmp_path, 'pillow.webp')
    case = Case('gray16', lambda: b'', 'TIFF', '.tif', 'webp', 'exact')
    _normalise(case, src, rust_out, rust=True)
    _normalise(case, src, pillow_out, rust=False)

    expected = Image.linear_gradient('L').rotate(90).resize(_SMALL_SIZE)
    with Image.open(rust_out) as rust:
        largest, _mean = _difference(rust, expected)
        assert largest <= 1
    with Image.open(pillow_out) as pillow:
        # Every sample clipped: a white rectangle.
        assert pillow.convert('L').getextrema() == (255, 255)


def test_formats_rust_does_not_decode_go_to_pillow(tmp_path: Any) -> None:
    """JPEG 2000 (like HEIC and AVIF) has no Rust decoder: the Rust call
    declines it before writing anything and Pillow converts it."""
    src = path.join(tmp_path, 'scan.jp2')
    _scene('RGB', _SMALL_SIZE).save(src, 'JPEG2000')
    out = path.join(tmp_path, 'scan.webp')
    case = Case('jp2', lambda: b'', 'JPEG2000', '.jp2', 'webp', 'exact')

    spy = _normalise(case, src, out, rust=True)

    spy.assert_called_once()
    with Image.open(out) as result:
        assert result.format == 'WEBP'
        assert result.size == _SMALL_SIZE


def test_corrupt_image_raises_unidentified_image_error(tmp_path: Any) -> None:
    """A file Rust can't decode raises the error the runner already
    handles for Pillow, so the operator sees the same failure."""
    data = io.BytesIO()
    _scene('RGB', _SMALL_SIZE).save(data, 'TIFF')
    src = path.join(tmp_path, 'cut.tif')
    with open(src, 'wb') as handle:
        handle.write(data.getvalue()[:200])
    case = Case('cut', lambda: b'', 'TIFF', '.tif', 'webp', 'exact')

    with pytest.raises(UnidentifiedImageError, match='cut.tif'):
        _normalise(case, src, path.join(tmp_path, 'out.webp'), rust=True)
    assert not path.exists(path.join(tmp_path, 'out.webp'))


def test_probe_reports_the_display_size(tmp_path: Any) -> None:
    src = path.join(tmp_path, 'portrait.jpg')
    image = _scene('RGB', (60, 40))
    image.save(src, 'JPEG', **_oriented(image, 6))

    info = native_image.probe(src)

    assert info == {
        'format': 'JPEG',
        'source_size': (60, 40),
        'orientation': 6,
        'display_size': (40, 60),
    }


@pytest.mark.parametrize(
    ('disable', 'expected'),
    [('', True), ('backup', True), ('image', False), ('all', False)],
)
def test_the_switch_picks_the_implementation(
    monkeypatch: pytest.MonkeyPatch, disable: str, expected: bool
) -> None:
    monkeypatch.setenv(native.DISABLE_ENV, disable)
    assert processing._native_image_enabled() is expected
