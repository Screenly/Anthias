"""Accessible names for icon buttons and links in the templates.

Tabler icons are a font: each ``<i class="ti ...">`` paints a
private-use glyph (U+ED48 and friends) through ``::before``, and a
screen reader reads that glyph into the name of the button around it.
Two rules keep the glyphs out of the accessibility tree:

1. Every Tabler icon carries ``aria-hidden="true"``.
2. Every button and link has a name that does not depend on the
   viewport: visible text, an ``sr-only`` label, ``aria-label`` or
   ``aria-labelledby``. Text in a ``hidden md:inline`` span is not a
   name, since ``display: none`` drops it below that breakpoint (the
   schedule's Previous / Next at 390 px).

These are static scans, so a template-only change is checked too.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SERVER = REPO / 'src/anthias_server'

_COMMENT = re.compile(
    r'\{%\s*comment\s*%\}.*?\{%\s*endcomment\s*%\}|\{#.*?#\}', re.DOTALL
)
_BLOCK_TAG = re.compile(r'\{%.*?%\}', re.DOTALL)
_VARIABLE = re.compile(r'\{\{.*?\}\}', re.DOTALL)
# `hidden` plus a breakpoint display utility: shown only from that width.
_BREAKPOINT_DISPLAY = re.compile(
    r'(?:sm|md|lg|xl|2xl):(?:inline|block|flex|inline-flex|grid)'
)


def _responsive_hidden(classes: str) -> bool:
    tokens = classes.split()
    return 'hidden' in tokens and any(
        _BREAKPOINT_DISPLAY.fullmatch(t) for t in tokens
    )


_NAMING_ATTRS = (
    'aria-label',
    'aria-labelledby',
    ':aria-label',
    'x-bind:aria-label',
)
_TEXT_ATTRS = ('x-text', 'x-html')
_VOID = frozenset(
    {
        'area',
        'br',
        'col',
        'embed',
        'hr',
        'img',
        'input',
        'link',
        'meta',
        'source',
        'track',
        'wbr',
    }
)


_TRANSLATE_TAG = re.compile(r'\{%\s*(?:translate|trans)\s.*?%\}', re.DOTALL)
_STORED_AS = re.compile(r'\sas\s+\w+\s*%\}$')


def _prepare(text: str) -> str:
    """Drop comments and block tags; a {{ variable }} is text.

    So is a ``{% translate %}`` that prints its string (one with
    ``as name`` prints nothing). A ``{% blocktranslate %}`` body is
    already left in place as text once its tags are dropped.

    Removed spans keep their newlines so reported lines stay right.
    """

    def blank(match: re.Match[str]) -> str:
        return '\n' * match.group(0).count('\n')

    text = _COMMENT.sub(blank, text)
    text = _TRANSLATE_TAG.sub(
        lambda m: blank(m) if _STORED_AS.search(m[0]) else ' X ' + blank(m),
        text,
    )
    text = _BLOCK_TAG.sub(blank, text)
    return _VARIABLE.sub(lambda m: ' X ' + blank(m), text)


@dataclass
class _Control:
    tag: str
    line: int
    named: bool


class _Scan(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        # One frame per open element: (tag, hides_text).
        self._stack: list[tuple[str, bool]] = []
        # Open buttons/links, innermost last.
        self._controls: list[_Control] = []
        self.unhidden_icons: list[int] = []
        self.unnamed: list[tuple[int, str]] = []

    def _hidden(self) -> bool:
        return any(hides for _tag, hides in self._stack)

    def handle_starttag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        values = {name: value or '' for name, value in attrs}
        classes = values.get('class', '')
        is_icon = bool(re.search(r'(?:^|\s)ti(?:\s|$)', classes))
        if tag == 'i' and is_icon and values.get('aria-hidden') != 'true':
            self.unhidden_icons.append(self.getpos()[0])
        gives_text = any(a in values for a in _TEXT_ATTRS) or bool(
            tag == 'img' and values.get('alt', '').strip()
        )
        if self._controls and not self._hidden() and gives_text:
            self._controls[-1].named = True
        if tag in ('button', 'a'):
            named = any(a in values for a in _NAMING_ATTRS) or any(
                a in values for a in _TEXT_ATTRS
            )
            self._controls.append(_Control(tag, self.getpos()[0], named))
        if tag in _VOID:
            return
        hides = values.get('aria-hidden') == 'true' or _responsive_hidden(
            classes
        )
        self._stack.append((tag, hides))

    def handle_endtag(self, tag: str) -> None:
        if tag in _VOID:
            return
        while self._stack:
            open_tag, _hides = self._stack.pop()
            if open_tag == tag:
                break
        if tag in ('button', 'a') and self._controls:
            control = self._controls.pop()
            if not control.named:
                self.unnamed.append((control.line, tag))

    def handle_data(self, data: str) -> None:
        if self._controls and data.strip() and not self._hidden():
            self._controls[-1].named = True


def _scan(text: str) -> _Scan:
    scan = _Scan()
    scan.feed(_prepare(text))
    scan.close()
    return scan


def _templates() -> list[Path]:
    # Every app's templates: the web UI (app/) and the controller's
    # Screens page (controller/), and any app added later.
    return sorted(
        path
        for path in SERVER.rglob('*.html')
        if 'templates' in path.relative_to(SERVER).parts
    )


def test_the_scan_covers_every_app() -> None:
    apps = {p.relative_to(SERVER).parts[0] for p in _templates()}
    assert {'app', 'controller'} <= apps, apps


@pytest.mark.parametrize(
    'path', _templates(), ids=lambda p: str(p.relative_to(SERVER))
)
def test_icons_are_hidden_from_assistive_tech(path: Path) -> None:
    lines = _scan(path.read_text()).unhidden_icons
    assert not lines, (
        f'{path.name}: Tabler icons without aria-hidden="true" on lines '
        f'{lines}; their private-use glyph is read into the name'
    )


@pytest.mark.parametrize(
    'path', _templates(), ids=lambda p: str(p.relative_to(SERVER))
)
def test_buttons_and_links_have_a_name_at_every_width(path: Path) -> None:
    unnamed = _scan(path.read_text()).unnamed
    assert not unnamed, (
        f'{path.name}: buttons/links with no name at some widths '
        f'(line, tag): {unnamed}. Add visible or sr-only text, or '
        'aria-label.'
    )


@pytest.mark.parametrize(
    ('markup', 'unnamed', 'unhidden'),
    [
        # The schedule's Previous button before the fix: the label is
        # display: none below md, and the icon was the only content.
        (
            (
                '<button title="Skip"><i class="ti ti-player-skip-back"></i>'
                '<span class="hidden md:inline">Previous</span></button>'
            ),
            1,
            1,
        ),
        (
            (
                '<button aria-label="Previous asset">'
                '<i class="ti ti-player-skip-back" aria-hidden="true"></i>'
                '<span class="hidden md:inline">Previous</span></button>'
            ),
            0,
            0,
        ),
        (
            (
                '<button><i class="ti ti-x" aria-hidden="true"></i>'
                '<span class="sr-only">Close</span></button>'
            ),
            0,
            0,
        ),
        ('<a href="/"><i class="ti ti-x" aria-hidden="true"></i></a>', 1, 0),
        ('<a href="/">{{ asset.name }}</a>', 0, 0),
        ('<a href="/"><img src="logo.svg" alt="Anthias"></a>', 0, 0),
        ('<a href="/"><img src="logo.svg" alt=""></a>', 1, 0),
        ('<button><span x-text="label"></span></button>', 0, 0),
        ('<button :aria-label="\'Edit \' + name"></button>', 0, 0),
        (
            (
                '<button>{% if a %}<i class="ti ti-x" aria-hidden="true">'
                '</i>{% endif %}</button>'
            ),
            1,
            0,
        ),
    ],
)
def test_the_scan_catches_what_it_should(
    markup: str, unnamed: int, unhidden: int
) -> None:
    scan = _scan(markup)
    assert len(scan.unnamed) == unnamed
    assert len(scan.unhidden_icons) == unhidden
