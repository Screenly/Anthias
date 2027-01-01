"""Browser tests for the Light / Dark / System theme switch.

Everything here drives a real Chromium against the running server. The
OS preference is emulated with Playwright's ``color_scheme`` and
``emulate_media``, and a stored choice is seeded through the context's
``storage_state``, the way a returning browser would have it. Nothing
writes ``data-theme`` itself: the attribute is only ever read, so each
test fails if theme.js stops doing its job.

"Before first paint" is checked by an init script that watches the
document while it is parsed and records ``data-theme`` at the moment
``<body>`` is inserted. Nothing can be painted before the body exists,
so a theme set by then cannot flash.

The error pages are not loaded here: the integration server runs with
DEBUG on, which swaps them for Django's debug 404. They include the
same _theme_head.html and _theme_toggle.html partials, which
test_design_tokens.py checks statically.
"""

import os
from collections.abc import Iterator
from typing import Any

import pytest
from playwright.sync_api import Browser, BrowserContext, Page, expect

BASE_URL = os.environ.get('ANTHIAS_TEST_BASE_URL', 'http://localhost:8080')
STORAGE_KEY = 'anthias.appearance'

# Records data-theme when <body> is inserted, i.e. before any paint.
THEME_AT_BODY = """
window.__themeAtBody = undefined;
new MutationObserver((_, observer) => {
  if (document.body) {
    window.__themeAtBody = document.documentElement.getAttribute('data-theme');
    observer.disconnect();
  }
}).observe(document, { childList: true, subtree: true });
"""

PAGES = ['/', '/login/']


def _context(
    browser: Browser,
    *,
    scheme: str,
    stored: str | None = None,
    viewport: dict[str, int] | None = None,
) -> BrowserContext:
    options: dict[str, Any] = {
        'color_scheme': scheme,
        'viewport': viewport or {'width': 1400, 'height': 900},
    }
    if stored is not None:
        options['storage_state'] = {
            'cookies': [],
            'origins': [
                {
                    'origin': BASE_URL,
                    'localStorage': [{'name': STORAGE_KEY, 'value': stored}],
                }
            ],
        }
    context = browser.new_context(**options)
    context.add_init_script(THEME_AT_BODY)
    return context


@pytest.fixture
def contexts(browser: Browser) -> Iterator[list[BrowserContext]]:
    opened: list[BrowserContext] = []
    yield opened
    for context in opened:
        context.close()


def _open(
    contexts: list[BrowserContext],
    browser: Browser,
    path: str,
    **kwargs: Any,
) -> Page:
    context = _context(browser, **kwargs)
    contexts.append(context)
    page = context.new_page()
    page.goto(f'{BASE_URL}{path}')
    return page


def _theme(page: Page) -> str | None:
    theme: str | None = page.evaluate(
        "document.documentElement.getAttribute('data-theme')"
    )
    return theme


def _surface(page: Page) -> str:
    """The resolved --color-surface, to prove the CSS followed too."""
    surface: str = page.evaluate(
        'getComputedStyle(document.documentElement)'
        ".getPropertyValue('--color-surface').trim()"
    )
    return surface


def _toggle(page: Page) -> Any:
    return page.get_by_role('group', name='Colour theme').first


@pytest.mark.integration
@pytest.mark.parametrize('path', PAGES)
@pytest.mark.parametrize('scheme', ['light', 'dark'])
def test_system_default_follows_os_before_first_paint(
    browser: Browser,
    contexts: list[BrowserContext],
    path: str,
    scheme: str,
) -> None:
    page = _open(contexts, browser, path, scheme=scheme)
    assert page.evaluate('window.__themeAtBody') == scheme
    assert _theme(page) == scheme
    system = _toggle(page).get_by_role('button', name='System')
    expect(system).to_have_attribute('aria-pressed', 'true')


@pytest.mark.integration
def test_dark_theme_changes_the_rendered_colours(
    browser: Browser, contexts: list[BrowserContext]
) -> None:
    light = _open(contexts, browser, '/', scheme='light')
    dark = _open(contexts, browser, '/', scheme='dark')
    assert _surface(light) != _surface(dark)


@pytest.mark.integration
@pytest.mark.parametrize('path', PAGES)
@pytest.mark.parametrize(
    ('scheme', 'stored'), [('dark', 'light'), ('light', 'dark')]
)
def test_stored_choice_wins_over_os_before_first_paint(
    browser: Browser,
    contexts: list[BrowserContext],
    path: str,
    scheme: str,
    stored: str,
) -> None:
    page = _open(contexts, browser, path, scheme=scheme, stored=stored)
    assert page.evaluate('window.__themeAtBody') == stored
    chosen = _toggle(page).get_by_role('button', name=stored.capitalize())
    expect(chosen).to_have_attribute('aria-pressed', 'true')


@pytest.mark.integration
def test_keyboard_choice_applies_and_persists(
    browser: Browser, contexts: list[BrowserContext]
) -> None:
    page = _open(contexts, browser, '/login/', scheme='light')
    dark = _toggle(page).get_by_role('button', name='Dark')
    dark.focus()
    page.keyboard.press('Enter')
    assert _theme(page) == 'dark'
    expect(dark).to_have_attribute('aria-pressed', 'true')
    expect(
        _toggle(page).get_by_role('button', name='System')
    ).to_have_attribute('aria-pressed', 'false')
    assert page.evaluate(f"localStorage.getItem('{STORAGE_KEY}')") == 'dark'

    light = _toggle(page).get_by_role('button', name='Light')
    light.focus()
    page.keyboard.press('Space')
    assert _theme(page) == 'light'

    page.reload()
    assert page.evaluate('window.__themeAtBody') == 'light'


@pytest.mark.integration
def test_system_choice_follows_os_changes_live(
    browser: Browser, contexts: list[BrowserContext]
) -> None:
    page = _open(contexts, browser, '/', scheme='light')
    assert _theme(page) == 'light'
    page.emulate_media(color_scheme='dark')
    page.wait_for_function(
        "document.documentElement.getAttribute('data-theme') === 'dark'"
    )

    # An explicit choice stops the page following the OS.
    _toggle(page).get_by_role('button', name='Light').click()
    page.emulate_media(color_scheme='light')
    page.emulate_media(color_scheme='dark')
    page.wait_for_timeout(100)
    assert _theme(page) == 'light'


@pytest.mark.integration
def test_toggle_in_mobile_navbar(
    browser: Browser, contexts: list[BrowserContext]
) -> None:
    page = _open(
        contexts,
        browser,
        '/',
        scheme='light',
        viewport={'width': 390, 'height': 844},
    )
    nav = page.locator('nav.app-nav')
    toggle = nav.get_by_role('group', name='Colour theme')
    expect(toggle).to_be_hidden()
    nav.get_by_role('button', name='Toggle navigation').click()
    expect(toggle).to_be_visible()
    toggle.get_by_role('button', name='Dark').click()
    assert _theme(page) == 'dark'
