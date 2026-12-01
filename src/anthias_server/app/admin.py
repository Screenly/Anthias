from django.contrib import admin

from anthias_server.app.models import Asset


@admin.register(Asset)
class AssetAdmin(admin.ModelAdmin[Asset]):
    list_display = (
        'asset_id',
        'name',
        'uri',
        'md5',
        'start_date',
        'end_date',
        'duration',
        'mimetype',
        'is_enabled',
        'is_processing',
        'is_active',
        'nocache',
        'play_order',
        'play_days',
        'play_time_from',
        'play_time_to',
        'skip_asset_check',
    )
    # Read-only here: the default ModelForm would write the column
    # directly, bypassing set_touch_home() (which moves the role off the
    # previous home asset and refuses non-interactive assets) and hitting
    # the single_touch_home_asset constraint instead.
    readonly_fields = ('touch_home',)
