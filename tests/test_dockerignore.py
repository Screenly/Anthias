"""What the Docker build context, and so every image, contains.

Every image is built from this checkout with ``COPY . /usr/src/app/``
(plus narrower COPYs in the bun-builder stage), and all of them go
through ``.dockerignore``. So the context, filtered by those rules, is
the image's file set. These tests filter the real tree the same way
Docker does and assert on the result.

The rule they hold: the /_design/ demo page is dev-only and must not
ship. Any file under ``src/`` whose name mentions ``design`` is treated
as part of it, so a new include or helper for the page is caught too,
not only the two files excluded today.
"""

from __future__ import annotations

import os
import re
from functools import cache
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

# The page's view and template. Its styles are inline in the template,
# so there is no CSS file or bundle of its own.
DESIGN_PAGE_FILES = (
    'src/anthias_server/app/design_system.py',
    'src/anthias_server/app/templates/design_system.html',
)


def _pattern_regex(pattern: str) -> re.Pattern[str]:
    """Translate one .dockerignore pattern the way moby's matcher does.

    ``**`` spans any number of directories, ``*`` and ``?`` stay inside
    one path segment, and everything else is literal.
    """
    out = ''
    i = 0
    while i < len(pattern):
        char = pattern[i]
        if pattern.startswith('**/', i):
            out += '(?:.*/)?'
            i += 3
            continue
        if pattern.startswith('**', i):
            out += '.*'
            i += 2
            continue
        close = pattern.find(']', i + 1)
        if char == '[' and close > i:
            out += pattern[i : close + 1]
            i = close + 1
            continue
        if char == '*':
            out += '[^/]*'
        elif char == '?':
            out += '[^/]'
        else:
            out += re.escape(char)
        i += 1
    return re.compile(f'^{out}$')


@cache
def _rules() -> tuple[tuple[bool, re.Pattern[str]], ...]:
    rules = []
    for raw in (REPO / '.dockerignore').read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        negated = line.startswith('!')
        line = os.path.normpath(line.removeprefix('!')).lstrip('/')
        rules.append((negated, _pattern_regex(line)))
    return tuple(rules)


def _excluded(rel: str) -> bool:
    """Last matching rule wins; a rule also matches any parent directory."""
    parts = rel.split('/')
    prefixes = ['/'.join(parts[: n + 1]) for n in range(len(parts))]
    excluded = False
    for negated, regex in _rules():
        if any(regex.match(prefix) for prefix in prefixes):
            excluded = not negated
    return excluded


@cache
def _context() -> frozenset[str]:
    """Every file path (repo-relative) that reaches the build context."""
    has_exceptions = any(negated for negated, _ in _rules())
    files: set[str] = set()
    for root, dirs, names in os.walk(REPO):
        base = Path(root).relative_to(REPO).as_posix()
        prefix = '' if base == '.' else f'{base}/'
        if not has_exceptions:
            # Docker skips an excluded directory wholesale unless an
            # exception could re-include something inside it.
            dirs[:] = [d for d in dirs if not _excluded(prefix + d)]
        files |= {
            prefix + name for name in names if not _excluded(prefix + name)
        }
    return frozenset(files)


# design_system.py, _design_*.html and the like; not the Tabler font's
# ``tabler-icons.design-1.woff2`` build output.
_DESIGN_NAME = re.compile(r'(?:^|/|_)design[_.][^/]*$')


@pytest.mark.parametrize('path', DESIGN_PAGE_FILES)
def test_design_page_files_exist(path: str) -> None:
    """Otherwise the exclusion tests below pass vacuously."""
    assert (REPO / path).is_file()


def test_no_design_page_file_reaches_the_image() -> None:
    shipped = sorted(
        path
        for path in _context()
        if path.startswith('src/') and _DESIGN_NAME.search(path)
    )
    assert shipped == [], (
        'dev-only /_design/ files would ship in the image; add them to '
        f'.dockerignore: {shipped}'
    )


def test_the_context_still_carries_the_app() -> None:
    """The other direction: the rules must not drop what the page shares.

    The badge filter, the component CSS the page documents and the
    route table all ship, and so does the template the page includes.
    """
    context = _context()
    for path in (
        'src/anthias_server/app/urls.py',
        'src/anthias_server/app/templatetags/badges.py',
        'src/anthias_server/app/templates/_settings_toggle.html',
        'src/anthias_server/app/static/src/css/components/badge.css',
        'src/anthias_server/app/static/src/tailwind.css',
        'package.json',
    ):
        assert path in context, path


@pytest.mark.parametrize(
    ('path', 'excluded'),
    [
        ('node_modules/x/index.js', True),
        ('src/anthias_server/app/__pycache__/views.cpython-311.pyc', True),
        ('src/anthias_server/app/views.pyc', True),
        # Docker anchors every pattern at the context root (unlike
        # .gitignore): a slash-less `node_modules` or `venv` only matches
        # at the top, and nested matches need `**/`, as `**/__pycache__`
        # and `**/*.py[co]` do.
        ('src/vendor/node_modules/x/index.js', False),
        ('tools/venv/bin/python', False),
        ('src/anthias_server/__pycache__/x.pyc', True),
        ('website', True),
        ('websites/index.md', False),
        ('rust/target/debug/libx.so', True),
        ('website/content/index.md', True),
        ('src/anthias_server/app/templates/design_system.html', True),
        ('src/anthias_server/app/templates/home.html', False),
        ('src/anthias_server/app/views.py', False),
        ('docker/Dockerfile.server.j2', False),
    ],
)
def test_matcher_on_samples(path: str, excluded: bool) -> None:
    assert _excluded(path) is excluded
