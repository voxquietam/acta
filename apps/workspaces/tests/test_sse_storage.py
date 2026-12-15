"""SSE event history in Redis Streams (``apps.workspaces.sse_storage``)."""

from types import SimpleNamespace

from django_eventstream.eventstream import get_events
from django_eventstream.storage import EventDoesNotExist
import fakeredis
import pytest

from apps.accounts.tests.factories import UserFactory
from apps.workspaces import sse_storage
from apps.workspaces.sse_storage import RedisStreamStorage, to_event_id, to_stream_id
from apps.workspaces.tests.factories import WorkspaceFactory


@pytest.fixture
def storage(monkeypatch):
    """A storage instance talking to an in-memory Redis."""
    monkeypatch.setattr(sse_storage, "_client", fakeredis.FakeRedis())
    return RedisStreamStorage()


def _event_request(channel, last_id):
    """Build the minimal request object ``django_eventstream.get_events`` reads.

    Args:
        channel: The one channel subscribed to.
        last_id: The client's ``Last-Event-ID`` for it, or None on first connect.

    Returns:
        A stand-in for ``EventRequest``.
    """
    return SimpleNamespace(
        channels={
            channel,
        },
        channel_last_ids={channel: str(last_id)} if last_id is not None else {},
        is_next=False,
        is_recover=False,
    )


class TestIds:
    def test_round_trip(self):
        assert to_stream_id(to_event_id(b"1797346842806-3")) == "1797346842806-3"

    def test_ids_grow_with_the_clock(self):
        assert to_event_id("1797346842806-999") < to_event_id("1797346842807-0")


class TestRedisStreamStorage:
    def test_empty_channel_is_at_zero(self, storage):
        assert storage.get_current_id("workspace-1") == 0
        assert storage.get_events("workspace-1", 0) == []

    def test_append_assigns_growing_ids(self, storage):
        first = storage.append_event("workspace-1", "task.updated", '{"n": 1}')
        second = storage.append_event("workspace-1", "task.updated", '{"n": 2}')
        assert second.id > first.id
        assert storage.get_current_id("workspace-1") == second.id

    def test_replays_what_follows_the_last_seen_id(self, storage):
        first = storage.append_event("workspace-1", "task.created", '{"n": 1}')
        storage.append_event("workspace-1", "task.updated", '{"n": 2}')
        storage.append_event("workspace-1", "task.deleted", '{"n": 3}')

        events = storage.get_events("workspace-1", first.id)

        assert [(e.type, e.data) for e in events] == [
            ("task.updated", '{"n": 2}'),
            ("task.deleted", '{"n": 3}'),
        ]

    def test_caught_up_client_gets_nothing(self, storage):
        last = storage.append_event("workspace-1", "task.updated", "{}")
        assert storage.get_events("workspace-1", last.id) == []

    def test_client_from_an_empty_channel_gets_everything(self, storage):
        storage.append_event("workspace-1", "task.updated", "{}")
        storage.append_event("workspace-1", "task.updated", "{}")
        assert len(storage.get_events("workspace-1", 0)) == 2

    def test_limit_is_respected(self, storage):
        first = storage.append_event("workspace-1", "task.updated", "{}")
        for _ in range(5):
            storage.append_event("workspace-1", "task.updated", "{}")
        assert len(storage.get_events("workspace-1", first.id, limit=3)) == 3

    def test_channels_are_independent(self, storage):
        storage.append_event("workspace-1", "task.updated", "{}")
        assert storage.get_current_id("workspace-2") == 0

    def test_unknown_id_is_a_gap(self, storage):
        """An id from the old Postgres counter matches no entry."""
        last = storage.append_event("workspace-1", "task.updated", "{}")
        with pytest.raises(EventDoesNotExist) as exc:
            storage.get_events("workspace-1", 12000)
        assert exc.value.current_id == last.id

    def test_expired_channel_is_a_gap(self, storage):
        seen = storage.append_event("workspace-1", "task.updated", "{}")
        sse_storage.get_client().delete(storage.key("workspace-1"))
        with pytest.raises(EventDoesNotExist) as exc:
            storage.get_events("workspace-1", seen.id)
        assert exc.value.current_id == 0

    def test_key_expires_after_the_replay_window(self, storage):
        storage.append_event("workspace-1", "task.updated", "{}")
        ttl = sse_storage.get_client().ttl(storage.key("workspace-1"))
        assert 0 < ttl <= storage.replay_seconds

    @pytest.mark.django_db
    def test_touches_no_database(self, storage, django_assert_num_queries):
        with django_assert_num_queries(0):
            first = storage.append_event("workspace-1", "task.updated", "{}")
            storage.append_event("workspace-1", "task.updated", "{}")
            storage.get_events("workspace-1", first.id)
            storage.get_current_id("workspace-1")


@pytest.mark.django_db
class TestReplayThroughEventstream:
    """``Last-Event-ID`` catch-up, as ``django_eventstream`` drives the storage."""

    @pytest.fixture(autouse=True)
    def _redis_storage(self, storage, settings):
        settings.EVENTSTREAM_STORAGE_CLASS = "apps.workspaces.sse_storage.RedisStreamStorage"
        self.storage = storage
        self.user = UserFactory()
        self.channel = f"workspace-{WorkspaceFactory(owner=self.user).id}"

    @pytest.fixture(autouse=True)
    def _fresh_storage_instance(self, monkeypatch):
        """``django_eventstream`` caches the storage per thread; start clean."""
        from django_eventstream import utils

        monkeypatch.setattr(utils.tlocal, "loaded", {}, raising=False)

    def test_first_connect_gets_the_current_position(self):
        last = self.storage.append_event(self.channel, "task.updated", "{}")
        resp = get_events(_event_request(self.channel, None), user=self.user)
        assert resp.channel_last_ids[self.channel] == str(last.id)
        assert resp.channel_items[self.channel] == []

    def test_reconnect_catches_up(self):
        seen = self.storage.append_event(self.channel, "task.updated", '{"n": 1}')
        self.storage.append_event(self.channel, "task.updated", '{"n": 2}')
        resp = get_events(_event_request(self.channel, seen.id), user=self.user)
        assert [e.data for e in resp.channel_items[self.channel]] == [
            '{"n": 2}',
        ]
        assert not resp.channel_reset

    def test_reconnect_past_the_window_resets(self):
        self.storage.append_event(self.channel, "task.updated", "{}")
        resp = get_events(_event_request(self.channel, 12000), user=self.user)
        assert resp.channel_reset == {
            self.channel,
        }
