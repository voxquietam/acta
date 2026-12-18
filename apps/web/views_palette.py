"""Command palette search endpoint."""

from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import JsonResponse
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from apps.ai import switch as ai_switch
from apps.projects.models import Project
from apps.tasks.models import Task
from apps.web.nav import resolve_active_workspace
from apps.web.url_scoping import project_path, section_path


@login_required
def palette_search(request):
    """JSON typeahead for the global command palette (``Cmd/Ctrl+K``).

    Scoped to the user's active workspace. Returns three sections so the
    Alpine component can render them as labelled groups:

    * ``tasks`` — ILIKE on ``Task.title`` plus exact ``PREFIX-NUMBER`` or
      bare-number match (same shape as ``task_link_search``). Up to 8,
      newest-updated first.
    * ``projects`` — ILIKE on ``Project.name`` / ``slug_prefix`` within
      the active workspace. Up to 5, alphabetical.
    * ``nav`` — static list of top-level destinations (Dashboard, Inbox,
      My Work, etc.) filtered by case-insensitive substring on the
      label.

    An empty query returns the most-recent tasks, all accessible
    projects, and every nav entry — so the palette is useful the moment
    it opens, before the user types anything.
    """
    from apps.web.templatetags.lucide import lucide as _lucide

    q = (request.GET.get("q") or "").strip()
    workspace = resolve_active_workspace(request)

    task_items = []
    if workspace:
        # Palette tasks only need title / status / slug / project name —
        # no labels / blocks / blocked_by like ``_user_task_qs`` would
        # prefetch. Building a minimal queryset directly drops three
        # joins per palette request (negligible per-hit, but the
        # endpoint fires on every keystroke).
        qs = Task.objects.filter(
            project__workspace=workspace,
            project__workspace__memberships__user=request.user,
        ).select_related("project")
        if q:
            match = Q(title__icontains=q)
            upper = q.upper()
            if "-" in upper:
                prefix, _sep, num = upper.rpartition("-")
                if num.isdigit():
                    match |= Q(project__slug_prefix=prefix, number=int(num))
            elif q.isdigit():
                match |= Q(number=int(q))
            qs = qs.filter(match)
        for task in qs.order_by("-updated_at")[:8]:
            task_items.append(
                {
                    "slug": task.slug,
                    "title": task.title,
                    "status": task.status,
                    "project": task.project.name,
                    "url": reverse(
                        "web:task_detail",
                        kwargs={
                            "slug_prefix": task.project.slug_prefix,
                            "number": task.number,
                        },
                    ),
                },
            )

    project_items = []
    accessible_projects = []
    if workspace:
        base_pqs = (
            Project.objects.filter(
                workspace=workspace,
                workspace__memberships__user=request.user,
                archived=False,
            )
            .distinct()
            .order_by("name")
        )
        # Materialise once: same rows feed the projects section (filtered
        # by ``q``) and the "Create task in <project>" Quick Actions
        # (always full list, capped) so we don't run the lookup twice.
        accessible_projects = list(base_pqs[:25])
        pqs_for_section = accessible_projects
        if q:
            needle_upper = q.upper()
            pqs_for_section = [
                p for p in accessible_projects if q.lower() in p.name.lower() or needle_upper in p.slug_prefix
            ]
        for project in pqs_for_section[:5]:
            project_items.append(
                {
                    "name": project.name,
                    "slug_prefix": project.slug_prefix,
                    "icon_html": _lucide(project.icon or "folder", "w-3.5 h-3.5"),
                    "icon_color_class": project.icon_color_class,
                    "url": project_path(project),
                },
            )

    nav_targets = [
        ("layout-dashboard", _("Dashboard"), section_path("dashboard", workspace)),
        ("inbox", _("Inbox"), section_path("inbox", workspace)),
        ("briefcase", _("My Work"), section_path("my_work", workspace)),
        ("list-checks", _("All Tasks"), section_path("all_tasks", workspace)),
        ("folders", _("Projects"), section_path("project_list", workspace)),
        ("history", _("My activity"), section_path("my_activity", workspace)),
    ]
    if workspace and workspace.cycle_config()["enabled"]:
        nav_targets.append(("iteration-cw", _("Cycles"), section_path("cycles_overview", workspace)))
    nav_targets.append(("user", _("Account settings"), reverse("accounts:settings")))
    if workspace:
        nav_targets.append(
            (
                "settings",
                _("Workspace settings"),
                reverse("web:workspace_settings", kwargs={"slug": workspace.slug}),
            ),
        )

    needle = q.lower()
    nav_items = [
        {"icon_html": _lucide(icon, "w-4 h-4"), "label": str(label), "url": url}
        for icon, label, url in nav_targets
        if not needle or needle in str(label).lower()
    ]

    # Quick Actions — verbs the palette executes client-side instead of
    # navigating. Each carries ``action`` + optional ``payload`` so the
    # Alpine ``follow()`` handler can dispatch the right open-modal /
    # state change. We always offer "New task"; one entry per accessible
    # project (capped) pre-fills the create modal with that project.
    plus_icon = _lucide("plus", "w-4 h-4")
    action_items = [
        {"label": str(_("New task")), "icon_html": plus_icon, "action": "create_task"},
    ]
    for project in accessible_projects[:6]:
        action_items.append(
            {
                "label": str(_("New task in %(name)s")) % {"name": project.name},
                "icon_html": plus_icon,
                "action": "create_task",
                "payload": {"project": project.slug_prefix},
            },
        )
    filtered_actions = [a for a in action_items if not needle or needle in a["label"].lower()]

    # Search in plain words (ADR 0047): offered once the query reads like a
    # request rather than a title fragment, and only while AI is on — the
    # item hands the words to All Tasks, which turns them into filters.
    ai_items = []
    if (
        workspace
        and len(q.split()) >= 2
        and ai_switch.enabled_for(workspace)
        and ai_switch.feature_on(request.user, "search")
    ):
        ai_items.append(
            {
                "icon_html": _lucide("sparkles", "w-4 h-4"),
                "label": str(_("Find with AI: “%(q)s”")) % {"q": q[:120]},
                "url": f"{section_path('all_tasks', workspace)}?{urlencode({'ai': q[:300]})}",
            },
        )

    sections = [
        {"kind": "tasks", "label": str(_("Tasks")), "items": task_items},
        {"kind": "actions", "label": str(_("Quick actions")), "items": filtered_actions},
        {"kind": "projects", "label": str(_("Projects")), "items": project_items},
        {"kind": "nav", "label": str(_("Navigation")), "items": nav_items},
    ]
    if ai_items:
        sections.append({"kind": "ai", "label": str(_("Ask AI")), "items": ai_items})
    return JsonResponse(
        {
            "q": q,
            "sections": sections,
        },
    )
