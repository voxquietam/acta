"""Lazy AI insight cards for the Dashboard, My Work and the Inbox (ADR 0047).

Same contract as :mod:`apps.web.views_ai`: each endpoint answers with the
finished card from the cache or a poller while a background thread asks
the model. The Dashboard and Inbox cards are on demand: opening the page
shows the stored answer with its age, or an "Analyse" button, and only a
click asks the model. With AI off for the server or the workspace the body is empty
and the shell goes away; otherwise a failure or an empty result leaves a
one-line note naming the card, so the reader can tell "the AI found
nothing" from "the AI did not answer". The pages render without them.
"""

from __future__ import annotations

from django.contrib.auth.decorators import login_required
from django.http import HttpResponseBadRequest
from django.shortcuts import render
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_POST

from apps.ai import insights, switch
from apps.comments.models import Comment
from apps.milestones.models import Milestone
from apps.notifications.models import Notification
from apps.tasks.models import Task
from apps.web.nav import resolve_active_workspace
from apps.web.views_ai import _answer, _empty, _note
from apps.web.views_common import _get_user_task_or_404, _user_task_qs

DASHBOARD_RANGES = {
    7,
    14,
    30,
    90,
}


def _visible(request):
    """Return the tasks the reader may see, without the list-row joins."""
    return _user_task_qs(request.user).select_related(None).prefetch_related(None)


def _tasks_by_id(ids) -> dict:
    """Load tasks for rendering, keyed by id, in one query."""
    return Task.objects.select_related("project__workspace", "assignee").in_bulk(list(ids))


@require_GET
@login_required
def dashboard_links(request):
    """Render "hidden links": tasks in different projects about the same thing.

    Args:
        request: The current request.

    Returns:
        The card, a poller, or an empty body.
    """
    workspace = resolve_active_workspace(request)
    if not switch.allowed_for(workspace) or not switch.feature_on(request.user, "dashboard"):
        return _empty()

    def ready(pairs):
        """Render the pairs the model confirmed."""
        if not pairs:
            return _note(request, title=_("Hidden links"), text=_("No hidden links between projects this time."))
        by_id = _tasks_by_id({i for p in pairs for i in (p["a"], p["b"])})
        rows = [
            {**p, "left": by_id[p["a"]], "right": by_id[p["b"]]} for p in pairs if p["a"] in by_id and p["b"] in by_id
        ]
        return render(request, "web/ai/insights/_links.html", {"rows": rows})

    return _answer(
        request,
        kind="links",
        workspace=workspace,
        build=lambda: insights.prepare_links(_visible(request), workspace=workspace, user=request.user),
        ready=ready,
        label=_("Looking for tasks that are about the same thing…"),
        title=_("Hidden links"),
        nothing=_("No open tasks in different projects look alike."),
        on_demand=_("Find open tasks in different projects that are really about the same thing."),
    )


@require_GET
@login_required
def dashboard_themes(request):
    """Render the period's work grouped into themes by meaning.

    Args:
        request: The current request (``days`` from the dashboard range).

    Returns:
        The card, a poller, or an empty body.
    """
    workspace = resolve_active_workspace(request)
    if not switch.allowed_for(workspace) or not switch.feature_on(request.user, "dashboard"):
        return _empty()
    try:
        days = int((request.GET.get("days") or "7").rstrip("d"))
    except ValueError:
        days = 7
    if days not in DASHBOARD_RANGES:
        days = 7

    def ready(value):
        """Render the themes with their counted share."""
        if not value or not value.get("themes"):
            return _note(request, title=_("What the work was about"), text=_("No clear themes in this period's work."))
        return render(request, "web/ai/insights/_themes.html", {"total": value["total"], "themes": value["themes"]})

    return _answer(
        request,
        kind="themes",
        workspace=workspace,
        build=lambda: insights.prepare_themes(_visible(request), workspace=workspace, user=request.user, days=days),
        ready=ready,
        label=_("Grouping the period's work by theme…"),
        title=_("What the work was about"),
        nothing=_("Too little work in this period to group by theme."),
        on_demand=_("Group the period's work by what it was about."),
    )


@require_GET
@login_required
def dashboard_drift(request):
    """Render each open milestone's goal against the work attached to it.

    Args:
        request: The current request.

    Returns:
        The card, a poller, or an empty body.
    """
    workspace = resolve_active_workspace(request)
    if not switch.allowed_for(workspace) or not switch.feature_on(request.user, "dashboard"):
        return _empty()

    def ready(rows):
        """Render the verdicts with their milestones."""
        if not rows:
            return _note(request, title=_("Goal vs actual work"), text=_("Nothing to compare yet."))
        by_id = Milestone.objects.filter(workspace=workspace).in_bulk([r["id"] for r in rows])
        rows = [{**r, "milestone": by_id[r["id"]]} for r in rows if r["id"] in by_id]
        return render(request, "web/ai/insights/_drift.html", {"rows": rows})

    return _answer(
        request,
        kind="drift",
        workspace=workspace,
        build=lambda: insights.prepare_drift(_visible(request), workspace=workspace, user=request.user),
        ready=ready,
        label=_("Comparing milestone goals with the work…"),
        title=_("Goal vs actual work"),
        nothing=_("No open milestone has a written goal and enough tasks to compare."),
        on_demand=_("Check whether each open milestone's work still matches its goal."),
    )


@require_GET
@login_required
def my_work_before_start(request):
    """Render "before you start": gaps and splits for the reader's next tasks.

    Args:
        request: The current request.

    Returns:
        The card, a poller, or an empty body.
    """
    workspace = resolve_active_workspace(request)
    if not switch.allowed_for(workspace) or not switch.feature_on(request.user, "before_start"):
        return _empty()
    visible = _visible(request).filter(project__workspace=workspace)

    def ready(rows):
        """Render the tasks that have something to say."""
        if not rows:
            return _note(
                request,
                title=_("Before you start"),
                text=_("Your next tasks look clear: nothing to ask and nothing to split."),
            )
        by_id = _tasks_by_id(r["id"] for r in rows)
        rows = [{**r, "task": by_id[r["id"]]} for r in rows if r["id"] in by_id]
        return render(request, "web/ai/insights/_before_start.html", {"rows": rows})

    return _answer(
        request,
        kind="start",
        workspace=workspace,
        build=lambda: insights.prepare_before_start(visible, user=request.user),
        ready=ready,
        label=_("Reading your next tasks…"),
        title=_("Before you start"),
        nothing=_("No to-do tasks of yours to read."),
    )


@require_GET
@login_required
def task_prep_fragment(request, slug_prefix, number):
    """Render "how was this done before" from similar finished tasks.

    Args:
        request: The current request.
        slug_prefix: Project prefix from the URL.
        number: Task number.

    Returns:
        The brief, a poller, or an empty body.
    """
    task = _get_user_task_or_404(request.user, slug_prefix, number)
    if not switch.enabled_for(task.project.workspace) or not switch.feature_on(request.user, "prep"):
        return _empty()
    past = [] if request.GET.get("k") else insights.past_tasks_for(task, visible=_visible(request))
    if not request.GET.get("k") and not past:
        return render(request, "web/ai/insights/_prep_none.html")

    def build():
        """Build the prompt from the past tasks found above."""
        return insights.prepare_prep(task, past, user=request.user)

    def ready(text):
        """Render the brief as formatted text."""
        if not (text or "").strip():
            return _empty()
        return render(request, "web/ai/insights/_prep.html", {"text": text})

    return _answer(
        request,
        kind="prep",
        workspace=task.project.workspace,
        build=build,
        ready=ready,
        label=_("Reading similar finished tasks…"),
    )


@require_GET
@login_required
def inbox_urgent(request):
    """Render unread notifications that are urgent by their wording.

    Args:
        request: The current request.

    Returns:
        The card, a poller, or an empty body.
    """
    workspace = resolve_active_workspace(request)
    if not switch.allowed_for(workspace) or not switch.feature_on(request.user, "inbox"):
        return _empty()
    unread = list(
        Notification.objects.filter(
            recipient=request.user,
            workspace=workspace,
            is_read=False,
            archived_at__isnull=True,
        )
        .exclude(kind=Notification.Kind.PROJECT_UPDATE)
        .select_related("actor", "task__project", "comment")
        .order_by("-created_at")[: insights.URGENT_NOTIFICATIONS],
    )

    def ready(rows):
        """Render the urgent picks with their notifications."""
        by_id = {n.pk: n for n in unread}
        rows = [{**r, "notification": by_id[r["id"]]} for r in rows or [] if r["id"] in by_id]
        if not rows:
            return _note(
                request, title=_("Urgent by the wording"), text=_("Nothing urgent among your unread messages.")
            )
        return render(request, "web/ai/insights/_urgent.html", {"rows": rows})

    return _answer(
        request,
        kind="urgent",
        workspace=workspace,
        build=lambda: insights.prepare_urgent(unread, user=request.user),
        ready=ready,
        label=_("Reading unread messages for urgency…"),
        title=_("Urgent by the wording"),
        nothing=_("No unread messages to read."),
        on_demand=_("Pick the unread messages that sound urgent."),
    )


@require_GET
@login_required
def inbox_questions(request):
    """Render comments that ask the reader's area something without tagging them.

    Args:
        request: The current request.

    Returns:
        The card, a poller, or an empty body.
    """
    workspace = resolve_active_workspace(request)
    if not switch.allowed_for(workspace) or not switch.feature_on(request.user, "inbox"):
        return _empty()
    visible = _visible(request).filter(project__workspace=workspace)
    candidates = insights.question_candidates(Comment.objects.filter(task__in=visible), user=request.user)

    def ready(rows):
        """Render the picked comments."""
        by_id = {c.pk: c for c in candidates}
        rows = [{**r, "comment": by_id[r["id"]]} for r in rows or [] if r["id"] in by_id]
        if not rows:
            return _note(request, title=_("Probably for you"), text=_("No questions in your area are waiting for you."))
        return render(request, "web/ai/insights/_questions.html", {"rows": rows})

    return _answer(
        request,
        kind="questions",
        workspace=workspace,
        build=lambda: insights.prepare_questions(candidates, user=request.user, tasks=visible),
        ready=ready,
        label=_("Looking for questions in your area…"),
        title=_("Probably for you"),
        nothing=_("No recent questions in your projects."),
        on_demand=_("Find recent questions in your area that nobody tagged you in."),
    )


@require_GET
@login_required
def inbox_decisions(request):
    """Render decisions agreed in comments that the task text does not reflect.

    Args:
        request: The current request.

    Returns:
        The card, a poller, or an empty body.
    """
    workspace = resolve_active_workspace(request)
    if not switch.allowed_for(workspace) or not switch.feature_on(request.user, "inbox"):
        return _empty()
    visible = _visible(request).filter(project__workspace=workspace)
    candidates = insights.decision_candidates(visible, user=request.user)

    def ready(rows):
        """Render the decisions with their tasks."""
        by_id = {t.pk: t for t in candidates}
        rows = [{**r, "task": by_id[r["id"]]} for r in rows or [] if r["id"] in by_id]
        if not rows:
            return _note(
                request,
                title=_("Agreed in comments, missing from the task"),
                text=_("Every decision from the comments is already in its task."),
            )
        return render(request, "web/ai/insights/_decisions.html", {"rows": rows})

    return _answer(
        request,
        kind="decisions",
        workspace=workspace,
        build=lambda: insights.prepare_decisions(candidates, user=request.user),
        ready=ready,
        label=_("Reading recent discussions…"),
        title=_("Agreed in comments, missing from the task"),
        nothing=_("No busy discussions on your tasks lately."),
        on_demand=_("Find decisions agreed in comments that the task text is missing."),
    )


SPLIT_MAX = 5


@require_POST
@login_required
def split_task(request, slug_prefix, number):
    """Create the subtasks a "before you start" split proposed, in one click.

    The titles come back from the card the reader saw; they are the
    reader's to accept, so they go through the same serializer and
    activity log as any subtask the reader would type in. Each lands in
    the parent's project with the parent's assignee.

    Args:
        request: The current request (``title`` repeated, up to five).
        slug_prefix: Project prefix of the task being split.
        number: Its number.

    Returns:
        A short "created" line, or 400 when nothing valid was sent.
    """
    from django.db import transaction

    from apps.activity.models import ActivityLog
    from apps.activity.services import log_event
    from apps.mcp.tools._shared import FakeRequest
    from apps.notifications.services import notify_task_created
    from apps.tasks.serializers import TaskSerializer

    parent = _get_user_task_or_404(request.user, slug_prefix, number)
    titles = [t.strip()[:200] for t in request.POST.getlist("title") if t.strip()][:SPLIT_MAX]
    if not titles or parent.parent_id is not None or parent.kind != Task.KIND_TASK:
        return HttpResponseBadRequest(_("Nothing to create."))
    created = []
    with transaction.atomic():
        for title in titles:
            data = {
                "project": parent.project_id,
                "title": title,
                "parent": parent.pk,
            }
            if parent.assignee_id:
                data["assignee"] = parent.assignee_id
            serializer = TaskSerializer(data=data, context={"request": FakeRequest(request.user)})
            if not serializer.is_valid():
                transaction.set_rollback(True)
                return HttpResponseBadRequest(_("Could not create the subtasks."))
            task = serializer.save(reporter=request.user)
            log_event(
                workspace=parent.project.workspace,
                project=parent.project,
                actor=request.user,
                event_type="task.created",
                target_type=ActivityLog.TARGET_TASK,
                target_id=task.id,
                payload={
                    "title": task.title,
                    "project_id": task.project_id,
                    "parent_id": parent.pk,
                },
            )
            created.append(task)
    for task in created:
        notify_task_created(task=task, actor=request.user)
    response = render(request, "web/ai/insights/_split_done.html", {"created": created})
    response["HX-Trigger"] = "acta:task-changed"
    return response
