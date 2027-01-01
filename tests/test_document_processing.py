"""PDF uploads → one looping animated WebP (one frame per page)."""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Iterator
from os import path
from typing import Any
from unittest import mock

import pytest
from PIL import Image, ImageDraw

from anthias_server import processing
from anthias_server.app.models import Asset
from anthias_server.settings import settings as anthias_settings

needs_poppler = pytest.mark.skipif(
    not (shutil.which('pdftoppm') and shutil.which('pdfinfo'))
    or not shutil.which('ffmpeg'),
    reason='poppler-utils / ffmpeg not on PATH',
)

pytestmark = pytest.mark.django_db

A4 = (595, 842)
A4_LANDSCAPE = (842, 595)


@pytest.fixture
def asset_dir(tmp_path: Any) -> Iterator[str]:
    Asset.objects.all().delete()
    original = anthias_settings['assetdir']
    anthias_settings['assetdir'] = str(tmp_path)
    try:
        yield str(tmp_path)
    finally:
        anthias_settings['assetdir'] = original
        Asset.objects.all().delete()


def _write_pdf(out_path: str, sizes: list[tuple[int, int]]) -> str:
    pages = []
    for number, size in enumerate(sizes, 1):
        page = Image.new('RGB', size, 'white')
        ImageDraw.Draw(page).text((40, 40), f'Page {number}', fill='black')
        pages.append(page)
    pages[0].save(out_path, 'PDF', save_all=True, append_images=pages[1:])
    return out_path


def _processing_row(uri: str, duration: int = 10) -> Asset:
    return Asset.objects.create(
        asset_id='doc1',
        name='doc1',
        uri=uri,
        mimetype='image',
        duration=duration,
        is_enabled=True,
        is_processing=True,
        play_order=0,
        metadata={'upload_name': 'slides.pdf'},
    )


def _frame_durations(webp_path: str | None) -> list[int]:
    assert webp_path is not None
    with Image.open(webp_path) as image:
        durations: list[int] = []
        for frame in range(getattr(image, 'n_frames', 1)):
            image.seek(frame)
            image.load()
            durations.append(image.info['duration'])
    return durations


def _convert(asset: Asset) -> Asset:
    with mock.patch.object(processing, '_notify'):
        processing._run_document_normalisation(asset)
    return Asset.objects.get(asset_id=asset.asset_id)


@needs_poppler
def test_multi_page_pdf_becomes_looping_slideshow(asset_dir: str) -> None:
    src = _write_pdf(path.join(asset_dir, 'doc1.pdf'), [A4, A4, A4])
    row = _convert(_processing_row(src, duration=21))

    assert row.uri == path.join(asset_dir, 'doc1.webp')
    assert row.mimetype == 'image'
    assert row.is_processing is False
    assert row.duration == 21
    assert row.metadata['document'] == {'pages': 3}
    assert row.metadata['original_ext'] == '.pdf'
    assert row.metadata['upload_name'] == 'slides.pdf'
    assert not path.exists(src)
    assert not path.exists(f'{row.uri}.tmp')
    assert _frame_durations(row.uri) == [7000, 7000, 7000]
    assert row.uri is not None
    with Image.open(row.uri) as image:
        assert image.info['loop'] == 0
        assert max(image.size) == 1920


@needs_poppler
def test_mixed_page_sizes_share_first_page_canvas(asset_dir: str) -> None:
    src = _write_pdf(path.join(asset_dir, 'doc1.pdf'), [A4, A4_LANDSCAPE, A4])
    row = _convert(_processing_row(src))

    assert row.uri is not None
    with Image.open(row.uri) as image:
        width, height = image.size
        assert height > width
    assert len(_frame_durations(row.uri)) == 3


@needs_poppler
def test_single_page_pdf_keeps_duration(asset_dir: str) -> None:
    src = _write_pdf(path.join(asset_dir, 'doc1.pdf'), [A4])
    row = _convert(_processing_row(src, duration=15))

    assert row.duration == 15
    assert row.metadata['document'] == {'pages': 1}


@needs_poppler
def test_pages_longer_than_webp_allows_still_convert(asset_dir: str) -> None:
    """A WebP frame holds at most 24 bits of milliseconds (about 4 h 39
    min). The asset keeps its total and the pages loop within it."""
    src = _write_pdf(path.join(asset_dir, 'doc1.pdf'), [A4, A4])
    row = _convert(_processing_row(src, duration=36000))

    assert row.duration == 36000
    assert _frame_durations(row.uri) == [16_777_000, 16_777_000]


@needs_poppler
def test_zero_duration_falls_back_to_default(asset_dir: str) -> None:
    src = _write_pdf(path.join(asset_dir, 'doc1.pdf'), [A4, A4])
    with mock.patch.dict(anthias_settings.data, {'default_duration': 4}):
        row = _convert(_processing_row(src, duration=0))
    assert row.duration == 8


@needs_poppler
def test_duration_is_the_total_spread_over_pages(asset_dir: str) -> None:
    src = _write_pdf(path.join(asset_dir, 'doc1.pdf'), [A4, A4, A4])
    row = _convert(_processing_row(src, duration=10))

    assert row.duration == 10
    assert abs(sum(_frame_durations(row.uri)) - 10000) <= 3


@needs_poppler
def test_duration_below_one_second_per_page_is_raised(asset_dir: str) -> None:
    src = _write_pdf(path.join(asset_dir, 'doc1.pdf'), [A4, A4, A4])
    row = _convert(_processing_row(src, duration=2))

    assert row.duration == 3
    assert _frame_durations(row.uri) == [1000, 1000, 1000]


@needs_poppler
def test_duration_edited_during_conversion_is_applied(asset_dir: str) -> None:
    src = _write_pdf(path.join(asset_dir, 'doc1.pdf'), [A4, A4])
    asset = _processing_row(src, duration=10)
    real_encode = processing._encode_document

    def encode_while_operator_edits(
        pdf_path: str, pages: int, total_seconds: int, output_path: str
    ) -> None:
        Asset.objects.filter(asset_id=asset.asset_id).update(duration=30)
        real_encode(pdf_path, pages, total_seconds, output_path)

    with mock.patch.object(
        processing, '_encode_document', encode_while_operator_edits
    ):
        row = _convert(asset)

    assert row.duration == 30
    assert _frame_durations(row.uri) == [15000, 15000]
    assert row.uri != path.join(asset_dir, 'doc1.webp')
    assert not path.exists(path.join(asset_dir, 'doc1.webp'))


@needs_poppler
def test_duration_edited_during_single_page_conversion_is_applied(
    asset_dir: str,
) -> None:
    src = _write_pdf(path.join(asset_dir, 'doc1.pdf'), [A4])
    asset = _processing_row(src, duration=10)
    encode = processing._encode_document

    def encode_while_operator_edits(*args: Any) -> None:
        encode(*args)
        Asset.objects.filter(asset_id='doc1').update(duration=30)

    with mock.patch.object(
        processing, '_encode_document', encode_while_operator_edits
    ):
        row = _convert(asset)

    assert row.duration == 30


@needs_poppler
def test_encode_timeout_is_a_document_error(asset_dir: str) -> None:
    src = _write_pdf(path.join(asset_dir, 'doc1.pdf'), [A4, A4])
    row = _processing_row(src)
    with (
        mock.patch.object(processing, '_DOCUMENT_ENCODE_TIMEOUT_S', 0),
        pytest.raises(processing.DocumentError, match='took too long'),
    ):
        processing._run_document_normalisation(row)
    assert path.exists(src)
    assert not path.exists(path.join(asset_dir, 'doc1.webp.tmp'))


@needs_poppler
def test_page_limit_rejected_before_rendering(asset_dir: str) -> None:
    src = _write_pdf(path.join(asset_dir, 'doc1.pdf'), [A4, A4, A4])
    row = _processing_row(src)
    with (
        mock.patch.object(processing, 'MAX_DOCUMENT_PAGES', 2),
        mock.patch.object(processing, '_render_pdf_page') as render,
        pytest.raises(processing.DocumentError, match='3 pages'),
    ):
        processing._run_document_normalisation(row)
    render.assert_not_called()
    assert path.exists(src)


@needs_poppler
def test_oversized_output_rejected_and_staging_removed(
    asset_dir: str,
) -> None:
    src = _write_pdf(path.join(asset_dir, 'doc1.pdf'), [A4, A4])
    row = _processing_row(src)
    with (
        mock.patch.object(processing, 'MAX_DOCUMENT_BYTES', 10),
        pytest.raises(processing.DocumentError, match='MB limit'),
    ):
        processing._run_document_normalisation(row)
    assert path.exists(src)
    assert not path.exists(path.join(asset_dir, 'doc1.webp'))
    assert not path.exists(path.join(asset_dir, 'doc1.webp.tmp'))


@needs_poppler
def test_not_a_pdf_is_rejected(asset_dir: str) -> None:
    src = path.join(asset_dir, 'doc1.pdf')
    with open(src, 'wb') as handle:
        handle.write(b'this is not a pdf')
    row = _processing_row(src)
    with pytest.raises(processing.DocumentError, match='could not be read'):
        processing._run_document_normalisation(row)


def test_password_protected_pdf_is_rejected(asset_dir: str) -> None:
    src = path.join(asset_dir, 'doc1.pdf')
    with open(src, 'wb') as handle:
        handle.write(b'%PDF-1.7\n')
    result = subprocess.CompletedProcess(
        ['pdfinfo'], 1, b'', b'Command Line Error: Incorrect password\n'
    )
    row = _processing_row(src)
    with (
        mock.patch.object(processing, '_run_tool', return_value=result),
        pytest.raises(processing.DocumentError, match='password-protected'),
    ):
        processing._run_document_normalisation(row)


def test_page_render_timeout_names_the_page() -> None:
    with (
        mock.patch.object(
            processing,
            '_run_tool',
            side_effect=subprocess.TimeoutExpired('pdftoppm', 60),
        ),
        pytest.raises(processing.DocumentError, match='Page 4'),
    ):
        processing._render_pdf_page('/nonexistent.pdf', 4)


def test_missing_source_raises_file_not_found(asset_dir: str) -> None:
    row = _processing_row(path.join(asset_dir, 'gone.pdf'))
    with pytest.raises(FileNotFoundError):
        processing._run_document_normalisation(row)


def test_on_failure_writes_document_error_without_prefix(
    asset_dir: str,
) -> None:
    _processing_row(path.join(asset_dir, 'doc1.pdf'))
    with mock.patch.object(processing, '_notify'):
        processing._NormalizeAssetTask().on_failure(
            processing.DocumentError('This PDF has no pages.'),
            'task-id',
            ('doc1',),
            {},
            None,
        )
    row = Asset.objects.get(asset_id='doc1')
    assert row.is_processing is False
    assert row.metadata['error_message'] == 'This PDF has no pages.'


@pytest.mark.parametrize(
    ('uri', 'task'),
    [
        ('/data/anthias_assets/x.pdf', 'normalize_document_asset'),
        ('/data/anthias_assets/x.heic', 'normalize_image_asset'),
    ],
)
def test_dispatch_routes_pdf_to_document_task(uri: str, task: str) -> None:
    Asset.objects.create(
        asset_id='x', name='x', uri=uri, mimetype='image', duration=10
    )
    with mock.patch(f'anthias_server.celery_tasks.{task}.delay') as delay:
        processing.dispatch_normalize_image('x')
    delay.assert_called_once_with('x')


def test_pdf_needs_image_processing() -> None:
    assert processing.needs_image_processing('/a/b/upload.PDF')
    assert processing.is_document('/a/b/upload.pdf')
    assert not processing.is_document('/a/b/upload.png')


def test_is_pdf_file_sniffs_header(tmp_path: Any) -> None:
    pdf = tmp_path / 'noext'
    pdf.write_bytes(b'\n%PDF-1.4\n...')
    other = tmp_path / 'other'
    other.write_bytes(b'\x89PNG\r\n')
    assert processing.is_pdf_file(str(pdf))
    assert not processing.is_pdf_file(str(other))
    assert not processing.is_pdf_file(str(tmp_path / 'missing'))


@needs_poppler
def test_retime_spreads_duration_and_moves_file(asset_dir: str) -> None:
    src = _write_pdf(path.join(asset_dir, 'doc1.pdf'), [A4, A4, A4, A4])
    row = _convert(_processing_row(src, duration=10))
    old_uri = row.uri
    assert old_uri is not None

    processing.set_asset_duration(row, 60)

    stored = Asset.objects.get(asset_id='doc1')
    assert stored.uri == row.uri != old_uri
    assert stored.duration == row.duration == 60
    assert not path.exists(old_uri)
    assert _frame_durations(row.uri) == [15000, 15000, 15000, 15000]


@needs_poppler
def test_retime_enforces_one_second_per_page(asset_dir: str) -> None:
    src = _write_pdf(path.join(asset_dir, 'doc1.pdf'), [A4, A4, A4])
    row = _convert(_processing_row(src, duration=10))

    processing.set_asset_duration(row, 1)

    assert row.duration == 3
    assert sum(_frame_durations(row.uri)) == 3000


def test_set_duration_on_plain_image_only_sets_field() -> None:
    asset = Asset(asset_id='img', uri='/x.png', duration=10, metadata={})
    with mock.patch.object(processing, 'retime_document') as retime:
        processing.set_asset_duration(asset, 30)
    retime.assert_not_called()
    assert asset.duration == 30


def test_set_duration_falls_back_when_file_is_missing(asset_dir: str) -> None:
    missing = path.join(asset_dir, 'doc.webp')
    asset = Asset(
        asset_id='doc',
        uri=missing,
        duration=10,
        metadata={'document': {'pages': 2}},
    )
    processing.set_asset_duration(asset, 30)
    assert asset.duration == 30
    assert asset.uri == missing


def test_retime_refuses_a_file_outside_the_asset_dir(
    asset_dir: str, tmp_path: Any
) -> None:
    confined = tmp_path / 'assets'
    confined.mkdir()
    anthias_settings['assetdir'] = str(confined)
    outside = tmp_path / 'outside.webp'
    first, second = (Image.new('RGB', (8, 8), c) for c in ('red', 'blue'))
    first.save(outside, save_all=True, append_images=[second], duration=5000)
    original = outside.read_bytes()
    uri = f'{confined}/../outside.webp'
    asset = Asset(
        asset_id='doc',
        uri=uri,
        duration=10,
        metadata={'document': {'pages': 2}},
    )

    processing.set_asset_duration(asset, 30)

    assert asset.uri == uri
    assert outside.read_bytes() == original
    assert sorted(tmp_path.iterdir()) == [confined, outside]


def test_scaled_durations_keep_the_exact_total() -> None:
    assert processing._scaled_durations([7000, 7000, 7000], 10000) == [
        3333,
        3333,
        3334,
    ]
    assert processing._scaled_durations([3000, 9000], 4000) == [1000, 3000]
