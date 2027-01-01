"""Daily display-control figures for telemetry.

The viewer drives the display (HDMI-CEC or Sharp/NEC), so it records
what it chose and how display control has been going in Redis; the
server's daily telemetry task reports them to GA4 as one
``display_control`` event and subtracts the counters it sent.

Only low-cardinality values are kept: the backend, how it was chosen,
the Compute Module generation, the transport kind, a normalized model
name and firmware version, counters, and the worst temperature and fan
state as ``ok``/``warn``/``fail``. Never a serial number, IP or MAC
address, host name, serial device path or monitor ID.
"""

import re
from typing import Any

INFO_KEY = 'anthias:display_info'
STATS_KEY = 'anthias:display_stats'
# A screen whose telemetry never goes out (opted out, no network)
# mustn't keep counters forever.
STATS_TTL_S = 8 * 24 * 3600

# Snapshot outcomes. ``deadline``: the display stopped answering
# mid-snapshot or the 45 s budget ran out, so the report is partial.
SNAP_OK = 'snap_ok'
SNAP_FAILED = 'snap_failed'
SNAP_PREEMPTED = 'snap_preempted'
SNAP_DEADLINE = 'snap_deadline'
POWER_OK = 'power_ok'
POWER_FAILED = 'power_failed'
ERR_TRANSPORT = 'err_transport'
ERR_PROTOCOL = 'err_protocol'
ERR_UNSUPPORTED = 'err_unsupported'
ERR_BUSY = 'err_busy'
COUNTERS = (
    SNAP_OK,
    SNAP_FAILED,
    SNAP_PREEMPTED,
    SNAP_DEADLINE,
    POWER_OK,
    POWER_FAILED,
    ERR_TRANSPORT,
    ERR_PROTOCOL,
    ERR_UNSUPPORTED,
    ERR_BUSY,
)

# Worst state seen since the last report, as a level.
TEMP_WORST = 'temp_worst'
FAN_WORST = 'fan_worst'
WORST_FIELDS = (TEMP_WORST, FAN_WORST)
LEVELS = ('ok', 'warn', 'fail')

# Celsius thresholds for a Sharp/NEC temperature sensor. The panels run
# their sensors in the 30s-40s; the displays protect themselves in the
# 70s. necpd reports raw readings only, so these are the one source of
# truth: the System Info card, the Sentry tags and the GA4 health
# bucket all go through ``temperature_level`` / ``health_levels``.
TEMP_WARN_C = 60.0
TEMP_FAIL_C = 70.0

# Self-diagnosis codes (necpd ``DIAGNOSTIC_ERROR_CODES``) in which the
# display itself reports a temperature or fan fault. When the display
# says so, that wins over a reading that looks fine to us.
DIAGNOSTIC_TEMPERATURE_LEVELS = {
    0xA0: 'fail',  # Temperature abnormality - shutdown
    0xA1: 'fail',  # Temperature abnormality - half brightness
    0xA2: 'warn',  # A sensor reached the user-set temperature
}
DIAGNOSTIC_FAN_LEVELS = {
    0x80: 'fail',  # Cooling fan-1 abnormality
    0x81: 'fail',  # Cooling fan-2 abnormality
    0x82: 'fail',  # Cooling fan-3 abnormality
    0x83: 'fail',  # Compute Module cooling fan abnormality
}
# The fan (necpd's 1-based ``fans[].fan``) each fan code names. The
# Compute Module fan has no row of its own in the fan readings.
DIAGNOSTIC_FAN_NUMBERS = {0x80: 1, 0x81: 2, 0x82: 3}

# ``display_info`` fields: what the viewer selected, then what the
# Sharp/NEC display reported about itself.
SELECTION_FIELDS = (
    'display_backend',
    'display_mode',
    'cm_generation',
    'display_transport',
    'display_detection',
    'necpd_version',
)
IDENTITY_FIELDS = ('nec_model', 'nec_firmware')
INFO_FIELDS = SELECTION_FIELDS + IDENTITY_FIELDS
_MAX_VALUE = 32


def _text(value: object) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def normalize_model(model: object) -> str:
    """``' ma552 '`` → ``'MA552'``: upper case, only ``A-Z 0-9 - _ .``,
    at most 32 characters; ``'unknown'`` when nothing is left."""
    cleaned = re.sub(r'[^A-Z0-9._-]', '', str(model or '').upper())
    return cleaned[:_MAX_VALUE] or 'unknown'


def normalize_firmware(firmware: object) -> str:
    """The first firmware version a display reports, e.g. ``'R1.302'``,
    normalized like a model name."""
    if isinstance(firmware, list | tuple):
        firmware = next((v for v in firmware if isinstance(v, str) and v), '')
    return normalize_model(firmware)


def normalize_version(version: object) -> str:
    cleaned = re.sub(r'[^0-9A-Za-z.+-]', '', str(version or ''))
    return cleaned[:_MAX_VALUE] or 'unknown'


def cm_generation(compute_module: object) -> str:
    """``'CM4'`` → ``'cm4'``; anything that isn't ``cmN`` → ``'none'``."""
    value = str(compute_module or '').strip().lower()
    return value if re.fullmatch(r'cm\d\+?', value) else 'none'


def transport(target: object) -> str:
    """``serial``, ``tcp`` or ``none`` for a Sharp/NEC target. Only the
    kind: the path or address itself is never kept."""
    value = str(target or '').strip()
    if not value or value == 'none':
        return 'none'
    return 'serial' if value.startswith('/') else 'tcp'


def set_selection(r: Any, info: dict[str, str]) -> None:
    """Replace what the viewer chose. The model and firmware stay until
    a display reports new ones, or the backend is no longer Sharp/NEC."""
    fields = {k: v for k, v in info.items() if k in SELECTION_FIELDS}
    pipe = r.pipeline()
    pipe.hdel(INFO_KEY, *SELECTION_FIELDS)
    if fields.get('display_backend') != 'nec':
        pipe.hdel(INFO_KEY, *IDENTITY_FIELDS)
    if fields:
        pipe.hset(INFO_KEY, mapping=fields)
    pipe.execute()


def set_identity(r: Any, model: object, firmware: object) -> None:
    fields: dict[str, str] = {}
    if model:
        fields['nec_model'] = normalize_model(model)
    if firmware:
        fields['nec_firmware'] = normalize_firmware(firmware)
    if fields:
        r.hset(INFO_KEY, mapping=fields)


def info(r: Any) -> dict[str, str]:
    raw = r.hgetall(INFO_KEY) or {}
    return {
        name: _text(value)
        for key, value in raw.items()
        if (name := _text(key)) in INFO_FIELDS
    }


def record(r: Any, field: str, amount: int = 1) -> None:
    pipe = r.pipeline()
    pipe.hincrby(STATS_KEY, field, amount)
    pipe.expire(STATS_KEY, STATS_TTL_S)
    pipe.execute()


# Raise a worst-level field to ARGV[2] unless it is already at least
# that, in one step, so two writers can't lower each other's level.
RAISE_LEVEL_SCRIPT = """
local current = tonumber(redis.call('HGET', KEYS[1], ARGV[1]))
if current == nil or current < tonumber(ARGV[2]) then
  redis.call('HSET', KEYS[1], ARGV[1], ARGV[2])
end
redis.call('EXPIRE', KEYS[1], ARGV[3])
return 0
"""

# Clear each (field, value) pair in ARGV only while the field still
# holds the value that was reported; a level recorded since then stays
# for the next report.
CLEAR_IF_UNCHANGED_SCRIPT = """
for i = 1, #ARGV, 2 do
  if redis.call('HGET', KEYS[1], ARGV[i]) == ARGV[i + 1] then
    redis.call('HDEL', KEYS[1], ARGV[i])
  end
end
return 0
"""


def record_worst(r: Any, field: str, level: str) -> None:
    """Keep the worst ``level`` (``ok`` < ``warn`` < ``fail``) seen."""
    r.eval(
        RAISE_LEVEL_SCRIPT,
        1,
        STATS_KEY,
        field,
        LEVELS.index(level),
        STATS_TTL_S,
    )


def worse(a: str | None, b: str | None) -> str | None:
    """The worse of two levels (``None`` means no reading)."""
    if a is None or b is None:
        return a or b
    return a if LEVELS.index(a) >= LEVELS.index(b) else b


def temperature_level(celsius: float) -> str:
    """``ok``/``warn``/``fail`` for one sensor reading."""
    if celsius >= TEMP_FAIL_C:
        return 'fail'
    if celsius >= TEMP_WARN_C:
        return 'warn'
    return 'ok'


def diagnosed_level(
    report: dict[str, Any], codes: dict[int, str]
) -> str | None:
    """The worst level the display's own self-diagnosis reports among
    ``codes``, or ``None`` if it reports none of them."""
    level = None
    diagnosis = report.get('self_diagnosis')
    if not isinstance(diagnosis, list):
        return None
    for entry in diagnosis:
        code = entry.get('code') if isinstance(entry, dict) else None
        if isinstance(code, int) and code in codes:
            level = worse(level, codes[code])
    return level


def diagnosis_level(report: dict[str, Any]) -> str | None:
    """The level of the display's whole self-diagnosis: ``ok`` when it
    reports nothing wrong, otherwise the worst entry, where a known
    temperature or fan code has its own level and any other fault is
    ``fail``. ``None`` when there is no self-diagnosis."""
    diagnosis = report.get('self_diagnosis')
    if not isinstance(diagnosis, list) or not diagnosis:
        return None
    known = {**DIAGNOSTIC_TEMPERATURE_LEVELS, **DIAGNOSTIC_FAN_LEVELS}
    levels = ['ok']
    for entry in diagnosis:
        if isinstance(entry, dict) and entry.get('ok') is not True:
            code = entry.get('code')
            levels.append(
                known.get(code, 'fail') if isinstance(code, int) else 'fail'
            )
    return max(levels, key=LEVELS.index)


def diagnosed_fan_faults(report: dict[str, Any]) -> set[int]:
    """The fan numbers the display's self-diagnosis reports as faulty."""
    diagnosis = report.get('self_diagnosis')
    if not isinstance(diagnosis, list):
        return set()
    return {
        DIAGNOSTIC_FAN_NUMBERS[code]
        for entry in diagnosis
        if isinstance(entry, dict)
        and isinstance(code := entry.get('code'), int)
        and code in DIAGNOSTIC_FAN_NUMBERS
    }


def temperature_readings(report: dict[str, Any]) -> list[tuple[Any, float]]:
    """``[(sensor, celsius), ...]`` for the sensors that answered."""
    temps = report.get('temperatures')
    if not isinstance(temps, list):
        return []
    return [
        (t.get('sensor'), float(t['celsius']))
        for t in temps
        if isinstance(t, dict)
        and isinstance(t.get('celsius'), int | float)
        and not isinstance(t.get('celsius'), bool)
    ]


def health_levels(report: dict[str, Any]) -> dict[str, str]:
    """``{temp_worst: level, fan_worst: level}`` from a Sharp/NEC
    snapshot, for whichever of the two it carried.

    A fault the display reports in its self-diagnosis raises the level
    even when the readings look fine; a reading past our thresholds
    still counts when the display reports nothing (many models don't
    self-diagnose temperature at all)."""
    out: dict[str, str] = {}
    temp = None
    for _, celsius in temperature_readings(report):
        temp = worse(temp, temperature_level(celsius))
    temp = worse(temp, diagnosed_level(report, DIAGNOSTIC_TEMPERATURE_LEVELS))
    if temp is not None:
        out[TEMP_WORST] = temp
    fan = None
    fans = report.get('fans')
    if isinstance(fans, list):
        for f in fans:
            if isinstance(f, dict):
                fan = worse(fan, 'ok' if f.get('ok') is True else 'fail')
    fan = worse(fan, diagnosed_level(report, DIAGNOSTIC_FAN_LEVELS))
    if fan is not None:
        out[FAN_WORST] = fan
    return out


def snapshot(r: Any) -> dict[str, int]:
    """Current counters with every field present, plus the worst levels
    (as ranks into ``LEVELS``) that have been seen."""
    raw = r.hgetall(STATS_KEY) or {}
    out: dict[str, int] = dict.fromkeys(COUNTERS, 0)
    for key, value in raw.items():
        name = _text(key)
        if name not in COUNTERS and name not in WORST_FIELDS:
            continue
        try:
            out[name] = int(value)
        except (TypeError, ValueError):
            continue
    return out


def consume(r: Any, sent: dict[str, int]) -> None:
    """Subtract the counters that were reported and clear the worst
    levels that were reported, in one MULTI/EXEC so it is all or
    nothing. Increments made since the snapshot, and a level recorded
    since then, stay for the next report."""
    pipe = r.pipeline(transaction=True)
    for name, value in sent.items():
        if name in COUNTERS and value:
            pipe.hincrby(STATS_KEY, name, -value)
    pairs: list[object] = []
    for name in WORST_FIELDS:
        if name in sent:
            pairs += [name, str(sent[name])]
    if pairs:
        pipe.eval(CLEAR_IF_UNCHANGED_SCRIPT, 1, STATS_KEY, *pairs)
    pipe.execute()


def level_name(rank: int | None) -> str:
    if rank is None or not 0 <= rank < len(LEVELS):
        return 'unknown'
    return LEVELS[rank]
