"""Calendar sync for calls: import feeds in, an ICS feed of Acta calls out.

The "Calendar sync" modal on the Calls page lists the member's calendar
feeds for the active workspace, adds / edits / removes them, syncs one on
demand, and shows the member's personal ICS export URL. The export itself
(:func:`calls_ics_feed`) is a token-authenticated, cookie-less endpoint so
calendar apps can poll it. See docs/decisions/0043-calendar-import.md.
"""

import datetime
import secrets

from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

import icalendar

from apps.meetings.calendar_sync import FeedError, normalize_feed_url, sync_feed
from apps.meetings.models import CalendarFeed, CallsExportToken, Meeting
from apps.web.nav import resolve_active_workspace

EXPORT_PAST_WINDOW = datetime.timedelta(days=30)
EXPORT_MAX_EVENTS = 500


def _workspace_or_404(request):
    """Return the active workspace, or raise 404 when the user has none.

    Args:
        request: The current request.

    Returns:
        The active :class:`Workspace`.

    Raises:
        Http404: If the user belongs to no workspace.
    """
    workspace = resolve_active_workspace(request)
    if workspace is None:
        raise Http404
    return workspace


def _render_body(request, workspace, *, error="", message="", form_url=""):
    """Render the modal body (feeds list, add form, export URL).

    Args:
        request: The current request.
        workspace: The active workspace.
        error: Error text to show above the add form.
        message: Success text to show above the feeds list.
        form_url: URL to keep in the add form after a failed attempt.

    Returns:
        The rendered ``_calendar_sync_body.html`` response.
    """
    feeds = list(CalendarFeed.objects.filter(user=request.user, workspace=workspace))
    token = CallsExportToken.objects.filter(user=request.user, workspace=workspace).first()
    export_url = ""
    if token is not None:
        export_url = request.build_absolute_uri(reverse("web:calls_ics_feed", kwargs={"token": token.token}))
    return render(
        request,
        "web/meetings/_calendar_sync_body.html",
        {
            "workspace": workspace,
            "feeds": feeds,
            "modes": CalendarFeed.MODE_CHOICES,
            "default_mode": CalendarFeed.MODE_VIDEO_OR_COLLEAGUES,
            "export_url": export_url,
            "error": error,
            "message": message,
            "form_url": form_url,
        },
    )


def _sync_message(result) -> str:
    """Return a short human summary of a sync result.

    Args:
        result: A :class:`~apps.meetings.calendar_sync.SyncResult`.

    Returns:
        Text like "Synced: 3 new, 1 updated, 0 removed".
    """
    return _("Synced: %(c)s new, %(u)s updated, %(r)s removed") % {
        "c": result.created,
        "u": result.updated,
        "r": result.removed,
    }


def _with_refresh(response):
    """Tag a response so open call lists refetch.

    Args:
        response: The response to tag.

    Returns:
        The same response with ``HX-Trigger: acta:meeting-changed``.
    """
    response["HX-Trigger"] = "acta:meeting-changed"
    return response


@login_required
def calendar_sync_modal(request):
    """Render the Calendar sync modal for the active workspace.

    Args:
        request: GET request.

    Returns:
        The modal shell with its body.
    """
    workspace = _workspace_or_404(request)
    body = _render_body(request, workspace).content.decode()
    return render(request, "web/meetings/_calendar_sync_modal.html", {"body": body})


@login_required
@require_POST
def calendar_feed_add(request):
    """Add a calendar feed and sync it right away.

    The first sync runs inline so a wrong address is reported at once; a
    feed whose first fetch fails is not kept.

    Args:
        request: POST with ``url``, ``name``, ``mode`` and ``ignore_keywords``.

    Returns:
        The re-rendered modal body.
    """
    workspace = _workspace_or_404(request)
    raw_url = (request.POST.get("url") or "").strip()
    try:
        url = normalize_feed_url(raw_url)
    except FeedError as exc:
        return _render_body(request, workspace, error=str(exc), form_url=raw_url)
    mode = request.POST.get("mode") or CalendarFeed.MODE_VIDEO_OR_COLLEAGUES
    if mode not in dict(CalendarFeed.MODE_CHOICES):
        mode = CalendarFeed.MODE_VIDEO_OR_COLLEAGUES
    feed = CalendarFeed.objects.create(
        user=request.user,
        workspace=workspace,
        name=(request.POST.get("name") or "").strip()[:80],
        url=url,
        mode=mode,
        ignore_keywords=(request.POST.get("ignore_keywords") or "").strip(),
    )
    try:
        result = sync_feed(feed)
    except FeedError as exc:
        feed.delete()
        return _render_body(request, workspace, error=str(exc), form_url=raw_url)
    return _with_refresh(_render_body(request, workspace, message=_sync_message(result)))


@login_required
@require_POST
def calendar_feed_update(request, pk):
    """Change a feed's label, mode, ignore keywords or paused state.

    Args:
        request: POST with any of ``name``, ``mode``, ``ignore_keywords``,
            ``is_active``.
        pk: The feed id; must belong to the user and the active workspace.

    Returns:
        The re-rendered modal body.
    """
    workspace = _workspace_or_404(request)
    feed = get_object_or_404(CalendarFeed, pk=pk, user=request.user, workspace=workspace)
    if "name" in request.POST:
        feed.name = request.POST["name"].strip()[:80]
    if request.POST.get("mode") in dict(CalendarFeed.MODE_CHOICES):
        feed.mode = request.POST["mode"]
    if "ignore_keywords" in request.POST:
        feed.ignore_keywords = request.POST["ignore_keywords"].strip()
    if "is_active" in request.POST:
        feed.is_active = request.POST["is_active"] == "1"
    feed.save()
    return _render_body(request, workspace, message=_("Saved"))


@login_required
@require_POST
def calendar_feed_sync(request, pk):
    """Sync one feed now instead of waiting for the scheduled run.

    Args:
        request: POST request.
        pk: The feed id; must belong to the user and the active workspace.

    Returns:
        The re-rendered modal body with the result or the error.
    """
    workspace = _workspace_or_404(request)
    feed = get_object_or_404(
        CalendarFeed.objects.select_related("user", "workspace"),
        pk=pk,
        user=request.user,
        workspace=workspace,
    )
    try:
        result = sync_feed(feed)
    except FeedError:
        return _render_body(request, workspace)
    return _with_refresh(_render_body(request, workspace, message=_sync_message(result)))


@login_required
@require_POST
def calendar_feed_delete(request, pk):
    """Remove a feed. Calls it already imported stay in Acta.

    Args:
        request: POST request.
        pk: The feed id; must belong to the user and the active workspace.

    Returns:
        The re-rendered modal body.
    """
    workspace = _workspace_or_404(request)
    feed = get_object_or_404(CalendarFeed, pk=pk, user=request.user, workspace=workspace)
    feed.delete()
    return _render_body(request, workspace, message=_("Calendar removed. Imported calls stay."))


@login_required
@require_POST
def calls_export_rotate(request):
    """Create the member's export token, or replace it to revoke the old URL.

    Args:
        request: POST request.

    Returns:
        The re-rendered modal body showing the new URL.
    """
    workspace = _workspace_or_404(request)
    CallsExportToken.objects.update_or_create(
        user=request.user,
        workspace=workspace,
        defaults={
            "token": secrets.token_urlsafe(32),
        },
    )
    return _render_body(request, workspace)


def calls_ics_feed(request, token):
    """Serve a member's Acta calls as an ICS calendar (no session needed).

    Lists calls of the token's workspace that the member takes part in or
    logged, from 30 days back on. Calls imported from a calendar are left
    out: they already live in a calendar, so re-exporting them would show
    every such call twice.

    Args:
        request: GET request from a calendar app.
        token: The secret export token from the URL.

    Returns:
        ``text/calendar`` body.

    Raises:
        Http404: If the token is unknown or the member left the workspace.
    """
    export = get_object_or_404(CallsExportToken.objects.select_related("user", "workspace"), token=token)
    user, workspace = export.user, export.workspace
    if not workspace.memberships.filter(user=user).exists():
        raise Http404
    since = timezone.now() - EXPORT_PAST_WINDOW
    meetings = (
        Meeting.objects.filter(
            workspace=workspace,
            source=Meeting.SOURCE_MANUAL,
            happened_at__gte=since,
        )
        .filter(Q(participants=user) | Q(created_by=user))
        .distinct()
        .order_by("happened_at")[:EXPORT_MAX_EVENTS]
    )

    cal = icalendar.Calendar()
    cal.add("PRODID", "-//Acta//Calls//EN")
    cal.add("VERSION", "2.0")
    cal.add("X-WR-CALNAME", f"Acta · {workspace.name}")
    host = request.get_host().split(":")[0]
    for meeting in meetings:
        event = icalendar.Event()
        event.add("UID", f"acta-meeting-{meeting.pk}@{host}")
        event.add("SUMMARY", meeting.title)
        event.add("DTSTART", meeting.happened_at)
        event.add("DTEND", meeting.happened_at + datetime.timedelta(minutes=meeting.duration_minutes))
        event.add("DTSTAMP", meeting.updated_at)
        link = request.build_absolute_uri(reverse("web:call_detail", kwargs={"pk": meeting.pk}))
        event.add("URL", link)
        description = meeting.notes.strip()
        event.add("DESCRIPTION", f"{description}\n\n{link}" if description else link)
        cal.add_component(event)

    response = HttpResponse(cal.to_ical(), content_type="text/calendar; charset=utf-8")
    response["Content-Disposition"] = 'inline; filename="acta-calls.ics"'
    response["Cache-Control"] = "private, max-age=300"
    return response
