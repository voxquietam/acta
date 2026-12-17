import datetime
from unittest import mock

import pytest

from apps.activity.models import ActivityLog
from apps.comments.models import Comment
from apps.meetings import calendar_sync
from apps.meetings.calendar_sync import FeedError, is_call, normalize_feed_url, parse_feed, sync_feed
from apps.meetings.models import CalendarFeed, DismissedCalendarEvent, Meeting
from apps.workspaces.tests.factories import WorkspaceFactory, WorkspaceMemberFactory

NOW = datetime.datetime(2026, 12, 17, 12, 0, tzinfo=datetime.timezone.utc)
WINDOW = (
    NOW - calendar_sync.PAST_WINDOW,
    NOW + calendar_sync.FUTURE_WINDOW,
)


def ics(*events: str, extra: str = "") -> bytes:
    """Wrap VEVENT bodies into a calendar."""
    body = "".join(f"BEGIN:VEVENT\r\n{e.strip()}\r\nEND:VEVENT\r\n" for e in events)
    return f"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:test\r\n{extra}{body}END:VCALENDAR\r\n".encode()


def event(uid="e1", start="20261218T100000Z", end="20261218T104500Z", summary="Client sync", extra=""):
    """Build one VEVENT body."""
    lines = [
        f"UID:{uid}",
        f"DTSTART:{start}",
        f"DTEND:{end}",
        f"SUMMARY:{summary}",
    ]
    if extra:
        lines.append(extra.strip())
    return "\r\n".join(lines)


ZOOM = "LOCATION:https://us02web.zoom.us/j/123456789?pwd=abc"


class TestNormalizeUrl:
    def test_webcal_becomes_https(self):
        assert normalize_feed_url("webcal://p01.icloud.com/x.ics") == "https://p01.icloud.com/x.ics"

    @pytest.mark.parametrize(
        "raw",
        [
            "ftp://example.com/x.ics",
            "file:///etc/passwd",
            "not a url",
        ],
    )
    def test_rejects_other_schemes(self, raw):
        with pytest.raises(FeedError):
            normalize_feed_url(raw)


class TestSsrfGuard:
    @pytest.mark.parametrize(
        "ip",
        [
            "127.0.0.1",
            "10.0.0.5",
            "192.168.97.142",
            "169.254.169.254",
            "::1",
        ],
    )
    def test_private_addresses_refused(self, ip):
        with mock.patch.object(calendar_sync.socket, "getaddrinfo", return_value=[(0, 0, 0, "", (ip, 0))]):
            with pytest.raises(FeedError):
                calendar_sync.fetch_feed("https://calendar.example.com/x.ics")


class TestParseFeed:
    def test_timed_event_parsed(self):
        events = parse_feed(ics(event(extra=ZOOM)), *WINDOW)
        assert len(events) == 1
        e = events[0]
        assert e.uid == "e1"
        assert e.duration_minutes == 45
        assert e.start == datetime.datetime(2026, 12, 18, 10, 0, tzinfo=datetime.timezone.utc)
        assert e.video_url == "https://us02web.zoom.us/j/123456789?pwd=abc"

    def test_all_day_event_dropped(self):
        body = "UID:ad\r\nDTSTART;VALUE=DATE:20261218\r\nSUMMARY:Holiday"
        assert parse_feed(ics(body), *WINDOW) == []

    def test_recurring_series_expands_with_stable_keys(self):
        series = event(uid="s1", start="20261215T090000Z", end="20261215T091500Z", extra="RRULE:FREQ=WEEKLY;COUNT=3")
        moved = event(
            uid="s1",
            start="20261222T110000Z",
            end="20261222T111500Z",
            summary="Standup (moved)",
            extra="RECURRENCE-ID:20261222T090000Z",
        )
        events = parse_feed(ics(series, moved), *WINDOW)
        keys = sorted(e.uid for e in events)
        assert keys == [
            "s1#20261215T090000Z",
            "s1#20261222T090000Z",
            "s1#20261229T090000Z",
        ]
        moved_event = next(e for e in events if e.uid == "s1#20261222T090000Z")
        assert moved_event.start.hour == 11

    def test_floating_time_uses_calendar_zone(self):
        body = "UID:f1\r\nDTSTART:20261218T100000\r\nDTEND:20261218T110000\r\nSUMMARY:Float"
        events = parse_feed(ics(body, extra="X-WR-TIMEZONE:Europe/Kiev\r\n"), *WINDOW)
        assert events[0].start == datetime.datetime(2026, 12, 18, 8, 0, tzinfo=datetime.timezone.utc)

    def test_google_meet_found_in_conference_property(self):
        e = parse_feed(ics(event(extra="X-GOOGLE-CONFERENCE:https://meet.google.com/abc-defg-hij")), *WINDOW)[0]
        assert e.video_url == "https://meet.google.com/abc-defg-hij"

    def test_attendees_and_partstat(self):
        extra = "ATTENDEE;PARTSTAT=DECLINED:mailto:Me@Example.com\r\nORGANIZER:mailto:boss@example.com"
        e = parse_feed(ics(event(extra=extra)), *WINDOW)[0]
        assert e.attendees == {"me@example.com": "DECLINED"}
        assert e.organizer == "boss@example.com"

    def test_garbage_raises_feed_error(self):
        with pytest.raises(FeedError):
            parse_feed(b"<html>login</html>", *WINDOW)


class TestIsCall:
    def _feed(self, mode=CalendarFeed.MODE_VIDEO_OR_COLLEAGUES, keywords=""):
        return CalendarFeed(mode=mode, ignore_keywords=keywords)

    def _event(self, **kw):
        base = {
            "uid": "x",
            "title": "Sync",
            "start": NOW,
            "duration_minutes": 30,
        }
        base.update(kw)
        return calendar_sync.CalendarEvent(**base)

    def test_video_link_is_a_call(self):
        assert is_call(self._event(video_url="https://zoom.us/j/1"), self._feed(), {"me@x"}, {"me@x"})

    def test_colleague_guest_is_a_call(self):
        e = self._event(attendees={"me@x": "ACCEPTED", "kate@x": "ACCEPTED"})
        assert is_call(e, self._feed(), {"me@x"}, {"me@x", "kate@x"})

    def test_private_event_is_not_a_call(self):
        assert not is_call(self._event(title="Dentist"), self._feed(), {"me@x"}, {"me@x", "kate@x"})

    def test_video_only_mode_ignores_colleagues(self):
        e = self._event(attendees={"kate@x": "ACCEPTED"})
        assert not is_call(e, self._feed(CalendarFeed.MODE_VIDEO), {"me@x"}, {"me@x", "kate@x"})

    def test_all_mode_takes_plain_events(self):
        assert is_call(self._event(), self._feed(CalendarFeed.MODE_ALL), {"me@x"}, set())

    @pytest.mark.parametrize(
        "kw",
        [
            {"cancelled": True},
            {"transparent": True},
            {"attendees": {"me@x": "DECLINED"}},
            {"title": "Focus time with team"},
        ],
    )
    def test_always_skipped(self, kw):
        e = self._event(video_url="https://zoom.us/j/1", **kw)
        assert not is_call(e, self._feed(CalendarFeed.MODE_ALL, keywords="focus time"), {"me@x"}, {"me@x"})


@pytest.fixture
def feed(db):
    ws = WorkspaceFactory()
    return CalendarFeed.objects.create(user=ws.owner, workspace=ws, url="https://calendar.example.com/x.ics")


@pytest.mark.django_db
class TestSyncFeed:
    def test_creates_meeting_with_participants(self, feed):
        colleague = WorkspaceMemberFactory(workspace=feed.workspace).user
        extra = f"ATTENDEE:mailto:{colleague.email}\r\nATTENDEE:mailto:stranger@else.com"
        result = sync_feed(feed, now=NOW, data=ics(event(extra=extra)))
        assert result.created == 1
        m = Meeting.objects.get()
        assert m.source == Meeting.SOURCE_ICAL
        assert m.external_uid == "e1"
        assert m.duration_minutes == 45
        assert m.calendar_feed == feed
        assert set(m.participants.all()) == {feed.user, colleague}
        assert ActivityLog.objects.filter(event_type="meeting.created", target_id=m.id).exists()
        feed.refresh_from_db()
        assert feed.last_synced_at is not None
        assert feed.last_error == ""

    def test_resync_is_idempotent(self, feed):
        data = ics(event(extra=ZOOM))
        sync_feed(feed, now=NOW, data=data)
        result = sync_feed(feed, now=NOW, data=data)
        assert (result.created, result.updated, result.removed) == (0, 0, 0)
        assert Meeting.objects.count() == 1

    def test_reschedule_updates_but_keeps_acta_fields(self, feed):
        sync_feed(feed, now=NOW, data=ics(event(extra=ZOOM)))
        m = Meeting.objects.get()
        m.notes = "Agreed on scope"
        m.save()
        result = sync_feed(
            feed,
            now=NOW,
            data=ics(event(start="20261219T100000Z", end="20261219T110000Z", summary="Renamed", extra=ZOOM)),
        )
        assert result.updated == 1
        m.refresh_from_db()
        assert m.title == "Renamed"
        assert m.duration_minutes == 60
        assert m.happened_at.day == 19
        assert m.notes == "Agreed on scope"

    def test_dedupes_across_members(self, feed):
        colleague = WorkspaceMemberFactory(workspace=feed.workspace).user
        other = CalendarFeed.objects.create(user=colleague, workspace=feed.workspace, url="https://c.example.com/y")
        data = ics(event(extra=f"{ZOOM}\r\nATTENDEE:mailto:{feed.user.email}\r\nATTENDEE:mailto:{colleague.email}"))
        sync_feed(feed, now=NOW, data=data)
        sync_feed(other, now=NOW, data=data)
        assert Meeting.objects.count() == 1
        assert set(Meeting.objects.get().participants.all()) == {feed.user, colleague}

    def test_cancelled_future_event_removed_when_untouched(self, feed):
        sync_feed(feed, now=NOW, data=ics(event(extra=ZOOM)))
        result = sync_feed(feed, now=NOW, data=ics(event(extra=f"{ZOOM}\r\nSTATUS:CANCELLED")))
        assert result.removed == 1
        assert not Meeting.objects.exists()

    def test_vanished_event_with_notes_is_kept(self, feed):
        sync_feed(feed, now=NOW, data=ics(event(extra=ZOOM)))
        Meeting.objects.update(notes="keep me")
        result = sync_feed(feed, now=NOW, data=ics())
        assert result.removed == 0
        assert Meeting.objects.count() == 1

    def test_vanished_event_with_comment_is_kept(self, feed):
        sync_feed(feed, now=NOW, data=ics(event(extra=ZOOM)))
        Comment.objects.create(meeting=Meeting.objects.get(), author=feed.user, body="hi")
        assert sync_feed(feed, now=NOW, data=ics()).removed == 0

    def test_past_meetings_never_removed(self, feed):
        past = event(start="20261215T100000Z", end="20261215T103000Z", extra=ZOOM)
        sync_feed(feed, now=NOW, data=ics(past))
        assert sync_feed(feed, now=NOW, data=ics()).removed == 0

    def test_imports_calls_from_the_last_month(self, feed):
        nine_days_ago = event(start="20261208T131000Z", end="20261208T141000Z", extra=ZOOM)
        assert sync_feed(feed, now=NOW, data=ics(nine_days_ago)).created == 1

    def test_dismissed_event_not_reimported(self, feed):
        DismissedCalendarEvent.objects.create(workspace=feed.workspace, external_uid="e1")
        assert sync_feed(feed, now=NOW, data=ics(event(extra=ZOOM))).created == 0

    def test_private_events_not_imported(self, feed):
        sync_feed(feed, now=NOW, data=ics(event(summary="Dentist")))
        assert not Meeting.objects.exists()

    def test_error_recorded(self, feed):
        with pytest.raises(FeedError):
            sync_feed(feed, now=NOW, data=b"nope")
        feed.refresh_from_db()
        assert feed.last_error

    def test_sync_all_survives_a_broken_feed(self, feed):
        good = CalendarFeed.objects.create(user=feed.user, workspace=feed.workspace, url="https://ok.example.com/")

        tomorrow = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=1)
        start = tomorrow.strftime("%Y%m%dT100000Z")
        end = tomorrow.strftime("%Y%m%dT103000Z")

        def fake_fetch(url):
            if "ok.example.com" in url:
                return ics(event(start=start, end=end, extra=ZOOM))
            raise FeedError("boom")

        with mock.patch.object(calendar_sync, "fetch_feed", side_effect=fake_fetch):
            calendar_sync.sync_all_feeds()
        feed.refresh_from_db()
        good.refresh_from_db()
        assert feed.last_error == "boom"
        assert good.last_synced_at is not None
