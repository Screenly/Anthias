"""Peak RSS and wall time of the upload image pipeline, Rust vs Pillow.

Runs the real ``anthias_server.processing`` functions, once per
implementation, each in a fresh child process so its peak RSS is its own:

* ``fit``: ``_downscale_image_in_place`` with the low-RAM fit on, which
  is what a Pi 2/3 does to an over-1080p JPEG or PNG.
* ``webp``: ``_convert_image_to_webp`` at full resolution, which is what
  a board with enough RAM does to a TIFF/BMP/ICO/TGA. Skipped by default
  on boards under 1.5 GiB, where Pillow can run the board out of memory.

The fixtures are a 50 MP JPEG and a 35 MP PNG, generated on first run
into ``--workdir`` and reused after. It needs the server's Python
environment (Django, Pillow and the anthias_native wheel), so on a
device run it inside the celery container:

    python rust/scripts/bench_image.py --workdir /data/bench

Prints one line per run and a JSON summary. ``peak`` is the child's
``VmHWM``; ``delta`` subtracts the RSS after imports, which is the
part the image work adds.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[2]

FIXTURES = {
    # 8660 x 5773 = 49 994 180 pixels, just under the 50 MP cap.
    'jpeg-50mp': ('photo.jpg', (8660, 5773)),
    'png-35mp': ('poster.png', (7000, 5000)),
}


def _mem_total_kb() -> int:
    try:
        with open('/proc/meminfo') as handle:
            for line in handle:
                if line.startswith('MemTotal:'):
                    return int(line.split()[1])
    except OSError:
        pass
    return 0


def _peak_kb() -> int:
    """This process's peak RSS. ``VmHWM`` starts again at ``exec``;
    ``ru_maxrss`` would carry over the parent's peak."""
    with open('/proc/self/status') as handle:
        for line in handle:
            if line.startswith('VmHWM:'):
                return int(line.split()[1])
    raise RuntimeError('no VmHWM in /proc/self/status')


def _make_fixture(name: str, out: Path) -> None:
    """Photo-like content: gradients plus noise, so neither format can
    compress it to nothing and the decoders do real work."""
    from PIL import Image, ImageChops

    _file, size = FIXTURES[name]
    across = Image.linear_gradient('L').rotate(90).resize(size)
    down = Image.linear_gradient('L').resize(size)
    noise = Image.effect_noise(size, 40)
    image = Image.merge(
        'RGB',
        (
            ImageChops.add(across, noise, scale=2),
            ImageChops.add(down, noise, scale=2),
            ImageChops.add(across, down, scale=2),
        ),
    )
    if out.suffix == '.png':
        image.save(out, 'PNG', compress_level=6)
    else:
        image.save(out, 'JPEG', quality=90)


def _child(implementation: str, operation: str, src: str, out: str) -> None:
    sys.path.insert(0, str(_ROOT / 'src'))
    os.environ.setdefault(
        'DJANGO_SETTINGS_MODULE', 'anthias_server.django_project.settings'
    )
    import django

    django.setup()
    from unittest import mock

    from anthias_server import processing

    baseline = _peak_kb()
    run = (
        processing._downscale_image_in_place
        if operation == 'fit'
        else processing._convert_image_to_webp
    )
    with (
        mock.patch.object(
            processing, '_use_native_image', implementation == 'rust'
        ),
        mock.patch.object(
            processing, 'is_low_ram_device', return_value=operation == 'fit'
        ),
    ):
        start = time.perf_counter()
        run(src, out)
        wall = time.perf_counter() - start
    peak = _peak_kb()
    print(
        json.dumps(
            {
                'wall_s': round(wall, 3),
                'peak_mb': round(peak / 1024, 1),
                'delta_mb': round((peak - baseline) / 1024, 1),
                'out_bytes': os.path.getsize(out),
            }
        )
    )


def _run_once(
    implementation: str, operation: str, src: Path, out: Path
) -> dict[str, Any]:
    proc = subprocess.run(
        [
            sys.executable,
            __file__,
            '--child',
            implementation,
            operation,
            str(src),
            str(out),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    out.unlink(missing_ok=True)
    if proc.returncode != 0:
        print(proc.stderr[-2000:], file=sys.stderr)
        return {'error': proc.returncode}
    result: dict[str, Any] = json.loads(proc.stdout.splitlines()[-1])
    return result


def _bench(
    name: str,
    operation: str,
    implementation: str,
    src: Path,
    out: Path,
    repeat: int,
) -> dict[str, Any]:
    """Best of ``repeat`` runs; stops at the first failure."""
    runs = []
    for _ in range(repeat):
        runs.append(_run_once(implementation, operation, src, out))
        if 'error' in runs[-1]:
            break
    row: dict[str, Any] = {
        'fixture': name,
        'operation': operation,
        'implementation': implementation,
        'runs': runs,
    }
    label = f'{name:10} {operation:5} {implementation:7}'
    ok = [r for r in runs if 'error' not in r]
    if not ok:
        print(f'{label} FAILED (exit {runs[0]["error"]})', flush=True)
        return row
    row['wall_s'] = min(r['wall_s'] for r in ok)
    row['peak_mb'] = max(r['peak_mb'] for r in ok)
    row['delta_mb'] = max(r['delta_mb'] for r in ok)
    row['out_bytes'] = ok[-1]['out_bytes']
    print(
        f'{label} wall {row["wall_s"]:7.2f}s  '
        f'peak {row["peak_mb"]:7.1f} MB  '
        f'delta {row["delta_mb"]:7.1f} MB  '
        f'out {row["out_bytes"] / 1e6:6.2f} MB',
        flush=True,
    )
    return row


def _ensure_fixture(name: str, src: Path) -> None:
    if src.exists():
        return
    print(f'generating {src} ...', flush=True)
    # In a child, so this process stays small.
    subprocess.run(
        [sys.executable, __file__, '--fixture', name, str(src)], check=True
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--workdir', type=Path, default=Path('bench-image'))
    parser.add_argument('--repeat', type=int, default=3)
    parser.add_argument(
        '--webp',
        choices=('auto', 'yes', 'no'),
        default='auto',
        help='run the full-resolution WebP conversion (auto: >= 1.5 GiB)',
    )
    parser.add_argument('--child', nargs=4, help=argparse.SUPPRESS)
    parser.add_argument('--fixture', nargs=2, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.child:
        _child(*args.child)
        return 0
    if args.fixture:
        _make_fixture(args.fixture[0], Path(args.fixture[1]))
        return 0

    # The operator picks where the fixtures go on their own machine;
    # nothing here is reachable by anyone else.
    workdir = args.workdir.resolve()  # NOSONAR: local benchmark CLI path
    workdir.mkdir(parents=True, exist_ok=True)
    mem_kb = _mem_total_kb()
    run_webp = args.webp == 'yes' or (
        args.webp == 'auto' and mem_kb >= 1536 * 1024
    )
    operations = ['fit', 'webp'] if run_webp else ['fit']
    print(
        f'{platform.machine()} {platform.python_version()} '
        f'MemTotal={mem_kb // 1024} MiB operations={",".join(operations)}'
    )

    results = []
    for name, (filename, _size) in FIXTURES.items():
        src = workdir / filename
        _ensure_fixture(name, src)
        for operation in operations:
            out_ext = '.webp' if operation == 'webp' else src.suffix
            for implementation in ('pillow', 'rust'):
                out = workdir / f'out-{implementation}{out_ext}'
                results.append(
                    _bench(
                        name, operation, implementation, src, out, args.repeat
                    )
                )
    print(json.dumps({'machine': platform.machine(), 'results': results}))
    failed = any('wall_s' not in row for row in results)
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
