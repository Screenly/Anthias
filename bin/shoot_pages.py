#!/usr/bin/env python
"""Screenshot the management UI without standing up the Docker stack.

Renders pages through Django's test client, serves the repo over a
throwaway HTTP server so ``{% static %}`` URLs resolve, and captures
each page with Playwright at several viewports and in both themes.

The Playwright integration suite is the real check, but it needs the
full compose stack. This is the fast loop for "did that CSS change
break the login page", which is otherwise invisible to the unit tests
because they only assert on markup.

    uv run python bin/shoot_pages.py --out /tmp/shots
    uv run python bin/shoot_pages.py --out /tmp/shots --only login
"""

from __future__ import annotations

import argparse
import os
import shutil
import socket
import sys
import tempfile
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from playwright.sync_api import Browser, Page

REPO = Path(__file__).resolve().parent.parent
STATIC_ROOT = REPO / 'src/anthias_server/app'

os.environ.setdefault('ENVIRONMENT', 'test')
os.environ.setdefault(
    'DJANGO_SETTINGS_MODULE', 'anthias_server.django_project.settings'
)
# A scratch database per run. Without this the settings module resolves
# to the repo's shared test DB, and a capture run would mutate whatever
# the last pytest run left behind.
_SCRATCH_DB = Path(tempfile.gettempdir()) / 'anthias-shots.db'
os.environ.setdefault('ANTHIAS_TEST_DB_PATH', str(_SCRATCH_DB))

# Pages worth a look after any CSS change. The standalone roots come
# first: they have their own <head> and are the ones a change to the
# shared bundle is most likely to break unnoticed.
PAGES: dict[str, str] = {
    'login': '/login/',
    'splash': '/splash-page/',
    'home': '/',
    'settings': '/settings/',
    'system-info': '/system-info/',
    'integrations': '/integrations/',
    'design': '/_design/',
}

# Error pages are rendered from their template rather than fetched by
# URL. The suite runs with ENVIRONMENT=test, hence DEBUG=True, so
# requesting a missing path returns Django's own debug 404 and never
# reaches _error.html.
ERROR_TEMPLATES: dict[str, str] = {
    'error-404': '404.html',
    'error-500': '500.html',
    'error-403': '403.html',
}

VIEWPORTS = {
    'desktop': (1440, 900),
    'tablet': (900, 1200),
    'mobile': (390, 844),
}


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return int(sock.getsockname()[1])


def _serve(root: Path, port: int) -> ThreadingHTTPServer:
    """Serve `root` so /static/... resolves to the built bundles."""
    handler = partial(SimpleHTTPRequestHandler, directory=str(root))
    httpd = ThreadingHTTPServer(('127.0.0.1', port), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


def _setup_django(seed: bool) -> None:
    """Boot Django with the test suite's Redis fake and a scratch DB.

    The Redis fake has to be installed before django.setup(), because
    several modules bind ``r = connect_to_redis()`` at import time.
    Reusing conftest's means this script needs no running broker.

    The scratch database is thrown away on every run, so this can never
    touch a real ~/.anthias/anthias.db.
    """
    sys.path.insert(0, str(REPO))
    import conftest

    conftest._patch_connect_to_redis()

    import django

    django.setup()

    from django.core.management import call_command

    call_command('migrate', run_syncdb=True, verbosity=0)

    if not seed:
        return

    # Same six-asset schedule the marketing captures use, so the table
    # renders every visual branch (mixed mimetypes, durations, and a
    # disabled row) rather than an empty state.
    from anthias_server.app.models import Asset
    from tests._seed_data import home_seed_assets

    if not Asset.objects.exists():
        for fields in home_seed_assets():
            Asset.objects.create(**fields)


def _render(paths: dict[str, str]) -> dict[str, str]:
    """Fetch each page's HTML through the Django test client."""
    from django.test import Client

    client = Client()
    html: dict[str, str] = {}
    for name, url in paths.items():
        response = client.get(url)
        body = response.content.decode('utf-8', 'replace')
        if not body.strip():
            print(f'  ! {name}: empty response ({response.status_code})')
            continue
        html[name] = body
        print(f'  . {name}: {response.status_code} ({len(body)} bytes)')
    return html


def _render_templates(names: dict[str, str]) -> dict[str, str]:
    """Render templates directly, bypassing URL resolution."""
    from django.template.loader import render_to_string

    html: dict[str, str] = {}
    for name, template in names.items():
        body = render_to_string(template)
        html[name] = body
        print(f'  . {name}: {template} ({len(body)} bytes)')
    return html


def _choose_theme(page: Page, theme: str) -> bool:
    """Pick the theme the way a user does: click it in the toggle.

    The choice lands in localStorage, so every later page in the same
    context boots into it on its own. Returns False on a page with no
    reachable toggle (splash, hotspot), so the next page tries again.
    """
    option = page.locator(f'[data-theme-choice="{theme}"]:visible')
    if not option.count():
        menu = page.locator('.app-nav-toggler:visible')
        if not menu.count():
            return False
        menu.first.click()
    page.locator(f'[data-theme-choice="{theme}"]:visible').first.click()
    return True


def _shoot(page: Page, url: str, theme: str, shot: Path, choose: bool) -> bool:
    """Load one page in `theme` and screenshot it.

    With `choose`, pick the theme through the toggle first (and reload
    so the page boots into it). Returns whether the theme is now chosen.
    """
    page.goto(url, wait_until='networkidle')
    chosen = choose and _choose_theme(page, theme)
    if chosen:
        page.reload(wait_until='networkidle')
    actual = page.evaluate(
        "document.documentElement.getAttribute('data-theme')"
    )
    if actual != theme:
        print(f'  ! {shot.name}: theme is {actual}, not {theme}')
    page.screenshot(path=str(shot), full_page=True)
    print(f'  . {shot.name}')
    return chosen


def _capture_context(
    browser: Browser,
    names: list[str],
    port: int,
    out: Path,
    theme: str,
    viewport: tuple[str, tuple[int, int]],
) -> None:
    """Screenshot every page at one viewport in one theme."""
    vp_name, (width, height) = viewport
    context = browser.new_context(
        viewport={'width': width, 'height': height},
        device_scale_factor=2,
        # The OS preference, so a page captured before the toggle is
        # reached (System) resolves the same way.
        color_scheme='dark' if theme == 'dark' else 'light',
    )
    page = context.new_page()
    chosen = False
    for name in names:
        chosen = (
            _shoot(
                page,
                f'http://127.0.0.1:{port}/_shots_tmp/{name}.html',
                theme,
                out / f'{name}-{theme}-{vp_name}.png',
                choose=not chosen,
            )
            or chosen
        )
    context.close()


def _capture(
    names: list[str], port: int, out: Path, themes: list[str]
) -> None:
    """Screenshot every page, at every viewport, in every theme."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        for theme in themes:
            for viewport in VIEWPORTS.items():
                _capture_context(browser, names, port, out, theme, viewport)
        browser.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument(
        '--only',
        nargs='*',
        help='page names to capture (default: all)',
    )
    parser.add_argument(
        '--themes',
        nargs='*',
        default=['light', 'dark'],
    )
    args = parser.parse_args()

    selected = set(args.only) if args.only else None
    wanted = {
        k: v for k, v in PAGES.items() if selected is None or k in selected
    }
    wanted_templates = {
        k: v
        for k, v in ERROR_TEMPLATES.items()
        if selected is None or k in selected
    }
    if not wanted and not wanted_templates:
        known = ', '.join([*PAGES, *ERROR_TEMPLATES])
        print(f'no such page; known: {known}')
        return 2

    out: Path = args.out
    # Clear only this script's own artefacts, never the directory. --out
    # is a path a human types, and rmtree on it would take a real tree
    # with one typo; unlinking the PNGs keeps reruns just as repeatable.
    if out.exists() and not out.is_dir():
        print(f'--out exists and is not a directory: {out}')
        return 2
    out.mkdir(parents=True, exist_ok=True)
    for stale in out.glob('*.png'):
        stale.unlink()

    _setup_django(seed=True)

    print('rendering:')
    pages = _render(wanted) if wanted else {}
    if wanted_templates:
        pages.update(_render_templates(wanted_templates))
    if not pages:
        return 1

    # Django's test client emits absolute /static/... URLs, so the pages
    # are written into the tree the server roots at.
    staging = STATIC_ROOT / '_shots_tmp'
    staging.mkdir(exist_ok=True)
    try:
        for name, body in pages.items():
            (staging / f'{name}.html').write_text(body, encoding='utf-8')

        port = _free_port()
        httpd = _serve(STATIC_ROOT, port)
        try:
            print('capturing:')
            _capture(list(pages), port, out, args.themes)
        finally:
            httpd.shutdown()
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    print(f'\n{len(list(out.glob("*.png")))} screenshots in {out}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
