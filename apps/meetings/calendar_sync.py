"""Import calls from members' calendar feeds (iCal / ICS URLs).

A :class:`~apps.meetings.models.CalendarFeed` is a secret ICS address the
member pasted in settings. :func:`sync_feed` fetches it, expands recurring
events over a window around now, keeps the events that look like calls
(see :func:`is_call`) and upserts them as :class:`Meeting` rows. The rules
and trade-offs are in docs/decisions/0043-calendar-import.md.

Sync owns only the calendar facts of an imported meeting: title, start,
duration, join link, and it may add participants. Notes, tasks, project and
comments added in Acta are never overwritten.
"""

from dataclasses import dataclass, field
import datetime
import ipaddress
import logging
import re
import socket
from urllib.parse import urljoin, urlsplit, urlunsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.db import transaction
from django.utils import timezone

import httpx
import icalendar
import recurring_ical_events

from apps.activity.models import ActivityLog
from apps.activity.services import log_event
from apps.meetings.models import CalendarFeed, DismissedCalendarEvent, Meeting

logger = logging.getLogger(__name__)

PAST_WINDOW = datetime.timedelta(days=30)
FUTURE_WINDOW = datetime.timedelta(days=60)
MAX_FEED_BYTES = 10 * 1024 * 1024
FETCH_TIMEOUT = 15.0
MAX_REDIRECTS = 3
DEFAULT_DURATION_MINUTES = 30
MAX_DURATION_MINUTES = 24 * 60

VIDEO_LINK_RE = re.compile(
    r"https://(?:"
    r"(?:[\w-]+\.)?zoom\.us/(?:j|my|w|s|wc)/[^\s<>\"'\\]+"
    r"|meet\.google\.com/[a-z]{3}-[a-z]{4}-[a-z]{3}"
    r"|teams\.microsoft\.com/l/meetup-join/[^\s<>\"'\\]+"
    r"|teams\.live\.com/meet/[^\s<>\"'\\]+"
    r"|[\w-]+\.webex\.com/[^\s<>\"'\\]+"
    r"|(?:[\w-]+\.)?whereby\.com/[^\s<>\"'\\]+"
    r"|meet\.jit\.si/[^\s<>\"'\\]+"
    r"|telemost\.yandex\.(?:ru|com)/j/[^\s<>\"'\\]+"
    r")",
    re.IGNORECASE,
)

# Properties checked for a join link, most specific first: providers put the
# canonical link in their own X- property, people paste it into LOCATION,
# and DESCRIPTION is a long free text that may hold unrelated links too.
_LINK_PROPERTIES = [
    "X-GOOGLE-CONFERENCE",
    "X-MICROSOFT-SKYPETEAMSMEETINGURL",
    "X-MICROSOFT-ONLINEMEETINGCONFLINK",
    "URL",
    "LOCATION",
    "DESCRIPTION",
]


class FeedError(Exception):
    """A feed could not be fetched or parsed; the message is shown to the user."""


@dataclass
class CalendarEvent:
    """One timed occurrence read from a feed, reduced to what sync needs."""

    uid: str
    title: str
    start: datetime.datetime
    duration_minutes: int
    video_url: str = ""
    cancelled: bool = False
    transparent: bool = False
    attendees: dict[str, str] = field(default_factory=dict)
    organizer: str = ""


@dataclass
class SyncResult:
    """Counts of what one feed sync changed."""

    created: int = 0
    updated: int = 0
    removed: int = 0


def normalize_feed_url(raw: str) -> str:
    """Turn a pasted calendar address into a fetchable https/http URL.

    ``webcal://`` (what Apple and Outlook hand out) is the same feed over
    https.

    Args:
        raw: The address as pasted by the user.

    Returns:
        The URL with a ``https`` or ``http`` scheme.

    Raises:
        FeedError: If the address is not an http(s) or webcal URL.
    """
    url = (raw or "").strip()
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme in ("webcal", "webcals"):
        parts = parts._replace(scheme="https")
    elif scheme not in ("http", "https"):
        raise FeedError("Use the calendar's iCal / ICS address (https:// or webcal://).")
    if not parts.hostname:
        raise FeedError("The address has no host name.")
    return urlunsplit(parts)


def _assert_public_host(url: str) -> None:
    """Refuse URLs that resolve to a private, loopback or link-local address.

    The feed URL is user input fetched by the server, so without this check
    a member could make Acta read internal services.

    Args:
        url: An http(s) URL.

    Raises:
        FeedError: If the host does not resolve or resolves to a non-public IP.
    """
    host = urlsplit(url).hostname or ""
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise FeedError(f"Cannot resolve {host}.") from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise FeedError(f"{host} is not a public address.")


def fetch_feed(url: str) -> bytes:
    """Download an ICS feed with SSRF, size and redirect limits.

    Args:
        url: A URL already passed through :func:`normalize_feed_url`.

    Returns:
        The raw feed body.

    Raises:
        FeedError: On a network error, a non-200 answer, a body over
            ``MAX_FEED_BYTES`` or too many redirects.
    """
    current = url
    with httpx.Client(timeout=FETCH_TIMEOUT, follow_redirects=False) as client:
        for _hop in range(MAX_REDIRECTS + 1):
            if urlsplit(current).scheme not in ("http", "https"):
                raise FeedError("The calendar redirected to an unsupported address.")
            _assert_public_host(current)
            try:
                with client.stream("GET", current, headers={"Accept": "text/calendar, */*"}) as resp:
                    if resp.is_redirect:
                        current = urljoin(current, resp.headers.get("location", ""))
                        continue
                    if resp.status_code != 200:
                        raise FeedError(f"The calendar answered HTTP {resp.status_code}.")
                    chunks = []
                    size = 0
                    for chunk in resp.iter_bytes():
                        size += len(chunk)
                        if size > MAX_FEED_BYTES:
                            raise FeedError("The calendar is larger than 10 MB.")
                        chunks.append(chunk)
                    return b"".join(chunks)
            except httpx.HTTPError as exc:
                raise FeedError(f"Could not download the calendar: {exc.__class__.__name__}.") from exc
    raise FeedError("The calendar redirected too many times.")


def _email(value) -> str:
    """Return the lower-cased address of a ``mailto:`` calendar property.

    Args:
        value: An ``ATTENDEE`` / ``ORGANIZER`` value (``vCalAddress`` or str).

    Returns:
        The bare email, or ``""`` if the value is not a mailto address.
    """
    text = str(value or "").strip()
    if text.lower().startswith("mailto:"):
        text = text[7:]
    return text.lower() if "@" in text else ""


def _find_video_url(component) -> str:
    """Return the first video-call join link found in an event.

    Args:
        component: An ``icalendar`` VEVENT.

    Returns:
        The join URL, or ``""`` when the event carries none.
    """
    for prop in _LINK_PROPERTIES:
        value = component.get(prop)
        if value is None:
            continue
        values = value if isinstance(value, list) else [value]
        for item in values:
            match = VIDEO_LINK_RE.search(str(item))
            if match:
                return match.group(0).rstrip(".,;)>]")[:1000]
    return ""


def _calendar_tz(cal) -> datetime.tzinfo:
    """Return the zone floating times in this calendar should be read in.

    Args:
        cal: The parsed ``icalendar.Calendar``.

    Returns:
        ``X-WR-TIMEZONE`` when present and known, else the project zone.
    """
    name = str(cal.get("X-WR-TIMEZONE") or "").strip()
    if name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return ZoneInfo(settings.TIME_ZONE)


def parse_feed(data: bytes, window_start: datetime.datetime, window_end: datetime.datetime) -> list[CalendarEvent]:
    """Expand a feed into timed occurrences inside a window.

    All-day events are dropped: a call has a start time. A recurring
    series yields one event per occurrence, keyed ``UID#<original start>``
    so a moved occurrence keeps its identity; a one-off event is keyed by
    its bare ``UID`` so rescheduling it updates the same meeting.

    Args:
        data: Raw ICS body.
        window_start: Earliest occurrence start to return (aware).
        window_end: Latest occurrence start to return (aware).

    Returns:
        The occurrences, in feed order.

    Raises:
        FeedError: If the body is not a calendar.
    """
    try:
        cal = icalendar.Calendar.from_ical(data)
    except (ValueError, IndexError) as exc:
        raise FeedError("The address does not return an iCal calendar.") from exc
    if cal.name != "VCALENDAR":
        raise FeedError("The address does not return an iCal calendar.")
    tz = _calendar_tz(cal)
    recurring_uids = {
        str(c.get("UID"))
        for c in cal.walk("VEVENT")
        if c.get("RRULE") is not None or c.get("RECURRENCE-ID") is not None
    }

    try:
        occurrences = recurring_ical_events.of(cal).between(window_start, window_end)
    except Exception as exc:  # noqa: BLE001 — the library raises many types on malformed rules
        raise FeedError("The calendar has events Acta cannot read.") from exc

    events = []
    for comp in occurrences:
        start = comp.get("DTSTART")
        if start is None or not isinstance(start.dt, datetime.datetime):
            continue
        start_dt = start.dt if timezone.is_aware(start.dt) else start.dt.replace(tzinfo=tz)
        end = comp.get("DTEND")
        if end is not None and isinstance(end.dt, datetime.datetime):
            end_dt = end.dt if timezone.is_aware(end.dt) else end.dt.replace(tzinfo=tz)
            minutes = int((end_dt - start_dt).total_seconds() // 60)
        elif comp.get("DURATION") is not None:
            minutes = int(comp["DURATION"].dt.total_seconds() // 60)
        else:
            minutes = DEFAULT_DURATION_MINUTES
        minutes = min(max(minutes, 1), MAX_DURATION_MINUTES)

        uid = str(comp.get("UID") or "").strip()
        if not uid:
            continue
        if uid in recurring_uids:
            rid = comp.get("RECURRENCE-ID")
            original = rid.dt if rid is not None else start_dt
            if isinstance(original, datetime.datetime):
                original = original if timezone.is_aware(original) else original.replace(tzinfo=tz)
                key = original.astimezone(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            else:
                key = original.strftime("%Y%m%d")
            uid = f"{uid}#{key}"

        attendees = {}
        raw_attendees = comp.get("ATTENDEE") or []
        if not isinstance(raw_attendees, list):
            raw_attendees = [raw_attendees]
        for att in raw_attendees:
            email = _email(att)
            if email:
                params = getattr(att, "params", {}) or {}
                attendees[email] = str(params.get("PARTSTAT", "NEEDS-ACTION")).upper()

        events.append(
            CalendarEvent(
                uid=uid[:500],
                title=(str(comp.get("SUMMARY") or "").strip() or "Call")[:200],
                start=start_dt.astimezone(datetime.timezone.utc),
                duration_minutes=minutes,
                video_url=_find_video_url(comp),
                cancelled=str(comp.get("STATUS") or "").upper() == "CANCELLED",
                transparent=str(comp.get("TRANSP") or "").upper() == "TRANSPARENT",
                attendees=attendees,
                organizer=_email(comp.get("ORGANIZER")),
            )
        )
    return events


def is_call(event: CalendarEvent, feed: CalendarFeed, owner_emails: set[str], member_emails: set[str]) -> bool:
    """Decide whether a calendar occurrence should become an Acta call.

    Always skipped: cancelled events, events marked "free" (transparent),
    events the feed owner declined, and titles containing an ignore keyword.
    The feed's ``mode`` then requires a video link, a video link or another
    workspace member among the guests, or nothing more.

    Args:
        event: The occurrence.
        feed: The feed it came from (mode and keywords).
        owner_emails: Lower-cased addresses of the feed owner.
        member_emails: Lower-cased addresses of every workspace member.

    Returns:
        True when the occurrence counts as a call.
    """
    if event.cancelled or event.transparent:
        return False
    if any(event.attendees.get(e) == "DECLINED" for e in owner_emails):
        return False
    title = event.title.lower()
    if any(k in title for k in feed.keyword_list()):
        return False
    if feed.mode == CalendarFeed.MODE_ALL:
        return True
    if event.video_url:
        return True
    if feed.mode == CalendarFeed.MODE_VIDEO:
        return False
    guests = set(event.attendees) | ({event.organizer} if event.organizer else set())
    return bool((guests - owner_emails) & member_emails)


def _emails_by_user(workspace) -> dict[str, object]:
    """Map every known address of the workspace's members to the user.

    Covers the account email and the addresses allauth has on record
    (for example a Google sign-in address that differs from the account
    email).

    Args:
        workspace: The workspace.

    Returns:
        ``{lower-cased email: user}``.
    """
    from django.contrib.auth import get_user_model

    from allauth.account.models import EmailAddress

    User = get_user_model()
    users = {u.pk: u for u in User.objects.filter(workspace_memberships__workspace=workspace)}
    mapping = {u.email.lower(): u for u in users.values() if u.email}
    for addr in EmailAddress.objects.filter(user_id__in=users.keys()).only("email", "user_id"):
        mapping.setdefault(addr.email.lower(), users[addr.user_id])
    return mapping


def _is_untouched(meeting: Meeting) -> bool:
    """Return True when nobody added anything to an imported meeting in Acta.

    Only such a meeting may be removed when its event disappears from the
    calendar; one with notes, a project, linked tasks or comments stays.

    Args:
        meeting: An imported meeting.

    Returns:
        Whether removing it loses nothing a person wrote.
    """
    if meeting.notes.strip() or meeting.project_id:
        return False
    if meeting.tasks.exists():
        return False
    from apps.comments.models import Comment

    return not Comment.objects.filter(meeting=meeting).exists()


def sync_feed(feed: CalendarFeed, *, now: datetime.datetime | None = None, data: bytes | None = None) -> SyncResult:
    """Fetch one feed and upsert its calls into the feed's workspace.

    Records ``last_synced_at`` on success, or ``last_error`` and re-raises
    on failure.

    Args:
        feed: The feed to sync.
        now: Reference time; defaults to ``timezone.now()``.
        data: Pre-fetched ICS body (tests); fetched from ``feed.url`` if None.

    Returns:
        What changed.

    Raises:
        FeedError: When the feed cannot be fetched or parsed.
    """
    now = now or timezone.now()
    window_start = now - PAST_WINDOW
    window_end = now + FUTURE_WINDOW
    try:
        if data is None:
            data = fetch_feed(normalize_feed_url(feed.url))
        events = parse_feed(data, window_start, window_end)
    except FeedError as exc:
        feed.last_error = str(exc)[:500]
        feed.save(update_fields=["last_error"])
        raise

    workspace = feed.workspace
    by_email = _emails_by_user(workspace)
    owner_emails = {e for e, u in by_email.items() if u.pk == feed.user_id}
    if feed.user.email:
        owner_emails.add(feed.user.email.lower())
    member_emails = set(by_email)

    calls = {}
    for event in events:
        if is_call(event, feed, owner_emails, member_emails):
            calls.setdefault(event.uid, event)

    result = SyncResult()
    with transaction.atomic():
        dismissed = set(
            DismissedCalendarEvent.objects.filter(workspace=workspace, external_uid__in=calls).values_list(
                "external_uid", flat=True
            )
        )
        existing = {
            m.external_uid: m
            for m in Meeting.objects.filter(workspace=workspace, external_uid__in=calls).prefetch_related(
                "participants"
            )
        }
        for uid, event in calls.items():
            if uid in dismissed:
                continue
            people = {feed.user} | {by_email[e] for e in set(event.attendees) if e in by_email}
            meeting = existing.get(uid)
            if meeting is None:
                meeting = Meeting.objects.create(
                    workspace=workspace,
                    title=event.title,
                    happened_at=event.start,
                    duration_minutes=event.duration_minutes,
                    external_url=event.video_url,
                    source=Meeting.SOURCE_ICAL,
                    external_uid=uid,
                    calendar_feed=feed,
                    created_by=feed.user,
                )
                meeting.participants.set(people)
                log_event(
                    workspace=workspace,
                    actor=None,
                    event_type="meeting.created",
                    target_type=ActivityLog.TARGET_MEETING,
                    target_id=meeting.id,
                    payload={
                        "title": meeting.title,
                        "source": Meeting.SOURCE_ICAL,
                    },
                )
                result.created += 1
                continue

            calendar_facts = {
                "title": event.title,
                "happened_at": event.start,
                "duration_minutes": event.duration_minutes,
                "external_url": event.video_url,
            }
            changed = []
            for attr, value in calendar_facts.items():
                if getattr(meeting, attr) != value:
                    setattr(meeting, attr, value)
                    changed.append(attr)
            if changed:
                meeting.save(update_fields=[*changed, "updated_at"])
            missing = people - set(meeting.participants.all())
            if missing:
                meeting.participants.add(*missing)
            if changed or missing:
                log_event(
                    workspace=workspace,
                    project=meeting.project,
                    actor=None,
                    event_type="meeting.updated",
                    target_type=ActivityLog.TARGET_MEETING,
                    target_id=meeting.id,
                    payload={
                        "title": meeting.title,
                        "source": Meeting.SOURCE_ICAL,
                        "fields": changed,
                    },
                )
                result.updated += 1

        # Only future occurrences are reconciled: a past call that later fell
        # out of the feed (or the window) still happened.
        gone = Meeting.objects.filter(
            calendar_feed=feed,
            source=Meeting.SOURCE_ICAL,
            happened_at__gte=now,
            happened_at__lt=window_end,
        ).exclude(external_uid__in=calls)
        for meeting in gone:
            if not _is_untouched(meeting):
                continue
            meeting_id, title = meeting.id, meeting.title
            meeting.delete()
            log_event(
                workspace=workspace,
                actor=None,
                event_type="meeting.deleted",
                target_type=ActivityLog.TARGET_MEETING,
                target_id=meeting_id,
                payload={
                    "title": title,
                    "source": Meeting.SOURCE_ICAL,
                },
            )
            result.removed += 1

        feed.last_synced_at = timezone.now()
        feed.last_error = ""
        feed.save(update_fields=["last_synced_at", "last_error"])
    return result


def sync_all_feeds() -> None:
    """Sync every active feed; one broken feed never stops the others."""
    for feed in CalendarFeed.objects.filter(is_active=True).select_related("user", "workspace"):
        try:
            result = sync_feed(feed)
        except FeedError:
            continue
        except Exception:  # noqa: BLE001 — log and move on to the next member's feed
            logger.exception("calendar feed %s failed", feed.pk)
            CalendarFeed.objects.filter(pk=feed.pk).update(last_error="Unexpected error while syncing.")
            continue
        logger.info("calendar feed %s: %s", feed.pk, result)
