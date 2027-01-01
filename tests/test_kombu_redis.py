"""Tests for the broker transport that survives a corrupt unacked entry.

Sentry ANTHIAS-6Y: one undecodable entry in kombu's ``unacked`` hash
stopped the celery worker every time it started.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest import mock

import pytest
from kombu import Connection

from anthias_server.lib import kombu_redis

UNACKED = 'unacked'
UNACKED_INDEX = 'unacked_index'


class _FakePipe:
    """Just enough of a redis pipeline for ``restore_by_tag``."""

    def __init__(self, stored: dict[str, bytes]) -> None:
        self.stored = stored
        self.removed: list[tuple[str, str]] = []

    def hget(self, key: str, tag: str) -> bytes | None:
        assert key == UNACKED
        return self.stored.get(tag)

    def multi(self) -> None:
        pass

    def zrem(self, key: str, tag: str) -> _FakePipe:
        self.removed.append((key, tag))
        return self

    def hdel(self, key: str, tag: str) -> _FakePipe:
        self.removed.append((key, tag))
        return self

    def execute(self) -> None:
        for _key, tag in self.removed:
            self.stored.pop(tag, None)


class _FakeClient:
    def __init__(self, stored: dict[str, bytes]) -> None:
        self.stored = stored
        self.pipes: list[_FakePipe] = []

    def _pipe(self) -> _FakePipe:
        pipe = _FakePipe(self.stored)
        self.pipes.append(pipe)
        return pipe

    def pipeline(self) -> _FakePipe:
        return self._pipe()

    def transaction(self, func: Any, *_watches: str) -> None:
        # Like redis-py: queued commands only run if ``func`` returns.
        pipe = self._pipe()
        func(pipe)
        pipe.execute()


def _qos(client: _FakeClient) -> tuple[kombu_redis.QoS, mock.Mock]:
    channel = mock.Mock(unacked_key=UNACKED, unacked_index_key=UNACKED_INDEX)

    @contextmanager
    def conn_or_acquire(_client: Any = None) -> Iterator[_FakeClient]:
        yield client

    channel.conn_or_acquire = conn_or_acquire
    return kombu_redis.QoS(channel), channel


def test_a_corrupt_entry_is_dropped_instead_of_raising(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The ANTHIAS-6Y payload: a raw control character inside a string.
    client = _FakeClient({'tag-1': b'[{"body": "a\x01b"}, "", "celery"]'})
    qos, channel = _qos(client)

    with caplog.at_level('WARNING', logger=kombu_redis.__name__):
        qos.restore_by_tag('tag-1', client)

    assert client.stored == {}
    channel._do_restore_message.assert_not_called()
    assert 'tag-1' in caplog.text


@pytest.mark.parametrize(
    'payload',
    [b'', b'\xff\xfe', b'{"not": "a triple"}', b'[1, 2]'],
)
def test_other_undecodable_payloads_are_dropped(payload: bytes) -> None:
    client = _FakeClient({'tag-1': payload})

    qos, _channel = _qos(client)
    qos.restore_by_tag('tag-1', client)

    assert client.stored == {}


def test_a_good_entry_is_still_restored() -> None:
    message = {'body': 'x', 'properties': {}}
    client = _FakeClient(
        {'tag-1': json.dumps([message, '', 'celery']).encode()}
    )
    qos, channel = _qos(client)

    qos.restore_by_tag('tag-1', client)

    channel._do_restore_message.assert_called_once()
    args = channel._do_restore_message.call_args.args
    assert args[:3] == (message, '', 'celery')
    assert client.stored == {}


def test_the_transport_uses_the_guarded_qos() -> None:
    assert kombu_redis.Transport.Channel.QoS is kombu_redis.QoS


def test_the_celery_app_connects_through_it() -> None:
    from anthias_server.celery_tasks import celery

    assert celery.conf.broker_transport == kombu_redis.TRANSPORT
    conn = celery.connection_for_write()
    try:
        assert conn.transport_cls == kombu_redis.TRANSPORT
        assert issubclass(conn.get_transport_cls(), kombu_redis.Transport)
        # Still a redis connection to the configured broker.
        assert conn.hostname
    finally:
        conn.release()


def test_a_redis_url_with_the_transport_keeps_its_host() -> None:
    conn = Connection('redis://redis:6379/0', transport=kombu_redis.TRANSPORT)
    assert conn.hostname == 'redis'
    assert conn.port == 6379
    assert conn.virtual_host == '0'
