"""The weekly email of project updates.

People who opt in (``User.update_digest``) get one email per workspace and
week, after the weekly updates are out: every project they follow in one
message, each with its status, the week's numbers and the updates posted
that week, the AI round-up on top.

The numbers are counted here from the tasks, never by a model, so the
email works the same on a server without AI; then it simply carries the
updates people wrote, or the numbers alone.
"""

from __future__ import annotations

import datetime
import logging

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.translation import gettext as _
from django.utils.translation import pgettext

from apps.common.markdown import render_markdown
from apps.projects.models import Project, ProjectUpdate, UpdateDigest, WorkspaceUpdate
from apps.tasks.models import Task

logger = logging.getLogger(__name__)

#: Hours after the weekly slot when the email goes out even if the AI
#: round-up never came (AI off or down), so a dead model never holds it back.
ROUNDUP_GRACE_HOURS = 2

#: Health order in the email: what needs attention first.
HEALTH_ORDER = [
    ProjectUpdate.OFF_TRACK,
    ProjectUpdate.AT_RISK,
    ProjectUpdate.ON_TRACK,
    ProjectUpdate.COMPLETED,
    "",
]

#: Colours of the health pill on the light email, matched to the web palette
#: (rose / amber / emerald / blue): background, text. The dark variants live
#: in the template's ``prefers-color-scheme`` block, keyed by the pill's tone.
HEALTH_COLOURS = {
    ProjectUpdate.OFF_TRACK: ("#ffe4e6", "#be123c"),
    ProjectUpdate.AT_RISK: ("#fef3c7", "#b45309"),
    ProjectUpdate.ON_TRACK: ("#d1fae5", "#047857"),
    ProjectUpdate.COMPLETED: ("#dbeafe", "#1d4ed8"),
}


def base_url() -> str:
    """Return the public origin links in the email point to."""
    return (getattr(settings, "ACTA_PUBLIC_BASE_URL", "") or "https://actaspace.com").rstrip("/")


def absolute_links(html: str, base: str, workspace) -> str:
    """Point the task chips of rendered Markdown at the full, workspace-scoped address.

    On a page, a mention links to ``/projects/HRW/12/`` and the site
    redirects; a mail client needs the origin, and the workspace avoids the
    redirect guessing between projects that share a prefix.

    Args:
        html: Rendered Markdown.
        base: The public origin.
        workspace: The workspace the tasks belong to.

    Returns:
        The HTML with absolute task links, styled inline for mail clients.
    """
    return html.replace(
        'class="acta-task-mention"',
        'class="acta-task-mention e-link" '
        'style="color:#4f46e5;text-decoration:none;font-weight:500;white-space:nowrap;"',
    ).replace('href="/projects/', f'href="{base}/{workspace.slug}/projects/')


def week_stats(projects: list, since: datetime.datetime, until: datetime.datetime, today: datetime.date) -> dict:
    """Count the week's work per project in one query.

    Args:
        projects: The projects.
        since: Start of the week.
        until: Now.
        today: Today's date, for overdue work.

    Returns:
        ``{project_id: {created, closed, cancelled, in_progress, in_review, overdue, open}}``.
    """
    open_ = Q(archived_at__isnull=True) & ~Q(status__in=[Task.STATUS_DONE, Task.STATUS_CANCELLED])
    rows = (
        Task.objects.work()
        .filter(project__in=projects)
        .values("project_id")
        .annotate(
            created=Count("id", filter=Q(created_at__gte=since, created_at__lte=until)),
            closed=Count(
                "id",
                filter=Q(status=Task.STATUS_DONE, completed_at__gte=since, completed_at__lte=until),
            ),
            cancelled=Count(
                "id",
                filter=Q(status=Task.STATUS_CANCELLED, updated_at__gte=since, updated_at__lte=until),
            ),
            in_progress=Count("id", filter=open_ & Q(status=Task.STATUS_IN_PROGRESS)),
            in_review=Count("id", filter=open_ & Q(status=Task.STATUS_IN_REVIEW)),
            overdue=Count("id", filter=open_ & Q(due_date__lt=today)),
            open=Count("id", filter=open_),
        )
        .order_by()
    )
    return {row.pop("project_id"): row for row in rows}


def week_rows(workspace, since: datetime.datetime, until: datetime.datetime, today: datetime.date) -> list[dict]:
    """Collect every project worth a place in the week's email.

    A project is in when it has an update this week or anything was
    created or closed in it. Its status is that of its latest update ever,
    so a quiet project that is off track still shows as off track.

    Args:
        workspace: The workspace.
        since: Start of the week.
        until: Now.
        today: Today's date.

    Returns:
        Rows ``{project, health, updates, stats}``, off track first.
    """
    projects = list(
        Project.objects.filter(workspace=workspace, archived=False).select_related("workspace", "lead"),
    )
    stats = week_stats(projects, since, until, today)
    updates: dict[int, list] = {}
    for update in (
        ProjectUpdate.objects.filter(project__in=projects, created_at__gte=since, created_at__lte=until)
        .select_related("author", "milestone")
        .order_by("created_at", "id")
    ):
        updates.setdefault(update.project_id, []).append(update)
    latest_health = dict(
        ProjectUpdate.objects.filter(project__in=projects)
        .order_by("project_id", "-created_at", "-id")
        .distinct("project_id")
        .values_list("project_id", "health"),
    )
    empty = {
        "created": 0,
        "closed": 0,
        "cancelled": 0,
        "in_progress": 0,
        "in_review": 0,
        "overdue": 0,
        "open": 0,
    }
    rows = []
    for project in projects:
        numbers = stats.get(project.id, empty)
        if not updates.get(project.id) and not (numbers["created"] or numbers["closed"]):
            continue
        rows.append(
            {
                "project": project,
                "health": latest_health.get(project.id, ""),
                "updates": updates.get(project.id, []),
                "stats": numbers,
            },
        )
    rows.sort(key=lambda row: (HEALTH_ORDER.index(row["health"]), row["project"].slug_prefix))
    return rows


def rows_for(user, rows: list[dict]) -> list[dict]:
    """Keep the rows ``user`` asked for and may read.

    A project that notifies only its members (a private board) reaches
    only its lead and members, whatever the person chose.

    Args:
        user: The recipient.
        rows: :func:`week_rows` output.

    Returns:
        The rows for this person.
    """
    from apps.accounts.models import User

    member_of = set(user.project_memberships.values_list("id", flat=True))

    def theirs(project) -> bool:
        """Return whether the person leads or belongs to ``project``."""
        return project.lead_id == user.id or project.id in member_of

    if user.update_digest == User.DIGEST_MINE:
        return [row for row in rows if theirs(row["project"])]
    return [row for row in rows if not row["project"].notify_members_only or theirs(row["project"])]


def _pill(health: str) -> dict:
    """Return the label, tone and inline colours of a health pill."""
    labels = dict(ProjectUpdate.HEALTH_CHOICES)
    background, text = HEALTH_COLOURS.get(health, ("#f4f4f5", "#71717a"))
    return {
        "label": str(labels.get(health, _("No status yet"))),
        "tone": health.replace("_", "-") if health in HEALTH_COLOURS else "none",
        "background": background,
        "text": text,
    }


def _stat_items(stats: dict) -> list[dict]:
    """Return a project's non-zero numbers for the email, in display order.

    Args:
        stats: The project's counts from :func:`week_stats`.

    Returns:
        ``{value, label, colour}`` per number that is not zero, so the line
        never starts with a separator or lists zeros.
    """
    items = [
        ("created", f"+{stats['created']}", _("created"), "created"),
        ("closed", stats["closed"], _("closed"), "closed"),
        ("in_progress", stats["in_progress"], pgettext("digest", "in progress"), "progress"),
        ("in_review", stats["in_review"], pgettext("digest", "in review"), "review"),
        ("overdue", stats["overdue"], _("overdue"), "overdue"),
    ]
    return [
        {
            "value": value,
            "label": label,
            "tone": tone,
        }
        for key, value, label, tone in items
        if stats[key]
    ]


def _weekday_name(weekday: int) -> str:
    """Return a weekday's name for the middle of a sentence in the active language.

    Args:
        weekday: 0 for Monday.

    Returns:
        The name, lower-cased where the language does not capitalise weekdays.
    """
    from django.utils.dates import WEEKDAYS

    name = str(WEEKDAYS[weekday])
    return name if (translation.get_language() or "en").startswith("en") else name.lower()


def preview_note(workspace, now: datetime.datetime, roundup) -> str:
    """Explain, in a preview, why the AI summary is not in the email yet.

    Args:
        workspace: The workspace.
        now: Current time.
        roundup: This week's :class:`WorkspaceUpdate`, or ``None``.

    Returns:
        One sentence for the top of the preview, or ``""`` once the
        summary is there.
    """
    from apps.ai import project_updates, switch

    if roundup is not None:
        return ""
    if not project_updates.enabled() or not switch.allowed_for(workspace):
        return _("Acta AI is off here, so the email carries the numbers and the updates people wrote, with no summary.")
    local = now.astimezone(project_updates.team_zone())
    if not project_updates.weekly_due(local):
        return _(
            "This is a preview. Acta AI writes this week's project updates and the summary on %(day)s after "
            "%(hour)s:00 (%(zone)s), and the email goes out once they are ready."
        ) % {
            "day": _weekday_name(int(getattr(settings, "ACTA_AI_UPDATES_WEEKDAY", 4))),
            "hour": int(getattr(settings, "ACTA_AI_UPDATES_HOUR", 16)),
            "zone": project_updates.team_zone().key,
        }
    return _(
        "Acta AI is writing this week's project updates and the summary now. They appear here when ready; "
        "the email waits for them up to %(hours)s hours."
    ) % {"hours": ROUNDUP_GRACE_HOURS}


def render(
    user,
    workspace,
    rows: list[dict],
    roundup,
    week_start: datetime.date,
    until: datetime.datetime,
    note: str = "",
) -> tuple:
    """Render the email for one person, in their language.

    Args:
        user: The recipient.
        workspace: The workspace.
        rows: The person's rows.
        roundup: This week's :class:`WorkspaceUpdate`, or ``None``.
        week_start: Monday of the week.
        until: Now.
        note: A line shown above everything, for previews only.

    Returns:
        ``(subject, text, html)``.
    """
    from apps.web.url_scoping import project_path

    language = getattr(user, "language", "") or settings.LANGUAGE_CODE
    with translation.override(language):
        base = base_url()
        totals = {
            key: sum(row["stats"][key] for row in rows)
            for key in [
                "created",
                "closed",
                "in_progress",
                "overdue",
            ]
        }
        projects = []
        for row in rows:
            project = row["project"]
            projects.append(
                {
                    "name": project.name,
                    "prefix": project.slug_prefix,
                    "url": f"{base}{project_path(project)}",
                    "pill": _pill(row["health"]),
                    "stats": row["stats"],
                    "stat_items": _stat_items(row["stats"]),
                    "updates": [
                        {
                            "by_ai": update.by_ai,
                            "author": update.author.display_name if update.author_id else "",
                            "kind": update.get_kind_display(),
                            "milestone": update.milestone.name if update.milestone_id else "",
                            "pill": _pill(update.health),
                            "html": absolute_links(render_markdown(update.display_body), base, workspace),
                            "text": update.display_body,
                            "date": timezone.localtime(update.created_at),
                        }
                        for update in row["updates"]
                    ],
                },
            )
        totals_tiles = [
            (totals["created"], _("Created"), "created"),
            (totals["closed"], _("Closed"), "closed"),
            (totals["in_progress"], _("In progress"), "progress"),
            (totals["overdue"], _("Overdue"), "overdue" if totals["overdue"] else "zero"),
        ]
        attention = sum(1 for row in rows if row["health"] in (ProjectUpdate.OFF_TRACK, ProjectUpdate.AT_RISK))
        context = {
            "user": user,
            "workspace": workspace,
            "week_start": week_start,
            "week_end": timezone.localtime(until).date(),
            "totals": totals,
            "totals_tiles": totals_tiles,
            "attention": attention,
            "projects": projects,
            "roundup_html": absolute_links(render_markdown(roundup.display_body), base, workspace) if roundup else "",
            "roundup_text": roundup.display_body if roundup else "",
            "inbox_url": f"{base}{reverse('web_ws:inbox', kwargs={'workspace': workspace.slug})}?tab=updates",
            "settings_url": f"{base}{reverse('accounts:settings')}#update-digest",
            "note": note,
        }
        if attention:
            subject = _("%(workspace)s this week: %(count)s project(s) need attention") % {
                "workspace": workspace.name,
                "count": attention,
            }
        else:
            subject = _("%(workspace)s this week: project updates") % {"workspace": workspace.name}
        text = render_to_string("projects/email/weekly_updates.txt", context)
        html = render_to_string("projects/email/weekly_updates.html", context)
    return subject, text, html


def recipients(workspace):
    """Return the workspace's members who asked for the weekly email."""
    from apps.accounts.models import User

    return (
        User.objects.filter(
            workspace_memberships__workspace=workspace,
            is_active=True,
        )
        .exclude(update_digest=User.DIGEST_OFF)
        .exclude(email="")
        .distinct()
        .order_by("id")
    )


def due(workspace, local: datetime.datetime) -> bool:
    """Return whether this week's email may go out now.

    After the weekly slot, once the AI round-up is written; without AI,
    or with AI failing, :data:`ROUNDUP_GRACE_HOURS` after the slot.

    Args:
        workspace: The workspace.
        local: Now, in the team's zone.

    Returns:
        True when it is time.
    """
    from apps.ai import project_updates, switch

    if not project_updates.weekly_due(local):
        return False
    if WorkspaceUpdate.objects.filter(workspace=workspace, week_start=project_updates.week_start(local)).exists():
        return True
    if not (project_updates.enabled() and switch.allowed_for(workspace)):
        return True
    slot_hour = int(getattr(settings, "ACTA_AI_UPDATES_HOUR", 16))
    weekday = int(getattr(settings, "ACTA_AI_UPDATES_WEEKDAY", 4))
    slot = project_updates.week_start_at(local) + datetime.timedelta(days=weekday, hours=slot_hour)
    return local >= slot + datetime.timedelta(hours=ROUNDUP_GRACE_HOURS)


def send_week(workspace, now: datetime.datetime | None = None) -> int:
    """Email this week's updates to everyone in ``workspace`` who asked, once.

    Args:
        workspace: The workspace.
        now: Current time.

    Returns:
        How many emails went out; 0 when the week was already sent,
        nobody asked, or nothing happened.
    """
    from apps.ai import project_updates

    now = now or timezone.now()
    local = now.astimezone(project_updates.team_zone())
    monday = project_updates.week_start(local)
    if UpdateDigest.objects.filter(workspace=workspace, week_start=monday).exists():
        return 0
    people = list(recipients(workspace))
    rows = week_rows(workspace, project_updates.week_start_at(local), now, local.date()) if people else []
    try:
        with transaction.atomic():
            digest = UpdateDigest.objects.create(workspace=workspace, week_start=monday)
    except IntegrityError:
        return 0
    roundup = WorkspaceUpdate.objects.filter(workspace=workspace, week_start=monday).first()
    sent = 0
    for person in people:
        mine = rows_for(person, rows)
        if not mine:
            continue
        subject, text, html = render(person, workspace, mine, roundup, monday, now)
        message = EmailMultiAlternatives(
            subject=subject,
            body=text,
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[person.email],
        )
        message.attach_alternative(html, "text/html")
        try:
            sent += message.send()
        except Exception:  # noqa: BLE001 — one bad address must not stop the rest
            logger.warning("weekly updates email to user %s failed", person.id, exc_info=True)
    UpdateDigest.objects.filter(pk=digest.pk).update(recipients=sent)
    return sent


def run(now: datetime.datetime | None = None) -> int:
    """Send every workspace's weekly email that is due. The scheduled entry point.

    Args:
        now: Current time; tests pin it.

    Returns:
        How many emails went out.
    """
    from apps.ai import project_updates
    from apps.workspaces.models import Workspace

    now = now or timezone.now()
    local = now.astimezone(project_updates.team_zone())
    if not project_updates.weekly_due(local):
        return 0
    sent = 0
    for workspace in Workspace.objects.order_by("id"):
        if due(workspace, local):
            sent += send_week(workspace, now=now)
    return sent


def this_week_roundup(workspace, now: datetime.datetime | None = None) -> WorkspaceUpdate | None:
    """Return the workspace's AI round-up of the current week, if it is written."""
    from apps.ai import project_updates

    local = (now or timezone.now()).astimezone(project_updates.team_zone())
    return WorkspaceUpdate.objects.filter(workspace=workspace, week_start=project_updates.week_start(local)).first()


def preview(user, workspace, now: datetime.datetime | None = None, with_note: bool = True) -> tuple:
    """Render this week's email for ``user`` as it would look now, without sending it.

    Args:
        user: The reader.
        workspace: The workspace.
        now: Current time.
        with_note: Put :func:`preview_note` on top, explaining a missing summary.

    Returns:
        ``(subject, text, html)``.
    """
    from apps.ai import project_updates

    now = now or timezone.now()
    local = now.astimezone(project_updates.team_zone())
    monday = project_updates.week_start(local)
    rows = week_rows(workspace, project_updates.week_start_at(local), now, local.date())
    if user.update_digest:
        rows = rows_for(user, rows)
    roundup = this_week_roundup(workspace, now)
    note = ""
    if with_note:
        with translation.override(getattr(user, "language", "") or settings.LANGUAGE_CODE):
            note = preview_note(workspace, now, roundup)
    return render(user, workspace, rows, roundup, monday, now, note=note)
