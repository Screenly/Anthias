"""Redis broker transport that survives a corrupt unacknowledged message.

kombu's redis transport keeps every message a worker has taken but not
yet acknowledged in the ``unacked`` hash. When a worker dies holding
one (a SIGKILL, an OOM kill, a power cut), the next worker to connect
puts it back on its queue: ``QoS.restore_visible`` runs from
``register_with_event_loop`` while the consumer starts, and again
periodically, and decodes each entry with ``json.loads``.

An entry that no longer decodes makes that raise, and nothing above it
catches the error. The consumer's start-up fails with ``Unrecoverable
error: JSONDecodeError(...)``, the worker exits, the container
restarts, and the same entry stops it again. Restoring is done inside
a redis transaction that is abandoned when the decode raises, so the
entry is never removed. On a Pi 3 whose redis data had a byte go bad
(Sentry ANTHIAS-6Y, ``Invalid control character``), this left the
worker unable to start, and with it every download, normalisation and
scheduled task on the device.

The message is gone either way, since its body can't be read. This
transport drops that one entry from the unacked hash and index, logs
it, and lets the worker start. Every other entry is restored as
before.
"""

from __future__ import annotations

import logging
from typing import Any

from kombu.transport import redis as kombu_redis

logger = logging.getLogger(__name__)

#: Dotted path for celery's ``broker_transport`` setting.
TRANSPORT = 'anthias_server.lib.kombu_redis:Transport'


class QoS(kombu_redis.QoS):
    def restore_by_tag(
        self, tag: Any, client: Any = None, leftmost: bool = False
    ) -> None:
        try:
            super().restore_by_tag(tag, client, leftmost)
        except ValueError as exc:
            # ``JSONDecodeError`` and ``UnicodeDecodeError`` are both
            # ``ValueError``s, as is unpacking a payload that decoded
            # to the wrong shape.
            logger.warning(
                'Dropping unacknowledged broker message %s: its stored '
                'payload is corrupt and cannot be restored (%s).',
                tag,
                exc,
            )
            # What kombu's ``_remove_from_indices`` queues, run on its
            # own now that the transaction it was part of has gone.
            channel: Any = self.channel
            with channel.conn_or_acquire(client) as conn:
                conn.pipeline().zrem(channel.unacked_index_key, tag).hdel(
                    channel.unacked_key, tag
                ).execute()


class Channel(kombu_redis.Channel):
    QoS = QoS


class Transport(kombu_redis.Transport):
    Channel = Channel
