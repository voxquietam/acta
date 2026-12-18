"""Inbox (notifications) page and its HTMX endpoints."""

import datetime

from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db.models import Count, Q
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404
from django.template.loader import render_to_string
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.views.generic import TemplateView

from apps.notifications.models import Notification
from apps.projects.models import Project, ProjectUpdate, WorkspaceUpdate
from apps.web.nav import resolve_active_workspace
from apps.web.views_comments import _attach_update_reactions, _attach_update_thread_reactions
from apps.web.views_common import _is_htmx_partial, _is_workspace_admin
from apps.web.views_projects import _can_modify_update

# ---------------------------------------------------------------------
# Inbox (notifications)
# ---------------------------------------------------------------------

_INBOX_FILTERS = {
    "all",
    "unread",
    "mentions",
    "assigned",
    "due",
    "comments",
    "announcements",
}


_INBOX_FILTER_KINDS = {
    "mentions": Notification.Kind.MENTION,
    "assigned": Notification.Kind.ASSIGNED,
    "due": Notification.Kind.DUE,
    "comments": Notification.Kind.COMMENT,
    "announcements": Notification.Kind.ANNOUNCEMENT,
}


_INBOX_PAGE_SIZE = 100


def _inbox_base_qs(user):
    """Active (non-archived) Notifications-tab notifications, render-ready.

    Scoped to the user's active workspace (``user.active_workspace_id``):
    the inbox only shows notifications for the workspace the user is
    currently in. Callers that depend on a freshly-resolved active
    workspace (the inbox views) call ``resolve_active_workspace`` first so
    the in-memory ``user.active_workspace_id`` is valid here.

    Excludes ``PROJECT_UPDATE``: "X posted an update" is already surfaced
    by the dedicated Updates tab (read straight from ``ProjectUpdate``),
    so listing it here too would duplicate it. Filtering at the base qs
    drops it from the list *and* the filter-chip counts in one place; the
    sidebar badge is kept in sync by the matching exclude in
    :func:`inbox_unread_count` / ``notifications.services._unread_count``.
    The rows are still created (a future "unread updates" indicator can
    use them) — they're just invisible in the Notifications tab.

    Args:
        user: The recipient :class:`User`.

    Returns:
        A queryset with the FK chain the row/preview templates read
        eager-loaded (``task__project``, ``actor``, ``comment``).
    """
    return (
        Notification.objects.filter(
            recipient=user,
            archived_at__isnull=True,
            workspace_id=user.active_workspace_id,
        )
        .exclude(kind=Notification.Kind.PROJECT_UPDATE)
        .select_related(
            "task__project__workspace",
            "actor",
            "comment",
            "meeting",
        )
        .order_by("-created_at", "-id")
    )


def _inbox_filtered_qs(user, filter_key):
    """Apply one inbox filter chip to the base queryset.

    Args:
        user: The recipient :class:`User`.
        filter_key: One of :data:`_INBOX_FILTERS`.

    Returns:
        The filtered notification queryset.
    """
    qs = _inbox_base_qs(user)
    if filter_key == "unread":
        return qs.filter(is_read=False)
    kind = _INBOX_FILTER_KINDS.get(filter_key)
    if kind is not None:
        return qs.filter(kind=kind)
    return qs


def _inbox_counts(user):
    """Return chip counts for the inbox filter row in a single query.

    Args:
        user: The recipient :class:`User`.

    Returns:
        A dict with ``all`` / ``unread`` / ``mentions`` / ``assigned`` /
        ``due`` / ``comments`` / ``announcements`` integer counts over
        active notifications.
    """
    return _inbox_base_qs(user).aggregate(
        all=Count("id"),
        unread=Count("id", filter=Q(is_read=False)),
        mentions=Count("id", filter=Q(kind=Notification.Kind.MENTION)),
        assigned=Count("id", filter=Q(kind=Notification.Kind.ASSIGNED)),
        due=Count("id", filter=Q(kind=Notification.Kind.DUE)),
        comments=Count("id", filter=Q(kind=Notification.Kind.COMMENT)),
        announcements=Count("id", filter=Q(kind=Notification.Kind.ANNOUNCEMENT)),
    )


def inbox_unread_count(user):
    """Return the active unread notification count for the sidebar badge.

    Scoped to the user's active workspace and mirrors
    :func:`_inbox_base_qs`'s ``PROJECT_UPDATE`` exclude, so the badge
    counts exactly what the Notifications tab will show.

    Args:
        user: The recipient :class:`User`.

    Returns:
        The number of non-archived, unread notifications in the active
        workspace (excluding project updates).
    """
    return (
        Notification.objects.filter(
            recipient=user,
            archived_at__isnull=True,
            is_read=False,
            workspace_id=user.active_workspace_id,
        )
        .exclude(kind=Notification.Kind.PROJECT_UPDATE)
        .count()
    )


def _inbox_badge_oob(user):
    """Render the sidebar unread badge as an out-of-band swap fragment.

    Args:
        user: The recipient :class:`User`.

    Returns:
        Rendered HTML for ``#inbox-badge`` with ``hx-swap-oob`` set.
    """
    return render_to_string(
        "web/_inbox_badge.html",
        {
            "inbox_unread": inbox_unread_count(user),
            "oob": True,
        },
    )


def _notification_row_oob(notification):
    """Render a single notification row as an out-of-band swap fragment.

    Args:
        notification: The :class:`Notification` to re-render.

    Returns:
        Rendered ``_notification_row.html`` with ``hx-swap-oob`` set.
    """
    return render_to_string(
        "web/_notification_row.html",
        {
            "n": notification,
            "oob": True,
        },
    )


def _get_user_notification_or_404(user, pk):
    """Fetch a notification owned by the user, or raise 404.

    Args:
        user: The recipient :class:`User`.
        pk: Notification primary key.

    Returns:
        The :class:`Notification` instance.
    """
    return get_object_or_404(
        Notification.objects.select_related(
            "task__project__workspace",
            "actor",
            "comment",
            "project_update__project",
            "meeting",
        ),
        pk=pk,
        recipient=user,
    )


class InboxView(LoginRequiredMixin, TemplateView):
    """The user's notification inbox at ``/inbox/``.

    Renders the Notifications tab of the split-pane inbox: filter chips,
    a scrollable notification list, and a preview pane. Filter chip
    clicks swap only the list fragment over HTMX; a cold load returns
    the full page.
    """

    def get_template_names(self):
        """Full page on cold load, list fragment for HTMX filter swaps."""
        if _is_htmx_partial(self.request):
            if self.request.GET.get("tab") == "updates":
                return ["web/_inbox_updates_list.html"]
            return ["web/_inbox_list.html"]
        return ["web/inbox.html"]

    def get_context_data(self, **kwargs):
        """Build the active tab (Notifications / Updates) + its split panes."""
        ctx = super().get_context_data(**kwargs)
        user = self.request.user
        # Resolve the active workspace first so the in-memory
        # ``user.active_workspace_id`` the inbox helpers scope by is valid.
        active = resolve_active_workspace(self.request)
        tab = self.request.GET.get("tab", "notifications")
        if tab not in {"notifications", "updates"}:
            tab = "notifications"

        # Project strip (shared with My Work via ``_project_strip.html``):
        # ``project`` / ``xproject`` carry project IDs to include / exclude.
        # Applies to both tabs — notifications via their task's project,
        # updates via the update's project.
        params = self.request.GET
        selected_projects = {int(p) for p in params.getlist("project") if p.isdigit()}
        excluded_projects = {int(p) for p in params.getlist("xproject") if p.isdigit()}
        # The strip only offers projects that actually have something on the
        # active tab — notifications for this user, or project updates —
        # so you can't filter to a project with nothing to show.
        available_qs = Project.objects.filter(workspace=active) if active else Project.objects.none()
        if tab == "updates":
            available_qs = available_qs.filter(updates__isnull=False)
        else:
            available_qs = available_qs.filter(
                tasks__notifications__recipient=user,
                tasks__notifications__archived_at__isnull=True,
            )
        available_projects = list(
            available_qs.select_related("workspace").order_by("workspace__name", "name").distinct()
        )

        counts = _inbox_counts(user)
        updates_qs = (
            ProjectUpdate.objects.filter(project__workspace=active).select_related("project", "author", "milestone")
            if active
            else ProjectUpdate.objects.none()
        )
        ctx.update(
            active_tab=tab,
            inbox_counts=counts,
            inbox_unread=counts["unread"],
            updates_count=updates_qs.count(),
            available_projects=available_projects,
            selected_projects=selected_projects,
            excluded_projects=excluded_projects,
            can_announce=bool(
                active and (_is_workspace_admin(user.id, active.id) or active.allow_member_announcements)
            ),
        )

        if tab == "updates":
            health_keys = dict(ProjectUpdate.HEALTH_CHOICES)
            selected_health = (self.request.GET.get("health") or "").strip()
            if selected_health not in health_keys:
                selected_health = ""
            filtered = updates_qs
            if selected_health:
                filtered = filtered.filter(health=selected_health)
            if selected_projects:
                filtered = filtered.filter(project_id__in=selected_projects)
            if excluded_projects:
                filtered = filtered.exclude(project_id__in=excluded_projects)
            updates = list(filtered.order_by("-created_at", "-id")[:_INBOX_PAGE_SIZE])
            sel_pk = self.request.GET.get("selected")
            selected_update = None
            if sel_pk:
                selected_update = next((u for u in updates if str(u.pk) == sel_pk), None)
            if selected_update is None and updates:
                selected_update = updates[0]
            if selected_update is not None:
                _attach_update_reactions([selected_update], user.id)
                _attach_update_thread_reactions(selected_update, user.id)
                selected_update.can_modify = _can_modify_update(user, selected_update)
            roundup = None
            if active and not (selected_health or selected_projects or excluded_projects):
                roundup = (
                    WorkspaceUpdate.objects.filter(
                        workspace=active,
                        created_at__gte=timezone.now() - datetime.timedelta(days=7),
                    )
                    .order_by("-week_start")
                    .first()
                )
            ctx.update(
                roundup=roundup,
                updates=updates,
                selected_update=selected_update,
                health_labels=health_keys,
                health_choices=ProjectUpdate.HEALTH_CHOICES,
                update_health=selected_health,
            )
        else:
            filter_key = self.request.GET.get("filter", "all")
            if filter_key not in _INBOX_FILTERS:
                filter_key = "all"
            qs = _inbox_filtered_qs(user, filter_key)
            # A notification belongs to a project via its task OR (for
            # project-update notifications) via the update's project.
            if selected_projects:
                qs = qs.filter(
                    Q(task__project_id__in=selected_projects) | Q(project_update__project_id__in=selected_projects)
                )
            if excluded_projects:
                qs = qs.exclude(task__project_id__in=excluded_projects).exclude(
                    project_update__project_id__in=excluded_projects
                )
            notifications = list(qs[:_INBOX_PAGE_SIZE])
            selected = None
            sel_pk = self.request.GET.get("selected")
            if sel_pk:
                selected = next((n for n in notifications if str(n.pk) == sel_pk), None)
            ctx.update(
                notifications=notifications,
                inbox_filter=filter_key,
                selected_notification=selected,
            )
        return ctx


@require_POST
@login_required
def open_notification(request, pk):
    """Mark a notification read and return its preview pane.

    Returns the preview fragment for the main target, plus out-of-band
    swaps for the (now-read) row and the sidebar unread badge.

    Args:
        request: The current request.
        pk: Notification primary key.

    Returns:
        Rendered ``_inbox_preview.html`` + OOB row + OOB badge.
    """
    notification = _get_user_notification_or_404(request.user, pk)
    notification.mark_read()
    html = render_to_string("web/_inbox_preview.html", {"selected_notification": notification})
    html += _notification_row_oob(notification)
    html += _inbox_badge_oob(request.user)
    return HttpResponse(html)


@require_POST
@login_required
def set_notification_read(request, pk):
    """Toggle a notification's read state; return OOB row + badge.

    The ``read`` POST field decides direction (``"1"`` → read,
    otherwise unread).

    Args:
        request: The current request carrying a ``read`` field.
        pk: Notification primary key.

    Returns:
        OOB row fragment + OOB badge fragment.
    """
    notification = _get_user_notification_or_404(request.user, pk)
    if request.POST.get("read") == "1":
        notification.mark_read()
    else:
        notification.mark_unread()
    html = _notification_row_oob(notification)
    html += _inbox_badge_oob(request.user)
    return HttpResponse(html)


@require_POST
@login_required
def archive_notification(request, pk):
    """Archive a notification out of the inbox.

    The triggering row targets itself with an ``outerHTML`` swap, so the
    empty body removes it; the sidebar badge updates out of band.

    Args:
        request: The current request.
        pk: Notification primary key.

    Returns:
        An empty body (row removed) + OOB badge fragment.
    """
    notification = _get_user_notification_or_404(request.user, pk)
    notification.archived_at = timezone.now()
    notification.save(
        update_fields=[
            "archived_at",
        ],
    )
    return HttpResponse(_inbox_badge_oob(request.user))


@require_POST
@login_required
def bulk_notifications(request):
    """Apply a bulk action to selected notifications, re-render the list.

    The ``action`` field is one of ``read`` / ``unread`` / ``archive``;
    ``ids`` is a repeated form field of notification primary keys. Scoped
    to the requesting user — foreign ids are silently ignored.

    Args:
        request: The current request carrying ``action`` + ``ids``.

    Returns:
        Re-rendered ``_inbox_list.html`` + OOB badge fragment.
    """
    action = request.POST.get("action")
    ids = request.POST.getlist("ids")
    qs = Notification.objects.filter(recipient=request.user, pk__in=ids)
    if action == "read":
        qs.update(is_read=True, read_at=timezone.now())
    elif action == "unread":
        qs.update(is_read=False, read_at=None)
    elif action == "archive":
        qs.update(archived_at=timezone.now())
    else:
        return HttpResponseBadRequest("invalid action")
    return _render_inbox_list(request)


@require_POST
@login_required
def read_all_notifications(request):
    """Mark every active notification read, re-render the list.

    Args:
        request: The current request.

    Returns:
        Re-rendered ``_inbox_list.html`` + OOB badge fragment.
    """
    active = resolve_active_workspace(request)
    Notification.objects.filter(
        recipient=request.user,
        archived_at__isnull=True,
        is_read=False,
        workspace=active,
    ).update(is_read=True, read_at=timezone.now())
    return _render_inbox_list(request)


def _render_inbox_list(request):
    """Render the inbox list fragment for the current filter + OOB badge.

    Args:
        request: The current request (reads ``?filter=``).

    Returns:
        Rendered ``_inbox_list.html`` + OOB badge fragment.
    """
    user = request.user
    resolve_active_workspace(request)  # ensure active_workspace_id is valid for scoping
    filter_key = request.GET.get("filter", "all")
    if filter_key not in _INBOX_FILTERS:
        filter_key = "all"
    notifications = list(_inbox_filtered_qs(user, filter_key)[:_INBOX_PAGE_SIZE])
    counts = _inbox_counts(user)
    html = render_to_string(
        "web/_inbox_list.html",
        {
            "notifications": notifications,
            "inbox_filter": filter_key,
            "inbox_counts": counts,
            "inbox_unread": counts["unread"],
        },
        request=request,
    )
    html += _inbox_badge_oob(user)
    return HttpResponse(html)


@login_required
def inbox_update_preview(request, pk):
    """Render the preview pane for one project update (inbox Updates tab).

    Args:
        request: The current request.
        pk: ProjectUpdate primary key.

    Returns:
        Rendered ``_inbox_update_preview.html`` for the selected update,
        scoped to the user's workspaces (404 otherwise).
    """
    update = get_object_or_404(
        ProjectUpdate.objects.select_related("project", "author", "milestone").filter(
            project__workspace__memberships__user=request.user,
        ),
        pk=pk,
    )
    _attach_update_reactions([update], request.user.id)
    _attach_update_thread_reactions(update, request.user.id)
    update.can_modify = _can_modify_update(request.user, update)
    return HttpResponse(
        render_to_string(
            "web/_inbox_update_preview.html",
            {
                "selected_update": update,
                "health_labels": dict(ProjectUpdate.HEALTH_CHOICES),
            },
            request=request,
        )
    )
