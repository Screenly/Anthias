import logging
import os
import re
import shutil
import tarfile
import uuid
from contextlib import suppress
from datetime import UTC, datetime, time
from mimetypes import guess_extension, guess_type
from os import path, remove
from typing import Any
from urllib.parse import urlparse, urlunparse

from django.contrib import messages
from django.contrib.auth import authenticate
from django.contrib.auth import login as django_login
from django.core.files.uploadedfile import UploadedFile
from django.http import (
    FileResponse,
    Http404,
    HttpRequest,
    HttpResponse,
    JsonResponse,
    StreamingHttpResponse,
)
from django.http.response import HttpResponseBase
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import Promise
from django.utils.http import (
    content_disposition_header,
    url_has_allowed_host_and_scheme,
)
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext
from django.views.decorators.http import require_http_methods

from anthias_common.paths import PathOutsideBaseError, resolve_within
from anthias_common.utils import (
    DISK_FULL_ERROR,
    STAGED_UPLOAD_DIR,
    clamp_screen_rotation,
    connect_to_redis,
    is_disk_full,
)
from anthias_server.api.views.v2 import wifi_setup_state
from anthias_server.app import display_control, page_context
from anthias_server.app.models import (
    clamp_duration,
    clamp_idle_timeout,
    clamp_refresh_interval,
    is_interactive,
    parse_allowed_sites_lines,
    parse_header_lines,
    set_touch_home,
)
from anthias_server.celery_tasks import (
    get_display_power,
    reboot_anthias,
    shutdown_anthias,
)
from anthias_server.django_project.settings import is_valid_time_zone
from anthias_server.lib import (
    api_tokens,
    backup_helper,
    cec,
    cec_client,
    diagnostics,
    display_config,
    display_errors,
    management,
)
from anthias_server.lib.auth import (
    AuthSettingsError,
    apply_auth_settings,
    authorized,
)
from anthias_server.lib.wifi_connect import read_qr_data_uri
from anthias_server.settings import ViewerPublisher, settings

from .helpers import (
    add_default_assets,
    remove_default_assets,
    template,
)

logger = logging.getLogger(__name__)
r = connect_to_redis()


_ANTHIAS_REPO_URL = 'https://github.com/Screenly/Anthias'

# Plain ``.<alnum>`` literal — anything else is rejected by
# ``assets_upload`` so a hostile ``Content-Disposition: filename=``
# can't smuggle ``/`` or ``..`` into the on-disk path (CodeQL
# py/path-injection on ``open(final_path, ...)``).
_SAFE_EXT_RE = re.compile(r'\.[A-Za-z0-9]{1,16}')

# Extensions that mark a file as transient somewhere else in the
# system, so an asset must never be stored under one. See _safe_ext.
_RESERVED_EXTS = frozenset({'.tmp', '.part'})

# ``<staged>/<upload_id>.part``. The id arrives on every chunk and
# lands in a filesystem path — our own uploader mints it, anything
# else may send what it likes — so require the exact shape minted
# here (``uuid4().hex``): 32 hex characters cannot hold ``/`` or
# ``..``.
_UPLOAD_ID_RE = re.compile(r'[0-9a-f]{32}')

# ``bytes <start>-<end>/<total>``. ``*`` is rejected: the last-chunk
# handoff needs the total. 19 digits covers any file and keeps a
# client header off ``int()``'s 4300-digit ValueError (a 500).
_CONTENT_RANGE_RE = re.compile(r'bytes (\d{1,19})-(\d{1,19})/(\d{1,19})')


def _staged_upload_path(upload_id: str) -> str:
    """Absolute path of the partial file for ``upload_id``.

    ``upload_id`` is already held to 32 hex characters by the caller;
    the containment check is the second line of defence, so a future
    change to the id format cannot turn the header into a path.
    """
    return resolve_within(
        settings['assetdir'], STAGED_UPLOAD_DIR, f'{upload_id}.part'
    )


# Every message a ranged upload can answer with, and its status. The
# response is looked up here by key rather than rendered from the
# exception, so nothing but these fixed strings can reach the client.
# The uploader shows these to the operator, so they are translated;
# DISK_FULL_ERROR is shared with the REST API and stays English.
_CHUNKED_UPLOAD_ERRORS: dict[str, tuple[str | Promise, int]] = {
    'malformed_id': (
        gettext_lazy('Malformed upload id. Please try again.'),
        400,
    ),
    'malformed_range': (
        gettext_lazy('Malformed upload range. Please try again.'),
        400,
    ),
    'empty': (
        gettext_lazy(
            'Cannot upload an empty file in chunks. Please try again.'
        ),
        400,
    ),
    'invalid_range': (
        gettext_lazy('Invalid upload range. Please try again.'),
        400,
    ),
    'size_mismatch': (
        gettext_lazy(
            'Upload chunk did not match its range. Please try again.'
        ),
        400,
    ),
    # Not "try again": one way here is the sweep taking a partial that
    # went an hour without a chunk. Another is a client resending a
    # commit — ours does not, precisely because os.replace may already
    # have moved the partial away and created the asset.
    'not_resumable': (
        gettext_lazy(
            'This upload could not be resumed. Check whether it already '
            'appears in the asset list before uploading it again.'
        ),
        409,
    ),
    'disk_full': (DISK_FULL_ERROR, 507),
}


class _ChunkedUploadError(Exception):
    """A ranged upload the server will not continue.

    Every case means starting over, and the uploader is JavaScript
    reading a response rather than a browser following a form post, so
    these answer with a real status code. ``code`` is a key of
    ``_CHUNKED_UPLOAD_ERRORS``.
    """

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _stage_upload_chunk(
    request: HttpRequest, file_upload: UploadedFile[bytes]
) -> tuple[str, str, bool]:
    """Write one ``Content-Range`` chunk of an upload to its partial file.

    Returns ``(upload_id, staged_path, is_final)``; the caller renames
    the staged file into the asset dir once ``is_final``.

    Chunks for one id must arrive **strictly in sequence, one in
    flight**: what is tracked is a byte count, not a set of received
    ranges, so a chunk starting past the end cannot be told apart from
    a resumed upload whose partial has gone. Both are treated as the
    latter — partial dropped, operator asked to start over — so
    parallel or out-of-order chunks discard the upload rather than
    degrade it. Real resumability needs a received-ranges record.
    """
    # Resolved first: every rejection below abandons the upload, and
    # dropping the partial it abandons needs the id. Only honoured
    # alongside a range, so a single-shot upload never reaches here at
    # all. What keeps one caller off another's partial is the id
    # itself — 32 unguessable hex, minted per upload — not the range
    # checks, which now run after this point.
    upload_id = request.headers.get('X-Upload-Id')
    if upload_id is None:
        upload_id = uuid.uuid4().hex
    else:
        upload_id = upload_id.strip().lower()
        if not _UPLOAD_ID_RE.fullmatch(upload_id):
            # Nothing to drop: without a well-formed id there is no
            # partial whose name we could derive.
            raise _ChunkedUploadError('malformed_id')

    staged_dir = path.join(settings['assetdir'], STAGED_UPLOAD_DIR)
    try:
        staged_path = _staged_upload_path(upload_id)
    except PathOutsideBaseError as exc:
        raise _ChunkedUploadError('malformed_id') from exc

    try:
        match = _CONTENT_RANGE_RE.fullmatch(
            request.headers['Content-Range'].strip()
        )
        if match is None:
            raise _ChunkedUploadError('malformed_range')

        start_bytes, end_bytes, total_bytes = (int(g) for g in match.groups())
        if total_bytes == 0:
            # No range describes an empty file (0-0/0 claims one byte),
            # and nothing that size needs chunking anyway.
            raise _ChunkedUploadError('empty')
        if end_bytes < start_bytes or end_bytes >= total_bytes:
            raise _ChunkedUploadError('invalid_range')
        if file_upload.size != end_bytes - start_bytes + 1:
            raise _ChunkedUploadError('size_mismatch')
        is_final = end_bytes + 1 == total_bytes

        os.makedirs(staged_dir, exist_ok=True)
        # Measure the descriptor, not the path: between a stat and an
        # open, the sweep (or a concurrent error path) can unlink the
        # partial, and the open would recreate it empty, the seek would
        # leave a hole, and the asset would be silently corrupt at
        # exactly the right size. O_NOFOLLOW: the name comes from a
        # client header.
        fd = os.open(
            staged_path,
            os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW,
            0o666,
        )
        with os.fdopen(fd, 'r+b') as f:
            held = os.fstat(f.fileno()).st_size
            # Checked on every chunk, not just the first. `total_bytes`
            # is re-read from each request and never pinned, so a
            # client whose declared total grows after chunk 0 would
            # otherwise never be measured against the disk at all —
            # the refusal reads like a property of the upload and was
            # a property of its first request. Costs one statvfs per
            # chunk and needs no state.
            try:
                free = shutil.disk_usage(settings['assetdir']).free
            except OSError:
                free = None
            if free is not None and total_bytes - held > free:
                raise _ChunkedUploadError('disk_full')
            # Never seek past what we hold; see the docstring.
            if start_bytes > held:
                # See 'not_resumable' in _CHUNKED_UPLOAD_ERRORS.
                raise _ChunkedUploadError('not_resumable')
            f.seek(start_bytes)
            for piece in file_upload.chunks():
                f.write(piece)
            if is_final:
                # Drop anything a longer earlier attempt left past the end.
                f.truncate(total_bytes)
    except _ChunkedUploadError:
        # Every rejection above abandons the upload — the client starts
        # over under a fresh id — so whatever is staged is dead weight
        # on the card until the sweep. Drop it now.
        with suppress(OSError):
            remove(staged_path)
        raise
    except OSError as exc:
        if not is_disk_full(exc):
            raise
        # Don't squat on the last free bytes of an already-full disk.
        # Matches the single-shot path and the REST API, which both
        # surface ENOSPC rather than raising.
        with suppress(OSError):
            remove(staged_path)
        raise _ChunkedUploadError('disk_full') from exc

    return upload_id, staged_path, is_final


def _parse_local_datetime(value: str) -> datetime:
    """Parse a date/time the edit-form posts back from Flatpickr.

    Flatpickr formats the value using whatever format we asked for
    (m/d/Y h:i K, d-m-Y H:i, Y/m/d, etc.) — i.e. the device's
    configured date_format + use_24_hour_clock pair. Try the active
    set of formats here, fall back to ISO fromisoformat() so any
    pre-existing rows / API-side writes still parse cleanly.
    """
    settings.load()
    df = settings['date_format']
    date_part_map = {
        'mm/dd/yyyy': '%m/%d/%Y',
        'dd/mm/yyyy': '%d/%m/%Y',
        'yyyy/mm/dd': '%Y/%m/%d',
        'mm-dd-yyyy': '%m-%d-%Y',
        'dd-mm-yyyy': '%d-%m-%Y',
        'yyyy-mm-dd': '%Y-%m-%d',
        'mm.dd.yyyy': '%m.%d.%Y',
        'dd.mm.yyyy': '%d.%m.%Y',
        'yyyy.mm.dd': '%Y.%m.%d',
    }
    date_fmt = date_part_map.get(df, '%m/%d/%Y')
    time_fmt = '%H:%M' if settings['use_24_hour_clock'] else '%I:%M %p'
    candidates = [f'{date_fmt} {time_fmt}', f'{date_fmt} %H:%M']
    parsed: datetime | None = None
    for fmt in candidates:
        try:
            # Naive strptime is deliberate — make_aware attaches the tz.
            parsed = timezone.make_aware(datetime.strptime(value, fmt))
            break
        except ValueError:
            continue
    if parsed is None:
        parsed = timezone.make_aware(datetime.fromisoformat(value))
    # A date at the edge of the calendar (e.g. 12/31/9999 23:59 on a
    # device west of UTC) parses fine but overflows when the sqlite
    # backend converts it to UTC on save, which 500'd the edit form
    # (Sentry ANTHIAS-3B). Probe the conversion here so callers get
    # the ValueError they already turn into an error toast.
    try:
        parsed.astimezone(UTC)
    except OverflowError as exc:
        raise ValueError(f'date out of range: {value!r}') from exc
    return parsed


def _parse_local_time(value: str) -> time:
    """Parse a time-of-day the edit-form posts back from Flatpickr.

    The Play from / Play until pickers format with 'H:i' when the
    24-hour clock is on and 'h:i K' (e.g. "02:30 PM") otherwise —
    issue #2988 was this function's predecessor splitting on ':' and
    int()-ing "30 PM". Try both formats regardless of the active
    setting (a form rendered before a clock-format change still has
    the old shape), fall back to ISO fromisoformat() so API-side /
    pre-existing "HH:MM:SS" values parse too. Raises ValueError on
    garbage — the caller turns that into an error toast, not a 500.
    """
    value = value.strip()
    for fmt in ('%H:%M', '%I:%M %p'):
        try:
            # Time-of-day only, no date or tz involved.
            return datetime.strptime(value, fmt).time()
        except ValueError:
            continue
    return time.fromisoformat(value)


def _prettify_upload_name(filename: str) -> str:
    """Turn 'My_day-2.mp4' into 'My Day 2'.

    Strips the file extension, normalises common separators
    (underscores, hyphens, dots within the stem) into spaces, collapses
    repeated whitespace, and title-cases the result. Empty input or a
    bare extension falls back to the original filename so the operator
    never gets a blank Asset.name."""
    if not filename:
        return filename
    stem, _ext = path.splitext(filename)
    if not stem:
        return filename
    # Drop any leading dot from a hidden file once the extension is
    # gone (e.g. `.hidden.mp4` → `.hidden` → `hidden`).
    cleaned = stem.lstrip('.')
    cleaned = cleaned.replace('_', ' ').replace('-', ' ').replace('.', ' ')
    cleaned = ' '.join(cleaned.split())
    if not cleaned:
        return filename
    return cleaned.title()


def _checkbox(post: HttpRequest, name: str) -> bool:
    """Read a HTML checkbox: present-and-truthy = True, otherwise False.

    The settings form pairs every checkbox with a hidden 'false' input
    of the same name so unchecked boxes still POST a value. Django's
    QueryDict.getlist returns both, last wins — pick the last 'true'.
    """
    return 'true' in post.POST.getlist(name)


@authorized
@require_http_methods(['GET'])
def integrations(request: HttpRequest) -> HttpResponse:
    context = page_context.integrations()
    context['active_nav'] = 'integrations'
    return template(request, 'integrations.html', context)


@authorized
@require_http_methods(['GET'])
def migrate_to_screenly(request: HttpRequest) -> HttpResponse:
    # Highlight the Settings tab — the migration wizard is reached
    # from the Settings page; it shouldn't visually orphan the user.
    return template(
        request,
        'migrate_to_screenly.html',
        {'active_nav': 'settings'},
    )


@authorized
@require_http_methods(['GET'])
def import_content(request: HttpRequest, provider: str) -> HttpResponse:
    """Render the import wizard for a given provider.

    Provider display copy (label, token help) comes from the registry so
    the same template serves every registered provider. An unknown key
    404s.
    """
    from anthias_server.lib.integrations.registry import get_provider_meta

    meta = get_provider_meta(provider)
    if meta is None:
        raise Http404('Unknown import provider.')
    return template(
        request,
        'import_content.html',
        {'active_nav': 'settings', 'provider': meta},
    )


# --- /home (Schedule Overview) ----------------------------------------------


@authorized
@require_http_methods(['GET'])
def home(request: HttpRequest) -> HttpResponse:
    context = page_context.assets()
    context['active_nav'] = 'home'
    return template(request, 'home.html', context)


@authorized
@require_http_methods(['GET'])
def assets_table_partial(request: HttpRequest) -> HttpResponse:
    """HTMX endpoint for the table area only — re-rendered every 5s
    by the home page and after every successful write."""
    from django.shortcuts import render as _render

    return _render(request, '_asset_table.html', page_context.assets())


@authorized
@require_http_methods(['POST'])
def assets_create(request: HttpRequest) -> HttpResponse:
    """URI-based asset add (the Add modal's URI tab). Mirrors the
    minimum field-set the React modal sent: uri, derived mimetype,
    default duration window.

    YouTube URLs are special-cased: rather than persisting the URL as
    a webpage (which YouTube's referrer policy renders as a broken
    embed), the row is created as ``mimetype='video'`` pointing at a
    yet-to-be-downloaded local mp4, and ``download_youtube_asset`` is
    queued to fetch the file. The "Processing" pill on the table row
    clears once the worker completes.
    """
    from datetime import timedelta

    from anthias_common.remote_video import is_streaming_uri
    from anthias_common.utils import validate_url
    from anthias_common.youtube import (
        dispatch_download,
        is_youtube_url,
        youtube_destination_path,
    )
    from anthias_server.app.models import Asset

    uri = (request.POST.get('uri') or '').strip()
    if not uri or not validate_url(uri):
        # RTMP is a well-formed URL, but Qt6's QMediaPlayer can't open
        # it (the FFmpeg backend sets a `timeout` option the rtmp
        # protocol misreads as TCP listen mode), so the stream would
        # only ever render black. validate_url already rejects it;
        # give the operator a clear reason and a working alternative
        # rather than the generic "Invalid URL".
        if uri and urlparse(uri).scheme.lower() == 'rtmp':
            messages.error(
                request,
                _(
                    'RTMP streams are not supported. '
                    'Use an RTSP, HLS, or DASH URL instead.'
                ),
            )
        else:
            messages.error(request, _('Invalid URL.'))
        return _asset_table_response(request)

    # Best-effort mimetype guess; default to webpage. Order matters:
    #
    #   1. YouTube first — its watch URLs end in `?v=…` not a video
    #      extension, so the file-extension heuristic below would
    #      otherwise classify them as a webpage.
    #   2. Live streams (rtsp:// scheme, HLS/DASH manifests) next —
    #      these are streaming-by-construction regardless of the URL's
    #      path extension (`rtsp://host/feed.mp4` is still an RTSP
    #      session, not a downloadable MP4). They must land as
    #      `mimetype='streaming'` so the viewer routes them through
    #      view_video; classifying them as a webpage (the pre-#2818
    #      regression) makes QtWebEngine try to open the URL and the
    #      stream never plays.
    #   3. Extension heuristic last.
    is_youtube = is_youtube_url(uri)
    if is_youtube:
        mimetype = 'video'
    elif is_streaming_uri(uri):
        mimetype = 'streaming'
    else:
        mimetype = 'webpage'
        lower = uri.lower()
        if lower.endswith(('.jpg', '.jpeg', '.png', '.gif', '.webp', '.svg')):
            mimetype = 'image'
        elif lower.endswith(('.mp4', '.mov', '.mkv', '.webm', '.avi', '.flv')):
            mimetype = 'video'

    now = timezone.now()
    # New assets land at the end of the active playlist instead of
    # always-position-zero, so a fresh upload doesn't yank ordering
    # from under everything else.
    # Count is_enabled rows (the same partition the home page uses to
    # split Active vs Inactive). is_active() also factors in the date
    # range and play_window, which would silently shrink play_order
    # past the visible row count whenever today's weekday excluded
    # some scheduled assets.
    play_order = Asset.objects.filter(
        is_enabled=True, is_processing=False
    ).count()

    if is_youtube:
        # Generate the asset_id up front so the row's URI can point
        # at the destination path the Celery task will write to.
        # Title + duration land on the row when the task completes;
        # the placeholder name is the URL the operator pasted, which
        # is at least recognisable in the table while processing.
        asset_id = uuid.uuid4().hex
        asset = Asset.objects.create(
            asset_id=asset_id,
            name=uri,
            uri=youtube_destination_path(asset_id, settings),
            mimetype='video',
            duration=0,
            is_enabled=True,
            is_processing=True,
            play_order=play_order,
            start_date=now,
            end_date=now + timedelta(days=30),
        )
        dispatch_download(asset.asset_id, uri)
        return _asset_table_response(
            request,
            toast=('info', _('Downloading YouTube video…')),
            offer_review_cta=True,
        )

    # Streams have no intrinsic length, so they reuse the dedicated
    # `default_streaming_duration` window (how long each stream holds
    # the screen before rotation) the same way the pre-#2818 React
    # frontend did. Everything else gets the standard default. int()
    # because `default_streaming_duration` is stored as a string in
    # the config file (BigIntegerField on the model wants an int).
    if mimetype == 'streaming':
        duration = int(settings['default_streaming_duration'])
    else:
        duration = settings['default_duration']

    Asset.objects.create(
        name=uri,
        uri=uri,
        mimetype=mimetype,
        duration=duration,
        is_enabled=True,
        is_processing=False,
        play_order=play_order,
        start_date=now,
        end_date=now + timedelta(days=30),
    )
    return _asset_table_response(
        request,
        toast=('success', _('Asset added')),
        offer_review_cta=True,
    )


def _host_allowed(host: str) -> bool:
    """True if ``host`` is under an allowed store-app suffix.

    ``host`` is the URL's ``hostname`` (already port/userinfo-free and
    lower-cased by ``urlparse``). Each configured suffix is normalised
    to its bare domain and matched on a dotted boundary — enforced here
    regardless of whether the operator wrote the suffix with a leading
    dot — so ``srly.io`` / ``.srly.io`` both match ``weather.srly.io``
    (and ``srly.io`` itself) but never a look-alike like
    ``evilsrly.io``.
    """
    from django.conf import settings as django_settings

    host = (host or '').lower()
    if not host:
        return False
    for suffix in django_settings.APP_STORE_ALLOWED_HOST_SUFFIXES:
        bare = suffix.strip().lstrip('.').lower()
        if not bare:
            continue
        if host == bare or host.endswith('.' + bare):
            return True
    return False


@authorized
@require_http_methods(['POST'])
def assets_create_app(request: HttpRequest) -> HttpResponse:
    """Install a signage-store app as a webpage asset (the Add → Apps
    tab).

    The catalog and manifest-driven config form live entirely in the
    operator's browser (apps.ts); by the time we're called the client
    has already built the launch URL from the app's ``launch.template``.
    We persist it as an ordinary ``webpage`` asset — so playback,
    scheduling and the viewer treat it like any other web page — but
    stamp ``metadata.app`` with the app id, its manifest URL/version and
    the raw setting *values*. Values (not just the finished URL) are
    what let the edit modal reopen the exact config form the operator
    last saw; the URI stays the source of truth for what actually
    plays.
    """
    import json
    from datetime import timedelta

    from anthias_common.utils import validate_url
    from anthias_server.app.models import Asset

    # The launch URL / values are posted as app_uri / app_values (not
    # uri / values) so the Apps form's hidden inputs don't collide with
    # the URL tab's visible name="uri" input.
    uri = (request.POST.get('app_uri') or '').strip()
    app_id = (request.POST.get('app_id') or '').strip()
    manifest_url = (request.POST.get('manifest_url') or '').strip()
    manifest_version = (request.POST.get('manifest_version') or '').strip()
    name = (request.POST.get('name') or '').strip()

    if not app_id or not uri or not validate_url(uri):
        return _asset_table_response(
            request,
            toast=('error', _('Could not add app — invalid app data.')),
        )

    # Defence in depth: the launch URL and the manifest must sit on an
    # allowed store origin. Without it, this endpoint would be a way to
    # stamp the "app" badge (and its edit-time config form) onto an
    # arbitrary URL. The operator can already add any plain webpage via
    # the URL tab, so this guards data integrity, not access.
    if not _host_allowed(urlparse(uri).hostname or ''):
        return _asset_table_response(
            request,
            toast=(
                'error',
                _('That app is not from a recognised app store.'),
            ),
        )
    if manifest_url and not _host_allowed(
        urlparse(manifest_url).hostname or ''
    ):
        return _asset_table_response(
            request,
            toast=(
                'error',
                _('That app is not from a recognised app store.'),
            ),
        )

    # Setting values chosen in the config form, echoed back for the edit
    # modal to reseed from. Malformed / non-object JSON degrades to an
    # empty bag rather than 500-ing the install.
    try:
        values = json.loads(request.POST.get('app_values') or '{}')
    except (TypeError, ValueError, json.JSONDecodeError):
        values = {}
    if not isinstance(values, dict):
        values = {}

    metadata: dict[str, Any] = {
        'app': {
            'id': app_id,
            'manifest_url': manifest_url,
            'manifest_version': manifest_version,
            'values': values,
        }
    }
    # Pace the page from the manifest's playback hint (refreshIntervalS),
    # reusing the same per-asset auto-refresh the viewer already honours.
    # Clamp with the shared helper so an out-of-range client value can't
    # land junk in the column.
    raw_interval = request.POST.get('refresh_interval_s')
    if raw_interval is not None and raw_interval.strip():
        interval = clamp_refresh_interval(raw_interval.strip())
        if interval:
            metadata['refresh_interval_s'] = interval

    now = timezone.now()
    play_order = Asset.objects.filter(
        is_enabled=True, is_processing=False
    ).count()

    Asset.objects.create(
        name=name or app_id,
        uri=uri,
        mimetype='webpage',
        duration=settings['default_duration'],
        is_enabled=True,
        is_processing=False,
        play_order=play_order,
        start_date=now,
        end_date=now + timedelta(days=30),
        metadata=metadata,
    )
    return _asset_table_response(
        request,
        toast=('success', _('App added')),
        offer_review_cta=True,
    )


@authorized
@require_http_methods(['POST'])
def assets_upload(request: HttpRequest) -> HttpResponse:
    """File upload tab. Mirrors api.views.mixins.FileAssetViewMixin.post:
    move the upload into assetdir, create an Asset row, return the
    table partial so HTMX can swap straight in."""
    from datetime import timedelta

    from anthias_server.app.models import Asset

    # ``request.FILES`` triggers the (lazy) multipart parse, which
    # spools the body to a temp file — on a full disk that write is
    # where ENOSPC actually surfaces (Sentry ANTHIAS-3K). Turn it
    # into an actionable toast instead of a 500.
    try:
        file_upload = request.FILES.get('file_upload')
    except OSError as exc:
        if not is_disk_full(exc):
            raise
        return _asset_table_response(request, toast=('error', DISK_FULL_ERROR))
    if file_upload is None or not file_upload.name:
        return _asset_table_response(
            request, toast=('error', _('No file uploaded.'))
        )

    upload_name: str = file_upload.name

    # Three-step format detection so HEIC/HEIF/TIFF uploads on hosts
    # with a sparse mimetypes DB (some Pi base images don't ship
    # ``image/heic`` mappings out of the box) still classify
    # correctly. Order: mimetypes.guess_type → Django's
    # UploadedFile.content_type (the browser's own header) → the
    # filename extension as last resort. Once any step yields
    # image/* or video/*, take it; otherwise reject.
    from anthias_server.processing import NORMALIZE_IMAGE_EXTS

    client_type = (getattr(file_upload, 'content_type', '') or '').lower()
    file_type = guess_type(upload_name)[0] or ''

    # Misnamed-file upgrade: if the operator renamed a HEIC to
    # ``photo.jpg`` (or any normalisable format to a passthrough
    # extension), ``guess_type`` returns the lying mime
    # ``image/jpeg`` and the file would be saved as ``.jpg``,
    # bypassing the normalise pipeline and silently failing to
    # render. Cross-check the browser's Content-Type: when *it*
    # advertises a subtype that maps to a NORMALIZE_IMAGE_EXTS
    # extension (and the top-level matches), trust the browser.
    # The browser typically sniffs based on actual file bytes, so
    # it sees through the rename. Only upgrades — never downgrades
    # — to avoid the inverse case (a JPEG with a .heic extension
    # the browser somehow tagged as image/jpeg) accidentally
    # routing into the pipeline.
    if (
        client_type
        and file_type
        and client_type.split('/')[0] == file_type.split('/')[0]
        and client_type != file_type
    ):
        client_subtype = client_type.split('/', 1)[1]
        client_ext = f'.{client_subtype}'
        guessed_ext = (guess_extension(file_type) or '').lower()
        if (
            client_ext in NORMALIZE_IMAGE_EXTS
            and guessed_ext not in NORMALIZE_IMAGE_EXTS
        ):
            file_type = client_type

    if file_type.split('/')[0] not in ('image', 'video'):
        # ``UploadedFile.content_type`` is the Content-Type the browser
        # sent in the multipart request. Modern browsers tag HEIC /
        # HEIF / TIFF correctly even when the host's mimetypes DB
        # doesn't carry the entry, so this catches the common case.
        if client_type.split('/')[0] in ('image', 'video'):
            file_type = client_type
        else:
            # Last resort: classify by extension. The image set is the
            # union of "viewer-friendly direct uploads" (jpg/png/...
            # — never normalised) and ``NORMALIZE_IMAGE_EXTS`` (the
            # full set the upload pipeline knows how to convert). The
            # latter is a single source of truth, so adding a new
            # normalisable format only touches one place.
            ext = path.splitext(upload_name)[1].lower()
            image_exts = {
                '.jpg',
                '.jpeg',
                '.png',
                '.gif',
                '.webp',
                '.svg',
            } | NORMALIZE_IMAGE_EXTS
            video_exts = {
                '.mp4',
                '.mov',
                '.mkv',
                '.webm',
                '.avi',
                '.flv',
                '.mpg',
                '.mpeg',
                '.ts',
                '.m4v',
            }
            if ext in image_exts:
                file_type = f'image/{ext.lstrip(".")}'
            elif ext in video_exts:
                file_type = f'video/{ext.lstrip(".")}'
    # A PDF is stored as an image row: the pipeline turns it into an
    # animated WebP slideshow (processing._run_document_normalisation).
    is_document_upload = 'application/pdf' in (file_type, client_type) or (
        path.splitext(upload_name)[1].lower() == '.pdf'
    )
    if is_document_upload:
        file_type = 'application/pdf'
    elif file_type.split('/')[0] not in ('image', 'video'):
        return _asset_table_response(
            request,
            toast=(
                'error',
                _('Invalid file type. Expected image, video or PDF.'),
            ),
        )

    # Operator-friendly display name: 'My_day-2.mp4' → 'My Day 2'.
    # Drops the extension (the row already carries mimetype) and
    # title-cases the stem so the schedule reads cleanly. The original
    # filename still rides along on the upload toast so the operator
    # has a breadcrumb back to what they picked.
    display_name = _prettify_upload_name(upload_name)

    mimetype = 'image' if is_document_upload else file_type.split('/')[0]

    # Preserve the source extension on disk so the normalisation
    # pipeline can identify the format from the filename without
    # re-running guess_type. Three-step fallback so the file never
    # lands extensionless if we can possibly avoid it (an
    # extensionless file silently bypasses the normalise pipeline
    # via ``needs_image_normalisation`` returning False).
    #
    # Every candidate must clear ``_SAFE_EXT_RE`` (a plain
    # ``.<alnum>`` literal) before we accept it — a hostile
    # ``Content-Disposition: filename=`` value can otherwise smuggle
    # ``/`` or ``..`` into ``final_path`` (CodeQL py/path-injection).
    # Each step also falls back to the next one if its own candidate
    # fails the regex, so an upload with a junk filename ext still
    # gets the MIME-subtype fallback that keeps the HEIC-on-sparse-DB
    # pipeline-routing test green.
    #
    #   1. ``guess_extension(file_type)`` — works for every MIME
    #      that's in the host's mimetypes DB.
    #   2. ``path.splitext(upload_name)[1]`` — operator-supplied
    #      filename. Covers the case where the browser tagged the
    #      upload with a generic MIME but the file itself was named
    #      ``photo.HEIC``. lowercase'd so the case-insensitive ext
    #      check downstream still matches.
    #   3. Map ``image/<subtype>`` → ``.<subtype>`` if that ext is
    #      in ``NORMALIZE_IMAGE_EXTS``. Covers an Android share
    #      with no filename on a host whose mimetypes DB doesn't
    #      carry the modern ``image/heic`` / ``image/avif`` /
    #      ``image/jp2`` entries — without it, a HEIC upload from
    #      a clean Pi base image could slip past normalisation
    #      and fail to render.
    def _safe_ext(candidate: str) -> str:
        if not _SAFE_EXT_RE.fullmatch(candidate):
            return ''
        # Suffixes the platform treats as transient. An asset stored
        # under one is not merely odd, it is unstable: the celery
        # sweep deletes `*.tmp` from this directory on sight, and the
        # backup filter drops `*.part`, so the row would outlive its
        # file or vanish from every backup. A crafted multipart part
        # (filename `clip.tmp`, Content-Type `video/tmp`) reaches here
        # — a browser cannot, it sends application/octet-stream, which
        # the type gate above rejects. Falls through to the next
        # candidate in the chain rather than erroring: the operator's
        # file is fine, only the name we would store it under is not.
        if candidate.lower() in _RESERVED_EXTS:
            return ''
        return candidate

    src_ext = _safe_ext(guess_extension(file_type) or '')
    if not src_ext:
        src_ext = _safe_ext(path.splitext(upload_name)[1].lower())
    if not src_ext:
        from anthias_server.processing import NORMALIZE_IMAGE_EXTS

        subtype = file_type.split('/', 1)[1] if '/' in file_type else ''
        candidate_ext = f'.{subtype}'
        if mimetype == 'image' and candidate_ext in NORMALIZE_IMAGE_EXTS:
            src_ext = _safe_ext(candidate_ext)

    # uuid4 (random) instead of uuid5(NAMESPACE_URL, name): the
    # deterministic v5 form would collide on disk for two files
    # uploaded with the same name (different content), silently
    # overwriting the older one.
    final_name = uuid.uuid4().hex
    final_path = resolve_within(settings['assetdir'], f'{final_name}{src_ext}')

    # A ranged upload arrives as several requests: each stages its
    # bytes and returns early, and only the one carrying the final byte
    # falls through to create the asset. Everything above (type,
    # display name, extension) runs per chunk on the same filename, so
    # a file Anthias will refuse is refused on the first chunk, not
    # after the whole upload.
    staged_path = None
    if 'Content-Range' in request.headers:
        # JSON and a real status, not the asset table: our own
        # uploader is reading this, and re-rendering per chunk would
        # fan out a websocket refresh for an asset that does not exist
        # yet.
        try:
            upload_id, staged_path, is_final = _stage_upload_chunk(
                request, file_upload
            )
        except _ChunkedUploadError as exc:
            message, status = _CHUNKED_UPLOAD_ERRORS[exc.code]
            return JsonResponse({'error': str(message)}, status=status)
        if not is_final:
            return JsonResponse({'upload_id': upload_id})

    try:
        if staged_path is not None:
            # Already on disk in the asset dir: a rename within one
            # filesystem, not a copy.
            os.replace(staged_path, final_path)
        else:
            with open(final_path, 'wb') as f:
                f.writelines(file_upload.chunks())
    except OSError as exc:
        if not is_disk_full(exc):
            raise
        # Don't leave a truncated file squatting on the last free
        # bytes of an already-full disk.
        with suppress(OSError):
            remove(final_path)
        return _asset_table_response(request, toast=('error', DISK_FULL_ERROR))

    # Decide which Celery task — if any — needs to run before the
    # viewer can play the row.
    #   * Videos always go through the normalisation pipeline: the
    #     passthrough branch of normalize_video_asset is the same
    #     "ffprobe + write duration" the old probe_video_duration
    #     did, and the transcode branch covers the non-H.264 case
    #     this issue exists to fix.
    #   * Images whose extension is in
    #     anthias_server.processing.NORMALIZE_IMAGE_EXTS (HEIC /
    #     HEIF / TIFF / BMP / ICO / TGA / JPEG 2000 family / AVIF)
    #     are converted to lossless WebP. JPEG / PNG / WebP / GIF
    #     / SVG skip the pipeline entirely and land ready-to-play.
    #     The set lives in one place so adding a new format only
    #     touches that constant — this comment is intentionally
    #     not the source of truth.
    from anthias_server.processing import needs_image_processing

    is_video = mimetype == 'video'
    # Either reason earns the Celery hop: a format that needs converting
    # to WebP, or a JPEG/PNG too large for a low-RAM board to render.
    needs_image_pipeline = mimetype == 'image' and needs_image_processing(
        final_path
    )
    is_processing = is_video or needs_image_pipeline

    # A PDF's duration is the whole document; 0 lets the conversion
    # give every page the default duration once it knows the count.
    duration = 0 if is_document_upload else settings['default_duration']

    now = timezone.now()
    # Count is_enabled rows (the same partition the home page uses to
    # split Active vs Inactive). is_active() also factors in the date
    # range and play_window, which would silently shrink play_order
    # past the visible row count whenever today's weekday excluded
    # some scheduled assets.
    play_order = Asset.objects.filter(
        is_enabled=True, is_processing=False
    ).count()
    asset = Asset.objects.create(
        name=display_name,
        uri=final_path,
        mimetype=mimetype,
        duration=duration,
        is_enabled=True,
        is_processing=is_processing,
        play_order=play_order,
        start_date=now,
        end_date=now + timedelta(days=30),
        # Stash the operator's original filename. The on-disk file
        # is renamed to <uuid>.<ext> at upload time (see
        # ``final_name = uuid.uuid4().hex`` above) so the operator's
        # local filename would otherwise be lost — but the video
        # gate's ``UnsupportedVideoCodecError`` recipe wants to
        # quote a name the operator can paste straight into their
        # terminal, which is the upload name, not the on-disk UUID.
        metadata={'upload_name': upload_name},
    )
    # Route through the shared ``dispatch_normalize_*`` helpers rather
    # than ``.delay()`` directly so the
    # ``metadata.processing_started_at`` stamp the periodic reconciler
    # depends on (see celery_tasks.reconcile_stuck_processing) is
    # applied on every entry into the pipeline — UI, API, and YouTube.
    if is_video:
        from anthias_server.processing import dispatch_normalize_video

        dispatch_normalize_video(asset.asset_id)
        return _asset_table_response(
            request,
            toast=(
                'info',
                _('Uploaded %(name)s — reading metadata…')
                % {'name': upload_name},
            ),
            offer_review_cta=True,
        )
    if needs_image_pipeline:
        from anthias_server.processing import dispatch_normalize_image

        dispatch_normalize_image(asset.asset_id)
        return _asset_table_response(
            request,
            toast=(
                'info',
                (
                    _('Uploaded %(name)s — converting PDF…')
                    if is_document_upload
                    else _('Uploaded %(name)s — converting image…')
                )
                % {'name': upload_name},
            ),
            offer_review_cta=True,
        )
    return _asset_table_response(
        request,
        toast=('success', _('Uploaded %(name)s') % {'name': upload_name}),
        offer_review_cta=True,
    )


@authorized
@require_http_methods(['POST'])
def assets_update(request: HttpRequest, asset_id: str) -> HttpResponse:
    from anthias_server.app.models import Asset

    asset = Asset.objects.filter(asset_id=asset_id).first()
    if asset is None:
        return _asset_table_response(request)

    asset.name = request.POST.get('name', asset.name)
    # mimetype is intentionally NOT pulled from the POST: it's derived
    # from the URI/file at create time, and accepting a client-supplied
    # update would let the row desync from the actual content (an image
    # row marked as 'webpage', etc.). The edit modal renders mimetype
    # read-only for the same reason.
    new_duration: int | None = None
    if asset.mimetype == 'video':
        # Video duration is owned by the probe_video_duration Celery
        # task, not the edit form. Leave the persisted value alone so
        # an edit doesn't clobber the probed length back to 0. The
        # edit form already disables the duration input for videos
        # (`:disabled="editAsset.mimetype === 'video'"`); this branch
        # is the matching server-side guard against hand-crafted POSTs
        # that try to write a duration anyway.
        pass
    else:
        # Clamp (rather than reject) like the refresh-interval handler
        # below — an out-of-range duration would crash-loop the
        # viewer's Event.wait (Sentry ANTHIAS-3E). Applied just before
        # the save: for a converted PDF it rewrites the file, which
        # must not happen when a later check rejects the form.
        new_duration = clamp_duration(
            request.POST.get('duration') or asset.duration or 0
        )
    start = request.POST.get('start_date')
    end = request.POST.get('end_date')
    try:
        if start:
            asset.start_date = _parse_local_datetime(start)
        if end:
            asset.end_date = _parse_local_datetime(end)
    except ValueError:
        # The pickers run with allowInput, so a hand-typed value can
        # be anything. A parse failure is operator input error, not a
        # server fault — surface a toast instead of a 500.
        return _asset_table_response(
            request,
            toast=(
                'error',
                _('Could not read the start/end date — not saved'),
            ),
        )
    asset.nocache = _checkbox(request, 'nocache')
    asset.skip_asset_check = _checkbox(request, 'skip_asset_check')
    asset.skip_ssl_verify = _checkbox(request, 'skip_ssl_verify')

    # Day-of-week filter — POST sends one value per checked weekday
    # (1=Mon..7=Sun, ISO). Empty / unchecked-all means "every day", same
    # convention Asset.get_play_days() falls back to. Persist as JSON
    # so Asset.get_play_days() (which json.loads the field on read) can
    # round-trip cleanly.
    import json as _json

    raw_days = request.POST.getlist('play_days')
    parsed_days: list[int] = []
    for d in raw_days:
        try:
            n = int(d)
        except (TypeError, ValueError):
            continue
        if 1 <= n <= 7:
            parsed_days.append(n)
    asset.play_days = _json.dumps(
        sorted(set(parsed_days)) or [1, 2, 3, 4, 5, 6, 7]
    )

    # Time-of-day window. Reject partial windows (only one endpoint
    # set) the same way _validate_time_window does on the API path —
    # clearing both on a half-filled form would silently wipe an
    # existing window. Both empty means "play all day".
    play_from = (request.POST.get('play_time_from') or '').strip()
    play_to = (request.POST.get('play_time_to') or '').strip()
    if play_from and play_to:
        try:
            asset.play_time_from = _parse_local_time(play_from)
            asset.play_time_to = _parse_local_time(play_to)
        except ValueError:
            # Issue #2988: the 12-hour picker posts "02:30 PM"-shaped
            # values; anything unparseable (including hand-typed junk
            # via allowInput) must toast, never 500.
            return _asset_table_response(
                request,
                toast=(
                    'error',
                    _('Could not read the play from/until times — not saved'),
                ),
            )
    elif play_from or play_to:
        return _asset_table_response(
            request,
            toast=(
                'error',
                _(
                    'Set both play from and until times, or clear both '
                    '— not saved'
                ),
            ),
        )
    else:
        asset.play_time_from = None
        asset.play_time_to = None

    # Webpage auto-refresh — feature #2813. Persisted inside
    # ``metadata`` so the upload pipeline's read-only posture on that
    # field is preserved. The edit modal only renders the input for
    # webpage assets, so a missing key here means "non-webpage edit,
    # leave the metadata alone"; an empty string means "operator
    # cleared the field, disable auto-refresh" (stored as 0, the
    # viewer treats it the same as a missing key). Out-of-range /
    # non-int values are clamped instead of 400'd because this is a
    # server-rendered form (the v2 API does the strict 400). The cap
    # is shared with the v2 serializer via REFRESH_INTERVAL_S_MAX so
    # the two paths can't drift.
    raw_interval = request.POST.get('refresh_interval_s')
    if raw_interval is not None:
        metadata = dict(asset.metadata or {})
        metadata['refresh_interval_s'] = clamp_refresh_interval(
            raw_interval.strip() or 0
        )
        asset.metadata = metadata

    # Per-asset custom request headers — feature #2215. Same
    # ``metadata``-backed, webpage-only posture as refresh_interval_s: a
    # missing field means "non-webpage edit, leave the bag alone"; an
    # empty textarea means "operator cleared the headers" and pops the
    # key. The form clamps (drops malformed lines via parse_header_lines)
    # rather than 400ing — the strict reject lives in the v2 API.
    raw_headers = request.POST.get('custom_headers')
    if raw_headers is not None:
        metadata = dict(asset.metadata or {})
        headers = parse_header_lines(raw_headers)
        if headers:
            metadata['headers'] = headers
        else:
            metadata.pop('headers', None)
        asset.metadata = metadata

    # Touch-interactive page (SIRI-2498). Webpage-only like the two
    # above: the modal only renders these for webpages, so a missing
    # field means "leave the bag alone". Unticking pops the key (clean
    # metadata for ordinary assets); the idle timeout is clamped rather
    # than 400'd, the strict reject lives in the v2 API.
    if 'interactive' in request.POST:
        metadata = dict(asset.metadata or {})
        if _checkbox(request, 'interactive'):
            metadata['interactive'] = True
        else:
            metadata.pop('interactive', None)
        raw_idle = request.POST.get('idle_timeout_s')
        if raw_idle is not None and raw_idle.strip():
            metadata['idle_timeout_s'] = clamp_idle_timeout(raw_idle.strip())
        # Extra allowed sites, one per line; malformed lines are dropped
        # (the strict reject lives in the v2 API). Empty pops the key.
        raw_sites = request.POST.get('allowed_sites')
        if raw_sites is not None:
            sites = parse_allowed_sites_lines(raw_sites)
            if sites:
                metadata['allowed_sites'] = sites
            else:
                metadata.pop('allowed_sites', None)
        asset.metadata = metadata

    # Store-app reconfiguration. When editing an app asset (one carrying
    # ``metadata.app``), the modal re-renders the manifest config form
    # and rebuilds the launch URL client-side, posting the new URL and
    # values back here. We refresh both the ``uri`` (the source of truth
    # for playback) and ``metadata.app.values`` (what reseeds the form
    # next time). Guarded by the same host allowlist as install so an
    # app edit can't be turned into an arbitrary URL, and only when the
    # row is actually an app — a plain-webpage edit never sends these.
    from anthias_common.utils import validate_url

    app_uri = (request.POST.get('app_uri') or '').strip()
    app_values_raw = request.POST.get('app_values')
    existing_app = (asset.metadata or {}).get('app')
    if existing_app and app_values_raw is not None and app_uri:
        if not validate_url(app_uri) or not _host_allowed(
            urlparse(app_uri).hostname or ''
        ):
            return _asset_table_response(
                request,
                toast=(
                    'error',
                    _(
                        'That app URL is not from a recognised '
                        'app store — not saved'
                    ),
                ),
            )
        try:
            app_values = _json.loads(app_values_raw)
        except (TypeError, ValueError, _json.JSONDecodeError):
            app_values = {}
        if not isinstance(app_values, dict):
            app_values = {}
        metadata = dict(asset.metadata or {})
        app_meta = dict(metadata.get('app') or {})
        app_meta['values'] = app_values
        metadata['app'] = app_meta
        asset.metadata = metadata
        asset.uri = app_uri

    if new_duration is not None:
        from anthias_server.processing import set_asset_duration

        set_asset_duration(asset, new_duration)
    asset.save()
    # Touch to start (SIRI-2498): through the helper, which clears any
    # other home asset first (the DB allows only one). An asset that is no
    # longer interactive stops being home.
    if 'touch_home' in request.POST:
        set_touch_home(asset, _checkbox(request, 'touch_home'))
    elif asset.touch_home and not is_interactive(asset.metadata):
        set_touch_home(asset, False)
    ViewerPublisher.get_instance().send_to_viewer('reload')
    return _asset_table_response(
        request, toast=('success', _('Changes saved'))
    )


@authorized
@require_http_methods(['POST'])
def assets_toggle(request: HttpRequest, asset_id: str) -> HttpResponse:
    from anthias_server.app.models import Asset

    toast: tuple[str, str] | None = None
    asset = Asset.objects.filter(asset_id=asset_id).first()
    if asset is not None:
        asset.is_enabled = not asset.is_enabled
        asset.save()
        ViewerPublisher.get_instance().send_to_viewer('reload')
        toast = (
            'success',
            _('Asset enabled') if asset.is_enabled else _('Asset disabled'),
        )
    return _asset_table_response(request, toast=toast)


@authorized
@require_http_methods(['POST'])
def assets_delete(request: HttpRequest, asset_id: str) -> HttpResponse:
    from anthias_server.app.helpers import delete_asset_with_file
    from anthias_server.app.models import Asset

    asset = Asset.objects.filter(asset_id=asset_id).first()
    if asset is not None:
        delete_asset_with_file(asset)
    return _asset_table_response(
        request, toast=('success', _('Asset deleted'))
    )


@authorized
@require_http_methods(['POST'])
def assets_order(request: HttpRequest) -> HttpResponse:
    """Mirrors api.helpers.save_active_assets_ordering — same comma-csv
    body that React's @dnd-kit handler POSTs."""
    from anthias_server.api.helpers import save_active_assets_ordering

    ids = [i for i in request.POST.get('ids', '').split(',') if i]
    save_active_assets_ordering(ids)
    ViewerPublisher.get_instance().send_to_viewer('reload')
    return _asset_table_response(request)


def _bulk_ids(request: HttpRequest) -> list[str]:
    """Pull the comma-separated asset_id list the bulk-action bar POSTs.

    Same wire shape as ``assets_order`` ('ids' = "a,b,c"). Each segment
    is stripped and empty ones dropped, so a trailing comma, an empty
    field, or a hand-built ``"a, b"`` (with spaces) still resolves to
    clean ids rather than silently failing to match a row.
    """
    parts = (i.strip() for i in request.POST.get('ids', '').split(','))
    return [i for i in parts if i]


@authorized
@require_http_methods(['POST'])
def assets_bulk_action(request: HttpRequest) -> HttpResponse:
    """Enable / disable / delete a set of assets in one request.

    Backs the home-page bulk-action bar. ``action`` is one of
    enable/disable/delete and ``ids`` is the comma-separated selection.
    A single table partial + viewer reload covers the whole batch
    rather than one round-trip per row, which is the painful workaround
    this feature replaces (#3046).
    """
    from anthias_server.app.models import Asset

    action = request.POST.get('action', '')
    ids = _bulk_ids(request)
    # Toast on the degenerate cases instead of a silent no-toast 2xx —
    # the client's success gate treats the latter as success and would
    # clear the selection (e.g. an empty POST racing a table swap, or a
    # stale/typoed action value).
    if action not in ('enable', 'disable', 'delete'):
        return _asset_table_response(
            request,
            toast=('error', _('Unknown bulk action')),
        )
    if not ids:
        return _asset_table_response(
            request,
            toast=('info', _('No assets selected')),
        )

    if action == 'delete':
        from anthias_server.app.helpers import delete_asset_with_file

        assets = list(Asset.objects.filter(asset_id__in=ids))
        if not assets:
            return _asset_table_response(
                request,
                toast=('info', _('No matching assets to delete')),
            )
        for asset in assets:
            # Suppress the per-row viewer reload — a large batch would
            # otherwise spam the pub/sub channel with one 'reload' per
            # asset — and send a single reload after the batch instead.
            delete_asset_with_file(asset, nudge_viewer=False)
        ViewerPublisher.get_instance().send_to_viewer('reload')
        count = len(assets)
        return _asset_table_response(
            request,
            toast=(
                'success',
                ngettext(
                    '%(count)d asset deleted',
                    '%(count)d assets deleted',
                    count,
                )
                % {'count': count},
            ),
        )

    # Enable/disable have no model signals, so collapse to a single
    # queryset UPDATE (one DB write regardless of selection size) plus
    # one viewer reload. Count is taken from a separate matched-rows
    # count(), NOT update()'s return value: some backends (and SQLite in
    # some builds) report rows *changed*, so bulk-enabling already-
    # enabled assets could return 0 even though the selection was valid.
    # We want the count of rows the selection actually addressed.
    enabled = action == 'enable'
    qs = Asset.objects.filter(asset_id__in=ids)
    count = qs.count()
    if not count:
        # A genuinely empty match (stale ids) — toast so the client's
        # success gate keeps the selection and the operator sees why.
        return _asset_table_response(
            request,
            toast=('info', _('No matching assets selected')),
        )
    qs.update(is_enabled=enabled)
    ViewerPublisher.get_instance().send_to_viewer('reload')
    if enabled:
        message = ngettext(
            '%(count)d asset enabled', '%(count)d assets enabled', count
        )
    else:
        message = ngettext(
            '%(count)d asset disabled', '%(count)d assets disabled', count
        )
    return _asset_table_response(
        request,
        toast=('success', message % {'count': count}),
    )


@authorized
@require_http_methods(['POST'])
def assets_bulk_update(request: HttpRequest) -> HttpResponse:
    """Apply common schedule fields to a set of assets at once.

    Mirrors the per-asset ``assets_update`` parsing for dates,
    duration, time-of-day, weekday filters, and the No cache /
    Skip asset check flags (#3137), but each group is opt-in via an
    ``apply_*`` flag so an operator only overwrites the fields they
    ticked — an unticked group is left untouched on every selected
    asset. Everything is parsed before any row is mutated so a bad
    date/time toasts without leaving a half-applied batch (#3046).
    """
    import json as _json

    from anthias_server.app.models import Asset

    ids = _bulk_ids(request)
    if not ids:
        # Empty selection (e.g. a submit racing a table swap). Toast so
        # the client's success gate keeps the modal open rather than
        # treating the silent 2xx as success — mirrors assets_bulk_action.
        return _asset_table_response(
            request,
            toast=('info', _('No assets selected')),
        )
    base_qs = Asset.objects.filter(asset_id__in=ids)
    matched = base_qs.count()
    if not matched:
        # Non-empty ids that match nothing (e.g. a stale selection after
        # another operator deleted the rows). Toast so the client's
        # success gate keeps the selection / leaves the modal open
        # rather than treating a silent no-toast 2xx as success — same
        # contract as the enable/disable path.
        return _asset_table_response(
            request,
            toast=('info', _('No matching assets selected')),
        )

    apply_dates = request.POST.get('apply_dates') == 'true'
    apply_duration = request.POST.get('apply_duration') == 'true'
    apply_time = request.POST.get('apply_time') == 'true'
    apply_days = request.POST.get('apply_days') == 'true'
    apply_nocache = request.POST.get('apply_nocache') == 'true'
    apply_skip = request.POST.get('apply_skip_asset_check') == 'true'

    if not (
        apply_dates
        or apply_duration
        or apply_time
        or apply_days
        or apply_nocache
        or apply_skip
    ):
        return _asset_table_response(
            request,
            toast=('info', _('Nothing to change — pick a field to edit')),
        )

    # --- Parse everything up-front; toast on the first bad value ---
    new_start: datetime | None = None
    new_end: datetime | None = None
    if apply_dates:
        start = request.POST.get('start_date')
        end = request.POST.get('end_date')
        try:
            if start:
                new_start = _parse_local_datetime(start)
            if end:
                new_end = _parse_local_datetime(end)
        except ValueError:
            return _asset_table_response(
                request,
                toast=(
                    'error',
                    _('Could not read the start/end date — nothing changed'),
                ),
            )

    new_duration: int | None = None
    if apply_duration:
        # A blank field must NOT silently clobber every selected asset's
        # duration to 0 (the per-asset edit form preserves the existing
        # value on blank; bulk has no single "existing" to fall back to,
        # so require a value instead). Toast and change nothing.
        raw_duration = (request.POST.get('duration') or '').strip()
        if not raw_duration:
            return _asset_table_response(
                request,
                toast=('error', _('Enter a duration — nothing changed')),
            )
        try:
            new_duration = int(raw_duration)
        except (TypeError, ValueError):
            return _asset_table_response(
                request,
                toast=(
                    'error',
                    _('Duration must be a number — nothing changed'),
                ),
            )
        if new_duration < 0:
            return _asset_table_response(
                request,
                toast=(
                    'error',
                    _('Duration must be zero or more — nothing changed'),
                ),
            )

    new_time_from: time | None = None
    new_time_to: time | None = None
    clear_time = False
    if apply_time:
        play_from = (request.POST.get('play_time_from') or '').strip()
        play_to = (request.POST.get('play_time_to') or '').strip()
        if play_from and play_to:
            try:
                new_time_from = _parse_local_time(play_from)
                new_time_to = _parse_local_time(play_to)
            except ValueError:
                return _asset_table_response(
                    request,
                    toast=(
                        'error',
                        _(
                            'Could not read the play from/until times '
                            '— nothing changed'
                        ),
                    ),
                )
        elif play_from or play_to:
            return _asset_table_response(
                request,
                toast=(
                    'error',
                    _(
                        'Set both play from and until times, or clear both '
                        '— nothing changed'
                    ),
                ),
            )
        else:
            # Both empty with the toggle on means "remove the window".
            clear_time = True

    new_play_days: str | None = None
    if apply_days:
        parsed_days: list[int] = []
        for d in request.POST.getlist('play_days'):
            try:
                n = int(d)
            except (TypeError, ValueError):
                continue
            if 1 <= n <= 7:
                parsed_days.append(n)
        new_play_days = _json.dumps(
            sorted(set(parsed_days)) or [1, 2, 3, 4, 5, 6, 7]
        )

    # The new values are uniform across the whole selection, so apply
    # them with plain queryset update()s — one UPDATE per affected
    # column-group — instead of loading every row and building the big
    # CASE statement bulk_update() would (Copilot review of #3048).
    # Duration goes through a separate update that excludes videos, so a
    # video row's probe-owned duration is never touched.
    shared: dict[str, object] = {}
    if apply_dates:
        if new_start is not None:
            shared['start_date'] = new_start
        if new_end is not None:
            shared['end_date'] = new_end
    if apply_time:
        shared['play_time_from'] = None if clear_time else new_time_from
        shared['play_time_to'] = None if clear_time else new_time_to
    if apply_days and new_play_days is not None:
        shared['play_days'] = new_play_days
    # Boolean flags: when a group is applied, its On/Off segmented radio
    # POSTs the target state ('true'/'false'), so a group can clear the
    # flag as well as set it. When the group isn't applied the field is
    # absent (radios disabled) and the stored value is left untouched.
    if apply_nocache:
        shared['nocache'] = request.POST.get('nocache') == 'true'
    if apply_skip:
        shared['skip_asset_check'] = (
            request.POST.get('skip_asset_check') == 'true'
        )

    if not shared and not apply_duration:
        # e.g. apply_dates ticked but both date fields left blank.
        return _asset_table_response(
            request,
            toast=('info', _('Nothing to change — pick a field to edit')),
        )

    # Count the rows actually affected from matched-rows count()s rather
    # than update()'s return value (which reports rows *changed* on some
    # backends — re-applying an identical value would otherwise read as
    # zero). Shared fields touch every matched row; duration touches
    # only the non-video subset.
    if shared:
        base_qs.update(**shared)
    nonvideo_count = 0
    if apply_duration:
        # A PDF's duration is spread over its pages, so one shared
        # value would squeeze a long document; it is edited one row at
        # a time instead. Until converted it has no document metadata,
        # only its .pdf source.
        nonvideo_qs = (
            base_qs.exclude(mimetype='video')
            .exclude(metadata__has_key='document')
            .exclude(mimetype='image', uri__iendswith='.pdf')
        )
        nonvideo_count = nonvideo_qs.count()
        if nonvideo_count:
            nonvideo_qs.update(duration=new_duration)

    count = matched if shared else nonvideo_count
    if not count:
        # Duration-only edit on an all-video selection — nothing the
        # duration rule allows us to change.
        return _asset_table_response(
            request,
            toast=(
                'info',
                _(
                    'Duration applies to images and web pages only '
                    '— nothing changed'
                ),
            ),
        )
    ViewerPublisher.get_instance().send_to_viewer('reload')
    return _asset_table_response(
        request,
        toast=(
            'success',
            ngettext(
                '%(count)d asset updated', '%(count)d assets updated', count
            )
            % {'count': count},
        ),
    )


def _safe_redirect_uri(uri: str) -> str | None:
    """Defang asset.uri before handing it to redirect().

    Threat model: the asset row is operator-controlled (authenticated
    session, gated by @authorized on the calling endpoint). The risk
    we mitigate is a hostile-but-authenticated operator stashing a
    `javascript:` / `data:` URI on an asset and tricking a colleague
    into a "download"-link click that runs script in their session
    against the management UI's origin — i.e. a stored XSS via the
    redirect sink.

    Defenses:
      1. Allowlist schemes to plain http / https only. javascript:,
         data:, vbscript:, file:, about: etc. are all rejected.
      2. Require a netloc. `http:///foo` and friends parse with an
         empty host; redirect() would resolve them as same-origin
         relative paths.

    Operators legitimately store http:// URIs for LAN-only signage
    (intranet pages, RTSP/RTMP gateways) where TLS isn't terminated,
    so we accept http alongside https.
    """
    if not uri:
        return None
    parsed = urlparse(uri.strip())
    # `scheme` and `netloc` are both mandatory — empty either means
    # the input wasn't a fully qualified URL we can safely send the
    # browser to.
    if parsed.scheme.lower() not in ('http', 'https'):  # NOSONAR(S5332)
        return None
    if not parsed.netloc:
        return None
    # Reconstruct from the parsed components instead of returning the
    # raw input string. Static analysers (CodeQL py/url-redirection)
    # treat urlparse + urlunparse as a sanitization step because the
    # output URL is built from validated parts, not concatenated user
    # input — even though the resulting string is byte-equivalent.
    return urlunparse(parsed)


def _safe_local_asset_path(uri: str) -> str | None:
    """Resolve uri to a real path under settings['assetdir'].

    Mirrors the realpath + startswith guard that views_files.anthias_assets
    uses for the public asset URL prefix. CodeQL flags the raw
    open(asset.uri) calls as path-traversal sinks even though the
    upload view writes filenames as uuid4().hex; defending here means
    a hand-crafted DB row can't escape the assets directory.
    """
    if not uri:
        return None
    base = path.realpath(settings['assetdir'])
    # Rebuild the candidate from a trusted base + the basename of the
    # stored URI. The basename strips any '..' or absolute prefix the
    # operator could have written into the DB, leaving a single
    # filename component that can only refer to a file under base.
    # CodeQL's py/path-injection sees this `basename → join → realpath
    # → startswith` pattern as a recognised sanitisation step.
    filename = path.basename(uri)
    if not filename or filename in ('.', '..'):
        return None
    candidate = path.realpath(path.join(base, filename))
    if not candidate.startswith(base + path.sep):
        return None
    if not path.isfile(candidate):
        return None
    return candidate


@authorized
@require_http_methods(['GET'])
def assets_download(request: HttpRequest, asset_id: str) -> HttpResponseBase:
    """Stream the asset's content back the way React's download button
    did: redirect to the URL for url-mimetypes, FileResponse for files."""
    from anthias_server.app.models import Asset

    asset = Asset.objects.filter(asset_id=asset_id).first()
    if asset is None or not asset.uri:
        return redirect(reverse('anthias_app:home'))
    # Any asset whose content lives at a remote http(s) URL — a webpage,
    # a stream, or a remote-hosted image/video — has no local file to
    # stream, so we redirect the browser to the source. Only locally
    # uploaded assets (uri is a filesystem path) are served from disk.
    # Keying off the URI scheme rather than the mimetype is what fixes
    # the blank preview/download for remote image/video assets (forum
    # "web content doesn't display"): those are stored mimetype
    # image/video but their uri is an http(s) URL, so the old
    # mimetype-only branch fell through to the local-path lookup, found
    # nothing, and bounced to the home page.
    safe = _safe_redirect_uri(asset.uri)
    if safe is not None:
        # `safe` is whitelisted to http(s):// schemes by _safe_redirect_uri,
        # and the endpoint is gated by @authorized (only operators with a
        # session reach this). The redirect target is the operator's own
        # asset URI — that's the feature, not a sink.
        return redirect(safe)  # lgtm [py/url-redirection]
    safe_path = _safe_local_asset_path(asset.uri)
    if safe_path is None:
        return redirect(reverse('anthias_app:home'))
    # _safe_local_asset_path realpaths the URI and verifies it lives
    # under settings['assetdir'] before returning, so the open() call
    # cannot escape the assets directory.
    return FileResponse(
        open(safe_path, 'rb'), as_attachment=True
    )  # lgtm [py/path-injection]


@authorized
@require_http_methods(['GET'])
def assets_preview(request: HttpRequest, asset_id: str) -> HttpResponseBase:
    """Serve an uploaded asset inline so the preview modal can embed it
    in <img>/<video>. URL-typed assets (webpage/streaming) redirect to
    the source URI; the modal renders those in an <iframe>."""
    from anthias_server.app.models import Asset

    asset = Asset.objects.filter(asset_id=asset_id).first()
    if asset is None or not asset.uri:
        return redirect(reverse('anthias_app:home'))
    # Remote http(s) assets (webpage, streaming, or a remote-hosted
    # image/video) redirect to the source; the modal renders those in an
    # <img>/<video>/<iframe>. Keying off the URI scheme rather than the
    # mimetype is what makes remote image/video previews work — see
    # assets_download for the full rationale.
    safe = _safe_redirect_uri(asset.uri)
    if safe is not None:
        # `safe` is whitelisted to http(s):// schemes by _safe_redirect_uri,
        # and the endpoint is gated by @authorized (only operators with a
        # session reach this). The redirect target is the operator's own
        # asset URI — that's the feature, not a sink.
        return redirect(safe)  # lgtm [py/url-redirection]
    safe_path = _safe_local_asset_path(asset.uri)
    if safe_path is None:
        return redirect(reverse('anthias_app:home'))
    return FileResponse(
        open(safe_path, 'rb'), as_attachment=False
    )  # lgtm [py/path-injection]


@authorized
@require_http_methods(['POST'])
def assets_control(request: HttpRequest, command: str) -> HttpResponse:
    """Previous / Next playback. Dispatches the same Redis pub/sub
    command the API mixin sends."""
    if command in ('previous', 'next'):
        ViewerPublisher.get_instance().send_to_viewer(command)
    return redirect(reverse('anthias_app:home'))


def _asset_table_response(
    request: HttpRequest,
    *,
    toast: tuple[str, str] | None = None,
    offer_review_cta: bool = False,
) -> HttpResponse:
    """Shared response helper for all write endpoints.

    HTMX requests (hx-post) get the swapped partial; plain form
    submits fall back to a redirect so the page reloads end-to-end.

    Pass `toast=("success", "Asset deleted")` to fire a client toast
    via the HX-Trigger header (HTMX requests) or a Django flash
    message (full-page reload).

    Pass `offer_review_cta=True` from the asset-*add* endpoints so the
    "Star on GitHub / Review on G2" nudge can surface at that positive
    moment — but only once the operator has enough real content on the
    device to have gotten value (see `_maybe_offer_review_cta`)."""
    # Fan out a refresh nudge over the WebSocket so other browsers
    # currently looking at the home page repaint without waiting for
    # their next 5s poll. Skipped on read endpoints (those don't call
    # this helper at all). Failures are swallowed inside notify_asset_update.
    from anthias_server.app.consumers import notify_asset_update

    notify_asset_update()

    if request.headers.get('HX-Request'):
        from django.shortcuts import render as _render

        response = _render(request, '_asset_table.html', page_context.assets())
        if toast is not None:
            _set_toast_header(response, toast[0], toast[1])
        if offer_review_cta:
            _maybe_offer_review_cta(response)
        return response

    if toast is not None:
        _msg_fn = {
            'success': messages.success,
            'error': messages.error,
            'info': messages.info,
        }.get(toast[0], messages.info)
        _msg_fn(request, toast[1])
    return redirect(reverse('anthias_app:home'))


def _merge_hx_trigger(response: HttpResponse, key: str, value: Any) -> None:
    """Merge ``{key: value}`` into the response's ``HX-Trigger`` header,
    preserving any keys already present so stacked callers don't clobber
    each other. The header is a JSON-encoded object; this decodes it,
    sets ``key``, and re-encodes.

    htmx dispatches one client event per top-level key on the swapped
    element (the toast store and the review-CTA nudge both listen this
    way), so each feature just claims its own key."""
    import json as _json

    payload: dict[str, Any] = {}
    existing = response.headers.get('HX-Trigger')
    if existing:
        try:
            parsed = _json.loads(existing)
            if isinstance(parsed, dict):
                payload = parsed
        except _json.JSONDecodeError:
            # Existing value was a bare event name, not JSON — drop it;
            # our structured payload supersedes for our use case.
            pass
    payload[key] = value
    # ensure_ascii (the default) keeps translated text such as
    # Esperanto's ĉ/ŝ as \u escapes: header values must stay ASCII.
    # default=str turns any lazy translation into its text.
    response['HX-Trigger'] = _json.dumps(payload, default=str)


def _set_toast_header(response: HttpResponse, kind: str, message: str) -> None:
    """Attach an HX-Trigger header so the global Alpine store
    (registered in vendor.ts) renders a toast for this response."""
    _merge_hx_trigger(
        response, 'toast', {'kind': kind, 'message': str(message)}
    )


# How many real (operator-added, enabled) assets a device must carry
# before the star/review nudge is allowed to appear. Below this the
# operator hasn't invested enough content to have felt the product's
# value, so asking would be premature. "default_*" seed assets don't
# count — they're not the operator's own work.
REVIEW_CTA_MIN_ASSETS = 3

# "Maybe later" hides the nudge for this many days before it may
# resurface on a future asset-add.
REVIEW_CTA_SNOOZE_DAYS = 90


def _review_cta_suppressed() -> bool:
    """True when the nudge must stay hidden: the operator has already
    acted on it (permanent), or "Maybe later" hasn't elapsed yet."""
    from datetime import datetime

    # Re-read from disk: a "dismiss"/"snooze" POST may have been served
    # by a different uvicorn worker than the one handling this add.
    settings.load()

    if settings['review_cta_dismissed']:
        return True

    snooze = settings['review_cta_snooze_until'] or ''
    if snooze:
        try:
            until = datetime.fromisoformat(snooze)
        except ValueError:
            # Corrupt hand-edited value — treat as no snooze rather
            # than suppressing forever.
            return False
        if until.tzinfo is None:
            # We always write an aware ISO timestamp; a naive value can
            # only come from a hand edit. Anchor it to the current zone
            # so the comparison below doesn't raise on aware-vs-naive.
            until = timezone.make_aware(until)
        if timezone.now() < until:
            return True

    return False


def _maybe_offer_review_cta(response: HttpResponse) -> None:
    """Attach the ``review-cta`` HX-Trigger when the operator has just
    added an asset and the device has crossed into "engaged" territory.

    Fires on every qualifying add (not just the crossing one) so an
    operator who ignored it without dismissing gets another gentle
    chance next time; "dismiss"/"snooze" are what actually stop it."""
    from anthias_server.app.models import Asset

    if _review_cta_suppressed():
        return

    # Only the threshold matters, so cap the scan at REVIEW_CTA_MIN_ASSETS
    # rows rather than counting the whole (possibly large) asset table.
    real_enabled = (
        Asset.objects.filter(is_enabled=True)
        .exclude(asset_id__startswith='default_')[:REVIEW_CTA_MIN_ASSETS]
        .count()
    )
    if real_enabled < REVIEW_CTA_MIN_ASSETS:
        return

    _merge_hx_trigger(response, 'review-cta', True)


@authorized
@require_http_methods(['POST'])
def review_cta_dismiss(request: HttpRequest) -> HttpResponse:
    """Operator acted on a star/review CTA (starred or reviewed) —
    silence the nudge permanently."""
    settings.load()
    settings['review_cta_dismissed'] = True
    settings.save()
    return HttpResponse(status=204)


@authorized
@require_http_methods(['POST'])
def review_cta_snooze(request: HttpRequest) -> HttpResponse:
    """Snooze the nudge for REVIEW_CTA_SNOOZE_DAYS (the "Maybe later"
    and close actions), after which it may resurface on a future
    asset-add."""
    from datetime import timedelta

    settings.load()
    settings['review_cta_snooze_until'] = (
        timezone.now() + timedelta(days=REVIEW_CTA_SNOOZE_DAYS)
    ).isoformat()
    settings.save()
    return HttpResponse(status=204)


def _apply_display_power_schedule_settings(request: HttpRequest) -> None:
    """Persist the scheduled display-power fields from the settings form.

    Times are normalised through ``parse_hhmm`` so a malformed value is
    rejected here and the stored setting keeps its previous value —
    the Celery beat must never read a time it cannot parse.
    """
    from anthias_server.lib import display_power

    settings['display_power_schedule_enabled'] = _checkbox(
        request, 'display_power_schedule_enabled'
    )

    for field in ('display_power_on_time', 'display_power_off_time'):
        raw = (request.POST.get(field) or '').strip()
        parsed = display_power.parse_hhmm(raw)
        if parsed is not None:
            settings[field] = parsed.strftime('%H:%M')
        elif raw:
            # Keep the previous value, but say so. Silently discarding
            # the edit while still reporting "successfully saved" would
            # show the operator the old time with no sign it was
            # rejected.
            messages.error(
                request,
                _('Ignored invalid display schedule time: %(time)s')
                % {'time': raw},
            )

    # An empty selection means "every day" rather than "no days", which
    # would leave an enabled schedule silently inert.
    days = [d for d in request.POST.getlist('display_power_days') if d.strip()]
    parsed_days = display_power.parse_days(','.join(days))
    settings['display_power_days'] = ','.join(
        str(d) for d in sorted(parsed_days)
    )


def _api_tokens_context(
    new_token: str | None = None,
    token_error: str | None = None,
) -> dict[str, Any]:
    return {
        'api_tokens': list(api_tokens.active_tokens()),
        'api_tokens_enabled': api_tokens.tokens_enabled(),
        'new_api_token': new_token,
        'api_token_error': token_error,
        'api_token_name_max': api_tokens.MAX_NAME_LEN,
    }


def _settings_page(
    request: HttpRequest, extra: dict[str, Any] | None = None
) -> HttpResponse:
    from anthias_server.lib.integrations.registry import list_provider_meta

    context = page_context.device_settings()
    context['active_nav'] = 'settings'
    # Data-driven so a newly registered provider appears in Settings with
    # no template edit.
    context['import_providers'] = list_provider_meta()
    context['web_tls'] = _web_tls_context()
    context.update(_api_tokens_context())
    context.update(_management_context())
    context.update(display_control.context())
    if extra:
        context.update(extra)
    return template(request, 'settings.html', context)


def _web_tls_context() -> dict[str, Any]:
    from anthias_server.lib import node_identity, web_certificate

    state = web_certificate.load_state()
    context: dict[str, Any] = {
        'mode': state.mode,
        'domain': state.domain,
        'certificate': None,
        'node_fingerprint': '',
    }
    try:
        identity = node_identity.ensure_node_identity()
        node_cert = node_identity.certificate()
    except (OSError, ValueError):
        logger.warning('Cannot read the node certificate', exc_info=True)
        return context
    context['node_fingerprint'] = ':'.join(
        identity.fingerprint[i : i + 2].upper()
        for i in range(0, len(identity.fingerprint), 2)
    )
    if state.mode == web_certificate.MODE_CUSTOM:
        context['certificate'] = web_certificate.current_custom_info()
    elif state.mode == web_certificate.MODE_DEFAULT:
        context['certificate'] = web_certificate.describe(node_cert)
    return context


_FILE_TOO_LARGE = {
    'certificate': gettext_lazy('The certificate file is too large.'),
    'private_key': gettext_lazy('The private key file is too large.'),
    'chain': gettext_lazy('The chain file is too large.'),
}


def _read_upload(request: HttpRequest, field: str) -> bytes | None:
    from anthias_server.lib import web_certificate

    upload = request.FILES.get(field)
    if upload is None or not upload.name:
        return None
    if upload.size is not None and upload.size > (
        web_certificate.MAX_PEM_BYTES
    ):
        raise web_certificate.CertificateError(_FILE_TOO_LARGE[field])
    return bytes(upload.read())


@authorized
@require_http_methods(['POST'])
def settings_certificate_upload(request: HttpRequest) -> HttpResponse:
    from anthias_server.lib import caddy, web_certificate

    try:
        cert_pem = _read_upload(request, 'certificate')
        key_pem = _read_upload(request, 'private_key')
        chain_pem = _read_upload(request, 'chain')
        if not cert_pem or not key_pem:
            raise web_certificate.CertificateError(
                _('Choose both a certificate and its private key.')
            )
        validated = web_certificate.validate(cert_pem, key_pem, chain_pem)
        caddy.apply_change(lambda: web_certificate.install_custom(validated))
    except web_certificate.CertificateError as exc:
        logger.warning('Web certificate upload rejected: %s', exc)
        messages.error(request, str(exc))
    except caddy.CaddyConfigError as exc:
        logger.warning('Caddy rejected the uploaded certificate: %s', exc)
        messages.error(
            request,
            _(
                'The web server rejected this certificate; '
                'nothing was changed.'
            ),
        )
    except caddy.CaddyError as exc:
        logger.warning('Cannot apply the uploaded certificate: %s', exc)
        messages.error(
            request,
            _(
                'The web server is not reachable right now; '
                'nothing was changed.'
            ),
        )
    else:
        info = validated.info
        messages.success(
            request,
            _(
                'Certificate for %(name)s installed. It expires on '
                '%(date)s. Reload the page to see it.'
            )
            % {
                'name': ', '.join(info.sans) or info.subject,
                'date': f'{info.not_after:%Y-%m-%d}',
            },
        )
    return redirect(reverse('anthias_app:settings'))


@authorized
@require_http_methods(['POST'])
def settings_certificate_revert(request: HttpRequest) -> HttpResponse:
    from anthias_server.lib import caddy, web_certificate

    try:
        caddy.apply_change(web_certificate.revert_to_default)
    except caddy.CaddyError as exc:
        logger.warning('Cannot revert the web certificate: %s', exc)
        messages.error(
            request,
            _(
                'Could not switch back to the default certificate; '
                'nothing was changed.'
            ),
        )
    else:
        messages.success(
            request, _("Switched back to the screen's own certificate.")
        )
    return redirect(reverse('anthias_app:settings'))


@authorized
@require_http_methods(['GET'])
def settings_view(request: HttpRequest) -> HttpResponse:
    return _settings_page(request)


def _api_tokens_response(
    request: HttpRequest,
    *,
    new_token: str | None = None,
    token_error: str | None = None,
) -> HttpResponse:
    """Render the API-tokens section after a create or revoke.

    htmx swaps just the section; a plain form post gets the whole
    settings page. Either way the response is rendered rather than
    redirected, because a freshly created token's plaintext exists
    only in this response and must never be parked in the session.
    """
    extra = _api_tokens_context(new_token, token_error)
    if request.headers.get('HX-Request'):
        response = template(request, '_api_tokens.html', extra)
    else:
        response = _settings_page(request, extra)
    if new_token:
        response['Cache-Control'] = 'no-store'
    return response


@authorized
@require_http_methods(['POST'])
def settings_api_tokens_create(request: HttpRequest) -> HttpResponse:
    try:
        token, plaintext = api_tokens.create_token(
            request.user,
            request.POST.get('name', ''),
        )
    except api_tokens.ApiTokenError as exc:
        logger.warning('API token not created: %s', exc)
        return _api_tokens_response(request, token_error=str(exc))
    logger.info('API token %r (%s…) created', token.name, token.prefix)
    return _api_tokens_response(request, new_token=plaintext)


@authorized
@require_http_methods(['POST'])
def settings_api_tokens_revoke(
    request: HttpRequest, token_id: int
) -> HttpResponse:
    # A controller's token is revoked by leaving management, so the
    # :8443 site closes along with it rather than staying open for a
    # controller that can no longer authenticate.
    if management.unpair_token(token_id):
        logger.info('API token %d revoked; left management', token_id)
        return _api_tokens_response(request)
    if not api_tokens.revoke_token(token_id):
        return _api_tokens_response(
            request, token_error=_('That token was already revoked.')
        )
    logger.info('API token %d revoked', token_id)
    return _api_tokens_response(request)


def _management_context(
    error: str | None = None,
    form: dict[str, str] | None = None,
) -> dict[str, Any]:
    controller_mode = bool(settings['controller_mode'])
    screens = pending = 0
    if controller_mode:
        from django.utils import timezone

        from anthias_server.controller.models import JoinRequest, Node

        screens = Node.objects.count()
        pending = JoinRequest.objects.filter(
            expires_at__gte=timezone.now()
        ).count()
    return {
        'management_controller_mode': controller_mode,
        'management_screen_count': screens,
        'management_request_count': pending,
        'management_auth_enabled': management.auth_enabled(),
        'management_controller': management.current_controller(),
        'management_pending': management.pending_controller(),
        'management_check_code': _safe_check_code(),
        'management_error': error,
        'management_form': form or {},
        'management_port': management.M2M_PORT,
    }


def _safe_check_code() -> str:
    try:
        return management.check_code()
    except management.ManagementError:
        return ''


@authorized
@require_http_methods(['GET'])
def settings_management_section(request: HttpRequest) -> HttpResponse:
    """The management section alone; polled while a join is pending."""
    response = template(request, '_management.html', _management_context())
    response['Cache-Control'] = 'no-store'
    return response


def _management_response(
    request: HttpRequest,
    error: str | None = None,
    form: dict[str, str] | None = None,
) -> HttpResponse:
    extra = _management_context(error, form)
    if request.headers.get('HX-Request'):
        response = template(request, '_management.html', extra)
    else:
        response = _settings_page(request, extra)
    response['Cache-Control'] = 'no-store'
    return response


@authorized
@require_http_methods(['POST'])
def settings_management_join(request: HttpRequest) -> HttpResponse:
    snippet = request.POST.get('join_info', '')
    screen_host = request.POST.get('screen_host', '')
    try:
        controller = management.join(snippet, screen_host)
    except management.ManagementError as exc:
        logger.warning('Join refused: %s', exc)
        return _management_response(
            request,
            error=str(exc),
            form={'join_info': snippet, 'screen_host': screen_host},
        )
    logger.info('Asked to join controller %r', controller.name)
    return _management_response(request)


@authorized
@require_http_methods(['POST'])
def settings_management_controller(request: HttpRequest) -> HttpResponse:
    """Turn controller mode on (then go to Screens) or off."""
    settings.load()
    if request.POST.get('enable') != '1':
        if settings['controller_mode']:
            settings['controller_mode'] = False
            settings.save()
            management.sync_state()
            logger.info('Controller mode turned off')
        return _management_response(request)
    error = None
    if not settings['auth_backend']:
        error = _(
            'Turn on authentication first: a controller holds access '
            'to every screen it manages.'
        )
    elif management.is_managed() or management.pending_controller():
        error = _(
            'This screen is managed by (or waiting to join) a '
            'controller, so it cannot be one. Leave management first.'
        )
    if error:
        return _management_response(request, error=error)
    settings['controller_mode'] = True
    settings.save()
    management.sync_state()
    logger.info('Controller mode turned on')
    messages.success(
        request,
        _('This screen is now a controller. Add screens from here.'),
    )
    target = reverse('controller:screens')
    if request.headers.get('HX-Request'):
        response = HttpResponse(status=204)
        response['HX-Redirect'] = target
        return response
    return redirect(target)


@authorized
@require_http_methods(['POST'])
def settings_management_leave(request: HttpRequest) -> HttpResponse:
    management.leave_management()
    return _management_response(request)


def _login_context(next_url: str) -> dict[str, Any]:
    """Sign-in page context; on a managed screen, who manages it."""
    context: dict[str, Any] = {'next': next_url}
    try:
        if management.ui_locked():
            controller = management.current_controller()
            if controller is not None:
                context['managed_by'] = controller.name
                context['controller_web_url'] = management.controller_web_url(
                    controller
                )
    except Exception:
        logger.exception('Could not read the management state')
    return context


@authorized
@require_http_methods(['GET'])
def managed(request: HttpRequest) -> HttpResponse:
    """What the web interface of a managed screen shows instead."""
    controller = management.current_controller()
    if controller is None or not management.ui_locked():
        return redirect(reverse('anthias_app:home'))
    return render(
        request,
        'managed.html',
        {
            'controller': controller,
            'controller_web_url': management.controller_web_url(controller),
            'player_name': settings['player_name'],
        },
    )


@authorized
@require_http_methods(['POST'])
def managed_leave(request: HttpRequest) -> HttpResponse:
    """Take a managed screen back, e.g. when its controller is gone."""
    if management.leave_management():
        logger.info('Left management from the managed page')
        messages.success(
            request,
            _('This screen left management. Its web interface is back.'),
        )
    return redirect(reverse('anthias_app:home'))


@authorized
@require_http_methods(['POST'])
def settings_save(request: HttpRequest) -> HttpResponse:
    """Mirror of api.views.v2.DeviceSettingsViewV2.patch.

    Touches the same settings primitives the API view does so the JSON
    and HTML write paths stay aligned without re-routing through HTTP.
    """
    settings.load()
    auth_backend = request.POST.get('auth_backend', '')
    current_password = request.POST.get('current_password', '')

    # Reject a bad timezone up front (mirrors the v2 serializer's
    # validate_timezone). Blank defers to the resolved default (TZ env
    # -> /etc/timezone -> UTC). Handled here rather
    # than inside the try so it stays operator-input (warning-level, no
    # Sentry event) and can't half-write a value that would crash-loop
    # the settings module on the next read.
    tz_value = (request.POST.get('timezone') or '').strip()
    if tz_value and not is_valid_time_zone(tz_value):
        logger.warning('Settings save rejected: unknown timezone %r', tz_value)
        messages.error(
            request,
            _('Unknown or unavailable timezone: %(timezone)s.')
            % {'timezone': tz_value},
        )
        return redirect(reverse('anthias_app:settings'))

    try:
        prev_auth_backend = settings['auth_backend']
        auth_change = apply_auth_settings(
            request,
            new_auth_backend=auth_backend,
            current_pwd=current_password,
            new_username=request.POST.get('user', ''),
            new_pwd=request.POST.get('password', ''),
            new_pwd_confirm=request.POST.get('password_2', ''),
            prev_auth_backend=prev_auth_backend,
        )
        settings['auth_backend'] = auth_backend

        settings['player_name'] = request.POST.get('player_name', '')
        # Clamped for the same reason as the per-asset duration: these
        # defaults get copied onto new asset rows and would reach the
        # viewer's Event.wait (Sentry ANTHIAS-3E).
        settings['default_duration'] = clamp_duration(
            request.POST.get('default_duration') or 0
        )
        settings['default_streaming_duration'] = clamp_duration(
            request.POST.get('default_streaming_duration') or 0
        )
        settings['audio_output'] = request.POST.get('audio_output', 'hdmi')
        settings['date_format'] = request.POST.get('date_format', 'mm/dd/yyyy')
        settings['timezone'] = tz_value

        new_default_assets = _checkbox(request, 'default_assets')
        if new_default_assets and not settings['default_assets']:
            add_default_assets()
        elif not new_default_assets and settings['default_assets']:
            remove_default_assets()
        settings['default_assets'] = new_default_assets

        settings['show_splash'] = _checkbox(request, 'show_splash')
        settings['shuffle_playlist'] = _checkbox(request, 'shuffle_playlist')
        settings['skip_deactivated_asset'] = _checkbox(
            request, 'skip_deactivated_asset'
        )
        settings['prefer_dark_mode'] = _checkbox(request, 'prefer_dark_mode')
        settings['use_24_hour_clock'] = _checkbox(request, 'use_24_hour_clock')
        settings['debug_logging'] = _checkbox(request, 'debug_logging')
        settings['verify_ssl'] = _checkbox(request, 'verify_ssl')

        # Controller mode is switched in the Multi-screen section, not
        # here; but it holds access to every managed screen, so turning
        # authentication off turns it off too.
        controller_mode_changed = False
        if settings['controller_mode'] and not auth_backend:
            settings['controller_mode'] = False
            controller_mode_changed = True
            messages.warning(
                request,
                _('Controller mode was turned off: it needs authentication.'),
            )

        # Restrict to the four cardinal angles via the shared
        # clamp_screen_rotation() helper. The Qt linuxfb plugin only
        # honors 0/90/180/270 (anything else is silently treated as
        # 0); wlr-randr rejects non-cardinal --transform values
        # outright. Going through the helper keeps the HTML form
        # path, the v2 serializer, and the viewer-side read sites on
        # exactly the same allowed set.
        settings['screen_rotation'] = clamp_screen_rotation(
            request.POST.get('screen_rotation')
        )

        _apply_display_power_schedule_settings(request)

        # Narrow on purpose: it guards the conf write, which is the
        # only thing here that can fail *after* apply_auth_settings()
        # has already committed its half. A toggle is live in the
        # in-process settings dict from the assignment above — that is
        # what _is_authorized() reads — so reaping is owed whether or
        # not the write lands.
        #
        # backend_changed, not "anything changed": a credential
        # rotation is already reaped by the User post_save receiver in
        # app/signals.py, and firing here too would fan a second
        # force_disconnect out over Redis for every password change. A
        # backend toggle writes no User row, so nothing but this sees
        # it — but one save can do both (enable auth *and* set the
        # username/password), and checking only backend_changed
        # double-reaps exactly that case: the receiver fires on the User
        # write, then this fires again, bumping the generation twice for
        # one operator action.
        try:
            settings.save()
        finally:
            if (
                auth_change.backend_changed
                and not auth_change.credentials_rotated
            ):
                from anthias_server.app.consumers import disconnect_all

                disconnect_all()
            if auth_change.backend_changed or controller_mode_changed:
                # Management needs auth: turning auth off withdraws the
                # m2m site and the pairing code, turning it back on
                # restores them if "Allow management" is still set.
                # Controller mode puts the same site up so screens can
                # reach this device's join endpoint.
                management.sync_state()
        ViewerPublisher.get_instance().send_to_viewer('reload')

        messages.success(request, _('Settings were successfully saved.'))
    except AuthSettingsError as exc:
        # Operator input the form should have caught — mismatched or
        # incorrect password, a taken username, a too-weak password.
        # Expected, self-correcting, and already surfaced to the
        # operator, so log at warning (no traceback) instead of
        # logger.exception; the ERROR-level record is what Sentry's
        # logging integration turns into an event (ANTHIAS-3D).
        logger.warning('Settings save rejected: %s', exc)
        messages.error(request, str(exc) or _('Failed to save settings.'))
    except Exception as exc:
        logger.exception('Settings save failed')
        messages.error(request, str(exc) or _('Failed to save settings.'))

    return redirect(reverse('anthias_app:settings'))


def _device_keys_refusal(request: HttpRequest) -> tuple[str, str]:
    """Why the device keys can't be exported now, or ``('', '')``.

    Returns the reason in English for the audit log and the message
    to show the operator, in their language.

    The keys can stand in for this device (and, on a controller, sign
    certificates every managed screen trusts), so exporting them needs
    authentication turned on and the operator's current password, not
    just a session someone may have left open.
    """
    if not settings['auth_backend']:
        return (
            'turn on authentication before exporting the device keys.',
            _(
                'Backup not created: turn on authentication before '
                'exporting the device keys.'
            ),
        )
    from anthias_server.lib.auth import _persisted_operator

    operator = _persisted_operator()
    current = request.POST.get('current_password', '')
    if operator is None or not current or not operator.check_password(current):
        return (
            'the current password is incorrect.',
            _('Backup not created: the current password is incorrect.'),
        )
    return '', ''


def _audit_key_export(request: HttpRequest, outcome: str, detail: str) -> None:
    """Record a device-key export attempt in the audit log."""
    from anthias_server.controller import service

    user = getattr(request, 'user', None)
    actor = user.get_username() if user and user.is_authenticated else ''
    try:
        service.audit(
            'key export',
            outcome,
            node_name=str(settings['player_name'] or ''),
            detail=detail,
            actor=actor,
        )
    except Exception:
        # The audit row is best effort; keep the attempt in the log.
        logger.exception(
            'Could not audit the device key export (%s: %s)', outcome, detail
        )


@authorized
@require_http_methods(['POST'])
def settings_backup(request: HttpRequest) -> HttpResponseBase:
    """Stream the backup archive as it is being built.

    The pre-#2987 shape — create_backup() to a staging file, then a
    FileResponse — sent zero response bytes while tar+gzip ran, and
    that build takes minutes on an SBC with a real content library.
    Browsers abort a request that has produced no bytes for ~5
    minutes, so on devices like the reporter's Pi 3 "Get backup"
    spun and then silently failed every time. astream_backup() puts
    the first tar block on the wire immediately and keeps bytes
    flowing for the whole build (and needs no staging space on the
    SD card).

    The iterator must be async: StreamingHttpResponse list()-buffers a
    *sync* generator under ASGI (builds the whole archive before the
    first byte), which silently brought the timeout back — issue #3073.
    """
    device_keys = None
    if _checkbox(request, 'include_keys'):
        refusal, refusal_message = _device_keys_refusal(request)
        if refusal:
            _audit_key_export(request, 'refused', refusal)
            messages.error(request, refusal_message)
            return redirect(reverse('anthias_app:settings') + '#backup')
        # Opt-in and always encrypted: see lib.identity_backup.
        from anthias_server.lib import identity_backup

        try:
            device_keys = identity_backup.pack_checked(
                request.POST.get('keys_password', ''),
                request.POST.get('keys_password_2', ''),
            )
        except identity_backup.IdentityBackupError as exc:
            messages.error(
                request,
                _('Backup not created: %(reason)s') % {'reason': exc},
            )
            return redirect(reverse('anthias_app:settings') + '#backup')
        _audit_key_export(request, 'ok', 'device keys exported (encrypted)')
    filename = backup_helper.backup_archive_name(settings['player_name'])
    response = StreamingHttpResponse(
        backup_helper.astream_backup(device_keys),
        content_type='application/x-tgz',
    )
    # content_disposition_header() RFC-8187-escapes the filename —
    # player_name is operator-controlled, so it must not be able to
    # smuggle quotes/control chars into the header.
    response['Content-Disposition'] = content_disposition_header(
        as_attachment=True, filename=filename
    )
    return response


def _report_recovery(
    request: HttpRequest, keys: backup_helper.KeysRestore
) -> None:
    if keys == backup_helper.KeysRestore.RESTORED:
        # New node certificate / CA: Caddy must serve and trust them.
        management.sync_state()
        messages.success(
            request, _("Recovery successful, including this device's keys.")
        )
    elif keys == backup_helper.KeysRestore.SKIPPED:
        messages.warning(
            request,
            _(
                'Recovery successful. The backup also holds device keys, '
                'which were not restored: upload it again with its keys '
                'password to restore them.'
            ),
        )
    else:
        messages.success(request, _('Recovery successful.'))


@authorized
@require_http_methods(['POST'])
def settings_recover(request: HttpRequest) -> HttpResponse:
    publisher = ViewerPublisher.get_instance()
    file_upload = request.FILES.get('backup_upload')
    if file_upload is None or not file_upload.name:
        messages.error(request, _('No backup file uploaded.'))
        return redirect(reverse('anthias_app:settings'))

    if guess_type(file_upload.name)[0] != 'application/x-tar':
        messages.error(request, _('Incorrect file extension.'))
        return redirect(reverse('anthias_app:settings'))

    # Server-side filename to defend against path traversal in the
    # client-supplied name (mirrors RecoverViewMixin).
    location = path.join('static', f'{uuid.uuid4().hex}.tar.gz')
    try:
        publisher.send_to_viewer('stop')
        with open(location, 'wb') as f:
            f.writelines(file_upload.chunks())
        try:
            keys = backup_helper.recover(
                location, request.POST.get('keys_password') or None
            )
            _report_recovery(request, keys)
        except backup_helper.DeviceKeysError as exc:
            logger.warning('Backup restore rejected: %s', exc)
            messages.error(
                request,
                _('Nothing was restored: %(reason)s') % {'reason': exc},
            )
        except backup_helper.IncompatibleBackupError as exc:
            # Version mismatch is operator-actionable ("upgrade first"),
            # so surface the specific message rather than the generic one.
            logger.warning('Backup restore rejected: %s', exc)
            messages.error(request, str(exc))
        except (backup_helper.BackupRecoverError, tarfile.TarError) as exc:
            # Same operator-input case as the API recover view: a bad /
            # non-backup upload is validation, not a bug (the error
            # message below already tells them). Warning, not exception,
            # so it doesn't page Sentry (ANTHIAS-3W).
            logger.warning('Backup recovery failed: %s', exc)
            messages.error(request, _('Invalid backup archive.'))
    finally:
        if path.isfile(location):
            try:
                remove(location)
            except OSError:
                logger.exception(
                    'Failed to remove leftover backup upload at %s', location
                )
        publisher.send_to_viewer('play')

    return redirect(reverse('anthias_app:settings'))


@authorized
@require_http_methods(['POST'])
def settings_reboot(request: HttpRequest) -> HttpResponse:
    reboot_anthias.apply_async()
    messages.success(request, _('Reboot has started successfully.'))
    return redirect(reverse('anthias_app:settings'))


@authorized
@require_http_methods(['POST'])
def settings_shutdown(request: HttpRequest) -> HttpResponse:
    shutdown_anthias.apply_async()
    messages.success(
        request,
        _(
            'Device shutdown has started successfully. '
            'Soon you will be able to unplug the power from your '
            'Raspberry Pi.'
        ),
    )
    return redirect(reverse('anthias_app:settings'))


def _display_control_response(
    request: HttpRequest, extra: dict[str, Any]
) -> HttpResponse:
    if request.headers.get('HX-Request'):
        response = template(request, '_display_control.html', extra)
    else:
        response = _settings_page(request, extra)
    response['Cache-Control'] = 'no-store'
    return response


@authorized
@require_http_methods(['POST'])
def settings_display_control(request: HttpRequest) -> HttpResponse:
    """Save the display control settings and, with ``action=test``, test
    the connection. The viewer applies them without a restart."""
    settings.load()
    try:
        clean = display_control.validate_form(request.POST)
    except display_config.DisplayConfigError as exc:
        # Not the values: a rejected address can hold a PIN.
        logger.warning(
            'Display control settings rejected: %s', ', '.join(exc.errors)
        )
        return _display_control_response(
            request, display_control.context(request.POST, exc.errors)
        )
    settings.update(clean)
    settings.save()
    extra = display_control.context()
    if request.POST.get('action') == 'test':
        extra.update(_display_test_pending(uuid.UUID(cec_client.start_test())))
        message = ''
    else:
        ViewerPublisher.get_instance().send_to_viewer('reload')
        message = _('Display control settings were saved.')
    if message and not request.headers.get('HX-Request'):
        messages.success(request, message)
        return redirect(reverse('anthias_app:settings'))
    response = _display_control_response(request, extra)
    if message:
        _set_toast_header(response, 'success', message)
    return response


def _display_test_pending(
    test_id: uuid.UUID, deadline: float | None = None
) -> dict[str, Any]:
    if deadline is None:
        deadline = timezone.now().timestamp() + cec_client.TEST_TIMEOUT_S
    return {
        'display_test_id': test_id,
        'display_test_deadline': int(deadline),
    }


@authorized
@require_http_methods(['GET'])
def settings_display_test(
    request: HttpRequest, test_id: uuid.UUID, deadline: int
) -> HttpResponse:
    """The state of a connection test; polled until it has a result."""
    context: dict[str, Any]
    try:
        result = cec_client.test_result(test_id.hex)
    except cec_client.ViewerUnavailableError as exc:
        logger.warning('Connection test failed: %s', exc)
        result = {'error': str(exc.cause)}
    if result is not None:
        context = {'display_test': display_control.describe_test(result)}
        # System Info otherwise shows the previous reading for minutes.
        get_display_power.delay()
    elif timezone.now().timestamp() >= deadline:
        context = {
            'display_test': display_control.describe_test(
                {'error': str(display_errors.Cause.VIEWER)}
            )
        }
    else:
        context = _display_test_pending(test_id, deadline)
    response = template(request, '_display_control_test.html', context)
    response['Cache-Control'] = 'no-store'
    return response


@authorized
@require_http_methods(['POST'])
def settings_display_power(request: HttpRequest, state: str) -> HttpResponse:
    if state not in ('on', 'off'):
        messages.error(request, _('Invalid display state.'))
        return redirect(reverse('anthias_app:settings'))
    # Guard the (otherwise hidden) endpoint so a stale form or a
    # direct curl on non-CEC hardware doesn't burn the request thread
    # on a 10 s libcec subprocess that's guaranteed to fail.
    if not diagnostics.cec_available():
        messages.error(request, diagnostics.no_display_control_message())
        return redirect(reverse('anthias_app:settings'))
    ok, msg = diagnostics.set_display_power(on=(state == 'on'))
    (messages.success if ok else messages.error)(request, msg)
    return redirect(reverse('anthias_app:settings'))


def _display_key_outcome(
    request: HttpRequest, ok: bool, message: str
) -> HttpResponse:
    """Report a remote key or input switch: as a toast and no content
    for the Settings buttons' htmx request, so the page stays put and
    keyboard focus stays on the button; as a flash message and a
    redirect for a plain form post."""
    if request.headers.get('HX-Request'):
        response = HttpResponse(status=204)
        _set_toast_header(response, 'success' if ok else 'error', message)
        return response
    (messages.success if ok else messages.error)(request, message)
    return redirect(reverse('anthias_app:settings'))


def _settings_display_key(
    request: HttpRequest, actions: dict[str, cec.RemoteKey], action: str
) -> HttpResponse:
    key = actions.get(action)
    if key is None:
        return _display_key_outcome(request, False, _('Invalid action.'))
    if not diagnostics.cec_available():
        return _display_key_outcome(
            request, False, diagnostics.no_display_control_message()
        )
    if refusal := diagnostics.remote_key_refusal(key):
        return _display_key_outcome(request, False, refusal)
    return _display_key_outcome(request, *diagnostics.press_display_key(key))


@authorized
@require_http_methods(['POST'])
def settings_display_input(request: HttpRequest) -> HttpResponse:
    if not diagnostics.cec_available():
        return _display_key_outcome(
            request, False, diagnostics.no_display_control_message()
        )
    if refusal := diagnostics.remote_key_refusal():
        return _display_key_outcome(request, False, refusal)
    return _display_key_outcome(request, *diagnostics.switch_display_input())


@authorized
@require_http_methods(['POST'])
def settings_display_volume(request: HttpRequest, action: str) -> HttpResponse:
    return _settings_display_key(request, cec.VOLUME_ACTIONS, action)


@authorized
@require_http_methods(['POST'])
def settings_display_channel(
    request: HttpRequest, action: str
) -> HttpResponse:
    return _settings_display_key(request, cec.CHANNEL_ACTIONS, action)


@authorized
@require_http_methods(['GET'])
def system_info(request: HttpRequest) -> HttpResponse:
    context = page_context.system_info()
    # Master-branch builds get a clickable link to the commit; other
    # branches stay as plain text (mirrors AnthiasVersionValue in the
    # old React component, which only built the link when branch==master).
    # Read git pieces straight off the env so we don't have to re-parse
    # the version label in lib.diagnostics.get_anthias_version().
    branch = diagnostics.get_git_branch() or ''
    commit = diagnostics.get_git_short_hash() or ''
    if branch == 'master' and commit:
        context['anthias_version_master_link'] = (
            f'{_ANTHIAS_REPO_URL}/commit/{commit}'
        )
    context['active_nav'] = 'system-info'
    return template(request, 'system_info.html', context)


@require_http_methods(['GET', 'POST'])
def login(request: HttpRequest) -> HttpResponse:
    # Read `next` from the form on POST (login.html round-trips the
    # query-string value through a hidden input) and from the query
    # string on GET (initial render after a 401/403 redirect).
    next_url = (
        request.POST.get('next')
        if request.method == 'POST'
        else request.GET.get('next')
    ) or ''

    if request.method == 'POST':
        username = request.POST.get('username') or ''
        password = request.POST.get('password') or ''

        user = authenticate(request, username=username, password=password)
        if user is not None:
            django_login(request, user)
            # The host/scheme allow-list guards the redirect directly:
            # only a `next` that passes it is ever redirected to, and
            # everything else gets a target rebuilt by reverse(), with
            # none of the inbound string in it.
            if next_url and url_has_allowed_host_and_scheme(
                url=next_url,
                allowed_hosts={request.get_host()},
                require_https=request.is_secure(),
            ):
                return redirect(next_url)
            return redirect(reverse('anthias_app:home'))
        else:
            messages.error(request, _('Invalid username or password'))
            return template(request, 'login.html', _login_context(next_url))

    return template(request, 'login.html', _login_context(next_url))


@require_http_methods(['GET'])
def hotspot(request: HttpRequest) -> HttpResponse:
    """The WiFi setup screen, shown while the setup portal is live.

    Rendered on the device's own display by the viewer (see
    ``_wifi_setup_watch_loop``), which is the only place the access
    point's passphrase can reach a user: it is generated per run and
    the network it unlocks is the one they need in order to read
    anything served over it.

    Unauth'd, like /splash-page, because the viewer has no credentials
    to present. The passphrase is only included while the portal is
    actually broadcasting — ``wifi_setup_state()`` returns nothing
    otherwise — and at that point it is already on the screen in 2cm
    type.
    """
    state = wifi_setup_state()

    return template(
        request,
        'hotspot.html',
        {
            'splash_logo_url': settings['splash_logo_url'],
            'active': state['active'],
            'ssid': state['ssid'],
            'passphrase': state['passphrase'],
            'portal_url': state['portal_url'],
            'qr_src': read_qr_data_uri() if state['active'] else None,
        },
    )


@require_http_methods(['GET'])
def splash_page(request: HttpRequest) -> HttpResponse:
    # IPs are populated client-side by polling /api/v2/network/ip-addresses
    # so the page renders immediately even when the host bus is slow on
    # first boot, and updates if IPs change during the splash's display
    # window (e.g. a DHCP renewal mid-splash). This also avoids the
    # historical `ipaddress.ip_address('Unknown')` crash that took the
    # whole render down on a flaky Balena supervisor.
    return template(
        request,
        'splash-page.html',
        {
            'splash_logo_url': settings['splash_logo_url'],
        },
    )
