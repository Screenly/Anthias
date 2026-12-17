//! Opcode numbers and lookup tables from NEC's external control
//! reference, as published in `nec_pd_sdk/constants.py` of
//! <https://github.com/NECDisplaySolutions/necpdsdk> (MIT, (C) 2016-18 NEC
//! Display Solutions, Ltd.; see `data/LICENSE-necpdsdk.txt`). Names keep
//! the SDK's spelling, minus the `OPCODE_` prefix, so the two can be
//! cross-referenced.
#![allow(clippy::unreadable_literal)]

pub const RESET__FACTORY_RESET: u16 = 0x0004;
pub const RESET__GEOMETRY_RESET: u16 = 0x0006;
pub const RESET__COLOR_RESET: u16 = 0x0008;
pub const ADJUST__CLOCK: u16 = 0x000E;
pub const PICTURE__BRIGHTNESS: u16 = 0x0010;
pub const PICTURE__CONTRAST: u16 = 0x0012;
pub const PICTURE__COLOR__SELECT_COLOR_PRESET: u16 = 0x0014;
pub const PICTURE__COLOR__GAIN__RED_GAIN: u16 = 0x0016;
pub const PICTURE__COLOR__GAIN__GREEN_GAIN: u16 = 0x0018;
pub const PICTURE__COLOR__GAIN__BLUE_GAIN: u16 = 0x001A;
pub const ADJUST__AUTO_SETUP: u16 = 0x001E;
pub const ADJUST__H_POSITION: u16 = 0x0020;
pub const ADJUST__V_POSITION: u16 = 0x0030;
pub const ADJUST__CLOCK_PHASE: u16 = 0x003E;
pub const PICTURE__COLOR__COLOR_TEMP: u16 = 0x0054;
pub const INPUT: u16 = 0x0060;
pub const AUDIO__AUDIO_VOLUME: u16 = 0x0062;
pub const OSD__OSD_LANGUAGE: u16 = 0x0068;
pub const PICTURE__COLOR__SATURATION: u16 = 0x008A;
pub const TV_CHANNEL: u16 = 0x008B;
pub const PICTURE__SHARPNESS: u16 = 0x008C;
pub const AUDIO__MUTE: u16 = 0x008D;
pub const AUDIO__AUDIO_TREBLE: u16 = 0x008F;
pub const PICTURE__COLOR__TINT: u16 = 0x0090;
pub const AUDIO__AUDIO_BASS: u16 = 0x0091;
pub const PICTURE__BLACK_LEVEL: u16 = 0x0092;
pub const AUDIO__AUDIO_BALANCE: u16 = 0x0093;
pub const AUDIO__AUDIO_CHANNEL_MODE: u16 = 0x0094;
pub const PICTURE__COLOR__6_AXIS_COLOR_RED: u16 = 0x009B;
pub const PICTURE__COLOR__6_AXIS_COLOR_YELLOW: u16 = 0x009C;
pub const PICTURE__COLOR__6_AXIS_COLOR_GREEN: u16 = 0x009D;
pub const PICTURE__COLOR__6_AXIS_COLOR_CYAN: u16 = 0x009E;
pub const PICTURE__COLOR__6_AXIS_COLOR_BLUE: u16 = 0x009F;
pub const PICTURE__COLOR__6_AXIS_COLOR_MAGENTA: u16 = 0x00A0;
pub const SETTINGS: u16 = 0x00B0;
pub const MONITOR_TYPE_READ_ONLY: u16 = 0x00B6;
pub const POWER_MODE_READ_ONLY: u16 = 0x00D6;
pub const SCAN_MODE: u16 = 0x00DA;
pub const VCP_VERSION_READ_ONLY: u16 = 0x00DF;
pub const POWER_SAVE: u16 = 0x00E1;
pub const TOTAL_OPERATING_TIME_30_MIN_READ_ONLY: u16 = 0x00FA;
pub const KEY_LOCK: u16 = 0x00FB;
pub const OSD__OSD_TURN_OFF_DELAY: u16 = 0x00FC;
pub const OPERATING_TIME_ON_30_MIN_READ_ONLY: u16 = 0x00FF;
pub const PICTURE__PICTURE_MODE: u16 = 0x021A;
pub const PICTURE__COLOR__COLOR: u16 = 0x021F;
pub const PICTURE__NOISE_REDUCTION: u16 = 0x0220;
pub const COLOR_SYSTEM: u16 = 0x0221;
pub const PICTURE__FILM_MODE: u16 = 0x0223;
pub const SCAN_CONVERSION: u16 = 0x0225;
pub const NOISE_REDUCTION: u16 = 0x0226;
pub const OFF_TIMER_HOURS: u16 = 0x022B;
pub const AUDIO__MTS_AUDIO: u16 = 0x022C;
pub const AUTO_BRIGHTNESS: u16 = 0x022D;
pub const AUDIO__AUDIO_INPUT: u16 = 0x022E;
pub const RESET__SOUND_RESET: u16 = 0x0231;
pub const AUDIO__SURROUND_SOUND: u16 = 0x0234;
pub const OSD__OSD_H_POSITION: u16 = 0x0238;
pub const OSD__OSD_V_POSITION: u16 = 0x0239;
pub const OSD__INFORMATION_OSD: u16 = 0x023D;
pub const MONITOR_ID: u16 = 0x023E;
pub const IR_CONTROL: u16 = 0x023F;
pub const INPUT_DETECT: u16 = 0x0240;
pub const OSD__OSD_ROTATION: u16 = 0x0241;
pub const ADJUST__H_RESOLUTION: u16 = 0x0250;
pub const ADJUST__V_RESOLUTION: u16 = 0x0251;
pub const PICTURE__GAMMA: u16 = 0x0268;
pub const ADJUST__ASPECT__ZOOM_H_EXPANSION: u16 = 0x026C;
pub const ADJUST__ASPECT__ZOOM_V_EXPANSION: u16 = 0x026D;
pub const ADJUST__ASPECT__ZOOM: u16 = 0x026F;
pub const ADJUST__ASPECT__ASPECT: u16 = 0x0270;
pub const PIP__PIP_SIZE: u16 = 0x0271;
pub const PIP__PIP_MODE: u16 = 0x0272;
pub const PIP__PIP_INPUT_SUB_INPUT: u16 = 0x0273;
pub const PIP__PIP_H_POSITION: u16 = 0x0274;
pub const PIP__PIP_V_POSITION: u16 = 0x0275;
pub const STILL_CAPTURE: u16 = 0x0276;
pub const SELECT_TEMPERATURE_SENSOR: u16 = 0x0278;
pub const READ_TEMPERATURE_SENSOR_READ_ONLY: u16 = 0x0279;
pub const FAN__FAN_SELECT: u16 = 0x027A;
pub const FAN__FAN_STATUS_READ_ONLY: u16 = 0x027B;
pub const FAN__FAN_CONTROL: u16 = 0x027D;
pub const PICTURE__ADAPTIVE_CONTRAST: u16 = 0x028D;
pub const STANDBY_MODE: u16 = 0x029A;
pub const SCART_MODE: u16 = 0x029E;
pub const SPECTRAVIEW_ENGINE__LUMINANCE_SET: u16 = 0x02B3;
pub const CURRENT_LUMINANCE_READ_ONLY: u16 = 0x02B4;
pub const BRIGHT_SENSOR_READ_READ_ONLY: u16 = 0x02B5;
pub const OSD__OSD_TRANSPARENCY: u16 = 0x02B8;
pub const POWER_LED_INDICATOR: u16 = 0x02BE;
pub const TEST_PATTERN__VT_MODE: u16 = 0x02C3;
pub const CSC_GAIN: u16 = 0x02CA;
pub const RESET__MENU_TREE_RESET: u16 = 0x02CB;
pub const ADJUST__ASPECT__ZOOM_H_POSITION: u16 = 0x02CC;
pub const ADJUST__ASPECT__ZOOM_V_POSITION: u16 = 0x02CD;
pub const ADJUST__ASPECT__BASE_ZOOM: u16 = 0x02CE;
pub const DVI_MODE: u16 = 0x02CF;
pub const TILE_MATRIX__TILE_MATRIX_H_MONITORS: u16 = 0x02D0;
pub const TILE_MATRIX__TILE_MATRIX_V_MONITORS: u16 = 0x02D1;
pub const TILE_MATRIX__TILE_MATRIX_POSITION: u16 = 0x02D2;
pub const TILE_MATRIX__TILE_MATRIX_MODE: u16 = 0x02D3;
pub const TILE_MATRIX__TILE_MATRIX_TILE_COMP: u16 = 0x02D5;
pub const VIDEO_AV_INPUT_POWER_SAVE: u16 = 0x02D6;
pub const IMAGE_FLIP: u16 = 0x02D7;
pub const POWER_ON_DELAY: u16 = 0x02D8;
pub const ADJUST__INPUT_RESOLUTION: u16 = 0x02DA;
pub const SCREEN_SAVER__SCREEN_SAVER_GAMMA: u16 = 0x02DB;
pub const SCREEN_SAVER__SCREEN_SAVER_BRIGHTNESS: u16 = 0x02DC;
pub const SCREEN_SAVER__SCREEN_SAVER_MOTION: u16 = 0x02DD;
pub const SIDE_BORDER_COLOR: u16 = 0x02DF;
pub const LONG_CABLE__MANUAL_SYNC_TERMINATE: u16 = 0x02E1;
pub const SCAN_MODE_ALT: u16 = 0x02E3;
pub const RESET__ADVANCED_OPTION_RESET: u16 = 0x02E4;
pub const ENABLE_SCHEDULE: u16 = 0x02E5;
pub const DISABLE_SCHEDULE: u16 = 0x02E6;
pub const SPECTRAVIEW_ENGINE__CUSTOM_GAMMA_VALUE: u16 = 0x02E8;
pub const SIGNAL_INFORMATION: u16 = 0x02EA;
pub const UNIFORMITY_CORRECTION_LEVEL: u16 = 0x02EE;
pub const LONG_CABLE__COMP_DVI: u16 = 0x02F0;
pub const RESET__GAMMA_PROGRAMMABLE_RESET: u16 = 0x02F8;
pub const GAMMA_PROGRAMMABLE_LUT_SIZE: u16 = 0x02F9;
pub const ISF: u16 = 0x1000;
pub const ISF_MODE: u16 = 0x1001;
pub const ISF_DATA_COPY: u16 = 0x1002;
pub const PIP__TEXT_TICKER_MODE: u16 = 0x1008;
pub const PIP__TEXT_TICKER_POSITION: u16 = 0x1009;
pub const PIP__TEXT_TICKER_SIZE: u16 = 0x100A;
pub const PIP__TEXT_TICKER_BLEND: u16 = 0x100B;
pub const PIP__TEXT_TICKER_DETECT: u16 = 0x100C;
pub const PIP__TEXT_TICKER_FADE_IN: u16 = 0x100D;
pub const CARBON_FOOTPRINT_G_READ_ONLY: u16 = 0x1010;
pub const CARBON_FOOTPRINT_KG_READ_ONLY: u16 = 0x1011;
pub const CARBON_USAGE_G_READ_ONLY: u16 = 0x1026;
pub const CARBON_USAGE_KG_READ_ONLY: u16 = 0x1027;
pub const CARBON_FOOTPRINT_SAVINGS_NO_RESET_G_READ_ONLY: u16 = 0x1028;
pub const CARBON_FOOTPRINT_SAVINGS_NO_RESET_KG_READ_ONLY: u16 = 0x1029;
pub const CARBON_USAGE_NO_RESET_G_READ_ONLY: u16 = 0x102A;
pub const CARBON_USAGE_NO_RESET_KG_READ_ONLY: u16 = 0x102B;
pub const CUSTOM_DETECT_PRIORITY_1: u16 = 0x102E;
pub const CUSTOM_DETECT_PRIORITY_2: u16 = 0x102F;
pub const CUSTOM_DETECT_PRIORITY_3: u16 = 0x1030;
pub const CUSTOM_DETECT_PRIORITY_4: u16 = 0x1031;
pub const CUSTOM_DETECT_PRIORITY_5: u16 = 0x1032;
pub const AMBIENT_BRIGHTNESS_LOW: u16 = 0x1033;
pub const AMBIENT_BRIGHTNESS_HIGH: u16 = 0x1034;
pub const SCREEN_SAVER__SCREEN_SAVER_ZOOM: u16 = 0x1035;
pub const LONG_CABLE__COMP_MANUAL_POLE: u16 = 0x1036;
pub const LONG_CABLE__COMP_MANUAL_PEAK: u16 = 0x1037;
pub const LONG_CABLE__COMP_MANUAL_GAIN: u16 = 0x1038;
pub const LONG_CABLE__COMP_MANUAL_OFFSET: u16 = 0x1039;
pub const TEST_PATTERN__TEST_PATTERN_RED_LEVEL: u16 = 0x103A;
pub const TEST_PATTERN__TEST_PATTERN_GREEN_LEVEL: u16 = 0x103B;
pub const TEST_PATTERN__TEST_PATTERN_BLUE_LEVEL: u16 = 0x103C;
pub const LONG_CABLE__COMP_MANUAL_EQUALIZE: u16 = 0x103D;
pub const EXTERNAL_CONTROL__EXTERNAL_CONTROL: u16 = 0x103E;
pub const FAN__FAN_SPEED: u16 = 0x103F;
pub const HDMI_SIGNAL: u16 = 0x1040;
pub const OPS__OPTION_SLOT_POWER: u16 = 0x1041;
pub const EDID_SWITCH: u16 = 0x1049;
pub const TILE_MATRIX__TILE_MATRIX_MEMORY: u16 = 0x104A;
pub const SPECTRAVIEW_ENGINE__PICTURE_MODE: u16 = 0x1050;
pub const SPECTRAVIEW_ENGINE__PRESET: u16 = 0x1051;
pub const SPECTRAVIEW_ENGINE__TARGET_WHITE_POINT_CIE_X_X1000: u16 = 0x1052;
pub const SPECTRAVIEW_ENGINE__TARGET_WHITE_POINT_CIE_Y_X1000: u16 = 0x1053;
pub const SPECTRAVIEW_ENGINE__BLACK_LEVEL_X10: u16 = 0x1054;
pub const SPECTRAVIEW_ENGINE__TARGET_COLORSPACE_RED_CIE_X_X1000: u16 = 0x1055;
pub const SPECTRAVIEW_ENGINE__TARGET_COLORSPACE_RED_CIE_Y_X1000: u16 = 0x1056;
pub const SPECTRAVIEW_ENGINE__TARGET_COLORSPACE_GREEN_CIE_X_X1000: u16 = 0x1057;
pub const SPECTRAVIEW_ENGINE__TARGET_COLORSPACE_GREEN_CIE_Y_X1000: u16 = 0x1058;
pub const SPECTRAVIEW_ENGINE__TARGET_COLORSPACE_BLUE_CIE_X_X1000: u16 = 0x1059;
pub const SPECTRAVIEW_ENGINE__TARGET_COLORSPACE_BLUE_CIE_Y_X1000: u16 = 0x105A;
pub const SPECTRAVIEW_ENGINE__COLOR_VISION_EMULATION: u16 = 0x105B;
pub const SPECTRAVIEW_ENGINE__METAMERISM: u16 = 0x105C;
pub const SPECTRAVIEW_ENGINE__PRINT_PREVIEW_3D_LUT: u16 = 0x1069;
pub const SPECTRAVIEW_ENGINE__3D_LUTPROG_GAMMA_SELECT: u16 = 0x106B;
pub const SPECTRAVIEW_ENGINE__RESET_PICTURE_MODE: u16 = 0x1070;
pub const SPECTRAVIEW_ENGINE__TARGET_COLORSPACE_RESET: u16 = 0x1071;
pub const HUMAN_SENSING__HUMAN_SENSING_MODE: u16 = 0x1075;
pub const HUMAN_SENSING__HUMAN_SENSING_READING: u16 = 0x1076;
pub const HUMAN_SENSING__HUMAN_SENSING_THRESHOLD: u16 = 0x1077;
pub const HUMAN_SENSING__HUMAN_SENSING_START_TIME: u16 = 0x1078;
pub const BNC_MODE: u16 = 0x107E;
pub const GROUP_ID: u16 = 0x107F;
pub const AUDIO__PIP_AUDIO: u16 = 0x1080;
pub const AUDIO__AUDIO_LINE_OUT: u16 = 0x1081;
pub const PIP__KEEP_PIP_MODE: u16 = 0x1082;
pub const PIP__PIP_ASPECT: u16 = 0x1083;
pub const CLOSED_CAPTION: u16 = 0x1084;
pub const EXTERNAL_CONTROL__ID_ALL_REPLY: u16 = 0x1085;
pub const INPUT_CHANGE: u16 = 0x1086;
pub const MOTION_COMPENSATION_120HZ: u16 = 0x1087;
pub const EDGE_COMPENSATION__MURA: u16 = 0x1088;
pub const OSD__OSD_OFF: u16 = 0x1089;
pub const SHUTDOWN: u16 = 0x108A;
pub const OPTION_LAN_ALERT: u16 = 0x108B;
pub const EDGE_COMP_TYPE: u16 = 0x108C;
pub const EDGE_COMP_BRIGHTNESS: u16 = 0x108D;
pub const DSUB_MODE: u16 = 0x108E;
pub const OSD__DISPLAY_ID_ON_OSD: u16 = 0x1095;
pub const EXPERT_ANALOG_VIDEO__ADC_OFFSET_BASE_RED: u16 = 0x1098;
pub const EXPERT_ANALOG_VIDEO__ADC_OFFSET_BASE_GREEN: u16 = 0x1099;
pub const EXPERT_ANALOG_VIDEO__ADC_OFFSET_BASE_BLUE: u16 = 0x109A;
pub const EXPERT_ANALOG_VIDEO__ADC_OFFSET_RED: u16 = 0x109B;
pub const EXPERT_ANALOG_VIDEO__ADC_OFFSET_GREEN: u16 = 0x109C;
pub const EXPERT_ANALOG_VIDEO__ADC_OFFSET_BLUE: u16 = 0x109D;
pub const EXPERT_ANALOG_VIDEO__ADC_GAIN_RED: u16 = 0x109E;
pub const EXPERT_ANALOG_VIDEO__ADC_GAIN_GREEN: u16 = 0x109F;
pub const EXPERT_ANALOG_VIDEO__ADC_GAIN_BLUE: u16 = 0x10A0;
pub const DIGITAL_CLOSED_CAPTION: u16 = 0x10A1;
pub const AUDIO__AUDIO_VOLUME_STEP: u16 = 0x10AD;
pub const AUDIO__OPTION_SLOT_AUDIO: u16 = 0x10B0;
pub const PIP__PBP_TYPE: u16 = 0x10B5;
pub const SCREEN_MUTE: u16 = 0x10B6;
pub const AUTO_ADJUST: u16 = 0x10B7;
pub const OSD__OSD_FLIP: u16 = 0x10B8;
pub const PIP__PIP_SIZE__VARIABLE: u16 = 0x10B9;
pub const MEMO_DISPLAY: u16 = 0x10BA;
pub const POWER_ON_DELAY_LINK_TO_ID: u16 = 0x10BC;
pub const DDCI: u16 = 0x10BE;
pub const OPS__INTERNAL_PC_OFF_WARNING: u16 = 0x10C0;
pub const OPS__INTERNAL_PC_AUTO_OFF: u16 = 0x10C1;
pub const OPS__INTERNAL_PC_START: u16 = 0x10C2;
pub const OPS__INTERNAL_PC_FORCE_QUIT: u16 = 0x10C3;
pub const TOUCH_PANEL_POWER_SUPPLY: u16 = 0x10C4;
pub const TOUCH_PANEL_PC_SOURCE: u16 = 0x10C5;
pub const HUMAN_SENSING__HUMAN_SENSING_BACKLIGHT: u16 = 0x10C6;
pub const HUMAN_SENSING__HUMAN_SENSING_VOLUME: u16 = 0x10C7;
pub const ROOM_LIGHT_SENSING: u16 = 0x10C8;
pub const ROOM_AMBIENT_BRIGHTNESS_MAX: u16 = 0x10C9;
pub const INPUT_CHANGE_SUPER_INPUT_1: u16 = 0x10CE;
pub const INPUT_CHANGE_SUPER_INPUT_2: u16 = 0x10CF;
pub const HUMAN_SENSING__HUMAN_SENSING_INPUT: u16 = 0x10D0;
pub const POWER_SAVE_TIMER: u16 = 0x10D2;
pub const LAN_POWER: u16 = 0x10D3;
pub const IR_LOCK_SETTINGS_MODE_SELECT: u16 = 0x10D4;
pub const IR_LOCK_SETTINGS_POWER: u16 = 0x10D5;
pub const IR_LOCK_SETTINGS_VOLUME: u16 = 0x10D6;
pub const IR_LOCK_SETTINGS_MIN_VOLUME: u16 = 0x10D7;
pub const IR_LOCK_SETTINGS_MAX_VOLUME: u16 = 0x10D8;
pub const IR_LOCK_SETTINGS_INPUT: u16 = 0x10D9;
pub const IR_LOCK_SETTINGS_UNLOCK_SELECT_1: u16 = 0x10DA;
pub const IR_LOCK_SETTINGS_UNLOCK_SELECT_2: u16 = 0x10DB;
pub const IR_LOCK_SETTINGS_UNLOCK_SELECT_3: u16 = 0x10DC;
pub const HUMAN_SENSING__HUMAN_SENSING_BACKLIGHT_ONOFF: u16 = 0x10DD;
pub const HUMAN_SENSING__HUMAN_SENSING_VOLUME_ONOFF: u16 = 0x10DE;
pub const HUMAN_SENSING__HUMAN_SENSING_INPUT_ONOFF: u16 = 0x10DF;
pub const FAN__FAN_CONTROL_SENSOR_1_SET_TEMPERATURE: u16 = 0x10E0;
pub const FAN__FAN_CONTROL_SENSOR_1_TEMPERATURE_FROM_MAX: u16 = 0x10E1;
pub const FAN__FAN_CONTROL_SENSOR_2_SET_TEMPERATURE: u16 = 0x10E2;
pub const FAN__FAN_CONTROL_SENSOR_2_TEMPERATURE_FROM_MAX: u16 = 0x10E3;
pub const FAN__FAN_CONTROL_SENSOR_3_SET_TEMPERATURE: u16 = 0x10E4;
pub const FAN__FAN_CONTROL_SENSOR_3_TEMPERATURE_FROM_MAX: u16 = 0x10E5;
pub const VIDEO_LOOP_OUT_SETTING: u16 = 0x10EA;
pub const INTELLIGENT_WIRELESS_DATA: u16 = 0x10EC;
pub const RF_TAG_DESTINATION_ID_READ_ONLY: u16 = 0x10EE;
pub const BOWLING_MODE: u16 = 0x10EF;
pub const HUMAN_SENSING__HUMAN_SENSOR_ATTACHMENT_STATUS_READ_ONLY: u16 = 0x10F0;
pub const DISPLAYPORT_TERMINAL_SELECT: u16 = 0x10F1;
pub const DISPLAYPORT_TERMINAL_TYPE: u16 = 0x10F2;
pub const EXTENDED_POWER_SAVE: u16 = 0x10F5;
pub const AUTO_POWER_SAVE_TIME_SEC_X5: u16 = 0x10F6;
pub const AUTO_STANDBY_TIME_SEC_X5: u16 = 0x10F7;
pub const TILE_MATRIX__FRAME_COMP_MODE: u16 = 0x1101;
pub const TILE_MATRIX__FRAME_COMP_AUTO_VALUE: u16 = 0x1102;
pub const TILE_MATRIX__FRAME_COMP_MANUAL_VALUE: u16 = 0x1103;
pub const TILE_MATRIX__V_SCAN_REVERSE_MODE: u16 = 0x1104;
pub const TILE_MATRIX__V_SCAN_REVERSE_MANUAL: u16 = 0x1105;
pub const INPUT_ALT: u16 = 0x1106;
pub const UHD_UPSCALING: u16 = 0x1109;
pub const PIP__ACTIVE_WINDOW: u16 = 0x110B;
pub const PIP__ACTIVE_FRAME: u16 = 0x110D;
pub const PIP__INPUT_SELECT_WINDOW_1: u16 = 0x110E;
pub const PIP__INPUT_SELECT_WINDOW_2: u16 = 0x110F;
pub const PIP__INPUT_SELECT_WINDOW_3: u16 = 0x1110;
pub const PIP__INPUT_SELECT_WINDOW_4: u16 = 0x1111;
pub const PIP__PIVOT_WINDOW_1: u16 = 0x1112;
pub const PIP__PIVOT_WINDOW_2: u16 = 0x1113;
pub const PIP__PIVOT_WINDOW_3: u16 = 0x1114;
pub const PIP__PIVOT_WINDOW_4: u16 = 0x1115;
pub const PIP__PIVOT_ALL_WINDOWS: u16 = 0x1116;
pub const OSD__COMMUNICATIONS_INFORMATION: u16 = 0x1117;
pub const HDMIDVI_SELECT: u16 = 0x1118;
pub const DISPLAY_PORT_BIT_RATE: u16 = 0x1119;
pub const LONG_CABLE__COMP_DVI2: u16 = 0x111A;
pub const LONG_CABLE__COMP_HDMI1: u16 = 0x111B;
pub const LONG_CABLE__COMP_HDMI2: u16 = 0x111C;
pub const LONG_CABLE__COMP_HDMI3: u16 = 0x111D;
pub const LONG_CABLE__COMP_HDMI4: u16 = 0x111E;
pub const INPUT_CONFIGURATION__PRESET_1_MODE: u16 = 0x111F;
pub const INPUT_CONFIGURATION__PRESET_2_MODE: u16 = 0x1120;
pub const INPUT_CONFIGURATION__PRESET_3_MODE: u16 = 0x1121;
pub const INPUT_CONFIGURATION__TOP_LEFT: u16 = 0x1122;
pub const INPUT_CONFIGURATION__TOP_RIGHT: u16 = 0x1123;
pub const INPUT_CONFIGURATION__BOTTOM_LEFT: u16 = 0x1124;
pub const INPUT_CONFIGURATION__BOTTOM_RIGHT: u16 = 0x1125;
pub const INPUT_CONFIGURATION__LEFT: u16 = 0x1126;
pub const INPUT_CONFIGURATION__RIGHT: u16 = 0x1127;
pub const INPUT_CONFIGURATION__TOP: u16 = 0x1128;
pub const INPUT_CONFIGURATION__BOTTOM: u16 = 0x1129;
pub const TEXT_TICKER__WINDOW_1: u16 = 0x112A;
pub const TEXT_TICKER__WINDOW_2: u16 = 0x112B;
pub const ADJUST__ASPECT__EXTENSION_ZOOM: u16 = 0x112C;
pub const ADJUST__ASPECT__EXTENSION_H_ZOOM: u16 = 0x112D;
pub const ADJUST__ASPECT__EXTENSION_V_ZOOM: u16 = 0x112E;
pub const SPECTRAVIEW_ENGINE__SPECTRAVIEW_ENGINE_MODE: u16 = 0x1147;
pub const HUMAN_SENSING_HUMAN_SENSOR_STATUS: u16 = 0x114C;
pub const COMMAND_TRANSFER: u16 = 0x114F;
pub const OSD_CLOSE_OSD: u16 = 0x1157;
pub const MULTI_INPUT_TERMINAL_SETTINGS_DISPLAYPORT: u16 = 0x1167;
pub const MULTI_INPUT_TERMINAL_SETTINGS_HDMI: u16 = 0x1168;
pub const CONTROL_IR_LOCK_SETTINGS_CHANNEL: u16 = 0x1169;
pub const CONTROL_KEY_LOCK_SETTINGS_MODE_SELECT: u16 = 0x116A;
pub const CONTROL_KEY_LOCK_SETTINGS_POWER: u16 = 0x116B;
pub const CONTROL_KEY_LOCK_SETTINGS_VOLUME: u16 = 0x116C;
pub const CONTROL_KEY_LOCK_SETTINGS_MIN_VOLUME: u16 = 0x116D;
pub const CONTROL_KEY_LOCK_SETTINGS_MAX_VOLUME: u16 = 0x116E;
pub const CONTROL_KEY_LOCK_SETTINGS_INPUT: u16 = 0x116F;
pub const CONTROL_KEY_LOCK_SETTINGS_CHANNEL: u16 = 0x1170;
pub const CONTROL_POWER_INDICATOR_SCHEDULE_INDICATOR: u16 = 0x1171;
pub const CONTROL_USB_USB_TOUCH_POWER: u16 = 0x1172;
pub const CONTROL_USB_USB_EXTERNAL_CONTROL: u16 = 0x1173;
pub const CONTROL_USB_USB_PC_SOURCE: u16 = 0x1174;
pub const CONTROL_USB_USB_POWER: u16 = 0x1175;
pub const CONTROL_CEC: u16 = 0x1176;
pub const CONTROL_CEC_AUTO_TURN_OFF: u16 = 0x1177;
pub const CONTROL_CEC_AUDIO_RECEIVER: u16 = 0x1178;
pub const CONTROL_CEC_SEARCH_DEVICE: u16 = 0x1179;
pub const OSD_KEY_GUIDE: u16 = 0x117A;
pub const POWER_SAVE_MESSAGE: u16 = 0x117B;
pub const COMPUTE_MODULE_POWER_SUPPLY: u16 = 0x117C;
pub const COMPUTE_MODULE_AUTO_POWER_ON: u16 = 0x117D;
pub const COMPUTE_MODULE_USB_BOOT_MODE: u16 = 0x117E;
pub const COMPUTE_MODULE_IR_SIGNAL: u16 = 0x117F;
pub const COMPUTE_MODULE_MONITOR_CONTROL: u16 = 0x1180;
pub const COMPUTE_MODULE_SHUTDOWN_SIGNAL: u16 = 0x1181;
pub const COMPUTE_MODULE_POWER_SUPPLY_OFF_DELAY: u16 = 0x1182;
pub const DP_POWER_SETTING: u16 = 0x1183;
pub const DUAL_LINK_HDCP_SWITCH: u16 = 0x1184;
pub const INTERNAL_TOUCH: u16 = 0x1185;
pub const HDMI_SW_THROUGH: u16 = 0x1186;
pub const COMPUTE_MODULE_WATCHDOG_TIMER_ENABLE: u16 = 0x119B;
pub const COMPUTE_MODULE_WATCHDOG_TIMER_START_UP_TIME: u16 = 0x119C;
pub const COMPUTE_MODULE_WATCHDOG_TIMER_PERIOD_TIME: u16 = 0x119D;
pub const COMPUTE_MODULE_WATCHDOG_TIMER_RESET: u16 = 0x119E;
pub const COMPUTE_MODULE_FAN_POWER_MODE: u16 = 0x11B5;
pub const COMPUTE_MODULE_FAN_POWER_STATUS: u16 = 0x11B6;
pub const COMPUTE_MODULE_AUTO_SHUTDOWN: u16 = 0x11B7;
pub const TOTAL_OPERATING_TIME__UPPER___MINUTES___READ_ONLY: u16 = 0x11FA;
pub const TOTAL_OPERATING_TIME__LOWER___MINUTES___READ_ONLY: u16 = 0x11FB;
pub const OPERATING_TIME_ON__UPPER___MINUTES___READ_ONLY: u16 = 0x11FE;
pub const OPERATING_TIME_ON__LOWER___MINUTES___READ_ONLY: u16 = 0x11FF;

/// IR remote key name to code (`PD_IR_COMMAND_CODES`), for [`crate::Monitor::send_ir_remote_control_code`].
pub const IR_COMMAND_CODES: &[(&str, u8)] = &[
    ("power", 0x03),
    ("standby", 0x4e),
    ("power_on", 0x52),
    ("menu", 0x20),
    ("display", 0x19),
    ("up", 0x15),
    ("-", 0x21),
    ("set", 0x23),
    ("+", 0x22),
    ("auto", 0x1c),
    ("down", 0x14),
    ("exit", 0x1f),
    ("1", 0x08),
    ("2", 0x09),
    ("3", 0x0a),
    ("4", 0x0b),
    ("5", 0x0c),
    ("6", 0x0d),
    ("7", 0x0e),
    ("8", 0x0f),
    ("9", 0x10),
    ("0", 0x12),
    ("hyphen", 0x44),
    ("ent", 0x45),
    ("vol+", 0x17),
    ("vol-", 0x16),
    ("ch+", 0x33),
    ("ch-", 0x32),
    ("guide", 0x34),
    ("mute", 0x1b),
    ("still", 0x27),
    ("capture", 0x28),
    ("dvi", 0x2d),
    ("displayport", 0x55),
    ("vga", 0x04),
    ("rgbhv", 0x2e),
    ("hdmi", 0x42),
    ("dvdhd", 0x31),
    ("ypbpr", 0x31),
    ("video", 0x06),
    ("svideo", 0x54),
    ("dvi1", 0x65),
    ("dvi2", 0x5b),
    ("hdmi1", 0x64),
    ("hdmi2", 0x58),
    ("hdmi3", 0x59),
    ("hdmi4", 0x5a),
    ("displayport1", 0x66),
    ("displayport2", 0x67),
    ("media_player", 0x68),
    ("compute_module", 0x69),
    ("picture_mode", 0x1d),
    ("aspect", 0x29),
    ("sound", 0x43),
    ("option", 0x39),
    ("image_flip", 0x57),
    ("option_menu", 0x56),
    ("audio_input", 0x1e),
    ("active_picture", 0x5f),
    ("multipicture_on_off", 0x24),
    ("multipicture_mode", 0x63),
    ("multipicture_change", 0x26),
    ("multipicture_picture_aspect", 0x62),
    ("multipicture_rotate", 0x60),
    ("multipicture_rotate_all", 0x61),
    ("preset1", 0x5c),
    ("preset2", 0x5d),
    ("preset3", 0x5e),
];

/// Self-diagnosis result codes (`DISPLAY_DIAGNOSTIC_ERROR_CODES`).
pub const DIAGNOSTIC_ERROR_CODES: &[(u8, &str)] = &[
    (0x00, "Normal"),
    (0x70, "Standby-power +3.3V abnormality"),
    (0x71, "Standby-power +5V abnormality"),
    (0x72, "Panel-power +12V abnormality"),
    (0x73, "Main-power +2.5V abnormality"),
    (0x74, "Main-power +1.8V abnormality"),
    (0x75, "Main-power +5V abnormality"),
    (0x76, "Sub-power +3.3V abnormality"),
    (0x77, "Main-power +3.3V abnormality"),
    (0x78, "Inverter power/Option slot2 power +24V Abnormality"),
    (0x80, "Cooling fan-1 abnormality"),
    (0x81, "Cooling fan-2 abnormality"),
    (0x82, "Cooling fan-3 abnormality)"),
    (0x83, "COMPUTE MODULE Cooling fan abnormality"),
    (0x90, "LED Backlight abnormality"),
    (0x91, "LED Backlight abnormality"),
    (0xA0, "Temperature abnormality -shutdown"),
    (0xA1, "Temperature abnormality - half brightness"),
    (
        0xA2,
        "SENSOR reached at the temperature that the user had specified.",
    ),
    (0xB0, "No signal"),
    (0xC0, "Option board (SLOT3) abnormality"),
    (0xD0, "PROOF OF PLAY buffer full"),
    (0xD1, "RTC error"),
    (0xE0, "System/EEPROM error"),
    (0xE1, "Pegasus error"),
    (0xE2, "LPM-Mission communication error"),
    (0xE3, "NFC-EEPROM error"),
    (0xE4, "CPLD error"),
];

/// Fan status values (`DISPLAY_FAN_STATUS`).
pub const FAN_STATUS: &[(u8, &str)] = &[(0x00, "Off"), (0x01, "On"), (0x02, "Error")];

/// Look up a value in one of the `(code, text)` tables above.
#[must_use]
pub fn lookup(table: &[(u8, &'static str)], code: u8) -> Option<&'static str> {
    table
        .iter()
        .find(|(c, _)| *c == code)
        .map(|(_, text)| *text)
}

/// Code of an IR remote key by its SDK name (`"power"`, `"hdmi1"`, ...).
#[must_use]
pub fn ir_code(name: &str) -> Option<u8> {
    IR_COMMAND_CODES
        .iter()
        .find(|(n, _)| n.eq_ignore_ascii_case(name))
        .map(|(_, code)| *code)
}
