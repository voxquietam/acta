"""SSE event storage on Redis Streams.

``django_eventstream`` keeps every broadcast so a reconnecting browser can
replay what it missed by ``Last-Event-ID``. Its ``DjangoModelStorage``
does that in Postgres: three to four writes per event (the event row,
the channel counter, the trim scan) and a read per stream poll. This
storage keeps the same history in one Redis Stream per channel instead,
so neither publishing nor streaming touches the database.

Ids. Redis assigns every entry an id ``<ms>-<seq>`` that only grows, even
across a Redis restart, because it comes from the clock. The event id the
browser sees is that pair packed into one integer
(``ms * ID_SEQ_FACTOR + seq``), which is what ``django_eventstream``
requires. An id from before the switch (a small Postgres counter) never
matches an entry, so such a client gets ``stream-reset`` and refetches its
page once, which is exactly what it should do.

Retention. Entries older than ``EVENTSTREAM_REPLAY_SECONDS`` are trimmed on
every append (``XADD … MINID ~``), and the whole key expires after the same
window without appends, so an idle channel leaves nothing behind. A client
whose last seen entry is gone, for whatever reason (trimmed, key expired,
evicted under ``maxmemory``, Redis restarted empty), is answered with
``stream-reset`` rather than a silent gap.

See docs/decisions/0015-real-time.md, amendment 2026-12-15.
"""

from __future__ import annotations

import threading
import time

from django.conf import settings

from django_eventstream.event import Event
from django_eventstream.storage import EventDoesNotExist, StorageBase
import redis

ID_SEQ_FACTOR = 1_000_000

KEY_PREFIX = "acta:sse:"

DEFAULT_REPLAY_SECONDS = 24 * 60 * 60

_client = None
_client_lock = threading.Lock()


def get_client() -> redis.Redis:
    """Return the process-wide Redis client for event storage.

    ``django_eventstream`` instantiates storage once per thread, and every
    open stream runs in a thread of its own. A client per instance would
    therefore open a Redis connection per tab; one shared client keeps a
    small pool for the whole process instead.

    Returns:
        A thread-safe :class:`redis.Redis` built from ``EVENTSTREAM_STORAGE_URL``.
    """
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                _client = redis.Redis.from_url(settings.EVENTSTREAM_STORAGE_URL)
    return _client


def to_event_id(stream_id: bytes | str) -> int:
    """Pack a Redis Stream entry id into the integer the browser sees.

    Args:
        stream_id: Entry id as returned by Redis, e.g. ``b"1797346842806-0"``.

    Returns:
        ``ms * ID_SEQ_FACTOR + seq``.
    """
    if isinstance(stream_id, bytes):
        stream_id = stream_id.decode()
    ms, seq = stream_id.split("-")
    return int(ms) * ID_SEQ_FACTOR + int(seq)


def to_stream_id(event_id: int) -> str:
    """Unpack a browser-facing event id into a Redis Stream entry id.

    Args:
        event_id: An id produced by :func:`to_event_id`.

    Returns:
        The ``<ms>-<seq>`` entry id.
    """
    ms, seq = divmod(event_id, ID_SEQ_FACTOR)
    return f"{ms}-{seq}"


class RedisStreamStorage(StorageBase):
    """``django_eventstream`` storage backed by one Redis Stream per channel."""

    def __init__(self):
        """Read the replay window from settings."""
        self.replay_seconds = getattr(
            settings,
            "EVENTSTREAM_REPLAY_SECONDS",
            DEFAULT_REPLAY_SECONDS,
        )

    @property
    def redis(self) -> redis.Redis:
        """The shared Redis client."""
        return get_client()

    @staticmethod
    def key(channel: str) -> str:
        """Return the Redis key holding ``channel``'s stream.

        Args:
            channel: Channel name, e.g. ``workspace-3``.

        Returns:
            The namespaced key.
        """
        return KEY_PREFIX + channel

    def append_event(self, channel: str, event_type: str, data) -> Event:
        """Store an event and return it with its id.

        Args:
            channel: Channel to append to.
            event_type: SSE event name.
            data: Payload, already JSON-encoded by ``send_event``.

        Returns:
            The stored :class:`Event`.
        """
        key = self.key(channel)
        min_ms = int(time.time() * 1000) - self.replay_seconds * 1000
        with self.redis.pipeline(transaction=True) as pipe:
            pipe.xadd(
                key,
                {
                    "type": event_type,
                    "data": data,
                },
                minid=str(min_ms),
                approximate=True,
            )
            pipe.expire(key, self.replay_seconds)
            stream_id, _ = pipe.execute()
        return Event(channel, event_type, data, id=to_event_id(stream_id))

    def get_current_id(self, channel: str) -> int:
        """Return the id of the newest event on ``channel``, or 0 if none.

        Args:
            channel: Channel name.

        Returns:
            The newest event id.
        """
        newest = self.redis.xrevrange(self.key(channel), count=1)
        return to_event_id(newest[0][0]) if newest else 0

    def get_events(self, channel: str, last_id: int, limit: int = 100) -> list[Event]:
        """Return up to ``limit`` events that follow ``last_id``.

        Args:
            channel: Channel name.
            last_id: The last event id the client has seen; 0 when it
                connected to an empty channel.
            limit: Maximum number of events to return.

        Returns:
            The events after ``last_id``, oldest first.

        Raises:
            EventDoesNotExist: If ``last_id`` is no longer stored, so the
                events between it and the oldest one kept are unknowable.
        """
        key = self.key(channel)
        with self.redis.pipeline(transaction=False) as pipe:
            pipe.xrevrange(key, count=1)
            if last_id:
                pipe.xrange(key, min=to_stream_id(last_id), count=limit + 1)
            else:
                pipe.xrange(key, count=limit)
            newest, entries = pipe.execute()

        current_id = to_event_id(newest[0][0]) if newest else 0
        if last_id == current_id:
            return []
        if last_id:
            if not entries or to_event_id(entries[0][0]) != last_id:
                raise EventDoesNotExist(f"No such event {last_id}", current_id)
            entries = entries[1:]

        return [
            Event(
                channel,
                fields[b"type"].decode(),
                fields[b"data"].decode(),
                id=to_event_id(stream_id),
            )
            for stream_id, fields in entries
        ]
