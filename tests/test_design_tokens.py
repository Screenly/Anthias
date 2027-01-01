"""Static guards on the design-token layer.

No database, no browser, no build step: these parse the CSS sources
directly, so they run in milliseconds and fail in CI long before a
Playwright run would notice anything.

The contrast test is the important one. Lighthouse / PageSpeed audits
colour contrast against WCAG AA (4.5:1 for normal text, 3:1 for large
text), and a token layer makes that checkable at the source rather than
per-rendered-page: every foreground role is only ever painted on a known
set of background roles, so the pairs below are the whole surface area.
Checking here also covers the dark theme, which a Lighthouse run against
the default theme would silently skip.
"""

from __future__ import annotations

import glob
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
STATIC = REPO / 'src/anthias_server/app/static/src'
ENTRY = STATIC / 'tailwind.css'
PALETTE = STATIC / 'css/palette.css'
DARK = STATIC / 'css/theme-dark.css'
COMPONENTS = STATIC / 'css/components'
ELEMENTS = STATIC / 'css/elements.css'
TEMPLATES = REPO / 'src/anthias_server/app/templates'


def component_sheets() -> list[Path]:
    """The files imported into @layer components and @layer base."""
    return [ELEMENTS, *sorted(COMPONENTS.glob('*.css'))]


def component_css() -> str:
    """Every component rule, as one string, for name lookups."""
    return '\n'.join(sheet.read_text() for sheet in component_sheets())


# WCAG AA for normal text. Lighthouse reports a failure below this.
#
# Deliberately applied to EVERY pair, including roles only ever used at
# large sizes today. WCAG would allow 3:1 for large text, but Lighthouse
# judges by rendered font size, so that exemption only holds until
# someone reuses the token on a caption. Holding one bar means the audit
# can never surprise us and nobody has to reason about it at the use
# site.
AA = 4.5

_DECL = re.compile(r'(--[a-z0-9-]+)\s*:\s*([^;]+);')


def _declarations(text: str) -> dict[str, str]:
    return {m[1]: m[2].strip() for m in _DECL.finditer(text)}


def theme_block() -> dict[str, str]:
    """The @theme declarations alone, without the palette primitives.

    Public because test_design_system_page.py checks the demo page
    against exactly this set: the roles, which a component may name,
    and not the primitives, which it may not.
    """
    entry = ENTRY.read_text()
    start = entry.index('@theme static {')
    # The @theme block runs to the closing brace at column 0.
    end = entry.index('\n}', start)
    return _declarations(entry[start:end])


def _light_tokens() -> dict[str, str]:
    """Palette primitives plus the light-theme roles from @theme."""
    tokens = _declarations(PALETTE.read_text())
    tokens.update(theme_block())
    return tokens


def _dark_tokens() -> dict[str, str]:
    """Light tokens with the dark-theme overrides applied on top."""
    tokens = _light_tokens()
    tokens.update(_declarations(DARK.read_text()))
    return tokens


def _resolve(name: str, tokens: dict[str, str], depth: int = 0) -> str:
    """Follow var() indirection down to a literal colour."""
    if depth > 10:
        raise AssertionError(f'var() cycle resolving {name}')
    value = tokens[name]
    match = re.fullmatch(r'var\((--[a-z0-9-]+)\)', value)
    if match:
        return _resolve(match[1], tokens, depth + 1)
    return value


def _parse_colour(value: str) -> tuple[float, float, float, float]:
    """Return (r, g, b, alpha) with channels in 0-255 and alpha 0-1."""
    value = value.strip()
    if value.startswith('#'):
        hex_digits = value[1:]
        if len(hex_digits) == 3:
            hex_digits = ''.join(c * 2 for c in hex_digits)
        r, g, b = (int(hex_digits[i : i + 2], 16) for i in (0, 2, 4))
        return r, g, b, 1.0
    match = re.fullmatch(
        r'rgba?\(\s*([\d.]+)[\s,]+([\d.]+)[\s,]+([\d.]+)'
        r'(?:\s*/\s*([\d.]+))?\s*\)',
        value,
    )
    if not match:
        raise AssertionError(f'cannot parse colour {value!r}')
    alpha = float(match[4]) if match[4] else 1.0
    return float(match[1]), float(match[2]), float(match[3]), alpha


def _composite(
    fg: tuple[float, float, float, float],
    bg: tuple[float, float, float, float],
) -> tuple[float, float, float, float]:
    """Flatten a translucent colour onto an opaque backdrop.

    Scrims and washes are declared with alpha, so the effective colour a
    reader sees depends on what is behind it. Contrast has to be measured
    on the composited result, not the declared one.
    """
    alpha = fg[3]
    return (
        fg[0] * alpha + bg[0] * (1 - alpha),
        fg[1] * alpha + bg[1] * (1 - alpha),
        fg[2] * alpha + bg[2] * (1 - alpha),
        1.0,
    )


def _luminance(colour: tuple[float, float, float, float]) -> float:
    def channel(raw: float) -> float:
        c = raw / 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b, _ = colour
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def contrast(
    fg_name: str,
    bg_name: str,
    tokens: dict[str, str],
    backdrop: str = '--color-surface',
) -> float:
    """WCAG contrast ratio between two token names, compositing alpha.

    ``backdrop`` is what a translucent background resolves against. It
    defaults to the surface plane because every translucent role we have
    (the status washes, the accent wash, the scrims) is painted inside a
    card. Getting this wrong is not a rounding error: composited against
    the plum canvas instead, the light theme's success wash reads as
    dark green and its on-wash text scores 1.28:1.

    Opaque backgrounds ignore it.
    """
    base = _parse_colour(_resolve(backdrop, tokens))
    bg = _composite(_parse_colour(_resolve(bg_name, tokens)), base)
    fg = _composite(_parse_colour(_resolve(fg_name, tokens)), bg)
    light, dark = sorted((_luminance(fg), _luminance(bg)), reverse=True)
    return (light + 0.05) / (dark + 0.05)


# Every (foreground, background) pair the UI can actually paint. Adding
# a colour role means adding its pairs here, otherwise the role is
# unaudited.
PAIRS: list[tuple[str, str]] = [
    # Text on the surface plane. --color-fg is deliberately NOT paired
    # with the canvas: the canvas is brand plum in both themes, so text
    # sitting directly on it uses --color-on-canvas instead.
    ('--color-fg', '--color-surface'),
    ('--color-fg', '--color-surface-soft'),
    ('--color-fg', '--color-surface-tint'),
    ('--color-fg-muted', '--color-surface'),
    ('--color-fg-muted', '--color-surface-soft'),
    ('--color-fg-muted', '--color-surface-tint'),
    ('--color-fg-faint', '--color-surface'),
    ('--color-fg-faint', '--color-surface-tint'),
    # Text on the canvas plane (page headers, section labels).
    ('--color-on-canvas', '--color-canvas'),
    ('--color-on-canvas-muted', '--color-canvas'),
    ('--color-on-canvas-faint', '--color-canvas'),
    ('--color-on-canvas', '--color-canvas-deep'),
    ('--color-on-canvas-muted', '--color-canvas-deep'),
    # Text on the chrome plane (navbar, footer, mobile nav drawer).
    ('--color-on-chrome', '--color-chrome'),
    ('--color-on-chrome-muted', '--color-chrome'),
    ('--color-on-chrome-faint', '--color-chrome'),
    ('--color-on-chrome', '--color-chrome-soft'),
    ('--color-on-chrome-muted', '--color-chrome-soft'),
    ('--color-on-chrome', '--color-chrome-scrim'),
    ('--color-on-chrome-muted', '--color-chrome-scrim'),
    # Text on the feature plane (active card, splash, login).
    ('--color-on-feature', '--color-feature-to'),
    ('--color-on-feature', '--color-feature-from'),
    ('--color-on-feature-muted', '--color-feature-to'),
    ('--color-on-feature-faint', '--color-feature-to'),
    # Anchors.
    ('--color-link', '--color-surface'),
    ('--color-link-hover', '--color-surface'),
    # Status text on a plain surface.
    ('--color-danger', '--color-surface'),
    # Glyphs drawn in a status or brand colour on a card (toast icons,
    # the load-average trend, the review nudge). The bright fill colours
    # (--color-success, --color-accent) fail here in light mode, which
    # is why these ink roles exist.
    ('--color-success-ink', '--color-surface'),
    ('--color-success-ink', '--color-surface-tint'),
    ('--color-accent-ink', '--color-surface'),
    # Status text on its own wash (chips, inline alerts).
    ('--color-danger-on-wash', '--color-danger-wash'),
    ('--color-warning-on-wash', '--color-warning-wash'),
    ('--color-success-on-wash', '--color-success-wash'),
    # Filled controls: label against the fill it sits on.
    ('--color-accent-text', '--color-accent'),
    ('--color-accent-text', '--color-accent-strong'),
    ('--color-on-danger', '--color-danger-fill'),
    ('--color-on-danger', '--color-danger-fill-hover'),
    ('--color-on-danger', '--color-danger-fill-active'),
]

# What a translucent background composites against, where the surface
# plane is the wrong answer. contrast() defaults to --color-surface
# because that is where every wash and scrim is painted, but the chrome
# veil is not: the navbar, footer and nav drawer are translucent over
# the canvas, and measuring them against white would score a colour that
# is never on screen.
BACKDROP: dict[str, str] = dict.fromkeys(
    ('--color-chrome', '--color-chrome-soft', '--color-chrome-scrim'),
    '--color-canvas',
)


@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_contrast_ratios_meet_wcag_aa(theme: str) -> None:
    """Every foreground/background role pair passes WCAG AA.

    This is the same threshold Lighthouse / PageSpeed audits against, so
    a failure here is a failure there. Checking tokens rather than
    rendered pages also covers the dark theme, which an audit run against
    the default theme would never visit.
    """
    tokens = _light_tokens() if theme == 'light' else _dark_tokens()
    failures = []
    for fg, bg in PAIRS:
        ratio = contrast(fg, bg, tokens, BACKDROP.get(bg, '--color-surface'))
        if ratio < AA:
            failures.append(f'  {fg} on {bg}: {ratio:.2f}:1 (needs {AA}:1)')
    assert not failures, (
        f'{theme} theme fails WCAG AA contrast:\n' + '\n'.join(failures)
    )


# WCAG 1.4.11 Non-text Contrast: the boundary of a control, and the
# indicator that shows which control has keyboard focus, need 3:1
# against what they sit on. Lighthouse does not measure either, which is
# how the 8% border on inputs (1.2:1) and the 35% focus ring (1.8:1)
# shipped for as long as they did.
NON_TEXT_AA = 3.0

# Control edges on every surface a form can render on.
CONTROL_PAIRS: list[tuple[str, str]] = [
    ('--color-control-edge', bg)
    for bg in (
        '--color-surface',
        '--color-surface-soft',
        '--color-surface-tint',
        '--color-surface-sunken',
    )
]

# Every plane a focusable control can sit on. The ring is two rings, a
# gap hugging the control and the ring outside it, so the requirement is
# that at least ONE of them clears 3:1 against the plane, and that they
# clear it against each other so the pair reads as an edge rather than a
# smear. See --focus-ring in base.css.
FOCUS_PLANES: tuple[str, ...] = (
    '--color-surface',
    '--color-surface-soft',
    '--color-surface-tint',
    '--color-canvas',
    '--color-canvas-deep',
    '--color-chrome',
    '--color-feature-from',
    '--color-feature-to',
)


@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_control_edges_meet_wcag_non_text_contrast(theme: str) -> None:
    tokens = _light_tokens() if theme == 'light' else _dark_tokens()
    failures = [
        f'  {fg} on {bg}: {ratio:.2f}:1 (needs {NON_TEXT_AA}:1)'
        for fg, bg in CONTROL_PAIRS
        if (ratio := contrast(fg, bg, tokens)) < NON_TEXT_AA
    ]
    assert not failures, (
        f'{theme} theme: form control edges fail WCAG 1.4.11:\n'
        + '\n'.join(failures)
    )


# Component-local colour pairs: a component sets these per tone, and
# its parts paint the first on the second. (ink, fill); ``None`` as the
# fill means the plane the component sits on.
_LOCAL_PAIRS = (
    ('--badge-fg', '--badge-bg'),
    ('--alert-fg', '--alert-bg'),
    ('--alert-ink', '--alert-wash'),
    ('--alert-ink', None),
)
_RULE = re.compile(r'([^{}]+)\{([^{}]*)\}')
_LAST_VAR = re.compile(r'var\((--color-[a-z0-9-]+)\)\)*\s*$')


def _local_pair_rules() -> list[tuple[str, dict[str, str]]]:
    """(selector, {local property: colour token}) per component rule."""
    css = re.sub(r'/\*.*?\*/', '', component_css(), flags=re.DOTALL)
    rules = []
    for selector, body in _RULE.findall(css):
        found = {}
        for prop, value in _declarations(body).items():
            token = _LAST_VAR.search(value)
            if token and any(prop in pair for pair in _LOCAL_PAIRS):
                found[prop] = token[1]
        if found:
            rules.append((' '.join(selector.split()), found))
    return rules


@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_component_tone_pairs_meet_wcag_aa(theme: str) -> None:
    """Every tone of a badge, alert or banner, measured as painted.

    A tone that sets only one side inherits the other from the base
    rule of its block. Inks on the component's own plane are measured
    against the surface, or the canvas for the on-dark variants.
    """
    tokens = _light_tokens() if theme == 'light' else _dark_tokens()
    rules = _local_pair_rules()
    failures = []
    for selector, found in rules:
        block = re.match(r'\.[\w-]+?(?=--|__|\b)', selector.split()[-1])
        base = next(
            (
                f
                for s, f in rules
                if block and s == block.group(0) and f is not found
            ),
            {},
        )
        merged = {**base, **found}
        plane = (
            '--color-canvas'
            if 'on-dark' in selector or 'splash' in selector
            else '--color-surface'
        )
        for ink_prop, fill_prop in _LOCAL_PAIRS:
            if ink_prop not in found and (fill_prop or '') not in found:
                continue
            ink = merged.get(ink_prop)
            fill = merged.get(fill_prop) if fill_prop else plane
            if not ink or not fill:
                continue
            ratio = contrast(ink, fill, tokens, backdrop=plane)
            if ratio < 4.5:
                failures.append(
                    f'  {selector}: {ink} on {fill}: {ratio:.2f}:1'
                )
    assert not failures, (
        f'{theme} theme: component tones fail WCAG AA (4.5:1):\n'
        + '\n'.join(failures)
    )


BASE = STATIC / 'css/base.css'

# Form-control indicator images (base.css, overridden in theme-dark.css)
# and the fill each one is drawn on.
CONTROL_INDICATORS = (
    ('--control-chevron', '--color-surface'),
    ('--control-knob', '--color-surface'),
    ('--control-tick', '--color-link'),
    ('--control-dash', '--color-link'),
    ('--control-knob-on', '--color-link'),
)
_SVG_INK = re.compile(r"(?:stroke|fill)='%23([0-9a-fA-F]{3,6})'")


@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_control_indicators_meet_wcag_non_text_contrast(theme: str) -> None:
    """The chevron, tick, dash and knob are data: URI SVGs.

    They can't read a custom property, so each theme supplies its own
    images. Measure the ink baked into each against the fill it sits
    on, so a theme can't ship a white tick on a light fill again.
    """
    tokens = _light_tokens() if theme == 'light' else _dark_tokens()
    images = _declarations(BASE.read_text())
    if theme == 'dark':
        images.update(_declarations(DARK.read_text()))
    failures = []
    for image, fill in CONTROL_INDICATORS:
        inks = _SVG_INK.findall(images[image])
        assert inks, f'{image} draws no inked stroke or fill'
        background = _parse_colour(_resolve(fill, tokens))
        for ink in inks:
            ratio = _ratio(_parse_colour(f'#{ink}'), background)
            if ratio < NON_TEXT_AA:
                failures.append(
                    f'  {image} #{ink} on {fill}: {ratio:.2f}:1 '
                    f'(needs {NON_TEXT_AA}:1)'
                )
    assert not failures, (
        f'{theme} theme: form control indicators fail WCAG 1.4.11:\n'
        + '\n'.join(failures)
    )


def _ratio(
    fg: tuple[float, float, float, float],
    bg: tuple[float, float, float, float],
) -> float:
    high, low = sorted((_luminance(fg), _luminance(bg)), reverse=True)
    return (high + 0.05) / (low + 0.05)


@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_focus_ring_is_visible_on_every_plane(theme: str) -> None:
    tokens = _light_tokens() if theme == 'light' else _dark_tokens()
    failures = []
    pair = contrast('--color-focus-ring', '--color-focus-gap', tokens)
    if pair < NON_TEXT_AA:
        failures.append(f'  ring against its own gap: {pair:.2f}:1')
    for plane in FOCUS_PLANES:
        backdrop = BACKDROP.get(plane, '--color-surface')
        best = max(
            contrast('--color-focus-ring', plane, tokens, backdrop),
            contrast('--color-focus-gap', plane, tokens, backdrop),
        )
        if best < NON_TEXT_AA:
            failures.append(f'  on {plane}: best {best:.2f}:1')
    assert not failures, (
        f'{theme} theme: focus indicator fails WCAG 1.4.11 '
        f'(needs {NON_TEXT_AA}:1):\n' + '\n'.join(failures)
    )


# Bootstrap's default palette and its grid-tier breakpoints. The class
# names were renamed away long ago (test_template_views.py guards those),
# but the *values* survived in the stylesheets, which nothing covered:
# the danger ramp was still Bootstrap's #dc3545/#c82333/#bd2130 and
# .app-container still stepped through Bootstrap 5's grid tiers.
BOOTSTRAP_HEX = {
    '#dc3545': 'danger',
    '#0d6efd': 'primary',
    '#007bff': 'primary (bs4)',
    '#6c757d': 'secondary',
    '#28a745': 'success (bs4)',
    '#198754': 'success',
    '#ffc107': 'warning',
    '#17a2b8': 'info (bs4)',
    '#0dcaf0': 'info',
    '#f8f9fa': 'light',
    '#212529': 'dark',
    '#343a40': 'dark (bs4)',
}

# Bootstrap 5 grid tiers. 768 and 1024 are deliberately omitted: they are
# ordinary device widths our own scale also lands on.
BOOTSTRAP_BREAKPOINTS = ('576px', '992px', '1200px', '1400px')


def _stylesheets() -> list[Path]:
    return sorted(STATIC.rglob('*.css'))


def test_no_bootstrap_palette_values_in_stylesheets() -> None:
    """No Bootstrap default colour survives as a literal.

    Complements the class-name guard in test_template_views.py. Renaming
    .btn-danger to .app-btn-danger removes the Bootstrap *class* but
    leaves the Bootstrap *colour*, which is how #dc3545 outlived the
    migration. It was a contrast problem too: 4.53:1 as text on white.
    """
    offenders = []
    for sheet in _stylesheets():
        for lineno, line in enumerate(sheet.read_text().splitlines(), 1):
            if line.lstrip().startswith(('//', '*', '/*')):
                continue
            for hex_value, role in BOOTSTRAP_HEX.items():
                if hex_value in line.lower():
                    offenders.append(
                        f'  {sheet.relative_to(REPO)}:{lineno} '
                        f'{hex_value} (Bootstrap {role})'
                    )
    assert not offenders, (
        'Bootstrap palette values reintroduced. Use a role token from '
        'the @theme block in tailwind.css:\n' + '\n'.join(offenders)
    )


def test_no_bootstrap_grid_breakpoints_in_stylesheets() -> None:
    """No Bootstrap grid tier survives as a media-query width.

    Breakpoints are declared once as --breakpoint-* in @theme and reached
    through `lg:` in markup or `@variant lg` in CSS. A raw min-width of
    576/992/1200/1400 means someone reached past the scale for a
    Bootstrap tier.
    """
    offenders = []
    for sheet in _stylesheets():
        for lineno, line in enumerate(sheet.read_text().splitlines(), 1):
            if '@media' not in line:
                continue
            for width in BOOTSTRAP_BREAKPOINTS:
                if width in line:
                    offenders.append(
                        f'  {sheet.relative_to(REPO)}:{lineno} {width}'
                    )
    assert not offenders, (
        'Bootstrap grid-tier breakpoints reintroduced. Breakpoints live '
        'in @theme; use a variant:\n' + '\n'.join(offenders)
    )


# Namespaces that belong to the token layer. A declaration of one of
# these inside a component file is a second source of truth for a name @theme
# already owns.
TOKEN_PREFIXES = (
    '--color-',
    '--radius-',
    '--shadow-',
    '--text-',
    '--tracking-',
    '--breakpoint-',
    '--font-',
    '--ease-',
    '--space-',
    '--scrim-',
)

# Component-scoped custom properties. These are the .surface pattern:
# a component declares them on ITS OWN selector and its children read
# them, which is how .surface--active flips every descendant without a
# descendant selector. They are local variables, not tokens.
COMPONENT_LOCAL = (
    '--color-scheme',  # not a token; the CSS property spelled long
)

# Anywhere in the line, not just at its start: `:root { --radius-sm: 4px }`
# on one line is the same reintroduction as a multi-line block. A var()
# READ never matches, because the name is followed by `)` or `,`, never
# by a colon.
_TOKEN_DECL = re.compile(r'(--[a-z0-9-]+)\s*:')


def test_components_declare_no_design_tokens() -> None:
    """Component CSS may READ tokens; it may not DECLARE them.

    This guards the failure that the "single authority" refactor did not
    actually close on its first pass. The old sass component sheet kept
    its own :root block declaring 39 names that @theme also declared,
    and because it loaded after tailwind.css, it won all 39 - @theme won
    none. Every consequence was silent: --radius-sm rendered 4px while
    @theme said 0.25rem, and the contrast test above scored @theme
    values the browser never painted.

    The components now live in @layer components, which still sits
    above @layer theme, so a declaration there would still win. Nothing
    about that is visible in a diff of either file alone, which is why
    it needs a test rather than a convention.
    """
    offenders = []
    for sheet in component_sheets():
        for lineno, line in enumerate(sheet.read_text().splitlines(), 1):
            if line.lstrip().startswith(('*', '/*')):
                continue
            for match in _TOKEN_DECL.finditer(line):
                name = match[1]
                if name in COMPONENT_LOCAL:
                    continue
                if name.startswith(TOKEN_PREFIXES):
                    offenders.append(
                        f'  {sheet.relative_to(REPO)}:{lineno} {name}'
                    )
    assert not offenders, (
        'Design tokens declared in component CSS. @layer components '
        'beats @layer theme, so these silently override @theme and '
        'nothing renders the value the token layer says it does. '
        'Declare the token in tailwind.css (@theme), palette.css '
        '(primitive) or base.css (no @theme namespace), and read it '
        'here with var():\n' + '\n'.join(offenders)
    )


_COLOUR_LITERAL = re.compile(
    r'#[0-9a-fA-F]{3,8}\b|\b(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch)\('
)


def test_component_css_has_no_colour_literals() -> None:
    """Component CSS names colours through tokens, never as literals.

    A literal does not follow the theme, and it is a second copy of a
    value the palette already owns. Primitives (var(--color-plum-500))
    are allowed here, for the brand furniture that stays the same in
    both themes; a raw #7c30cd is not. data: URIs are exempt, because an
    SVG inside one cannot read a custom property.
    """
    offenders = []
    for sheet in component_sheets():
        text = re.sub(
            r'/\*.*?\*/',
            lambda m: re.sub(r'[^\n]', ' ', m[0]),
            sheet.read_text(),
            flags=re.DOTALL,
        )
        text = re.sub(r'url\("data:[^"]*"\)', 'url()', text)
        for lineno, line in enumerate(text.splitlines(), 1):
            for match in _COLOUR_LITERAL.finditer(line):
                offenders.append(
                    f'  {sheet.relative_to(REPO)}:{lineno} {match[0]}'
                )
    assert not offenders, (
        'Colour literals in component CSS. Use a role from @theme in '
        'tailwind.css, or a primitive from palette.css for colour that '
        'must not change with the theme:\n' + '\n'.join(offenders)
    )


_TEMPLATE_COMMENT = re.compile(
    r'{%\s*comment\s*%}.*?{%\s*endcomment\s*%}|{#.*?#}|<!--.*?-->',
    re.DOTALL,
)
_STYLE_BLOCK = re.compile(r'<style[^>]*>(.*?)</style>', re.DOTALL)
# Quote-aware, so `x-show="n > 2"` does not end the tag early.
_TAG = re.compile(r"""<[a-zA-Z](?:"[^"]*"|'[^']*'|[^<>"'])*>""")
# Double-quoted, single-quoted or unquoted (`fill=#fff`).
_ATTR_VALUE = re.compile(
    r"""[\w:.@-]+\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))"""
)


def _template_colour_contexts(text: str) -> list[tuple[int, str]]:
    """(offset, value) for every <style> block and every attribute value.

    Attributes cover style="", inline-SVG fill/stroke, and <meta> content
    such as theme-color or msapplication-TileColor, which once carried a
    #FFFFFF that a style-only scan could not see. Template comments are
    blanked first, keeping offsets, so prose may quote a hex value.
    """
    text = _TEMPLATE_COMMENT.sub(lambda m: ' ' * len(m[0]), text)
    found = [(m.start(1), m[1]) for m in _STYLE_BLOCK.finditer(text)]
    for tag in _TAG.finditer(text):
        for attr in _ATTR_VALUE.finditer(tag[0]):
            value = next(v for v in attr.groups() if v is not None)
            found.append((tag.start(), value))
    return found


def test_templates_style_nothing_with_colour_literals() -> None:
    """No hard-coded colour anywhere in a template's markup.

    Style blocks and every attribute value are scanned: style="",
    SVG fill/stroke, <meta> colours. A literal there does not follow the
    theme and duplicates a palette value.
    """
    offenders = []
    for path in sorted(TEMPLATES.rglob('*.html')):
        text = path.read_text()
        for offset, value in _template_colour_contexts(text):
            for match in _COLOUR_LITERAL.finditer(value):
                lineno = text.count('\n', 0, offset) + 1
                offenders.append(f'  {path.name}:{lineno} {match[0]}')
    assert not offenders, (
        'Colour literals in template markup. Use a utility such as '
        'bg-surface, var(--color-*), or currentColor:\n' + '\n'.join(offenders)
    )


def test_template_colour_scan_sees_attributes() -> None:
    """The scan reaches the places a style-only check misses."""
    sample = (
        '<meta content="#FFFFFF" name="msapplication-TileColor"/>'
        "<path fill='#555555'/>"
        '<div style="color: rgb(0 0 0)"></div>'
        '<style>.x { color: #123456 }</style>'
        '{# a #abcdef in a comment is fine #}'
        # A `>` inside a quoted value must not end the tag early.
        '<div x-show="n > 2" style="color: #0a0b0c"></div>'
        '<rect fill=#fff />'
    )
    values = ' '.join(v for _, v in _template_colour_contexts(sample))
    hits = _COLOUR_LITERAL.findall(values)
    assert sorted(hits) == [
        '#0a0b0c',
        '#123456',
        '#555555',
        '#FFFFFF',
        '#fff',
        'rgb(',
    ]


_SOURCE = re.compile(r'@source\s+"([^"]+)"')


def test_source_globs_match_files() -> None:
    """Every @source glob in the entry file still points at something.

    The entry imports Tailwind with `source(none)`, which switches off
    the automatic scan of the working directory, so these globs are the
    only input the class detector gets. A glob that stops resolving does
    not fail the build. It just stops contributing classes, and the
    bundle comes out quietly missing the utilities the templates ask
    for, which shows up as one unstyled corner of a page rather than as
    an error.
    """
    patterns = _SOURCE.findall(ENTRY.read_text())
    assert patterns, 'No @source globs: nothing is scanned for classes.'
    empty = [
        pattern
        for pattern in patterns
        if not glob.glob(str(ENTRY.parent / pattern), recursive=True)
    ]
    assert not empty, (
        'These @source globs in tailwind.css match no files, so every '
        'class they were meant to contribute is missing from the '
        'bundle:\n' + '\n'.join(f'  {pattern}' for pattern in empty)
    )


# Four digits means the old Bootstrap-era ladder (1040/1050/1060/1080/
# 1090/1100). Small numbers are left alone on purpose: a local stacking
# context legitimately uses 0/1/2, and the map's pin sits at 500 to
# clear Leaflet's own panes, which is not a rung on our ladder.
_BIG_Z = re.compile(r'z-index:\s*(\d{4,})')


def test_no_magic_z_index_values() -> None:
    """Stacking order comes from the --z-* scale, not from a number.

    base.css claimed this scale had already replaced those values. It
    had not: every original number was still in place and the scale was
    referenced by nothing but the design page's own documentation of it.
    A declared-but-unused scale is worse than no scale, because it reads
    as done.
    """
    offenders = []
    sheets = [*_stylesheets(), *sorted(TEMPLATES.rglob('*.html'))]
    for sheet in sheets:
        for lineno, line in enumerate(sheet.read_text().splitlines(), 1):
            if line.lstrip().startswith(('//', '*', '/*')):
                continue
            for match in _BIG_Z.finditer(line):
                offenders.append(
                    f'  {sheet.relative_to(REPO)}:{lineno} z-index: {match[1]}'
                )
    assert not offenders, (
        'Magic z-index values. Use a rung from the --z-* scale in '
        'base.css: `z-index: var(--z-modal)` in CSS, or the '
        '`z-(--z-modal)` utility in markup:\n' + '\n'.join(offenders)
    )


# Foreground roles that name the background they are legible on. Each
# maps to the ONLY background token that is guaranteed to carry it.
#
# The danger pair is the one with teeth. --color-danger is ink and
# lightens in dark mode so it stays readable on a dark surface;
# --color-danger-fill is a button background and deliberately does not,
# because a fill that lightens strands the white label. Using the ink as
# a fill measures 2.75:1 in dark, which is what .app-btn-danger did.
INK_ON_FILL: dict[str, str] = {
    '--color-on-danger': '--color-danger-fill',
}

_BG = re.compile(r'\bbackground(?:-color)?\s*:\s*var\((--[a-z0-9-]+)\)')
# NOT background-color or border-color. A bare \b would match the tail of
# both, since `-` is a non-word character, and every fill would then read
# as its own foreground.
_FG = re.compile(r'(?<![-\w])color\s*:\s*var\((--[a-z0-9-]+)\)')


_STATE = re.compile(r'(?::[\w-]+(?:\([^)]*\))?)+$')


def _blocks(css: str) -> list[tuple[str, str, int]]:
    """Every rule block as (effective color, background, line).

    Resolved when the block CLOSES, not as declarations stream past:
    `background` is very often written above `color` in the same block,
    and a single pass would judge the fill before knowing what text
    sits on it. That ordering is exactly how .app-btn-danger looked.

    A state rule inherits the colour of the rule it is a state of, so
    `.app-btn-danger:hover` setting only a background is still checked
    against the colour `.app-btn-danger` sets. The same goes for a rule
    nested in an at-rule, such as a media query that restyles `.x`.
    """
    css = re.sub(r'/\*.*?\*/', ' ', css, flags=re.DOTALL)
    out: list[tuple[str, str, int]] = []
    # Colour declared by each selector so far, for the state lookup.
    known: dict[str, str] = {}
    # One frame per open block: its selectors, the colour in effect, and
    # the backgrounds seen so far in that block.
    selectors: list[list[str]] = [[]]
    colours: list[str] = ['']
    backgrounds: list[list[tuple[str, int]]] = [[]]
    buf = ''
    line = 1
    for char in css:
        if char == '\n':
            line += 1
        if char == '{':
            prelude = buf.strip()
            sels = (
                []
                if prelude.startswith('@')
                else [s.strip() for s in prelude.split(',') if s.strip()]
            )
            inherited = colours[-1] or next(
                (
                    known[_STATE.sub('', s)]
                    for s in sels
                    if _STATE.sub('', s) in known
                ),
                '',
            )
            selectors.append(sels)
            colours.append(inherited)
            backgrounds.append([])
            buf = ''
        elif char == '}':
            if len(colours) > 1:
                colour = colours.pop()
                for sel in selectors.pop():
                    if colour:
                        known.setdefault(sel, colour)
                out += [(colour, bg, at) for bg, at in backgrounds.pop()]
            buf = ''
        elif char == ';':
            fg = _FG.search(buf)
            if fg:
                colours[-1] = fg[1]
            bg = _BG.search(buf)
            if bg:
                backgrounds[-1].append((bg[1], line))
            buf = ''
        else:
            buf += char
    return out


def test_ink_tokens_are_not_used_as_fills() -> None:
    """A background carrying on-* text must be that text's fill token.

    Only pairs are flagged, never a bare background: a graphical fill
    with no text on it — the load-average bar, a legend swatch, the map
    pin — correctly uses the ink role and correctly lightens in dark.
    """
    offenders = []
    for sheet in component_sheets():
        for fg, bg, line in _blocks(sheet.read_text()):
            expected = INK_ON_FILL.get(fg)
            # The whole family is allowed: -fill, -fill-hover,
            # -fill-active are one ramp, and the next test holds every
            # rung to AA.
            if expected and not bg.startswith(expected):
                offenders.append(
                    f'  {sheet.name}:{line} color {fg} on background '
                    f'{bg}, expected {expected}*'
                )
    assert not offenders, (
        'A foreground role is painted on a background that is not its '
        'guaranteed partner, so contrast is whatever the two happen to '
        'measure in each theme:\n' + '\n'.join(offenders)
    )


@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_every_fill_in_a_ramp_carries_its_ink(theme: str) -> None:
    """Each rung of a fill ramp, not just the resting one.

    The guard above lets a component use any --color-danger-fill* token.
    That is only safe if every rung carries the ink, so hover and active
    are measured here rather than assumed to track the base.
    """
    tokens = _light_tokens() if theme == 'light' else _dark_tokens()
    failures = []
    for ink, prefix in INK_ON_FILL.items():
        rungs = sorted(n for n in tokens if n.startswith(prefix))
        assert rungs, f'no fill rungs found for {prefix}'
        for fill in rungs:
            ratio = contrast(ink, fill, tokens, backdrop=fill)
            if ratio < AA:
                failures.append(f'  {ink} on {fill}: {ratio:.2f}:1')
    assert not failures, (
        f'Fill rungs below {AA}:1 in the {theme} theme:\n'
        + '\n'.join(failures)
    )


_ROOT_TEMPLATES = (
    'base.html',
    'login.html',
    'managed.html',
    '_error.html',
    'splash-page.html',
    'hotspot.html',
    'design_system.html',
)


def test_every_root_template_boots_the_theme_before_styles() -> None:
    """data-theme is set before the first stylesheet is even requested.

    A root template (one that writes <html> itself) without the boot
    renders light for everyone and flashes for dark users when they
    navigate to it. The boot must come before the first <link
    rel="stylesheet"> so it is never behind a render-blocking fetch.
    The browser tests in test_theme_switch.py prove the attribute is on
    <html> before <body> exists; this keeps a new root from skipping it.
    """
    bodies = {
        path.name: _TEMPLATE_COMMENT.sub('', path.read_text())
        for path in TEMPLATES.glob('*.html')
    }
    roots = sorted(
        name
        for name, text in bodies.items()
        if '<html' in text and '{% extends' not in text
    )
    assert roots == sorted(_ROOT_TEMPLATES), (
        'Root templates changed; add the new one to _ROOT_TEMPLATES '
        'and give it the theme boot.'
    )
    for name in _ROOT_TEMPLATES:
        text = _TEMPLATE_COMMENT.sub('', (TEMPLATES / name).read_text())
        boot = text.find("{% include '_theme_head.html' %}")
        style = text.find('rel="stylesheet"')
        assert boot != -1, f'{name} does not include _theme_head.html'
        assert style == -1 or boot < text.rfind('<link', 0, style), (
            f'{name}: the theme boot must come before the stylesheets'
        )


def test_webview_pages_use_the_layer_free_stylesheet() -> None:
    """The pages the device's own webview renders link the legacy sheet.

    On Pi 1-3 that webview is QtWebEngine 5.15 (Chromium 87), which drops
    every @layer block, so tailwind.css would leave these pages unstyled.
    bin/build-legacy-css.ts flattens it; bin/legacy-css.test.ts covers
    the transform.
    """
    for name in ('splash-page.html', 'hotspot.html'):
        text = _TEMPLATE_COMMENT.sub('', (TEMPLATES / name).read_text())
        assert "'dist/css/tailwind.legacy.css'" in text, name
        assert "'dist/css/tailwind.css'" not in text, name
    package = (REPO / 'package.json').read_text()
    assert 'bin/build-legacy-css.ts' in package
    assert 'bun run build:css:legacy' in package
    # The production image runs `bun run build` in a stage that only has
    # what it copies, so both build scripts must be copied in.
    dockerfile = (REPO / 'docker/Dockerfile.server.j2').read_text()
    for script in ('bin/build-legacy-css.ts', 'bin/legacy-css.ts'):
        assert f'./{script}' in dockerfile, script


def test_theme_toggle_is_on_every_interactive_root() -> None:
    """Navbar (every app page), login, managed and error pages."""
    for name in ('_navbar.html', 'login.html', 'managed.html', '_error.html'):
        text = (TEMPLATES / name).read_text()
        assert "{% include '_theme_toggle.html'" in text, name


def test_dark_theme_has_no_media_query_arm() -> None:
    """The attribute is the single switch; CSS never reads the OS itself.

    theme.ts resolves System through prefers-color-scheme. A CSS
    @media arm would apply dark under an explicit Light choice.
    """
    media = [
        path.name
        for path in sorted(ENTRY.parent.rglob('*.css'))
        if 'prefers-color-scheme'
        in re.sub(r'/\*.*?\*/', '', path.read_text(), flags=re.DOTALL)
    ]
    assert not media
