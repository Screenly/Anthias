"""Exercise redis-py's own reconnect path, without mocking its socket reads.

The test image installs redis-server. Host runs without it skip this module;
no existing Redis instance is used or modified.
"""

import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path
from time import monotonic, sleep
from typing import Any
from unittest import mock

import pytest
import redis
from redis.backoff import NoBackoff
from redis.retry import Retry

from anthias_server.settings import VIEWER_CHANNEL
from anthias_viewer.messaging import ViewerSubscriber


@pytest.fixture
def live_redis() -> Iterator[redis.Redis]:
    executable = shutil.which('redis-server')
    if executable is None:
        pytest.skip(
            'redis-server is required for the live reconnect regression'
        )
    # Unix sockets have a short path limit; pytest's task paths can exceed it.
    with tempfile.TemporaryDirectory(
        prefix='anthias-redis-test-'
    ) as directory:
        socket = str(Path(directory) / 'redis.sock')
        process = subprocess.Popen(
            [
                executable,
                '--port',
                '0',
                '--unixsocket',
                socket,
                '--save',
                '',
                '--appendonly',
                'no',
                '--loglevel',
                'warning',
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        client = redis.Redis(
            unix_socket_path=socket,
            decode_responses=True,
            socket_timeout=2,
            retry=Retry(NoBackoff(), 2),
        )
        try:
            deadline = monotonic() + 5
            while True:
                try:
                    client.ping()
                    break
                except redis.ConnectionError:
                    if process.poll() is not None or monotonic() >= deadline:
                        pytest.fail('isolated Redis failed to start')
                    sleep(0.01)
            yield client
        finally:
            client.close()
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


def test_internal_redis_reconnect_catches_up_before_command(
    live_redis: redis.Redis,
) -> None:
    applied: list[str | None] = []
    handled: list[str | None] = []
    live_redis.set('test-setting', 'before')

    def catch_up() -> None:
        applied.append(live_redis.get('test-setting'))

    subscriber = ViewerSubscriber(
        live_redis,
        {'probe': lambda _: handled.append(applied[-1])},
        on_subscribed=catch_up,
    )

    class StopSubscriber(Exception):
        pass

    with live_redis.pubsub(ignore_subscribe_messages=False) as pubsub:
        listen = pubsub.listen

        def messages() -> Iterator[dict[str, Any]]:
            # Feed actual wire acknowledgements into the consumer. There
            # is no outer run() retry or mocked ConnectionError here.
            stream = listen()
            yield next(stream)
            assert applied == ['before']
            assert live_redis.client_kill_filter(_type='pubsub') == 1
            live_redis.set('test-setting', 'while-disconnected')
            assert live_redis.publish(VIEWER_CHANNEL, 'viewer reload') == 0
            # redis-py reconnects inside listen() and re-subscribes. Its
            # new acknowledgement must trigger catch-up before dispatch.
            yield next(stream)
            assert applied == ['before', 'while-disconnected']
            assert live_redis.publish(VIEWER_CHANNEL, 'viewer probe') == 1
            yield next(stream)
            raise StopSubscriber

        with (
            mock.patch.object(
                live_redis, 'pubsub', return_value=pubsub
            ) as factory,
            mock.patch.object(pubsub, 'listen', messages),
            pytest.raises(StopSubscriber),
        ):
            subscriber.run()
        factory.assert_called_once_with(ignore_subscribe_messages=False)
    assert handled == ['while-disconnected']
