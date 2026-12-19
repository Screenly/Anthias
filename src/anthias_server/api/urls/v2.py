from django.urls import URLPattern, URLResolver, path

from anthias_server.api.views.pairing import (
    PairingCertificateViewV2,
    PairingViewV2,
)
from anthias_server.api.views.v2 import (
    AssetContentViewV2,
    AssetListViewV2,
    AssetRecheckViewV2,
    AssetsControlViewV2,
    AssetViewV2,
    BackupViewV2,
    DeviceSettingsViewV2,
    DisplayChannelViewV2,
    DisplayDiagnosticsViewV2,
    DisplayInputViewV2,
    DisplayPowerViewV2,
    DisplayVolumeViewV2,
    FileAssetViewV2,
    ImportItemViewV2,
    ImportValidateViewV2,
    InfoViewV2,
    IntegrationsViewV2,
    NetworkIpAddressesViewV2,
    PlaylistOrderViewV2,
    RebootViewV2,
    RecoverViewV2,
    ScreenlyMigrateAssetViewV2,
    ScreenlyValidateTokenViewV2,
    ShutdownViewV2,
    SystemLogsViewV2,
    ViewerPlaylistViewV2,
    ViewerSettingsViewV2,
    WifiSetupViewV2,
)


def get_url_patterns() -> list[URLPattern | URLResolver]:
    return [
        path('v2/assets', AssetListViewV2.as_view(), name='asset_list_v2'),
        path(
            'v2/assets/order',
            PlaylistOrderViewV2.as_view(),
            name='playlist_order_v2',
        ),
        path(
            'v2/assets/control/<str:command>',
            AssetsControlViewV2.as_view(),
            name='assets_control_v2',
        ),
        path(
            'v2/assets/<str:asset_id>',
            AssetViewV2.as_view(),
            name='asset_detail_v2',
        ),
        path('v2/backup', BackupViewV2.as_view(), name='backup_v2'),
        path('v2/pairing', PairingViewV2.as_view(), name='pairing_v2'),
        path(
            'v2/pairing/certificate',
            PairingCertificateViewV2.as_view(),
            name='pairing_certificate_v2',
        ),
        path('v2/recover', RecoverViewV2.as_view(), name='recover_v2'),
        path('v2/reboot', RebootViewV2.as_view(), name='reboot_v2'),
        path('v2/shutdown', ShutdownViewV2.as_view(), name='shutdown_v2'),
        path(
            'v2/display-diagnostics',
            DisplayDiagnosticsViewV2.as_view(),
            name='display_diagnostics_v2',
        ),
        # Before ``display/<state>``, which would otherwise take
        # ``input`` as a power state and answer 400.
        path(
            'v2/display/input',
            DisplayInputViewV2.as_view(),
            name='display_input_v2',
        ),
        path(
            'v2/display/channel/<str:action>',
            DisplayChannelViewV2.as_view(),
            name='display_channel_v2',
        ),
        path(
            'v2/display/volume/<str:action>',
            DisplayVolumeViewV2.as_view(),
            name='display_volume_v2',
        ),
        path(
            'v2/display/<str:state>',
            DisplayPowerViewV2.as_view(),
            name='display_power_v2',
        ),
        path('v2/file_asset', FileAssetViewV2.as_view(), name='file_asset_v2'),
        path(
            'v2/assets/<str:asset_id>/content',
            AssetContentViewV2.as_view(),
            name='asset_content_v2',
        ),
        path(
            'v2/assets/<str:asset_id>/recheck',
            AssetRecheckViewV2.as_view(),
            name='asset_recheck_v2',
        ),
        path(
            'v2/device_settings',
            DeviceSettingsViewV2.as_view(),
            name='device_settings_v2',
        ),
        path(
            'v2/info',
            InfoViewV2.as_view(),
            name='info_v2',
        ),
        path(
            'v2/integrations',
            IntegrationsViewV2.as_view(),
            name='integrations_v2',
        ),
        path(
            'v2/integrations/screenly/validate',
            ScreenlyValidateTokenViewV2.as_view(),
            name='screenly_validate_token_v2',
        ),
        path(
            'v2/integrations/screenly/migrate',
            ScreenlyMigrateAssetViewV2.as_view(),
            name='screenly_migrate_asset_v2',
        ),
        path(
            'v2/integrations/import/<str:provider>/validate',
            ImportValidateViewV2.as_view(),
            name='import_validate_v2',
        ),
        path(
            'v2/integrations/import/<str:provider>/item',
            ImportItemViewV2.as_view(),
            name='import_item_v2',
        ),
        path(
            'v2/network/ip-addresses',
            NetworkIpAddressesViewV2.as_view(),
            name='network_ip_addresses_v2',
        ),
        path(
            'v2/network/wifi-setup',
            WifiSetupViewV2.as_view(),
            name='network_wifi_setup_v2',
        ),
        path(
            'v2/system/logs',
            SystemLogsViewV2.as_view(),
            name='system_logs_v2',
        ),
        path(
            'v2/viewer/playlist',
            ViewerPlaylistViewV2.as_view(),
            name='viewer_playlist_v2',
        ),
        path(
            'v2/viewer/settings',
            ViewerSettingsViewV2.as_view(),
            name='viewer_settings_v2',
        ),
    ]
