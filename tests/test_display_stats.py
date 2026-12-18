"""The display-control figures the viewer keeps for telemetry."""

from typing import Any

import pytest

from anthias_common import display_stats


class FakeHashRedis:
    """The Redis hash commands ``display_stats`` uses, in memory."""

    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str]] = {}
        self.strings: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    def get(self, key: str) -> str | None:
        return self.strings.get(key)

    def set(self, key: str, value: Any, ex: int | None = None) -> bool:
        self.strings[key] = str(value)
        if ex is not None:
            self.ttls[key] = ex
        return True

    def pipeline(self, transaction: bool = True) -> 'FakeHashRedis':
        return self

    def execute(self) -> list[Any]:
        return []

    def hset(
        self,
        key: str,
        field: str | None = None,
        value: Any = None,
        mapping: dict[str, Any] | None = None,
    ) -> int:
        target = self.hashes.setdefault(key, {})
        items = dict(mapping or {})
        if field is not None:
            items[field] = value
        for name, item in items.items():
            target[name] = str(item)
        return len(items)

    def hget(self, key: str, field: str) -> str | None:
        return self.hashes.get(key, {}).get(field)

    def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.hashes.get(key, {}))

    def hincrby(self, key: str, field: str, amount: int) -> int:
        target = self.hashes.setdefault(key, {})
        target[field] = str(int(target.get(field, 0)) + amount)
        return int(target[field])

    def hdel(self, key: str, *fields: str) -> int:
        target = self.hashes.get(key, {})
        return sum(1 for f in fields if target.pop(f, None) is not None)

    def expire(self, key: str, ttl: int) -> bool:
        self.ttls[key] = ttl
        return True

    def eval(self, script: str, numkeys: int, *args: Any) -> int:
        """The two Lua scripts ``display_stats`` runs, step for step
        (Redis runs a script atomically)."""
        keys, argv = args[:numkeys], [str(a) for a in args[numkeys:]]
        (key,) = keys
        target = self.hashes.setdefault(key, {})
        if script == display_stats.RAISE_LEVEL_SCRIPT:
            field, rank, ttl = argv
            current = target.get(field)
            if current is None or int(current) < int(rank):
                target[field] = rank
            self.ttls[key] = int(ttl)
        elif script == display_stats.CLEAR_IF_UNCHANGED_SCRIPT:
            for field, value in zip(argv[::2], argv[1::2], strict=True):
                if target.get(field) == value:
                    del target[field]
        else:
            raise AssertionError(f'unexpected script: {script!r}')
        return 0


@pytest.fixture
def r() -> FakeHashRedis:
    return FakeHashRedis()


def test_counters_start_at_zero_and_count(r: FakeHashRedis) -> None:
    assert display_stats.snapshot(r) == dict.fromkeys(
        display_stats.COUNTERS, 0
    )
    display_stats.record(r, display_stats.SNAP_OK)
    display_stats.record(r, display_stats.SNAP_OK)
    display_stats.record(r, display_stats.ERR_BUSY)
    stats = display_stats.snapshot(r)
    assert stats[display_stats.SNAP_OK] == 2
    assert stats[display_stats.ERR_BUSY] == 1
    assert r.ttls[display_stats.STATS_KEY] == display_stats.STATS_TTL_S


def test_consume_keeps_what_arrived_after_the_snapshot(
    r: FakeHashRedis,
) -> None:
    display_stats.record(r, display_stats.POWER_OK, 3)
    display_stats.record_worst(r, display_stats.TEMP_WORST, 'warn')
    sent = display_stats.snapshot(r)
    display_stats.record(r, display_stats.POWER_OK)
    display_stats.consume(r, sent)
    after = display_stats.snapshot(r)
    assert after[display_stats.POWER_OK] == 1
    assert display_stats.TEMP_WORST not in after


def test_a_level_recorded_after_the_snapshot_survives_consume(
    r: FakeHashRedis,
) -> None:
    display_stats.record_worst(r, display_stats.TEMP_WORST, 'ok')
    display_stats.record_worst(r, display_stats.FAN_WORST, 'ok')
    sent = display_stats.snapshot(r)
    # The next poll sees a hot sensor while the telemetry POST is out.
    display_stats.record_worst(r, display_stats.TEMP_WORST, 'fail')
    display_stats.consume(r, sent)
    after = display_stats.snapshot(r)
    assert display_stats.level_name(after[display_stats.TEMP_WORST]) == (
        'fail'
    )
    # The fan level did not change, so it was reported and cleared.
    assert display_stats.FAN_WORST not in after


def test_the_worst_level_wins(r: FakeHashRedis) -> None:
    display_stats.record_worst(r, display_stats.FAN_WORST, 'ok')
    display_stats.record_worst(r, display_stats.FAN_WORST, 'fail')
    display_stats.record_worst(r, display_stats.FAN_WORST, 'warn')
    rank = display_stats.snapshot(r)[display_stats.FAN_WORST]
    assert display_stats.level_name(rank) == 'fail'


@pytest.mark.parametrize(
    ('report', 'levels'),
    [
        ({}, {}),
        (
            {
                'temperatures': [{'sensor': 1, 'celsius': 41.5}],
                'fans': [{'fan': 1, 'status': 'Normal', 'ok': True}],
            },
            {'temp_worst': 'ok', 'fan_worst': 'ok'},
        ),
        (
            {'temperatures': [{'celsius': 40}, {'celsius': 63.0}]},
            {'temp_worst': 'warn'},
        ),
        ({'temperatures': [{'celsius': 75.0}]}, {'temp_worst': 'fail'}),
        (
            {'fans': [{'ok': True}, {'ok': False}]},
            {'fan_worst': 'fail'},
        ),
        # An unsupported field is an error dict, not a list.
        ({'temperatures': {'error': 'not supported'}}, {}),
    ],
)
def test_health_levels(report: dict[str, Any], levels: dict[str, str]) -> None:
    assert display_stats.health_levels(report) == levels


@pytest.mark.parametrize(
    ('raw', 'model'),
    [
        (' ma552 ', 'MA552'),
        ('P435 (EU)', 'P435EU'),
        ('', 'unknown'),
        (None, 'unknown'),
        ('x' * 80, 'X' * 32),
    ],
)
def test_normalize_model(raw: object, model: str) -> None:
    assert display_stats.normalize_model(raw) == model


def test_normalize_firmware_takes_the_first_version() -> None:
    assert display_stats.normalize_firmware(['R1.302', 'S2.0']) == 'R1.302'
    assert display_stats.normalize_firmware([]) == 'unknown'


@pytest.mark.parametrize(
    ('target', 'kind'),
    [
        ('/dev/ttyAMA0', 'serial'),
        ('tcp://<redacted>:7142', 'tcp'),
        ('192.0.2.10', 'tcp'),
        ('', 'none'),
        ('none', 'none'),
    ],
)
def test_transport_keeps_only_the_kind(target: str, kind: str) -> None:
    assert display_stats.transport(target) == kind


@pytest.mark.parametrize(
    ('value', 'generation'),
    [('CM4', 'cm4'), ('CM3+', 'cm3+'), ('', 'none'), ('Pi 5', 'none')],
)
def test_cm_generation(value: str, generation: str) -> None:
    assert display_stats.cm_generation(value) == generation


def test_a_new_selection_keeps_the_identity_only_for_nec(
    r: FakeHashRedis,
) -> None:
    display_stats.set_selection(r, {'display_backend': 'nec'})
    display_stats.set_identity(r, 'MA552', ['R1.302'])
    display_stats.set_selection(
        r, {'display_backend': 'nec', 'serial': 'dropped'}
    )
    assert display_stats.info(r) == {
        'display_backend': 'nec',
        'nec_model': 'MA552',
        'nec_firmware': 'R1.302',
    }
    display_stats.set_selection(r, {'display_backend': 'cec'})
    assert display_stats.info(r) == {'display_backend': 'cec'}


def test_consume_is_one_transaction() -> None:
    from unittest import mock

    r = mock.Mock()
    pipe = r.pipeline.return_value
    display_stats.consume(
        r, {display_stats.SNAP_OK: 2, display_stats.TEMP_WORST: 1}
    )
    r.pipeline.assert_called_once_with(transaction=True)
    pipe.hincrby.assert_called_once_with(
        display_stats.STATS_KEY, display_stats.SNAP_OK, -2
    )
    pipe.eval.assert_called_once_with(
        display_stats.CLEAR_IF_UNCHANGED_SCRIPT,
        1,
        display_stats.STATS_KEY,
        display_stats.TEMP_WORST,
        '1',
    )
    pipe.execute.assert_called_once_with()
    r.eval.assert_not_called()


@pytest.mark.parametrize(
    ('report', 'levels'),
    [
        # The display's own fault wins over a reading that looks fine.
        (
            {
                'self_diagnosis': [{'code': 0xA0, 'ok': False}],
                'temperatures': [{'celsius': 40.0}],
            },
            {'temp_worst': 'fail'},
        ),
        (
            {'self_diagnosis': [{'code': 0xA2, 'ok': False}]},
            {'temp_worst': 'warn'},
        ),
        # A reading past the thresholds still counts when the display
        # reports nothing.
        (
            {
                'self_diagnosis': [{'code': 0x00, 'ok': True}],
                'temperatures': [{'celsius': 71.0}],
            },
            {'temp_worst': 'fail'},
        ),
        (
            {
                'self_diagnosis': [{'code': 0x81, 'ok': False}],
                'fans': [{'ok': True}],
            },
            {'fan_worst': 'fail'},
        ),
        (
            {'self_diagnosis': {'error': 'not supported'}},
            {},
        ),
    ],
)
def test_self_diagnosis_raises_health_levels(
    report: dict[str, Any], levels: dict[str, str]
) -> None:
    assert display_stats.health_levels(report) == levels
