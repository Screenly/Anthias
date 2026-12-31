from datetime import UTC
from typing import Any, ClassVar

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.serializers import (
    BooleanField,
    CharField,
    ChoiceField,
    DateTimeField,
    DictField,
    IntegerField,
    ListField,
    ModelSerializer,
    Serializer,
    SerializerMethodField,
    TimeField,
)

from anthias_common import journal
from anthias_common.utils import SCREEN_ROTATION_CHOICES
from anthias_server.api.serializers import UpdateAssetSerializer
from anthias_server.api.serializers.mixins import CreateAssetSerializerMixin
from anthias_server.app.models import (
    DURATION_S_MAX,
    IDLE_TIMEOUT_S_MAX,
    IDLE_TIMEOUT_S_MIN,
    MAX_ASSET_HEADERS,
    REFRESH_INTERVAL_S_MAX,
    Asset,
    clamp_idle_timeout,
    clamp_refresh_interval,
    is_interactive,
    normalize_allowed_sites,
    normalize_asset_headers,
    set_touch_home,
    validate_allowed_sites,
    validate_asset_headers,
)
from anthias_server.django_project.settings import is_valid_time_zone
from anthias_server.lib import display_config, display_power


def _validate_hhmm(value: str) -> str:
    """Normalise an ``HH:MM`` (or ``HH:MM:SS``) time to ``HH:MM``.

    Rejects rather than ignores a malformed value. The HTML form keeps
    the previous setting and shows a toast, but an API client gets a 400:
    silently discarding a field it explicitly sent would be worse.
    """
    parsed = display_power.parse_hhmm(value)
    if parsed is None:
        raise serializers.ValidationError(
            f'Invalid time {value!r}: expected HH:MM.'
        )
    return parsed.strftime('%H:%M')


def _normalise_play_days(value: list[int]) -> list[int]:
    """Return a sorted, deduped list of weekday ints. Raises
    ValidationError for items outside [1..7] or for an empty selection.

    Empty `play_days` is rejected explicitly: silently widening it to
    "all days" would surprise an operator who unchecked everything
    expecting "never play". Disabling the asset (is_enabled=false) is
    the right primitive for that intent.

    Stays a list so DRF's ListField.to_representation can round-trip
    through serializer.data (the create view passes that dict straight
    into Asset.objects.create()). The TextField column stringifies the
    list at save time.
    """
    for d in value:
        if not isinstance(d, int) or d < 1 or d > 7:
            raise serializers.ValidationError(
                f'Invalid day: {d}. Must be 1 (Mon) - 7 (Sun).'
            )
    deduped = sorted(set(value))
    if not deduped:
        raise serializers.ValidationError(
            'play_days must contain at least one day. To stop playback '
            'entirely, disable the asset (is_enabled=false).'
        )
    return deduped


# Per-asset webpage auto-refresh cadence is stored inside ``Asset.metadata``
# but exposed as a top-level field on the v2 serializers so ``metadata``
# can stay read-only (the upload pipeline owns those keys). The cap
# itself lives on the model (REFRESH_INTERVAL_S_MAX, imported above) so
# the form handler in app/views.py and the v2 API agree on the same
# value without drift.


def _validate_custom_headers(value: Any) -> dict[str, str]:
    """Strictly validate the write-side ``custom_headers`` payload,
    translating the model's ``ValueError`` into a DRF 400.

    Delegates to ``validate_asset_headers`` (the single source of truth
    for the header-name / value rules and the count cap) so the API and
    the viewer read path can't drift apart.

    On failure we raise a fixed, self-authored message rather than
    surfacing the caught exception's text: the rules are few and the
    operator supplied the offending value themselves, so a static
    description is just as actionable and keeps any exception detail off
    the HTTP response (CodeQL "information exposure through an
    exception").
    """
    try:
        return validate_asset_headers(value)
    except ValueError:
        raise serializers.ValidationError(
            'Invalid custom headers. Each entry needs a valid header-name '
            "token (letters, digits, and !#$%&'*+-.^_`|~) and a value with "
            f'no CR/LF, and at most {MAX_ASSET_HEADERS} headers are allowed.'
        ) from None


def _validate_time_window(
    attrs: dict[str, Any],
    instance: Asset | None = None,
) -> dict[str, Any]:
    """Both play_time_from and play_time_to must be set, or neither.

    The model treats either side being null as "no time-of-day filter",
    so a partial window would silently disable the constraint while
    the UI showed it as enabled. We check the *post-update* state so
    PATCHes that touch only one field still see the merged result.
    """

    def resolve(field: str) -> Any:
        if field in attrs:
            return attrs[field]
        if instance is not None:
            return getattr(instance, field, None)
        return None

    has_from = resolve('play_time_from') is not None
    has_to = resolve('play_time_to') is not None
    if has_from != has_to:
        raise serializers.ValidationError(
            {
                'play_time_to' if has_from else 'play_time_from': (
                    'play_time_from and play_time_to must be set together.'
                )
            }
        )
    return attrs


def _fold_interactive(data: dict[str, Any], target: dict[str, Any]) -> None:
    """Fold the write-side ``interactive`` / ``idle_timeout_s`` fields
    into ``target['metadata']`` (SIRI-2498).

    ``interactive: false`` drops the key instead of storing ``false`` so
    ``metadata`` stays a clean ``{}`` for ordinary assets. The idle
    timeout is kept regardless, so toggling interactive off and back on
    doesn't lose a tuned value.
    """
    if not {'interactive', 'idle_timeout_s', 'allowed_sites'} & set(data):
        return
    metadata = dict(target.get('metadata') or {})
    if 'interactive' in data:
        if data['interactive']:
            metadata['interactive'] = True
        else:
            metadata.pop('interactive', None)
    if 'idle_timeout_s' in data:
        metadata['idle_timeout_s'] = int(data['idle_timeout_s'])
    if 'allowed_sites' in data:
        if data['allowed_sites']:
            metadata['allowed_sites'] = list(data['allowed_sites'])
        else:
            metadata.pop('allowed_sites', None)
    target['metadata'] = metadata


TOUCH_HOME_ERROR = (
    'Only an interactive web page asset can be the touch home asset.'
)


def _validate_allowed_sites(value: Any) -> list[str]:
    good, bad = validate_allowed_sites(value)
    if bad:
        raise serializers.ValidationError(
            'Not a valid site (use a host such as booking.example.com, '
            '*.example.com, or an origin such as https://pay.example.com): '
            + ', '.join(bad[:5])
        )
    return good


class AssetSerializerV2(ModelSerializer[Asset], CreateAssetSerializerMixin):
    is_active = SerializerMethodField()
    play_days = SerializerMethodField()
    refresh_interval_s = SerializerMethodField()
    custom_headers = SerializerMethodField()
    interactive = SerializerMethodField()
    idle_timeout_s = SerializerMethodField()
    allowed_sites = SerializerMethodField()
    metadata = SerializerMethodField()

    @extend_schema_field(OpenApiTypes.BOOL)
    def get_is_active(self, obj: Asset) -> bool:
        # When the caller has already evaluated activeness against a
        # shared ``now`` (e.g. ViewerPlaylistViewV2 freezes it once so
        # the filter and the deadline computation can't disagree
        # across a window-boundary tick), accept the same timestamp
        # via context so this field renders against the same instant
        # rather than re-reading ``timezone.now()`` a few ms later.
        # Default path (no context['now']) preserves the previous
        # "evaluate at render time" behaviour for every other caller.
        now = self.context.get('now')
        return obj.is_active(now=now)

    @extend_schema_field({'type': 'array', 'items': {'type': 'integer'}})
    def get_play_days(self, obj: Asset) -> list[int]:
        return obj.get_play_days()

    @extend_schema_field(OpenApiTypes.INT)
    def get_refresh_interval_s(self, obj: Asset) -> int:
        # Pulled out of metadata so it shows up as a first-class column
        # on GET; the field is itself written from UpdateAssetSerializerV2
        # back into metadata. Default 0 = no auto-refresh, mirroring the
        # viewer's handling for assets without the key set.
        return clamp_refresh_interval(
            (obj.metadata or {}).get('refresh_interval_s', 0)
        )

    @extend_schema_field(
        {'type': 'object', 'additionalProperties': {'type': 'string'}}
    )
    def get_custom_headers(self, obj: Asset) -> dict[str, str]:
        # Per-asset custom request headers for webpage assets (#2215),
        # surfaced as a first-class field like ``refresh_interval_s`` but
        # written back into ``metadata['headers']``. Sanitised on read so
        # a legacy / hand-edited row can never echo an unsafe (CR/LF)
        # value or a non-string blob. Empty {} = no custom headers.
        return normalize_asset_headers((obj.metadata or {}).get('headers'))

    @extend_schema_field(OpenApiTypes.BOOL)
    def get_interactive(self, obj: Asset) -> bool:
        # Touch-interactive webpage (SIRI-2498), stored in
        # ``metadata['interactive']``. Strict: only a JSON ``true``.
        return is_interactive(obj.metadata)

    @extend_schema_field(OpenApiTypes.INT)
    def get_idle_timeout_s(self, obj: Asset) -> int:
        # Seconds without a touch before an interactive page resets and
        # rotation resumes. Defaulted + clamped so a row without the key
        # still reports the value the viewer will actually use.
        return clamp_idle_timeout((obj.metadata or {}).get('idle_timeout_s'))

    @extend_schema_field({'type': 'array', 'items': {'type': 'string'}})
    def get_allowed_sites(self, obj: Asset) -> list[str]:
        # Extra sites an interactive page may navigate to beyond its own
        # (``metadata['allowed_sites']``). Sanitised on read.
        return normalize_allowed_sites(
            (obj.metadata or {}).get('allowed_sites')
        )

    @extend_schema_field({'type': 'object', 'additionalProperties': True})
    def get_metadata(self, obj: Asset) -> dict[str, Any]:
        # Sanitise ``refresh_interval_s`` in the embedded metadata too,
        # so a legacy/hand-edited row can't return a top-level
        # ``refresh_interval_s: 0`` while the ``metadata`` field still
        # echoes the raw out-of-range value. Other keys (the upload-
        # pipeline's original_ext / transcoded / error_message) pass
        # through untouched.
        raw = dict(obj.metadata or {})
        if 'refresh_interval_s' in raw:
            raw['refresh_interval_s'] = clamp_refresh_interval(
                raw['refresh_interval_s']
            )
        # Same posture for the custom headers bag: keep the embedded
        # ``metadata.headers`` consistent with the top-level
        # ``custom_headers`` field a client also reads off this response.
        if 'headers' in raw:
            raw['headers'] = normalize_asset_headers(raw['headers'])
        if 'interactive' in raw:
            raw['interactive'] = is_interactive(raw)
        if 'idle_timeout_s' in raw:
            raw['idle_timeout_s'] = clamp_idle_timeout(raw['idle_timeout_s'])
        if 'allowed_sites' in raw:
            raw['allowed_sites'] = normalize_allowed_sites(
                raw['allowed_sites']
            )
        return raw

    class Meta:
        model = Asset
        fields: ClassVar = [
            'asset_id',
            'name',
            'uri',
            'start_date',
            'end_date',
            'duration',
            'mimetype',
            'is_enabled',
            'nocache',
            'play_order',
            'skip_asset_check',
            'skip_ssl_verify',
            'is_active',
            'is_processing',
            'play_days',
            'play_time_from',
            'play_time_to',
            'is_reachable',
            'last_reachability_check',
            'metadata',
            'refresh_interval_s',
            'custom_headers',
            'interactive',
            'idle_timeout_s',
            'allowed_sites',
            'touch_home',
        ]
        read_only_fields: ClassVar = [
            'is_reachable',
            'last_reachability_check',
            # ``metadata`` is owned by the upload-pipeline tasks
            # (image_normalize_asset, video_normalize_asset). Operators
            # can read the original-extension / transcoded / error
            # bookkeeping but can't overwrite it from the API — letting
            # them stomp on it would invite "transcoded=true but the
            # file is the original" desync. Same posture as
            # is_reachable / last_reachability_check above. The webpage
            # auto-refresh interval is surfaced as its own writable
            # field (refresh_interval_s) so operators can edit just
            # that one key without opening the whole bag.
            'metadata',
        ]


class CreateAssetSerializerV2(
    Serializer[dict[str, Any]], CreateAssetSerializerMixin
):
    def __init__(
        self,
        *args: Any,
        unique_name: bool = False,
        **kwargs: Any,
    ) -> None:
        self.unique_name = unique_name
        super().__init__(*args, **kwargs)

    asset_id = CharField(read_only=True)
    ext = CharField(write_only=True, required=False)
    name = CharField()
    uri = CharField()
    start_date = DateTimeField(default_timezone=UTC)
    end_date = DateTimeField(default_timezone=UTC)
    duration = IntegerField(min_value=0, max_value=DURATION_S_MAX)
    mimetype = CharField()
    is_enabled = BooleanField()
    is_processing = BooleanField(required=False)
    nocache = BooleanField(required=False)
    play_order = IntegerField(required=False)
    skip_asset_check = BooleanField(required=False)
    skip_ssl_verify = BooleanField(required=False)
    play_days = ListField(
        child=IntegerField(min_value=1, max_value=7),
        required=False,
    )
    play_time_from = TimeField(required=False, allow_null=True)
    play_time_to = TimeField(required=False, allow_null=True)
    # write_only because ``Asset`` has no ``refresh_interval_s`` column
    # — the value lives inside ``metadata``. Keeping it out of
    # ``serializer.data`` avoids ``Asset.objects.create(**serializer.data)``
    # crashing on an unknown kwarg in the v2 POST view; the field is
    # surfaced back on the response via ``AssetSerializerV2``'s
    # SerializerMethodField. The view applies ``validated_data['metadata']``
    # (set in ``validate()`` below) to the persisted row after create().
    refresh_interval_s = IntegerField(
        required=False,
        write_only=True,
        min_value=0,
        max_value=REFRESH_INTERVAL_S_MAX,
    )
    # write_only for the same reason as ``refresh_interval_s`` above:
    # ``Asset`` has no ``custom_headers`` column — the value lives inside
    # ``metadata['headers']`` and is surfaced back via
    # ``AssetSerializerV2.get_custom_headers``. ``DictField`` gives a
    # clean 400 on a non-object; ``validate_custom_headers`` enforces the
    # header-name/value rules. No ``child=CharField``: that would *coerce*
    # a numeric/boolean JSON value (``{"X": 123}`` -> ``"123"``) instead
    # of rejecting it. The unvalidated child passes values through
    # verbatim so ``validate_asset_headers``' ``isinstance(str)`` gate
    # can 400 non-string values (and no CharField trimming mangles a
    # value we send on the wire byte-for-byte).
    custom_headers = DictField(required=False, write_only=True)
    # Touch-interactive webpage + its idle reset (SIRI-2498). write_only
    # and folded into ``metadata`` for the same reason as the two above.
    interactive = BooleanField(required=False, write_only=True)
    idle_timeout_s = IntegerField(
        required=False,
        write_only=True,
        min_value=IDLE_TIMEOUT_S_MIN,
        max_value=IDLE_TIMEOUT_S_MAX,
    )
    # No ``child=CharField``: it would coerce ``42`` to ``'42'`` before
    # validation. The unvalidated child keeps value types so
    # ``validate_allowed_sites`` rejects non-string entries with a 400.
    allowed_sites = ListField(required=False, write_only=True)
    # Touch to start (SIRI-2498). write_only like the fields above: it is
    # applied after create through set_touch_home(), which clears any
    # other home asset first (the DB allows only one).
    touch_home = BooleanField(required=False, write_only=True)

    def validate_allowed_sites(self, value: Any) -> list[str]:
        return _validate_allowed_sites(value)

    def validate_play_days(self, value: Any) -> list[int]:
        return _normalise_play_days(value)

    def validate_custom_headers(self, value: Any) -> dict[str, str]:
        return _validate_custom_headers(value)

    def validate(self, data: dict[str, Any]) -> dict[str, Any]:
        _validate_time_window(data)
        prepared = self.prepare_asset(data, version='v2')
        # POST round-trip for the webpage auto-refresh interval. Land it
        # in ``metadata`` so a fresh row that gets created with a
        # refresh interval doesn't need a follow-up PATCH to take
        # effect. Skipping the key entirely (rather than storing 0)
        # keeps ``metadata`` a clean ``{}`` for assets that didn't ask
        # for auto-refresh, matching what the upload pipeline expects.
        # ``metadata`` is not a declared field on this serializer, so
        # it appears in ``validated_data`` but not in ``serializer.data``
        # — the v2 POST view reads it from ``validated_data`` and
        # applies it to the asset after Asset.objects.create().
        if 'refresh_interval_s' in data:
            metadata = dict(prepared.get('metadata') or {})
            metadata['refresh_interval_s'] = int(data['refresh_interval_s'])
            prepared['metadata'] = metadata
        # POST round-trip for the per-asset custom headers, mirroring the
        # refresh-interval handling above: fold into ``metadata`` so a
        # freshly-created webpage asset carries its headers without a
        # follow-up PATCH. An explicit empty object clears the key rather
        # than storing ``{}`` so ``metadata`` stays clean for assets that
        # didn't ask for headers.
        if 'custom_headers' in data:
            metadata = dict(prepared.get('metadata') or {})
            headers = data['custom_headers']
            if headers:
                metadata['headers'] = headers
            else:
                metadata.pop('headers', None)
            prepared['metadata'] = metadata
        _fold_interactive(data, prepared)
        if data.get('touch_home'):
            if 'web' not in str(data.get('mimetype') or '') or not data.get(
                'interactive'
            ):
                raise serializers.ValidationError(
                    {'touch_home': [TOUCH_HOME_ERROR]}
                )
            prepared['touch_home'] = True
        return prepared


class UpdateAssetSerializerV2(UpdateAssetSerializer):
    is_enabled = BooleanField()
    is_processing = BooleanField(required=False)
    nocache = BooleanField(required=False)
    skip_asset_check = BooleanField(required=False)
    skip_ssl_verify = BooleanField(required=False)
    duration = IntegerField(min_value=0, max_value=DURATION_S_MAX)
    play_days = ListField(
        child=IntegerField(min_value=1, max_value=7),
        required=False,
    )
    play_time_from = TimeField(required=False, allow_null=True)
    play_time_to = TimeField(required=False, allow_null=True)
    refresh_interval_s = IntegerField(
        required=False,
        min_value=0,
        max_value=REFRESH_INTERVAL_S_MAX,
    )
    # No ``child=CharField`` — see CreateAssetSerializerV2.custom_headers:
    # the unvalidated child preserves value types so a non-string value is
    # rejected (not coerced) and header values aren't trimmed.
    custom_headers = DictField(required=False)
    interactive = BooleanField(required=False)
    idle_timeout_s = IntegerField(
        required=False,
        min_value=IDLE_TIMEOUT_S_MIN,
        max_value=IDLE_TIMEOUT_S_MAX,
    )
    # Unvalidated child, as in CreateAssetSerializerV2.allowed_sites.
    allowed_sites = ListField(required=False)
    touch_home = BooleanField(required=False)

    def validate_allowed_sites(self, value: Any) -> list[str]:
        return _validate_allowed_sites(value)

    def validate_play_days(self, value: Any) -> list[int]:
        return _normalise_play_days(value)

    def validate_custom_headers(self, value: Any) -> dict[str, str]:
        return _validate_custom_headers(value)

    def validate(self, data: dict[str, Any]) -> dict[str, Any]:
        data = _validate_time_window(data, instance=self.instance)
        if data.get('touch_home') and self.instance is not None:
            interactive = data.get(
                'interactive', is_interactive(self.instance.metadata)
            )
            if 'web' not in (self.instance.mimetype or '') or not interactive:
                raise serializers.ValidationError(
                    {'touch_home': [TOUCH_HOME_ERROR]}
                )
        return data

    def update(self, instance: Asset, validated_data: dict[str, Any]) -> Asset:
        # Apply schedule fields before delegating: super().update() calls
        # instance.save() at the end, so this lands in a single write.
        for field in ('play_days', 'play_time_from', 'play_time_to'):
            if field in validated_data:
                setattr(instance, field, validated_data[field])
        if 'refresh_interval_s' in validated_data:
            # Merge into metadata so pipeline-owned keys (original_ext,
            # transcoded, error_message) survive the update — clobbering
            # them via dict assignment would resurrect the
            # "transcoded=true but file is original" desync we made
            # ``metadata`` read-only to prevent. For non-webpage assets
            # we accept and persist the value but it's a no-op at
            # playback time (viewer only branches on refresh_interval_s
            # for ``mimetype contains 'web'``).
            metadata = dict(instance.metadata or {})
            metadata['refresh_interval_s'] = int(
                validated_data['refresh_interval_s']
            )
            instance.metadata = metadata
        if 'custom_headers' in validated_data:
            # Merge into metadata for the same reason as
            # refresh_interval_s: pipeline-owned keys (original_ext,
            # transcoded, error_message) must survive. An empty object
            # clears the headers rather than storing ``{}``. Like
            # refresh_interval_s, we accept and persist this on any
            # asset, but the viewer only injects it for webpage assets.
            metadata = dict(instance.metadata or {})
            headers = validated_data['custom_headers']
            if headers:
                metadata['headers'] = headers
            else:
                metadata.pop('headers', None)
            instance.metadata = metadata
        if {'interactive', 'idle_timeout_s', 'allowed_sites'} & set(
            validated_data
        ):
            # Merge into metadata (pipeline-owned keys must survive), same
            # as the two fields above.
            holder = {'metadata': dict(instance.metadata or {})}
            _fold_interactive(validated_data, holder)
            instance.metadata = holder['metadata']
        # Never written through the generic save: set_touch_home() clears
        # the previous home asset first (the DB allows only one), and an
        # asset that stops being interactive stops being home too.
        touch_home = validated_data.pop('touch_home', None)
        instance = super().update(instance, validated_data)
        if touch_home is not None:
            set_touch_home(instance, touch_home)
        elif instance.touch_home and not is_interactive(instance.metadata):
            set_touch_home(instance, False)
        return instance


class DeviceSettingsSerializerV2(Serializer[Any]):
    player_name = CharField()
    audio_output = CharField()
    default_duration = IntegerField()
    default_streaming_duration = IntegerField()
    date_format = CharField()
    timezone = CharField(allow_blank=True)
    auth_backend = CharField()
    show_splash = BooleanField()
    default_assets = BooleanField()
    shuffle_playlist = BooleanField()
    skip_deactivated_asset = BooleanField()
    use_24_hour_clock = BooleanField()
    debug_logging = BooleanField()
    prefer_dark_mode = BooleanField()
    display_mirroring = BooleanField()
    verify_ssl = BooleanField()
    # Mirror the PATCH-side ChoiceField so the OpenAPI schema
    # advertises the same enum on both directions — clients can rely
    # on the value being one of {0, 90, 180, 270} when reading too.
    screen_rotation = ChoiceField(choices=SCREEN_ROTATION_CHOICES)
    username = CharField()
    # Scheduled display power. Times are 'HH:MM' in the device's
    # configured timezone; days is a comma-separated list of Python
    # weekday numbers (Monday=0) naming the days an on-period *begins*
    # — which is what governs a schedule that wraps past midnight.
    display_power_schedule_enabled = BooleanField()
    display_power_on_time = CharField()
    display_power_off_time = CharField()
    display_power_days = CharField(allow_blank=True)
    display_control = ChoiceField(
        choices=display_config.MODES,
        help_text=(
            'How the display is controlled. More values may be added in v2 '
            'as Anthias supports more displays; clients must accept values '
            'they do not know.'
        ),
    )
    nec_display_target = CharField(allow_blank=True)
    nec_monitor_id = CharField()
    samsung_display_target = CharField(allow_blank=True)
    samsung_display_id = CharField()
    lg_display_target = CharField(allow_blank=True)
    lg_set_id = CharField()
    nec_clock_sync = BooleanField(
        help_text=(
            "Keep a Sharp/NEC display's clock set to the player's time, in "
            'the configured timezone.'
        ),
    )


class UpdateDeviceSettingsSerializerV2(Serializer[Any]):
    player_name = CharField(required=False, allow_blank=True)
    audio_output = CharField(required=False)
    # Bounded like Asset.duration — these defaults get copied onto new
    # asset rows (CreateAssetSerializerMixin, HTML add-asset path), so
    # a poisoned default would reach the viewer's Event.wait the same
    # way a bad per-asset duration does (Sentry ANTHIAS-3E).
    default_duration = IntegerField(
        required=False, min_value=0, max_value=DURATION_S_MAX
    )
    default_streaming_duration = IntegerField(
        required=False, min_value=0, max_value=DURATION_S_MAX
    )
    date_format = CharField(required=False)
    # Blank defers to resolve_time_zone() (TZ env -> /etc/timezone ->
    # UTC). A non-blank value must be a zone Django will accept,
    # validated the same way as the host zone so a save can never land a
    # value that crash-loops the settings module on the next read.
    timezone = CharField(required=False, allow_blank=True)
    show_splash = BooleanField(required=False)
    default_assets = BooleanField(required=False)
    shuffle_playlist = BooleanField(required=False)
    skip_deactivated_asset = BooleanField(required=False)
    use_24_hour_clock = BooleanField(required=False)
    debug_logging = BooleanField(required=False)
    prefer_dark_mode = BooleanField(required=False)
    display_mirroring = BooleanField(required=False)
    verify_ssl = BooleanField(required=False)
    screen_rotation = ChoiceField(
        required=False, choices=SCREEN_ROTATION_CHOICES
    )
    username = CharField(required=False, allow_blank=True)
    password = CharField(required=False, allow_blank=True)
    password_2 = CharField(required=False, allow_blank=True)
    auth_backend = ChoiceField(
        required=False,
        allow_blank=True,
        choices=[
            ('', 'No authentication'),
            ('auth_basic', 'Basic authentication'),
        ],
    )
    current_password = CharField(required=False, allow_blank=True)
    # Display control. Checked together by lib/display_config.validate,
    # as what is valid depends on display_control.
    display_control = ChoiceField(required=False, choices=display_config.MODES)
    nec_display_target = CharField(
        required=False,
        allow_blank=True,
        help_text=(
            'A serial port (/dev/ttyUSB0), a network address '
            '(tcp://192.0.2.10), or blank to detect a Compute Module slot.'
        ),
    )
    nec_monitor_id = CharField(
        required=False, help_text='1-100, all, or a group letter A-J.'
    )
    samsung_display_target = CharField(
        required=False,
        allow_blank=True,
        help_text='A serial port or a network address (tcp://192.0.2.10).',
    )
    samsung_display_id = CharField(required=False, help_text='0-253.')
    lg_display_target = CharField(
        required=False, allow_blank=True, help_text='A serial port.'
    )
    lg_set_id = CharField(required=False, help_text='1-99.')
    nec_clock_sync = BooleanField(
        required=False,
        help_text=(
            "Keep a Sharp/NEC display's clock set to the player's time, in "
            'the configured timezone.'
        ),
    )
    # Scheduled display power — mirrors the HTML form path in
    # anthias_app.views._apply_display_power_schedule_settings.
    display_power_schedule_enabled = BooleanField(required=False)
    display_power_on_time = CharField(required=False)
    display_power_off_time = CharField(required=False)
    display_power_days = CharField(required=False, allow_blank=True)

    def validate_display_power_on_time(self, value: str) -> str:
        return _validate_hhmm(value)

    def validate_display_power_off_time(self, value: str) -> str:
        return _validate_hhmm(value)

    def validate_display_power_days(self, value: str) -> str:
        """Normalise the weekday list.

        Rejected rather than silently coerced: unlike the HTML form —
        where an empty checkbox set legitimately means "every day" — an
        API client that sends garbage has made a mistake and should be
        told, not have it reinterpreted.
        """
        raw = (value or '').strip()
        if not raw:
            return display_power.ALL_DAYS
        days = []
        for token in raw.split(','):
            token = token.strip()
            if not token.isdigit() or not 0 <= int(token) <= 6:
                raise serializers.ValidationError(
                    f'Invalid weekday {token!r}: expected 0-6 '
                    '(Monday=0), comma-separated.'
                )
            days.append(int(token))
        return ','.join(str(d) for d in sorted(set(days)))

    def validate_timezone(self, value: str) -> str:
        value = (value or '').strip()
        if value and not is_valid_time_zone(value):
            raise serializers.ValidationError(
                f'Unknown or unavailable timezone: {value}.'
            )
        return value


class ViewerPlaylistSerializerV2(Serializer[Any]):
    """Server-evaluated playlist for the C++ viewer.

    The deadline is the soonest UTC moment at which the viewer should
    re-fetch this endpoint — derived from asset start/end boundaries
    plus a 60s cap when any returned asset has a day-of-week or
    time-of-day window. ``now`` is the server's notion of the
    evaluation timestamp; clients use it to compute deadline-relative
    sleeps without trusting their own clock.
    """

    assets = AssetSerializerV2(many=True)
    deadline = DateTimeField(allow_null=True)
    now = DateTimeField()


class ViewerSettingsSerializerV2(Serializer[Any]):
    """Viewer-relevant subset of device settings.

    Intentionally narrower than ``DeviceSettingsSerializerV2``: only
    the keys the viewer actually consults at runtime are exposed, so
    the C++ viewer's internal-auth path doesn't pull operator fields
    (``username``, ``auth_backend``, ``player_name``, …) it never
    needs to read.
    """

    shuffle_playlist = BooleanField()
    show_splash = BooleanField()
    screen_rotation = ChoiceField(choices=SCREEN_ROTATION_CHOICES)
    audio_output = CharField()
    debug_logging = BooleanField()


class IntegrationsSerializerV2(Serializer[Any]):
    is_balena = BooleanField()
    balena_device_id = CharField(required=False, allow_null=True)
    balena_app_id = CharField(required=False, allow_null=True)
    balena_app_name = CharField(required=False, allow_null=True)
    balena_supervisor_version = CharField(required=False, allow_null=True)
    balena_host_os_version = CharField(required=False, allow_null=True)
    balena_device_name_at_init = CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
    )


class ScreenlyTokenSerializerV2(Serializer[Any]):
    token = CharField(write_only=True)


class ScreenlyMigrateAssetSerializerV2(Serializer[Any]):
    token = CharField(write_only=True)
    asset_id = CharField()
    asset_group_id = CharField(required=False, allow_blank=True)


class ImportValidateSerializerV2(Serializer[Any]):
    """Request body for validating an import provider's token."""

    token = CharField(write_only=True)


class ImportItemSerializerV2(Serializer[Any]):
    """Request body for importing a single remote media item.

    ``enable`` defaults to True so the wizard's per-item calls don't have
    to send it on every request; the operator toggles it once and it
    rides on each item POST.
    """

    token = CharField(write_only=True)
    remote_id = CharField()
    enable = BooleanField(required=False, default=True)


class SystemLogsQuerySerializerV2(Serializer[Any]):
    """Query parameters for the host system-log snapshot endpoint.

    Snapshot-only: there is deliberately no ``follow`` field. The
    bare-metal backend runs inside the host agent's single-threaded
    ``subscriber_loop``, where a streaming read would queue
    reboot/shutdown behind it forever, so a live tail is not offered
    on either platform rather than only on Balena.

    Every filter is checked against the shared allowlist in
    ``anthias_common.journal`` — the same one the host agent applies
    again on its side — so a malformed value is a 400 here rather
    than something that reaches a ``journalctl`` argv.
    """

    count = IntegerField(
        required=False,
        default=journal.DEFAULT_COUNT,
        min_value=1,
        max_value=journal.MAX_COUNT,
        help_text=(
            'Number of the most recent journal lines to return. '
            'Entries come back in journald order, oldest first. '
            f'Capped at {journal.MAX_COUNT}.'
        ),
    )
    unit = CharField(
        required=False,
        allow_blank=True,
        help_text='Restrict to one systemd unit, e.g. "docker.service".',
    )
    container = CharField(
        required=False,
        allow_blank=True,
        help_text=(
            'Restrict to one container by name. Matched against '
            "journald's CONTAINER_NAME on bare metal; on Balena the "
            'name is resolved to a container ID first. A container ID '
            'is also accepted.'
        ),
    )
    since = CharField(
        required=False,
        allow_blank=True,
        help_text='journalctl time spec, e.g. "-1h" or "2026-10-26 09:00".',
    )
    until = CharField(
        required=False,
        allow_blank=True,
        help_text='journalctl time spec, same grammar as "since".',
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        try:
            journal.validate_filters(
                unit=attrs.get('unit'),
                container=attrs.get('container'),
                since=attrs.get('since'),
                until=attrs.get('until'),
            )
        except journal.JournalRequestError as error:
            raise serializers.ValidationError(error.user_message) from error
        return attrs
