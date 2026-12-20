"""axe-core WCAG 2.2 AA scan of every page, in both themes and widths.

Anthias claims WCAG 2.2 AA (anthias.screenly.io/features/#accessibility).
This runs axe-core against the live server with only the WCAG rule sets:
``wcag2a``, ``wcag2aa``, ``wcag21a``, ``wcag21aa`` and ``wcag22aa``.
Any violation fails the build. The scan covers every page, in light and
dark, at 390 and 1440 px, plus the states that only exist after a
click: the add, edit, preview and delete dialogs, the bulk-action bar, the
reorder menu and the mobile navigation drawer (which holds the theme
switch at 390 px; at 1440 px the switch is in the navbar and is scanned
with every page).

axe-core comes from ``node_modules`` (a devDependency, installed by
bin/prepare_test_environment.sh with the rest of the frontend build).

What axe cannot judge (focus order, focus under fixed headers, reflow at
400 %, text spacing, target sizes it can't measure, error handling) is
checked by hand and by the browser tests in test_responsive_ui.py; the
PR description has the criterion-by-criterion record.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import (
    Browser,
    BrowserContext,
    Page,
    ViewportSize,
    expect,
)

from anthias_server.app.models import Asset
from tests._seed_data import home_seed_assets

BASE_URL = os.environ.get('ANTHIAS_TEST_BASE_URL', 'http://localhost:8080')
STORAGE_KEY = 'anthias.appearance'
AXE = (
    Path(__file__).resolve().parent.parent / 'node_modules/axe-core/axe.min.js'
)
TAGS = ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa']

PAGES = [
    '/',
    '/settings/',
    '/system-info/',
    '/integrations/',
    '/settings/import/yodeck/',
    '/settings/migrate-to-screenly/',
    '/screens/',
    '/login/',
    '/splash-page/',
    '/hotspot/',
]
VIEWPORTS: dict[str, ViewportSize] = {
    '390': {'width': 390, 'height': 844},
    '1440': {'width': 1440, 'height': 900},
}
THEMES = ['light', 'dark']


def _open_add(page: Page) -> None:
    page.locator('#add-asset-button').click()
    expect(page.get_by_role('dialog')).to_be_visible()


def _open_edit(page: Page) -> None:
    page.locator('tr[data-asset-id] button[title="Edit"]').first.click()
    expect(page.get_by_role('dialog')).to_be_visible()


def _open_preview(page: Page) -> None:
    page.locator('tr[data-asset-id] button[title="Preview"]').first.click()
    expect(page.get_by_role('dialog')).to_be_visible()


def _select_row(page: Page) -> None:
    page.locator('.js-row-select').first.check()
    expect(page.locator('.bulk-bar, [data-bulk-bar]').first).to_be_visible()


def _open_reorder_menu(page: Page) -> None:
    page.locator('tr[data-asset-id] .drag-handle').first.click()
    expect(page.locator('.reorder-menu:popover-open')).to_be_visible()


def _open_delete(page: Page) -> None:
    page.locator('tr[data-asset-id] button[title="Delete"]').first.click()
    expect(page.get_by_role('dialog').first).to_be_visible()


def _open_nav(page: Page) -> None:
    page.locator('.app-nav-toggler').click()
    expect(page.locator('.app-nav .theme-toggle')).to_be_visible()


# (name, viewports it applies to, action on the home page)
STATES: list[tuple[str, list[str], Callable[[Page], None]]] = [
    ('add-dialog', ['390', '1440'], _open_add),
    ('edit-dialog', ['390', '1440'], _open_edit),
    ('preview-dialog', ['390', '1440'], _open_preview),
    ('delete-dialog', ['390', '1440'], _open_delete),
    ('bulk-bar', ['390', '1440'], _select_row),
    ('reorder-menu', ['390', '1440'], _open_reorder_menu),
    ('mobile-nav', ['390'], _open_nav),
]


@pytest.fixture(scope='module')
def axe_source() -> str:
    return AXE.read_text()


@pytest.fixture
def contexts(browser: Browser) -> Iterator[list[BrowserContext]]:
    opened: list[BrowserContext] = []
    yield opened
    for context in opened:
        context.close()


@pytest.fixture
def seeded() -> None:
    Asset.objects.all().delete()
    for spec in home_seed_assets():
        Asset.objects.create(**spec)


def _page(
    browser: Browser,
    contexts: list[BrowserContext],
    viewport: str,
    theme: str,
) -> Page:
    context = browser.new_context(
        viewport=VIEWPORTS[viewport],
        color_scheme='light',
        storage_state={
            'cookies': [],
            'origins': [
                {
                    'origin': BASE_URL,
                    'localStorage': [{'name': STORAGE_KEY, 'value': theme}],
                }
            ],
        },
    )
    contexts.append(context)
    return context.new_page()


# Finite animations and transitions (a dialog fading in) have to finish
# first, or axe measures half-transparent text. Infinite ones (the live
# pulse) never finish and don't change text colour.
_SETTLED = """() => document.getAnimations().every(
  (a) => a.playState !== 'running'
    || a.effect.getComputedTiming().iterations === Infinity)"""


def _violations(page: Page, axe_source: str) -> list[dict[str, Any]]:
    page.wait_for_function(_SETTLED)
    page.add_script_tag(content=axe_source)
    result: dict[str, Any] = page.evaluate(
        """async (tags) => {
          const r = await axe.run(document, {
            runOnly: { type: 'tag', values: tags },
            resultTypes: ['violations'],
          });
          return { violations: r.violations.map((v) => ({
            id: v.id,
            impact: v.impact,
            help: v.help,
            nodes: v.nodes.slice(0, 5).map((n) => ({
              target: n.target.join(' '),
              summary: n.failureSummary,
            })),
          })) };
        }""",
        TAGS,
    )
    return list(result['violations'])


def _assert_clean(violations: list[dict[str, Any]], where: str) -> None:
    assert not violations, f'{where}: axe WCAG violations\n' + json.dumps(
        violations, indent=1
    )


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('theme', THEMES)
@pytest.mark.parametrize('viewport', list(VIEWPORTS))
@pytest.mark.parametrize('path', PAGES)
def test_page_has_no_wcag_violations(
    browser: Browser,
    contexts: list[BrowserContext],
    axe_source: str,
    seeded: None,
    path: str,
    viewport: str,
    theme: str,
) -> None:
    page = _page(browser, contexts, viewport, theme)
    page.goto(f'{BASE_URL}{path}', wait_until='networkidle')
    _assert_clean(
        _violations(page, axe_source), f'{path} {theme} {viewport}px'
    )


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('theme', THEMES)
@pytest.mark.parametrize(
    ('state', 'viewport', 'action'),
    [(n, v, a) for n, vps, a in STATES for v in vps],
    ids=[f'{n}-{v}' for n, vps, _a in STATES for v in vps],
)
def test_interactive_state_has_no_wcag_violations(
    browser: Browser,
    contexts: list[BrowserContext],
    axe_source: str,
    seeded: None,
    state: str,
    viewport: str,
    action: Callable[[Page], None],
    theme: str,
) -> None:
    page = _page(browser, contexts, viewport, theme)
    page.goto(BASE_URL, wait_until='networkidle')
    action(page)
    _assert_clean(
        _violations(page, axe_source), f'{state} {theme} {viewport}px'
    )
