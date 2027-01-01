"""Interface translations: catalogs, language selection, API isolation.

The catalogs are gettext ``.po`` files under
``src/anthias_server/locale/<lang>/LC_MESSAGES/``: ``django.po`` for
templates and Python, ``djangojs.po`` for the TypeScript bundles. The
compiled ``.mo`` files are build output, so the tests that need them
compile the catalogs into a temporary ``LOCALE_PATHS`` with msgfmt and
skip when GNU gettext is not installed (the test image ships it).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.test import Client, RequestFactory, override_settings
from django.urls import reverse
from django.utils import translation
from django.utils.html import escapejs

from anthias_server.lib.i18n import AnthiasLocaleMiddleware

REPO = Path(__file__).resolve().parent.parent
LOCALE_DIR = REPO / 'src' / 'anthias_server' / 'locale'
DOMAINS = ('django', 'djangojs')

# Every language the interface offers apart from English, which is the
# source text and has no catalog.
TRANSLATED_LANGUAGES = [
    code for code, _name in settings.LANGUAGES if code != 'en'
]

needs_msgfmt = pytest.mark.skipif(
    shutil.which('msgfmt') is None, reason='GNU gettext is not installed'
)


@dataclass
class Entry:
    msgid: str = ''
    msgid_plural: str = ''
    msgstr: dict[int, str] = field(default_factory=dict)
    flags: set[str] = field(default_factory=set)
    obsolete: bool = False


def _unquote(line: str) -> str:
    return (
        line.strip()[1:-1]
        .replace('\\"', '"')
        .replace('\\n', '\n')
        .replace('\\t', '\t')
        .replace('\\\\', '\\')
    )


def parse_po(path: Path) -> list[Entry]:
    """Just enough of a .po reader for the checks below."""
    entries: list[Entry] = []
    current = Entry()
    target: tuple[str, int] | None = None

    def flush() -> None:
        nonlocal current
        if current.msgid or current.msgstr:
            entries.append(current)
        current = Entry()

    for raw in path.read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if not line:
            flush()
            target = None
            continue
        if line.startswith('#~'):
            current.obsolete = True
            continue
        if line.startswith('#,'):
            current.flags.update(f.strip() for f in line[2:].split(','))
            continue
        if line.startswith('#'):
            continue
        if line.startswith('msgctxt '):
            target = None
            continue
        if line.startswith('msgid_plural '):
            current.msgid_plural = _unquote(line[len('msgid_plural ') :])
            target = ('msgid_plural', 0)
        elif line.startswith('msgid '):
            current.msgid = _unquote(line[len('msgid ') :])
            target = ('msgid', 0)
        elif line.startswith('msgstr['):
            index = int(line[len('msgstr[') : line.index(']')])
            current.msgstr[index] = _unquote(line[line.index(']') + 1 :])
            target = ('msgstr', index)
        elif line.startswith('msgstr '):
            current.msgstr[0] = _unquote(line[len('msgstr ') :])
            target = ('msgstr', 0)
        elif line.startswith('"') and target is not None:
            kind, index = target
            text = _unquote(line)
            if kind == 'msgid':
                current.msgid += text
            elif kind == 'msgid_plural':
                current.msgid_plural += text
            else:
                current.msgstr[index] += text
    flush()
    # The first entry is the catalog header (empty msgid).
    return [e for e in entries if e.msgid and not e.obsolete]


PLACEHOLDER = re.compile(r'%\((\w+)\)[sd]|%[sd]')


def _placeholders(text: str) -> list[str]:
    return sorted(m.group(0) for m in PLACEHOLDER.finditer(text))


def _catalog_path(lang: str, domain: str) -> Path:
    """A language code's catalog: Django keeps a regional variant under
    its locale name (`pt-br` → `pt_BR`)."""
    return (
        LOCALE_DIR
        / translation.to_locale(lang)
        / 'LC_MESSAGES'
        / f'{domain}.po'
    )


def _catalogs() -> list[tuple[str, str]]:
    return [
        (lang, domain) for lang in TRANSLATED_LANGUAGES for domain in DOMAINS
    ]


@pytest.mark.parametrize(('lang', 'domain'), _catalogs())
def test_catalog_exists(lang: str, domain: str) -> None:
    path = _catalog_path(lang, domain)
    assert path.is_file(), f'{path} missing: run bin/update_translations.sh'
    assert parse_po(path), f'{path} has no entries'


@pytest.mark.parametrize(('lang', 'domain'), _catalogs())
def test_catalog_is_fully_translated(lang: str, domain: str) -> None:
    """A shipped language has no gaps: an untranslated or fuzzy entry
    would show English mid-page (fuzzy entries are not compiled)."""
    path = _catalog_path(lang, domain)
    missing = [
        e.msgid
        for e in parse_po(path)
        if 'fuzzy' in e.flags or not e.msgstr or not all(e.msgstr.values())
    ]
    assert not missing, f'{path}: untranslated or fuzzy: {missing[:20]}'


@pytest.mark.parametrize(('lang', 'domain'), _catalogs())
def test_translations_keep_placeholders(lang: str, domain: str) -> None:
    """A translation that drops or renames %(name)s raises KeyError (or
    prints the raw placeholder) at render time. msgfmt --check covers
    the Python side; this also covers the djangojs catalog."""
    path = _catalog_path(lang, domain)
    broken = []
    for entry in parse_po(path):
        source = set(_placeholders(entry.msgid))
        source |= set(_placeholders(entry.msgid_plural))
        plural = set(_placeholders(entry.msgid_plural))
        for index, text in entry.msgstr.items():
            got = set(_placeholders(text))
            if not entry.msgid_plural:
                ok = got == source
            elif index == 0:
                # The form for one may spell the count out ("unu", not
                # "1"): at most one placeholder may go, none be added.
                ok = got <= source and len(plural - got) <= 1
            else:
                ok = got == plural
            if not ok:
                broken.append((entry.msgid, index, text))
    assert not broken, f'{path}: placeholder mismatch: {broken[:10]}'


@needs_msgfmt
@pytest.mark.parametrize(('lang', 'domain'), _catalogs())
def test_catalog_compiles(lang: str, domain: str, tmp_path: Path) -> None:
    path = _catalog_path(lang, domain)
    subprocess.run(
        ['msgfmt', '--check', '-o', str(tmp_path / 'out.mo'), str(path)],
        check=True,
        capture_output=True,
    )


@pytest.fixture
def compiled_locale(tmp_path: Path) -> Iterator[Path]:
    if shutil.which('msgfmt') is None:
        pytest.skip('GNU gettext is not installed')
    out = tmp_path / 'locale'
    for po in LOCALE_DIR.glob('*/LC_MESSAGES/*.po'):
        target = out / po.relative_to(LOCALE_DIR)
        target.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ['msgfmt', '-o', str(target.with_suffix('.mo')), str(po)],
            check=True,
        )
    with override_settings(LOCALE_PATHS=[out]):
        yield out
    translation.activate(settings.LANGUAGE_CODE)


def _search(pattern: str, text: str) -> str:
    match = re.search(pattern, text, re.DOTALL)
    assert match is not None, pattern
    return match[1]


def _client(lang: str) -> Client:
    client = Client()
    client.cookies[settings.LANGUAGE_COOKIE_NAME] = lang
    return client


@pytest.mark.django_db
def test_default_language_is_english() -> None:
    response = Client().get(reverse('anthias_app:login'))
    assert response.status_code == 200
    assert '<html lang="en"' in response.content.decode()
    assert response['Content-Language'] == 'en'


@pytest.mark.django_db
@pytest.mark.usefixtures('compiled_locale')
@pytest.mark.parametrize('lang', TRANSLATED_LANGUAGES)
def test_language_cookie_renders_translation(lang: str) -> None:
    response = _client(lang).get(reverse('anthias_app:login'))
    body = response.content.decode()
    assert response.status_code == 200
    assert response['Content-Language'] == lang
    assert f'<html lang="{lang}"' in body
    with translation.override(lang):
        welcome = translation.gettext('Welcome back')
    assert welcome != 'Welcome back'
    assert welcome in body
    assert 'Welcome back' not in body


@pytest.mark.django_db
@pytest.mark.usefixtures('compiled_locale')
@pytest.mark.parametrize('lang', TRANSLATED_LANGUAGES)
def test_accept_language_header_selects_translation(lang: str) -> None:
    response = Client().get(
        reverse('anthias_app:login'), HTTP_ACCEPT_LANGUAGE=f'{lang},en;q=0.5'
    )
    assert response['Content-Language'] == lang


@pytest.mark.django_db
@pytest.mark.usefixtures('compiled_locale')
@pytest.mark.parametrize('lang', TRANSLATED_LANGUAGES)
def test_accept_language_with_region_selects_translation(lang: str) -> None:
    """Browsers usually send a region (`de-DE`, `fr-CA`); the base
    language's catalog serves it."""
    response = Client().get(
        reverse('anthias_app:login'),
        HTTP_ACCEPT_LANGUAGE=f'{lang}-XX,en;q=0.5',
    )
    assert response['Content-Language'] == lang


@pytest.mark.django_db
def test_unknown_language_falls_back_to_english() -> None:
    response = Client().get(
        reverse('anthias_app:login'), HTTP_ACCEPT_LANGUAGE='xx'
    )
    assert response['Content-Language'] == 'en'


@pytest.mark.django_db
def test_set_language_stores_cookie_and_redirects() -> None:
    response = Client().post(
        reverse('set_language'),
        {'language': 'eo', 'next': reverse('anthias_app:settings')},
    )
    assert response.status_code == 302
    assert response['Location'] == reverse('anthias_app:settings')
    assert response.cookies[settings.LANGUAGE_COOKIE_NAME].value == 'eo'


@pytest.mark.django_db
def test_set_language_rejects_unoffered_language() -> None:
    response = Client().post(
        reverse('set_language'), {'language': 'xx', 'next': '/'}
    )
    assert settings.LANGUAGE_COOKIE_NAME not in response.cookies


@pytest.mark.django_db
@pytest.mark.usefixtures('compiled_locale')
@pytest.mark.parametrize('lang', TRANSLATED_LANGUAGES)
def test_javascript_catalog_serves_translation(lang: str) -> None:
    response = _client(lang).get(reverse('javascript-catalog'))
    assert response.status_code == 200
    body = response.content.decode()
    assert 'django.gettext' in body
    # A string the TypeScript bundles show (home/upload-error.ts), as
    # the catalog's JSON keys it.
    msgid = 'Upload failed \u2014 check the file and try again'
    catalog = json.loads(_search(r'const newcatalog = (.*?);\s*for ', body))
    assert catalog[msgid] not in ('', msgid)


@pytest.mark.django_db
def test_settings_language_picker_offers_every_language() -> None:
    """Each language is listed under its own name, so someone who can't
    read the current language still finds theirs."""
    body = Client().get(reverse('anthias_app:settings')).content.decode()
    for code, name in settings.LANGUAGES:
        assert f'<option value="{code}" lang="{code}"' in body
        assert f'>{name}</option>' in body


def _language_seen_by_view(request: HttpRequest) -> tuple[str, HttpResponse]:
    seen: list[str] = []

    def view(_request: HttpRequest) -> HttpResponse:
        seen.append(translation.get_language() or '')
        return HttpResponse('ok')

    response = AnthiasLocaleMiddleware(view)(request)
    translation.activate(settings.LANGUAGE_CODE)
    assert isinstance(response, HttpResponse)
    return seen[0], response


@pytest.mark.parametrize(
    'path', ['/api/v2/info', '/api/v1/assets', '/api/docs/']
)
def test_api_requests_stay_in_english(path: str) -> None:
    """The REST API's text is part of its wire contract, so a browser's
    language cookie or Accept-Language never changes it."""
    request = RequestFactory().get(path, HTTP_ACCEPT_LANGUAGE='eo')
    request.COOKIES[settings.LANGUAGE_COOKIE_NAME] = 'eo'
    language, response = _language_seen_by_view(request)
    assert language == 'en'
    assert 'Content-Language' not in response


def test_ui_requests_follow_the_language_cookie() -> None:
    request = RequestFactory().get('/settings/')
    request.COOKIES[settings.LANGUAGE_COOKIE_NAME] = 'eo'
    language, response = _language_seen_by_view(request)
    assert language == 'eo'
    assert response['Content-Language'] == 'eo'


def test_language_endpoints_stay_open_on_a_managed_screen() -> None:
    from anthias_server.lib.management import _lockdown_open_paths

    open_paths = _lockdown_open_paths()
    assert reverse('set_language') in open_paths
    assert reverse('javascript-catalog') in open_paths


# The wizard's count messages: TEXT key prefix, singular, plural.
MIGRATION_COUNT_MESSAGES = [
    ('migrate', 'Migrate %(n)s asset', 'Migrate %(n)s assets'),
    ('retry', 'Retry %(n)s failed', 'Retry %(n)s failed'),
    ('failed', '%(n)s failed', '%(n)s failed'),
]


@pytest.mark.django_db
@pytest.mark.usefixtures('compiled_locale')
@pytest.mark.parametrize('lang', [code for code, _name in settings.LANGUAGES])
@pytest.mark.parametrize(
    ('prefix', 'singular', 'plural'), MIGRATION_COUNT_MESSAGES
)
def test_screenly_migration_counts_follow_the_plural_rule(
    lang: str, prefix: str, singular: str, plural: str
) -> None:
    """The migration wizard fills its counts in client-side, so the
    page carries the forms for 0, 1 and 2 already translated, and each
    is the one the language's plural rule picks for that number: 0 is
    the singular in French, the plural in English."""
    response = _client(lang).get(reverse('anthias_app:migrate_to_screenly'))
    body = response.content.decode()
    with translation.override(lang):
        for n, key in ((0, 'Zero'), (1, 'One'), (2, 'Other')):
            text = translation.ngettext(singular, plural, n) % {'n': '%(n)s'}
            if lang != 'en':
                # Otherwise a catalog that failed to load would pass:
                # page and ngettext would both fall back to English.
                english = singular if n == 1 else plural
                assert text != english, (lang, n, text)
            assert f"{prefix}{key}: '{escapejs(text)}'" in body


def test_screenly_migration_counts_use_every_form() -> None:
    """Each count message hands screenlyMigrationCount() its 0, 1 and
    2 forms, in that order."""
    template = (
        REPO
        / 'src'
        / 'anthias_server'
        / 'app'
        / 'templates'
        / 'migrate_to_screenly.html'
    ).read_text(encoding='utf-8')
    for prefix, _singular, _plural in MIGRATION_COUNT_MESSAGES:
        assert (
            f'TEXT.{prefix}Zero, TEXT.{prefix}One, TEXT.{prefix}Other)'
        ) in template


@pytest.mark.django_db
@pytest.mark.usefixtures('compiled_locale')
@pytest.mark.parametrize('lang', [code for code, _name in settings.LANGUAGES])
def test_system_info_chart_sizes_stay_css_numbers(
    lang: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The load bars and the memory and disk rings take their size from
    numbers in a style attribute. Languages with a decimal comma would
    write `width: 46,8%`, which CSS rejects (bars full, rings empty),
    so those numbers must stay unlocalized."""
    from anthias_server.app import page_context

    real = page_context.system_info

    def fractional() -> dict[str, object]:
        context = real()
        for window, _label in context['load']['windows']:
            window['pct'] = 46.8
        context['memory']['used_pct'] = 37.5
        context['memory']['cache_pct'] = 12.25
        context['disk']['used_pct'] = 61.3
        return context

    monkeypatch.setattr(page_context, 'system_info', fractional)
    response = _client(lang).get(reverse('anthias_app:system_info'))
    assert response.status_code == 200
    styles = re.findall(r'style="([^"]*)"', response.content.decode())
    assert 'width: 46.8%' in styles
    assert '--slice-1: 37.5; --slice-2: 12.25' in styles
    assert '--slice-1: 61.3; --slice-2: 0' in styles
    assert not [s for s in styles if re.search(r'\d,\d', s)], styles


@pytest.mark.django_db
@pytest.mark.usefixtures('compiled_locale')
@pytest.mark.parametrize(
    'accept_language', ['pt', 'pt-PT', 'pt-pt,pt;q=0.9', 'pt-BR']
)
def test_portuguese_browsers_get_brazilian_portuguese(
    accept_language: str,
) -> None:
    """Only Brazilian Portuguese ships, so a browser asking for plain
    Portuguese, or the European variant, gets it rather than English:
    Django falls back to a listed variant of the same base language."""
    response = Client().get(
        reverse('anthias_app:login'),
        HTTP_ACCEPT_LANGUAGE=f'{accept_language},en;q=0.5',
    )
    assert response['Content-Language'] == 'pt-br'
    assert '<html lang="pt-br"' in response.content.decode()
