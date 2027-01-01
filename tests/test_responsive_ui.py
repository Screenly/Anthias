"""Browser checks for small screens, zoom and reduced motion.

Each test pins one fix from the UI/UX review of the design-system PR:

* the Light / Dark / System switch on the login page stays clear of the
  card, clickable and readable on short viewports and at 200 % zoom
  (768 x 844 at 200 % is a 384 x 422 CSS-pixel viewport at 2x);
* the schedule's Previous / Next buttons keep their names when the
  visible labels are hidden below ``md``;
* the schedule does not scroll sideways at 320 px, or 640 px at 200 %;
* a jump to ``/settings/#authentication`` lands below the fixed navbar;
* reduced motion stops the decorative pulses and keeps the status;
* the add-asset dialog keeps its three source tabs on one row.

They drive Chromium against the running server, like
test_theme_switch.py; ANTHIAS_TEST_BASE_URL points them elsewhere.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from typing import Any

import pytest
from playwright.sync_api import Browser, BrowserContext, Page, expect

from anthias_server.app.models import Asset
from tests._seed_data import INITECH_ANNOUNCEMENT

BASE_URL = os.environ.get('ANTHIAS_TEST_BASE_URL', 'http://localhost:8080')
STORAGE_KEY = 'anthias.appearance'

LONG_NAME = (
    'Initech quarterly all-hands recording, final reviewed cut with '
    'captions and the extended Q&A'
)
UNBROKEN_NAME = 'Memo_TPS_cover_sheet_effective_immediately_v3_final.pdf'

# (label, CSS viewport, device scale factor)
SHORT_SCREENS = [
    ('768x844', {'width': 768, 'height': 844}, 1),
    ('768x844-at-200pct', {'width': 384, 'height': 422}, 2),
    ('320x480', {'width': 320, 'height': 480}, 1),
]

# For each switch option: is the centre point the option itself, and
# what contrast does the icon colour have against what is behind it?
# A transparent option shows the switch's own fill, which has to be
# opaque, or the contrast depends on whatever the switch sits over.
SWITCH_PROBE = """() => {
  const rgba = (value) => {
    const [r, g, b, a = 1] = value.match(/[\\d.]+/g).map(Number);
    return { r, g, b, a };
  };
  const luminance = ({ r, g, b }) => {
    const lin = (c) => {
      c /= 255;
      return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
    };
    return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b);
  };
  const ratio = (x, y) => {
    const [hi, lo] = [luminance(x), luminance(y)].sort((p, q) => q - p);
    return (hi + 0.05) / (lo + 0.05);
  };
  const toggle = document.querySelector('.auth-page__theme');
  const card = document.querySelector('.auth-card').getBoundingClientRect();
  const box = toggle.getBoundingClientRect();
  const fill = rgba(getComputedStyle(toggle).backgroundColor);
  return {
    overlapsCard: !(box.bottom <= card.top || box.top >= card.bottom
      || box.right <= card.left || box.left >= card.right),
    fillAlpha: fill.a,
    options: [...toggle.querySelectorAll('[data-theme-choice]')].map((btn) => {
      const r = btn.getBoundingClientRect();
      const hit = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
      const own = rgba(getComputedStyle(btn).backgroundColor);
      const behind = own.a > 0 ? own : fill;
      return {
        choice: btn.dataset.themeChoice,
        onTop: btn.contains(hit),
        inViewport: r.top >= 0 && r.left >= 0
          && r.bottom <= innerHeight && r.right <= innerWidth,
        contrast: ratio(rgba(getComputedStyle(btn).color), behind),
      };
    }),
  };
}"""


@pytest.fixture
def contexts(browser: Browser) -> Iterator[list[BrowserContext]]:
    opened: list[BrowserContext] = []
    yield opened
    for context in opened:
        context.close()


def _page(
    browser: Browser,
    contexts: list[BrowserContext],
    viewport: dict[str, int],
    *,
    scale: float = 1,
    stored: str | None = None,
    reduced_motion: str = 'no-preference',
) -> Page:
    options: dict[str, Any] = {
        'viewport': viewport,
        'device_scale_factor': scale,
        'color_scheme': 'light',
        'reduced_motion': reduced_motion,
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
    contexts.append(context)
    return context.new_page()


@pytest.fixture
def long_named_assets() -> None:
    Asset.objects.all().delete()
    Asset.objects.create(**{**INITECH_ANNOUNCEMENT, 'name': LONG_NAME})
    Asset.objects.create(
        **{
            **INITECH_ANNOUNCEMENT,
            'asset_id': 'unbrokenname0000000000000000000',
            'name': UNBROKEN_NAME,
            'play_order': 1,
        }
    )


@pytest.mark.integration
@pytest.mark.parametrize(
    ('label', 'viewport', 'scale'),
    SHORT_SCREENS,
    ids=[s[0] for s in SHORT_SCREENS],
)
@pytest.mark.parametrize('stored', ['system', 'light', 'dark'])
def test_login_theme_switch_stays_usable_on_short_screens(
    browser: Browser,
    contexts: list[BrowserContext],
    label: str,
    viewport: dict[str, int],
    scale: float,
    stored: str,
) -> None:
    page = _page(browser, contexts, viewport, scale=scale, stored=stored)
    page.goto(f'{BASE_URL}/login/')

    probe = page.evaluate(SWITCH_PROBE)

    assert not probe['overlapsCard'], f'{label}: the card is under it'
    assert probe['fillAlpha'] >= 0.9, 'the switch needs an opaque fill'
    for option in probe['options']:
        assert option['onTop'], f'{label}: {option["choice"]} is covered'
        assert option['inViewport'], f'{label}: {option["choice"]} is cut'
        # WCAG 1.4.11: icons are graphical objects, 3:1.
        assert option['contrast'] >= 3, (
            f'{label}: {option["choice"]} is {option["contrast"]:.2f}:1'
        )

    # Every option still works where it is.
    for choice in ('dark', 'light', 'system'):
        page.locator(
            f'.auth-page__theme [data-theme-choice="{choice}"]'
        ).click()
        expect(
            page.locator(f'.auth-page__theme [data-theme-choice="{choice}"]')
        ).to_have_attribute('aria-pressed', 'true')


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_playback_buttons_keep_their_names_on_a_phone(
    browser: Browser, contexts: list[BrowserContext]
) -> None:
    page = _page(browser, contexts, {'width': 390, 'height': 844})
    page.goto(BASE_URL)

    previous = page.locator('form[action*="/previous"] button')
    following = page.locator('form[action*="/next"] button')
    # The visible labels are display: none below md.
    expect(previous.get_by_text('Previous')).to_be_hidden()
    expect(previous).to_have_accessible_name('Previous asset')
    expect(following).to_have_accessible_name('Next asset')


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ('viewport', 'scale'),
    [
        ({'width': 320, 'height': 800}, 1),
        # 640 x 800 at 200 % zoom.
        ({'width': 320, 'height': 400}, 2),
    ],
    ids=['320', '640-at-200pct'],
)
def test_schedule_does_not_scroll_sideways_on_narrow_screens(
    browser: Browser,
    contexts: list[BrowserContext],
    long_named_assets: None,
    viewport: dict[str, int],
    scale: float,
) -> None:
    page = _page(browser, contexts, viewport, scale=scale)
    page.goto(BASE_URL)
    expect(page.locator('tr[data-asset-id]')).to_have_count(2)

    widths = page.evaluate(
        '() => [document.documentElement.scrollWidth,'
        ' document.documentElement.clientWidth]'
    )
    assert widths[0] <= widths[1], f'page is {widths[0]}px for {widths[1]}'
    # And no row pokes past its card (the card clips nothing).
    overflow = page.evaluate(
        """() => [...document.querySelectorAll('tr[data-asset-id]')].map(
          (row) => row.getBoundingClientRect().right
            - row.closest('.surface').getBoundingClientRect().right)"""
    )
    assert all(px <= 0.5 for px in overflow), overflow


@pytest.mark.integration
def test_settings_anchor_lands_below_the_navbar(
    browser: Browser, contexts: list[BrowserContext]
) -> None:
    page = _page(browser, contexts, {'width': 390, 'height': 844})
    page.goto(f'{BASE_URL}/settings/#authentication')

    nav_bottom = page.evaluate(
        "() => document.querySelector('.app-nav')"
        '.getBoundingClientRect().bottom'
    )
    section_top = page.evaluate(
        "() => document.getElementById('authentication')"
        '.getBoundingClientRect().top'
    )
    assert section_top >= nav_bottom, (section_top, nav_bottom)


_ANIMATION = (
    '(selector) => getComputedStyle(document.querySelector(selector))'
    '.animationName'
)


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ('reduced_motion', 'expected'),
    [('reduce', 'none'), ('no-preference', None)],
)
def test_reduced_motion_stops_the_pulses(
    browser: Browser,
    contexts: list[BrowserContext],
    long_named_assets: None,
    reduced_motion: str,
    expected: str | None,
) -> None:
    page = _page(
        browser,
        contexts,
        {'width': 1280, 'height': 900},
        reduced_motion=reduced_motion,
    )
    page.goto(BASE_URL)
    live = '.schedule-window--live .schedule-window__dot'
    expect(page.locator(live).first).to_be_visible()
    assert page.evaluate(_ANIMATION, live) == (
        expected or 'schedule-window-pulse'
    )

    page.goto(f'{BASE_URL}/splash-page/')
    dot = '.app-badge__dot--pulse'
    assert page.evaluate(_ANIMATION, dot) == (expected or 'splash-pulse')
    # The status itself stays.
    expect(page.locator('#splash-status-detecting-text')).to_have_text(
        'Detecting network…'
    )


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('width', [320, 390])
def test_add_asset_tabs_share_one_row(
    browser: Browser, contexts: list[BrowserContext], width: int
) -> None:
    page = _page(browser, contexts, {'width': width, 'height': 844})
    page.goto(BASE_URL)
    page.get_by_role('button', name='Add asset', exact=True).click()
    dialog = page.get_by_role('dialog')
    expect(dialog.get_by_role('heading', name='Add asset')).to_be_visible()

    tabs = dialog.get_by_role('tab')
    expect(tabs).to_have_count(3)
    boxes = [tabs.nth(i).bounding_box() for i in range(3)]
    strip = dialog.get_by_role('tablist').bounding_box()
    assert all(b is not None for b in boxes) and strip is not None
    tops = [b['y'] for b in boxes if b]
    # A wrapped tab sits a whole tab height lower; allow sub-row jitter.
    row = min(b['height'] for b in boxes if b) / 2
    assert max(tops) - min(tops) < row, f'tabs wrap at {width}px: {boxes}'
    right = max(b['x'] + b['width'] for b in boxes if b)
    assert right <= strip['x'] + strip['width'] + 0.5


# --- WCAG 2.2 checks axe can't make ---------------------------------------

# The focused element is "obscured" (2.4.11) when none of five points in
# it hit the element itself: something fixed or sticky is on top of it.
_FOCUS_PROBE = """() => {
  const el = document.activeElement;
  if (!el || el === document.body) return null;
  const r = el.getBoundingClientRect();
  const seen = [[.5,.5],[.1,.1],[.9,.1],[.1,.9],[.9,.9]].some(([x, y]) => {
    const px = r.left + r.width * x, py = r.top + r.height * y;
    if (px < 0 || py < 0 || px >= innerWidth || py >= innerHeight) return false;
    const hit = document.elementFromPoint(px, py);
    return !!hit && (el.contains(hit) || hit.contains(el));
  });
  const label = el.id || el.getAttribute('aria-label')
    || (el.textContent || '').trim().slice(0, 30) || el.className;
  // Identity, not label: repeated controls (one per row) share labels,
  // and the walk must only stop when focus comes back to an element.
  window.__focusWalk = window.__focusWalk || new WeakMap();
  const revisit = window.__focusWalk.has(el);
  if (!revisit) window.__focusWalk.set(el, true);
  return { label: el.tagName + ':' + label, revisit, seen };
}"""


def _focus_walk(
    page: Page, limit: int = 200, *, close_pickers: bool = False
) -> tuple[list[str], list[str]]:
    """Tab until focus returns to an element already visited.

    Returns every stop's label, in order, and the obscured ones.
    """
    hidden: list[str] = []
    visited: list[str] = []
    for _ in range(limit):
        page.keyboard.press('Tab')
        # A date picker's calendar is content the user opened, which
        # 2.4.11 exempts; a keyboard user closes it with Escape.
        if close_pickers and page.locator('.flatpickr-calendar.open').count():
            page.keyboard.press('Escape')
        stop = page.evaluate(_FOCUS_PROBE)
        if stop is None:
            continue
        if stop['revisit']:
            break
        visited.append(stop['label'])
        if not stop['seen']:
            hidden.append(stop['label'])
    assert visited, 'nothing took focus'
    return visited, hidden


def _obscured_focus_stops(
    page: Page, limit: int = 200, *, close_pickers: bool = False
) -> list[str]:
    return _focus_walk(page, limit, close_pickers=close_pickers)[1]


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    'viewport',
    [{'width': 1440, 'height': 600}, {'width': 390, 'height': 640}],
    ids=['1440', '390'],
)
def test_focus_is_not_hidden_under_the_bulk_bar(
    browser: Browser,
    contexts: list[BrowserContext],
    long_named_assets: None,
    viewport: dict[str, int],
) -> None:
    """2.4.11: with rows selected the fixed bar covers the page bottom."""
    page = _page(browser, contexts, viewport)
    page.goto(BASE_URL)
    page.locator('.js-row-select').first.check()
    expect(page.locator('.bulk-bar')).to_be_visible()
    page.evaluate('() => { document.activeElement.blur(); scrollTo(0, 0) }')

    visited, hidden = _focus_walk(page)
    assert hidden == []
    # The walk got past every row to the bottom of the page, where the
    # bar sits: the last footer link was a stop.
    assert any(label.endswith(':Support') for label in visited), visited
    rows = page.locator('tr[data-asset-id]').count()
    row_boxes = [
        label
        for label in visited
        if ':Select ' in label and ':Select all' not in label
    ]
    assert len(row_boxes) == rows, visited


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ('viewport', 'scale'),
    [
        ({'width': 390, 'height': 640}, 1),
        # 1280 x 720 at 400 % zoom: the sticky header and footer would
        # cover the whole card.
        ({'width': 320, 'height': 180}, 4),
    ],
    ids=['390', '1280x720-at-400pct'],
)
def test_edit_dialog_fields_stay_visible_when_focused(
    browser: Browser,
    contexts: list[BrowserContext],
    long_named_assets: None,
    viewport: dict[str, int],
    scale: float,
) -> None:
    """2.4.11 and 1.4.10 inside the scrolling dialog."""
    page = _page(browser, contexts, viewport, scale=scale)
    page.goto(BASE_URL)
    page.locator('tr[data-asset-id] button[title="Edit"]').first.click()
    expect(page.get_by_role('dialog').first).to_be_visible()
    assert _obscured_focus_stops(page, limit=40, close_pickers=True) == []


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_escape_closes_the_date_picker_before_the_dialog(
    browser: Browser,
    contexts: list[BrowserContext],
    long_named_assets: None,
) -> None:
    page = _page(browser, contexts, {'width': 1280, 'height': 800})
    page.goto(BASE_URL)
    page.locator('tr[data-asset-id] button[title="Edit"]').first.click()
    start = page.locator('#edit-start')
    # The pickers are bound a frame after the dialog opens.
    expect(start).to_have_class(re.compile(r'\bflatpickr-input\b'))
    start.focus()
    expect(page.locator('.flatpickr-calendar.open')).to_have_count(1)

    page.keyboard.press('Escape')
    expect(page.locator('.flatpickr-calendar.open')).to_have_count(0)
    expect(start).to_be_focused()
    expect(page.get_by_role('dialog', name='Edit asset')).to_be_visible()

    page.keyboard.press('Escape')
    expect(page.get_by_role('dialog', name='Edit asset')).to_be_hidden()


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('width', [390, 1440])
def test_small_controls_meet_the_target_size(
    browser: Browser,
    contexts: list[BrowserContext],
    long_named_assets: None,
    width: int,
) -> None:
    """2.5.8: 24 x 24 CSS px for the row checkboxes (their label is the
    hit area), the footer links and every icon-only button."""
    page = _page(browser, contexts, {'width': width, 'height': 900})
    page.goto(BASE_URL)
    small = page.evaluate(
        """() => [
          ...document.querySelectorAll('.asset-select'),
          ...document.querySelectorAll('#footer .links a'),
          ...document.querySelectorAll('.app-btn-icon, .drag-handle'),
          ...document.querySelectorAll('[data-theme-choice]'),
        ].filter((el) => el.getClientRects().length)
         .map((el) => {
           const r = el.getBoundingClientRect();
           return [el.className || el.tagName, r.width, r.height];
         })
         .filter(([, w, h]) => w < 24 || h < 24)"""
    )
    assert small == []


@pytest.mark.integration
@pytest.mark.parametrize('path', ['/login/', '/splash-page/', '/hotspot/'])
def test_page_resets_beat_the_global_body_and_main_rules(
    browser: Browser, contexts: list[BrowserContext], path: str
) -> None:
    """The bare `body` / `main` rules sit in @layer base (elements.css),
    so the component-layer resets on these full-bleed pages win: no
    navbar offset, their own background, and no global `main` height
    floor making a page that fits scroll."""
    page = _page(browser, contexts, {'width': 1280, 'height': 800})
    page.goto(f'{BASE_URL}{path}')
    styles = page.evaluate(
        """() => {
          const body = getComputedStyle(document.body);
          const root = document.documentElement;
          return {
            padTop: body.paddingTop,
            image: body.backgroundImage,
            scroll: root.scrollHeight - innerHeight,
            shellFloor: getComputedStyle(document.querySelector('main'))
              .minHeight,
          };
        }"""
    )
    assert styles['padTop'] == '0px'
    assert styles['scroll'] <= 0, styles
    if path == '/login/':
        # The auth shell fills the page by flex, not the 520 px floor.
        assert styles['shellFloor'] == '0px', styles
    else:
        assert styles['image'].startswith('radial-gradient'), styles
