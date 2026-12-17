import datetime
from unittest import mock

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

import icalendar
import pytest

from apps.meetings import calendar_sync
from apps.meetings.calendar_sync import FeedError
from apps.meetings.models import CalendarFeed, CallsExportToken, DismissedCalendarEvent, Meeting
from apps.meetings.tests.factories import MeetingFactory
from apps.projects.tests.factories import ProjectFactory
from apps.workspaces.tests.factories import WorkspaceFactory, WorkspaceMemberFactory


def _ics_tomorrow() -> bytes:
    """One Zoom call tomorrow, as an ICS body."""
    day = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=1)
    return (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:t\r\nBEGIN:VEVENT\r\nUID:z1\r\n"
        f"DTSTART:{day:%Y%m%d}T100000Z\r\nDTEND:{day:%Y%m%d}T103000Z\r\nSUMMARY:Zoom call\r\n"
        "LOCATION:https://zoom.us/j/42\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    ).encode()


@pytest.fixture
def ws(db):
    return WorkspaceFactory()


@pytest.mark.django_db
def test_modal_renders(client, ws):
    client.force_login(ws.owner)
    resp = client.get(reverse("web:calendar_sync_modal"))
    assert resp.status_code == 200
    assert b"Calendar sync" in resp.content


@pytest.mark.django_db
def test_add_feed_syncs_and_refreshes_list(client, ws):
    client.force_login(ws.owner)
    with mock.patch.object(calendar_sync, "fetch_feed", return_value=_ics_tomorrow()):
        resp = client.post(
            reverse("web:calendar_feed_add"),
            {
                "url": "webcal://calendar.example.com/me.ics",
                "mode": "video",
            },
        )
    assert resp.status_code == 200
    assert resp["HX-Trigger"] == "acta:meeting-changed"
    feed = CalendarFeed.objects.get()
    assert feed.url == "https://calendar.example.com/me.ics"
    assert feed.workspace == ws
    meeting = Meeting.objects.get()
    assert meeting.external_url == "https://zoom.us/j/42"


@pytest.mark.django_db
def test_add_feed_failure_keeps_nothing(client, ws):
    client.force_login(ws.owner)
    with mock.patch.object(calendar_sync, "fetch_feed", side_effect=FeedError("The calendar answered HTTP 404.")):
        resp = client.post(
            reverse("web:calendar_feed_add"),
            {
                "url": "https://calendar.example.com/bad.ics",
            },
        )
    assert b"HTTP 404" in resp.content
    assert not CalendarFeed.objects.exists()


@pytest.mark.django_db
def test_cannot_touch_someone_elses_feed(client, ws):
    other = WorkspaceMemberFactory(workspace=ws).user
    feed = CalendarFeed.objects.create(user=other, workspace=ws, url="https://c.example.com/x")
    client.force_login(ws.owner)
    assert client.post(reverse("web:calendar_feed_delete", kwargs={"pk": feed.pk})).status_code == 404
    assert client.post(reverse("web:calendar_feed_sync", kwargs={"pk": feed.pk})).status_code == 404
    assert CalendarFeed.objects.filter(pk=feed.pk).exists()


@pytest.mark.django_db
def test_update_feed_settings(client, ws):
    feed = CalendarFeed.objects.create(user=ws.owner, workspace=ws, url="https://c.example.com/x")
    client.force_login(ws.owner)
    client.post(
        reverse("web:calendar_feed_update", kwargs={"pk": feed.pk}),
        {
            "name": "Work",
            "mode": "all",
            "ignore_keywords": "Lunch",
            "is_active": "0",
        },
    )
    feed.refresh_from_db()
    assert (feed.name, feed.mode, feed.ignore_keywords, feed.is_active) == ("Work", "all", "Lunch", False)


@pytest.mark.django_db
def test_deleting_imported_call_dismisses_it(client, ws):
    project = ProjectFactory(workspace=ws)
    meeting = MeetingFactory(project=project, source=Meeting.SOURCE_ICAL, external_uid="abc#1")
    client.force_login(ws.owner)
    resp = client.post(reverse("web:delete_call", kwargs={"pk": meeting.pk}))
    assert resp.status_code == 204
    assert DismissedCalendarEvent.objects.filter(workspace=ws, external_uid="abc#1").exists()


@pytest.mark.django_db
def test_export_feed(client, ws):
    client.force_login(ws.owner)
    client.post(reverse("web:calls_export_rotate"))
    token = CallsExportToken.objects.get(user=ws.owner, workspace=ws).token

    project = ProjectFactory(workspace=ws)
    soon = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=2)
    for i in range(3):
        mine = MeetingFactory(project=project, title=f"Mine {i}", happened_at=soon)
        mine.participants.add(ws.owner)
    MeetingFactory(project=project, title="Not mine", happened_at=soon)
    imported = MeetingFactory(project=project, title="From calendar", happened_at=soon, source=Meeting.SOURCE_ICAL)
    imported.participants.add(ws.owner)

    client.logout()
    url = reverse("web:calls_ics_feed", kwargs={"token": token})
    with CaptureQueriesContext(connection) as ctx:
        resp = client.get(url)
    assert resp.status_code == 200
    assert resp["Content-Type"].startswith("text/calendar")
    cal = icalendar.Calendar.from_ical(resp.content)
    titles = sorted(str(e["SUMMARY"]) for e in cal.walk("VEVENT"))
    assert titles == [
        "Mine 0",
        "Mine 1",
        "Mine 2",
    ]
    assert len(ctx.captured_queries) <= 4


@pytest.mark.django_db
def test_rotating_export_token_kills_old_url(client, ws):
    client.force_login(ws.owner)
    client.post(reverse("web:calls_export_rotate"))
    old = CallsExportToken.objects.get().token
    client.post(reverse("web:calls_export_rotate"))
    client.logout()
    assert client.get(reverse("web:calls_ics_feed", kwargs={"token": old})).status_code == 404


@pytest.mark.django_db
def test_export_feed_404_after_leaving_workspace(client, ws):
    member = WorkspaceMemberFactory(workspace=ws)
    token = CallsExportToken.objects.create(user=member.user, workspace=ws, token="t" * 20)
    member.delete()
    assert client.get(reverse("web:calls_ics_feed", kwargs={"token": token.token})).status_code == 404
