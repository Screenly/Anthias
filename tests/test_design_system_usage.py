"""Every UI is built from the design-system components on /_design/.

The registry is the design page itself (design_system.html and the
partials it includes): a component counts once it is documented there.
Two rules keep templates and the TS-rendered UI on it:

1. Every form control (button, input, select, textarea) carries a
   design-system class: a documented class, or a part or modifier of a
   documented block (``modal-section__toggle``, ``app-badge--warning``).
   Hidden inputs are exempt; they render nothing.
2. No component is hand-rolled from visual utilities. Backgrounds,
   borders, radii, shadows, rings and status colours come from
   components; layout and type utilities (flex, gap, margins, font
   weight) can stay.

These are static scans; they run in the unit suite so a template- or
CSS-only PR is checked too.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SERVER = REPO / 'src/anthias_server'
APP_TEMPLATES = SERVER / 'app/templates'
STATIC = SERVER / 'app/static/src'

_TEMPLATE_COMMENT = re.compile(
    r'\{%\s*comment\s*%\}.*?\{%\s*endcomment\s*%\}|\{#.*?#\}', re.DOTALL
)
_DJANGO_TAG = re.compile(r'\{%.*?%\}|\{\{.*?\}\}', re.DOTALL)
_INCLUDE = re.compile(r'\{%\s*include\s+["\']([^"\']+)["\']')
_TAG = re.compile(r'<([a-zA-Z][\w-]*)((?:"[^"]*"|\'[^\']*\'|[^<>"\'])*)>')
# An attribute value in any of HTML's three forms: "double", 'single'
# or unquoted.
_VALUE = r"""\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))"""
_CLASS = re.compile(r'(?<![\w:.-])class' + _VALUE, re.IGNORECASE)
_BOUND_CLASS = re.compile(r'(?<![\w-])(?::|x-bind:)class' + _VALUE)
_TYPE = re.compile(r'(?<![\w:.-])type' + _VALUE, re.IGNORECASE)
# A string literal in a JS expression (an Alpine binding or TS source).
_JS_STRING = re.compile(r"""'([^'\\]*)'|"([^"\\]*)"|`([^`]*)`""")
# Template variables and tags inside a value render to something the
# scan can't know; this placeholder keeps the value's shape (no spaces,
# so an unquoted value stays one token) and is dropped afterwards.
_DJANGO_PLACEHOLDER = '\x00'
_CONTROLS = {'button', 'input', 'select', 'textarea'}

# Visual utilities a component should own. Matched after any variant
# prefix (`lg:`, `hover:`) is stripped.
_VISUAL_UTILITY = re.compile(
    r'^(?:bg-|border(?:-|$)|rounded|shadow|ring(?:-|$)|outline-'
    r'|fill-|stroke-|text-(?:danger|success|warning|accent|link|red|green'
    r'|yellow|amber|blue|gray|black|white))'
)


def _read(path: Path) -> str:
    return _TEMPLATE_COMMENT.sub('', path.read_text())


def _templates() -> list[Path]:
    return sorted(
        p
        for p in SERVER.rglob('templates/**/*.html')
        if 'node_modules' not in p.parts
    )


def _find_template(name: str) -> Path:
    for path in SERVER.rglob(f'templates/{name}'):
        return path
    raise AssertionError(f'design page includes a missing template: {name}')


def _values(pattern: re.Pattern[str], attrs: str) -> list[str]:
    """Every value of one attribute, whichever quoting it uses."""
    return [''.join(groups) for groups in pattern.findall(attrs)]


def _js_literals(source: str) -> list[str]:
    """The static text of every string literal in a JS expression.

    A template literal's ``${...}`` holes are dropped; the fixed text
    around them is what names classes.
    """
    return [
        re.sub(r'\$\{[^}]*\}', ' ', ''.join(groups))
        for groups in _JS_STRING.findall(source)
    ]


def _class_tokens(attrs: str) -> list[str]:
    """Static class names, plus names quoted in a `:class` binding."""
    attrs = _DJANGO_TAG.sub(_DJANGO_PLACEHOLDER, attrs)
    tokens: list[str] = []
    for value in _values(_CLASS, attrs):
        tokens += value.replace(_DJANGO_PLACEHOLDER, ' ').split()
    for binding in _values(_BOUND_CLASS, attrs):
        for literal in _js_literals(binding):
            tokens += literal.replace(_DJANGO_PLACEHOLDER, ' ').split()
    return tokens


def _block(name: str) -> str:
    return re.split(r'__|--', name, maxsplit=1)[0]


def _design_registry() -> set[str]:
    """Blocks documented on /_design/, following its includes."""
    seen: set[Path] = set()
    blocks: set[str] = set()
    queue = [APP_TEMPLATES / 'design_system.html']
    while queue:
        path = queue.pop()
        if path in seen:
            continue
        seen.add(path)
        text = _read(path)
        queue += [_find_template(name) for name in _INCLUDE.findall(text)]
        for match in _TAG.finditer(text):
            blocks |= {_block(t) for t in _class_tokens(match.group(2))}
    return blocks


def _is_exempt_input(tag: str, attrs: str, classes: list[str]) -> bool:
    if tag != 'input':
        return False
    if 'hidden' in (v.lower() for v in _values(_TYPE, attrs)):
        return True
    return (
        'hidden' in classes
        or re.search(r'\shidden(?:\s|$|=)', attrs) is not None
    )


Files = list[tuple[str, str]]


def _template_files() -> Files:
    return [(path.name, _read(path)) for path in _templates()]


def _undocumented_template_controls(
    registry: set[str], files: Files | None = None
) -> list[str]:
    problems: list[str] = []
    for label, text in _template_files() if files is None else files:
        for match in _TAG.finditer(text):
            tag, attrs = match.group(1).lower(), match.group(2)
            if tag not in _CONTROLS:
                continue
            classes = _class_tokens(attrs)
            if _is_exempt_input(tag, attrs, classes):
                continue
            if not any(_block(c) in registry for c in classes):
                line = text.count('\n', 0, match.start()) + 1
                shown = ' '.join(classes) or 'no class'
                problems.append(f'{label}:{line} <{tag}> ({shown})')
    return problems


_CREATE = re.compile(
    r'(?:const|let|var)\s+(\w+)\s*=\s*document\.createElement\(\s*'
    r"""['"`](button|input|select|textarea)['"`]\s*\)"""
)


def _call_arguments(text: str, start: int) -> str:
    """The argument text of a call whose ``(`` ends just before
    ``start``, up to its matching ``)``. Nested calls and parentheses
    inside string literals don't end it early.
    """
    depth, i, quote = 1, start, ''
    while i < len(text) and depth:
        char = text[i]
        if quote:
            if char == '\\':
                i += 1
            elif char == quote:
                quote = ''
        elif char in '\'"`':
            quote = char
        elif char == '(':
            depth += 1
        elif char == ')':
            depth -= 1
        i += 1
    return text[start : i - 1]


def _script_classes(text: str, name: str = r'[\w$.\[\]()]+') -> list[str]:
    """Classes a script gives an element: ``className``, ``classList``
    (add, toggle, replace) and ``setAttribute('class', ...)``.

    ``name`` narrows it to one variable; by default every element counts.
    """
    # `=` or `+=`, never a `==` / `===` comparison.
    sources = [
        m.group(1)
        for m in re.finditer(
            rf'(?<![\w$]){name}\.className\s*\+?=(?!=)\s*([^;\n]+)', text
        )
    ]
    # (call, whether its first argument is the attribute name to skip)
    calls = (
        (rf'(?<![\w$]){name}\.classList\.(?:add|toggle|replace)\(', False),
        (
            rf'(?<![\w$]){name}\.setAttribute\(\s*(?=[\'"]class[\'"]\s*,)',
            True,
        ),
    )
    for call, skip_name in calls:
        for m in re.finditer(call, text):
            arguments = _call_arguments(text, m.end())
            if skip_name:
                arguments = arguments.partition(',')[2]
            sources.append(arguments)
    return [
        token
        for source in sources
        for literal in _js_literals(source)
        for token in literal.split()
    ]


def _scripts() -> list[Path]:
    return [
        path
        for path in sorted(STATIC.rglob('*.ts'))
        if not path.name.endswith('.test.ts')
    ]


def _script_files() -> Files:
    return [(str(p.relative_to(STATIC)), p.read_text()) for p in _scripts()]


def _undocumented_script_controls(
    registry: set[str], files: Files | None = None
) -> list[str]:
    problems: list[str] = []
    if files is None:
        files = _script_files()
    for label, text in files:
        for match in _CREATE.finditer(text):
            name, tag = match.groups()
            after = text[match.end() :]
            classes = _script_classes(after, re.escape(name))
            # Never seen: a hidden input, or an off-screen helper such as
            # the clipboard fallback's transparent textarea.
            hidden = re.search(
                rf"""\b{name}\.(?:type\s*=\s*['"]hidden['"]"""
                rf"""|hidden\s*=\s*true|style\.opacity\s*=\s*['"]0['"])""",
                after,
            )
            if hidden or any(_block(c) in registry for c in classes):
                continue
            line = text.count('\n', 0, match.start()) + 1
            shown = ' '.join(classes) or 'no class'
            problems.append(f'{label}:{line} {tag} ({shown})')
    return problems


_CLASS_RECEIVER = re.compile(
    r'(?<![\w$.])([\w$]+(?:\.[\w$]+)*)\.'
    r'(?:className\s*\+?=(?!=)|classList\.|setAttribute\(\s*[\'"]class)'
)
_BADGE_NAME = re.compile(r'(?:^|[_-])(?:badge|pill)(?:$|[_-])')


def _bare_badges(class_sets: list[tuple[str, list[str]]]) -> list[str]:
    """Class lists that name a badge or pill but aren't an app-badge.

    A ``settings-section__badge`` or ``update-pill`` hook only adds
    spacing on top of the component; on its own it renders as plain
    text.
    """
    return [
        f'{label} ({" ".join(names)})'
        for label, names in class_sets
        if 'app-badge' not in names
        and any(
            # app-* names are components (app-btn-pill is a button).
            _BADGE_NAME.search(n) and not n.startswith('app-')
            for n in names
        )
    ]


def _hand_rolled_badges(
    templates: Files | None = None, scripts: Files | None = None
) -> list[str]:
    class_sets: list[tuple[str, list[str]]] = []
    for label, text in _template_files() if templates is None else templates:
        for match in _TAG.finditer(text):
            line = text.count('\n', 0, match.start()) + 1
            class_sets.append(
                (f'{label}:{line}', _class_tokens(match.group(2)))
            )
    for label, text in _script_files() if scripts is None else scripts:
        # One set per element variable, across lines and statements.
        for receiver in sorted(set(_CLASS_RECEIVER.findall(text))):
            names = _script_classes(text, re.escape(receiver))
            if names:
                class_sets.append((f'{label} {receiver}', names))
    return _bare_badges(class_sets)


def test_badges_and_pills_are_app_badges() -> None:
    problems = _hand_rolled_badges()
    assert not problems, (
        'These name a badge or pill without the component. Add '
        'app-badge (and a tone):\n  ' + '\n  '.join(problems)
    )


def _visual_utilities(
    templates: Files | None = None, scripts: Files | None = None
) -> list[str]:
    problems: list[str] = []
    for label, text in _template_files() if templates is None else templates:
        for match in _TAG.finditer(text):
            for token in _class_tokens(match.group(2)):
                bare = token.rsplit(':', 1)[-1]
                if _VISUAL_UTILITY.match(bare):
                    line = text.count('\n', 0, match.start()) + 1
                    problems.append(f'{label}:{line} {token}')
    for label, text in _script_files() if scripts is None else scripts:
        for token in _script_classes(text):
            if _VISUAL_UTILITY.match(token.rsplit(':', 1)[-1]):
                problems.append(f'{label}: {token}')
    return problems


def test_design_registry_reads_the_design_page() -> None:
    registry = _design_registry()
    for block in (
        'app-btn',
        'app-input',
        'app-badge',
        'app-alert',
        'app-menu',
        'app-choice',
        'theme-toggle',
        'empty-state',
    ):
        assert block in registry, block


def test_controls_use_design_system_classes() -> None:
    registry = _design_registry()
    problems = _undocumented_template_controls(
        registry
    ) + _undocumented_script_controls(registry)
    assert not problems, (
        'These controls carry no class from /_design/. Use the '
        'component (app-btn, app-input, app-select, app-check-input, '
        'app-choice__input, ...), or add and document a new one:\n  '
        + '\n  '.join(problems)
    )


def test_templates_hand_roll_no_component_from_utilities() -> None:
    problems = _visual_utilities()
    assert not problems, (
        'Visual utilities build a component by hand. Use the design-'
        'system component that owns that look (app-badge, app-alert, '
        'app-panel, app-text-*, ...):\n  ' + '\n  '.join(problems)
    )


# Classes a third-party script adds to its own DOM; the components only
# restyle them.
_VENDOR_CLASS = re.compile(r'^(?:flatpickr|leaflet|numInput|arrow|cur-)')
_CSS_COMMENT = re.compile(r'/\*.*?\*/', re.DOTALL)
_CSS_STRING = re.compile(r'"[^"]*"|\'[^\']*\'|url\([^)]*\)')
_CSS_INNERMOST_BLOCK = re.compile(r'\{[^{}]*\}')
_CSS_CLASS = re.compile(r'\.(-?[a-zA-Z_][\w-]*)')
# What follows the fixed part of a class built at render time: a
# template variable or tag, a JS template literal, or string concatenation.
_INTERPOLATION = r'(?:\{\{|\{%|\$\{|[\'"]\s*\+)'


def _css_class_names(css: str) -> set[str]:
    """Every class a stylesheet's selectors name, at any nesting depth.

    Only the innermost blocks are dropped. Those are the declaration
    bodies; the braces left over belong to @media, @supports, @layer or
    nesting wrappers, and the selectors inside them must still count.
    """
    css = _CSS_STRING.sub('', _CSS_COMMENT.sub('', css))
    css = _CSS_INNERMOST_BLOCK.sub(';', css)
    return set(_CSS_CLASS.findall(css))


def _is_rendered(name: str, markup: str) -> bool:
    """The class appears whole, or is built from one of its prefixes.

    ``loadavg-row--{{ level }}``, ``loadavg-{{ level }}``,
    ``'tone-' + kind`` and `` `tone-${kind}` `` all render
    ``loadavg-row--high`` / ``tone-ok``-style names, so a rule for any
    such name counts as used when a matching prefix is interpolated.
    """
    if re.search(rf'(?<![\w-]){re.escape(name)}(?![\w-])', markup):
        return True
    cuts = [i + 1 for i, char in enumerate(name) if char in '-_']
    return any(
        re.search(
            rf'(?<![\w-]){re.escape(name[:cut])}{_INTERPOLATION}', markup
        )
        for cut in cuts
    )


def _orphaned_component_classes() -> list[str]:
    """Class selectors in component CSS that no markup ever renders.

    A rule that outlives its markup hook fails silently: the element
    loses its layout or tone and nothing errors.
    """
    markup = '\n'.join(
        [_read(path) for path in _templates()]
        + [path.read_text() for path in sorted(STATIC.rglob('*.ts'))]
    )
    problems: list[str] = []
    for path in sorted((STATIC / 'css/components').glob('*.css')):
        for name in sorted(_css_class_names(path.read_text())):
            if not _VENDOR_CLASS.match(name) and not _is_rendered(
                name, markup
            ):
                problems.append(f'{path.name}: .{name}')
    return problems


def test_component_css_targets_markup_that_exists() -> None:
    problems = _orphaned_component_classes()
    assert not problems, (
        'These component classes are styled but never rendered. Restore '
        'the hook in the markup, or delete the rule:\n  '
        + '\n  '.join(problems)
    )


def test_css_class_scan_reaches_into_at_rules() -> None:
    css = (
        '.a { color: red; }\n'
        '@media (max-width: 40rem) { .b { margin: 0; } }\n'
        '@supports (display: grid) { @media print { .c > .d { x: y; } } }\n'
        '.e { background: url(x.svg); content: ".not-a-class"; }'
    )
    assert _css_class_names(css) == {'a', 'b', 'c', 'd', 'e'}


@pytest.mark.parametrize(
    ('markup', 'rendered'),
    [
        ('<li class="screens-activity__outcome">', True),
        ('<li class="loadavg-row--{{ level }}">', True),
        ('<li class="loadavg-{{ level }}">', True),
        ('<li class="x {% if on %}loadavg-row--high{% endif %}">', True),
        ("el.className = 'loadavg-row--' + level", True),
        ('el.className = "loadavg-row--" + level', True),
        ('el.className = `loadavg-row--${level}`', True),
        ('<li class="loadavg-row">', False),
        ('<li class="screens-activity__outcomes">', False),
    ],
)
def test_rendered_class_detection(markup: str, rendered: bool) -> None:
    name = (
        'screens-activity__outcome'
        if 'activity' in markup
        else 'loadavg-row--high'
    )
    assert _is_rendered(name, markup) is rendered


@pytest.mark.parametrize(
    ('markup', 'flagged'),
    [
        ('<button type="button">Go</button>', True),
        ('<button type="button" class="ml-2 px-3">Go</button>', True),
        ('<button type="button" class="app-btn app-btn-primary">', False),
        ('<button type="button" class="modal-section__toggle">', False),
        ('<input type="checkbox">', True),
        ('<input type="hidden" name="x">', False),
        ('<input type="file" hidden>', False),
        ('<select :class="open && \'app-select\'">', False),
        ('<textarea class="app-input"></textarea>', False),
        ('<select>', True),
        # Single-quoted, unquoted and mixed-case attributes.
        ("<button type='button' class='px-3'>Go</button>", True),
        ("<button type='button' class='app-btn app-btn-link'>", False),
        ('<button class=px-3>Go</button>', True),
        ('<button class=app-btn>Go</button>', False),
        ('<INPUT CLASS="app-input">', False),
        ("<input type='hidden' name='x'>", False),
        ('<input type=hidden name=x>', False),
        ("<input type='text'>", True),
        ('<select x-bind:class=\'open && "app-select"\'>', False),
        # A template variable can't vouch for a class.
        ("<button class='{{ cls }}'>Go</button>", True),
        ("<button class='app-btn {{ cls }}'>Go</button>", False),
    ],
)
def test_control_rule_on_samples(markup: str, flagged: bool) -> None:
    problems = _undocumented_template_controls(
        _design_registry(), [('sample.html', markup)]
    )
    assert bool(problems) is flagged, problems


@pytest.mark.parametrize(
    ('script', 'flagged'),
    [
        ("const b = document.createElement('button')", True),
        (
            (
                "const b = document.createElement('button')\n"
                "b.className = 'app-btn app-btn-light'"
            ),
            False,
        ),
        (
            (
                'const b = document.createElement("button")\n'
                'b.className = "app-btn"'
            ),
            False,
        ),
        (
            (
                "const b = document.createElement('button')\n"
                'b.className = `app-btn ${variant}`'
            ),
            False,
        ),
        (
            (
                "const i = document.createElement('input')\n"
                "i.classList.add('app-input', 'is-wide')"
            ),
            False,
        ),
        (
            (
                "const s = document.createElement('select')\n"
                "s.setAttribute('class', 'app-select')"
            ),
            False,
        ),
        (
            (
                "const b = document.createElement('button')\n"
                "b.classList.add('px-3', 'rounded-lg')"
            ),
            True,
        ),
        (
            'const i = document.createElement(\'input\')\ni.type = "hidden"',
            False,
        ),
    ],
)
def test_script_control_rule_on_samples(script: str, flagged: bool) -> None:
    problems = _undocumented_script_controls(
        _design_registry(), [('sample.ts', script)]
    )
    assert bool(problems) is flagged, problems


@pytest.mark.parametrize(
    ('markup', 'script', 'flagged'),
    [
        (
            '<span class="settings-section__badge">Experimental</span>',
            '',
            True,
        ),
        ("<span class='update-pill'>New</span>", '', True),
        (
            (
                '<span class="app-badge app-badge--accent '
                'settings-section__badge">Experimental</span>'
            ),
            '',
            False,
        ),
        ('<span class="app-badge">x</span>', '', False),
        ('', "el.className = 'splash-ip-pill'", True),
        # A multi-line call still counts, per element.
        ('', "el.classList.add(\n  'update-pill',\n)", True),
        (
            '',
            "a.className = 'app-badge'\nb.className = 'update-pill'",
            True,
        ),
        (
            '',
            "el.className = 'app-badge'\nel.classList.add('update-pill')",
            False,
        ),
        ('', "el.className = 'app-badge app-badge--lg splash-ip-pill'", False),
        ('<span class="badges-list">', '', False),
    ],
)
def test_badge_rule_on_samples(
    markup: str, script: str, flagged: bool
) -> None:
    problems = _hand_rolled_badges(
        [('sample.html', markup)], [('sample.ts', script)]
    )
    assert bool(problems) is flagged, problems


@pytest.mark.parametrize(
    ('markup', 'script', 'flagged'),
    [
        ("<span class='rounded-full bg-warning-wash'>", '', True),
        ('<span class=shadow-md>', '', True),
        ('<span :class=\'on && "bg-accent"\'>', '', True),
        ("<span class='flex gap-2 text-sm'>", '', False),
        ('', "el.className = 'rounded-lg border'", True),
        ('', "el.classList.add('text-danger')", True),
        ('', 'el.classList.toggle("bg-scrim-5", on)', True),
        ('', "el.className = 'app-badge app-badge--warning'", False),
        # A comparison is not an assignment.
        ('', "if (el.className === 'rounded-lg') return", False),
        # Arguments after a nested call still count.
        ('', "el.classList.add(pick('a'), 'px-3', 'rounded-lg')", True),
        ('', "el.setAttribute('class', cls('x') + ' shadow-md')", True),
        # A template tag inside a bound literal doesn't hide a utility.
        (
            '<span :class="on && \'x{% if a %}y{% endif %} bg-accent\'">',
            '',
            True,
        ),
    ],
)
def test_visual_utility_scan_on_samples(
    markup: str, script: str, flagged: bool
) -> None:
    problems = _visual_utilities(
        [('sample.html', markup)], [('sample.ts', script)]
    )
    assert bool(problems) is flagged, problems


@pytest.mark.parametrize(
    ('token', 'flagged'),
    [
        ('bg-white', True),
        ('hover:bg-scrim-5', True),
        ('rounded-lg', True),
        ('border-t', True),
        ('border', True),
        ('shadow-md', True),
        ('text-danger', True),
        ('text-sm', False),
        ('font-semibold', False),
        ('flex', False),
        ('mt-2', False),
        ('lg:hidden', False),
    ],
)
def test_visual_utility_rule_on_samples(token: str, flagged: bool) -> None:
    bare = token.rsplit(':', 1)[-1]
    assert bool(_VISUAL_UTILITY.match(bare)) is flagged
