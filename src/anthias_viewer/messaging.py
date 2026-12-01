import logging
from collections.abc import Callable
from threading import Thread
from time import sleep
from typing import Any

import redis

from anthias_server.settings import VIEWER_CHANNEL

logger = logging.getLogger(__name__)


class ViewerSubscriber(Thread):
    """Background thread that listens for viewer commands on Redis pub/sub.

    On startup, retries the subscribe() call until it succeeds — the redis
    container can take a few seconds longer than the viewer to start
    accepting connections, especially on first boot. After that, if the
    connection drops mid-stream, re-subscribe with backoff instead of
    letting the thread die silently (which would leave the viewer unable
    to receive ``next``/``previous``/``stop``/``reload``/``current_asset_id``
    commands for the rest of the process lifetime).

    ``viewer-subscriber-ready`` is set once Redis acknowledges subscribe and
    cleared on disconnect. No live consumer reads it today (the
    host-side wifi-connect publisher that used to gate on it has been
    removed); kept as a generic readiness signal for any future
    publisher that needs to wait before sending.

    Pub/sub doesn't queue: a command published while this thread isn't
    subscribed (before the first subscribe, which the viewer only reaches
    after the slow webview start, or while reconnecting) is lost. For
    ``reload`` that leaves the viewer on stale settings until the next
    change. ``on_subscribed`` runs after every successful subscribe so
    the owner can catch up on whatever it may have missed.
    """

    INITIAL_RETRY_DELAY_S = 1
    MAX_RETRY_DELAY_S = 30

    def __init__(
        self,
        redis_connection: Any,
        commands: dict[str, Callable[[str | None], Any]],
        topic: str = 'viewer',
        on_subscribed: Callable[[], Any] | None = None,
    ) -> None:
        Thread.__init__(self)
        self.redis_connection = redis_connection
        self.commands = commands
        self.topic = topic
        self.on_subscribed = on_subscribed

    def run(self) -> None:
        delay = self.INITIAL_RETRY_DELAY_S
        while True:
            pubsub: Any = None
            try:
                pubsub = self.redis_connection.pubsub(
                    ignore_subscribe_messages=False
                )
                pubsub.subscribe(VIEWER_CHANNEL)

                delay = self.INITIAL_RETRY_DELAY_S

                self._consume(pubsub)
            except redis.ConnectionError:
                logger.warning(
                    'Lost Redis connection in ViewerSubscriber; '
                    'reconnecting in %ss.',
                    delay,
                )
                # Mark unready while we're disconnected so any
                # readiness-gated publisher waits instead of dropping
                # messages on the floor.
                try:
                    self.redis_connection.set(
                        'viewer-subscriber-ready', int(False)
                    )
                except redis.ConnectionError:
                    pass
                sleep(delay)
                delay = min(delay * 2, self.MAX_RETRY_DELAY_S)
            finally:
                # Release the underlying socket on every iteration —
                # otherwise repeated reconnects (e.g. a flapping redis
                # container) accumulate dead PubSub objects, each
                # holding a connection from the pool until GC.
                if pubsub is not None:
                    try:
                        pubsub.close()
                    except redis.ConnectionError:
                        pass

    def _catch_up(self) -> None:
        if self.on_subscribed is None:
            return
        try:
            self.on_subscribed()
        except Exception:
            # A failed catch-up must not take down the subscriber: it
            # would stop every later command too.
            logger.exception(
                'ViewerSubscriber catch-up after subscribe failed'
            )

    def _consume(self, pubsub: Any) -> None:
        for raw in pubsub.listen():
            if raw.get('type') == 'subscribe':
                if raw.get('channel') in (
                    VIEWER_CHANNEL,
                    VIEWER_CHANNEL.encode(),
                ):
                    # subscribe() only sends a command. The ack proves
                    # the subscription is live, including redis-py's
                    # automatic resubscriptions inside listen(). Catch
                    # up before handling any subsequent commands.
                    self.redis_connection.set(
                        'viewer-subscriber-ready', int(True)
                    )
                    self._catch_up()
                continue
            data = raw.get('data')
            if not isinstance(data, str):
                continue

            topic, _, message = data.partition(' ')
            if topic != self.topic or not message:
                continue

            command, _, parameter = message.partition('&')

            handler = self.commands.get(command, self.commands.get('unknown'))
            if handler is not None:
                handler(parameter or None)
