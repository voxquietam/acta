"""HTMX endpoints for the server-side AI extras (ADR 0047).

Every endpoint here is a lazy fragment: the page renders without it, then
asks for it after load. Each answers one of three ways and never waits on
the model:

- the finished panel, straight from the cache;
- a small "thinking" placeholder that polls the same URL again, while a
  background thread asks the model;
- an empty body, which removes the shell — when AI is off for the server
  or the workspace, the model is down, the call failed, or there is
  simply nothing worth summarising.

Insight cards (those that pass a ``title``) are the exception to the last
point: someone opened the page to see them, so a failure or an empty
result leaves a one-line note in their place — what went wrong or that
nothing was found — with "try again" where a retry can help.

Polls carry the cache key (``k``) of the prompt they wait for, so a poll
re-checks access and reads one cache entry instead of rebuilding the
prompt; ``n`` counts polls so an answer that never comes stops being
waited for. Polls start two seconds apart and slow down to five, since
a thinking model behind a queue can take minutes.
"""

from __future__ import annotations

import datetime
import time
from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.safestring import mark_safe
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy as _lazy
from django.views.decorators.http import require_GET, require_POST

from apps.ai import features, runner, switch
from apps.milestones import services as milestone_services
from apps.projects.models import Project
from apps.tasks.models import Task
from apps.web.nav import resolve_active_workspace
from apps.web.url_scoping import section_path
from apps.web.views_common import (
    _get_user_task_or_404,
    _get_user_workspace_or_404,
    _user_is_workspace_admin,
    _user_task_qs,
)
from apps.web.views_milestones import _get_milestone_or_404

#: Polls before a panel gives up: 15 two seconds apart, then five
#: seconds apart, about six minutes in all.
MAX_POLLS = 80

#: Polls made at the short interval before slowing down.
FAST_POLLS = 15

#: What a note says for each failure reason (``client.REASON_*``).
FAILURE_TEXT = {
    "timeout": _lazy("The AI took too long to answer."),
    "busy": _lazy("The AI is busy with other requests."),
    "down": _lazy("The AI is not reachable right now."),
    "unfinished": _lazy("The AI ran out of room before it finished."),
}

#: The user-facing feature (``switch.FEATURES``) each prompt kind belongs to.
FEATURE_OF_KIND = {
    "links": "dashboard",
    "themes": "dashboard",
    "drift": "dashboard",
    "start": "before_start",
    "urgent": "inbox",
    "questions": "inbox",
    "decisions": "inbox",
}

#: Failure reasons a "try again" can help with.
RETRYABLE = {
    "timeout",
    "busy",
    "unfinished",
    "invalid",
    "error",
}


def _empty() -> HttpResponse:
    """Return the body that makes a lazy shell remove itself."""
    return HttpResponse("")


def _note(request, *, title: str, text: str, retry_url: str = ""):
    """Render the one-line note an insight card leaves when it has no answer.

    Inside a tabbed AI panel (an on-demand card) the tab already names the
    card, so the note drops the title.

    Args:
        request: The current request.
        title: The card's title, so the reader knows which card this was.
        text: What happened, in one short sentence.
        retry_url: When set, a "try again" link asks this URL.

    Returns:
        The HTTP response.
    """
    return render(
        request,
        "web/ai/_note.html",
        {
            "title": title,
            "text": text,
            "retry_url": retry_url,
            "bare": getattr(request, "ai_on_demand", False),
        },
    )


def _failed(request, *, title: str, reason: str, params):
    """Render an insight card's failure note, with a retry when it can help.

    Args:
        request: The current request.
        title: The card's title.
        reason: A ``client.REASON_*`` key, or ``""`` when unknown.
        params: The query parameters of the request being answered.

    Returns:
        The HTTP response.
    """
    retry_url = ""
    if reason in RETRYABLE or not reason:
        retry = params.copy()
        retry["retry"] = "1"
        retry["n"] = "0"
        retry_url = f"{request.path}?{retry.urlencode()}"
    text = FAILURE_TEXT.get(reason) or _("The AI's answer could not be used.")
    return _note(request, title=title, text=str(text), retry_url=retry_url)


#: Query parameters that steer a fragment rather than describe what it shows.
CONTROL_PARAMS = {
    "k",
    "n",
    "run",
    "fresh",
    "retry",
}


def _last_key(request, kind: str, workspace) -> str:
    """Return the cache key remembering the last answer of an on-demand card.

    Args:
        request: The current request (reader, path and what it shows).
        kind: Feature name.
        workspace: The workspace the card belongs to.

    Returns:
        A cache key per reader, workspace, card and view (e.g. the range).
    """
    shown = sorted((name, value) for name, value in request.GET.items() if name not in CONTROL_PARAMS)
    scope = runner.key_for("last", [request.user.pk, getattr(workspace, "pk", None), request.path, shown])
    return f"ai:last:{kind}:{scope.rsplit(':', 1)[-1]}"


def _with_age(request, response, *, key: str, stale: bool):
    """Wrap an on-demand card's answer with its age and a refresh button.

    Args:
        request: The current request.
        response: What ``ready`` rendered.
        key: Cache key of the answer shown.
        stale: The data changed since; the answer is the last one there was.

    Returns:
        The HTTP response.
    """
    params = request.GET.copy()
    for name in CONTROL_PARAMS:
        params.pop(name, None)
    params["run"] = "1"
    params["fresh"] = "1"
    produced = runner.ready_at(key)
    return render(
        request,
        "web/ai/_slot_result.html",
        {
            "body": mark_safe(response.content.decode()),
            "when": datetime.datetime.fromtimestamp(produced, tz=datetime.timezone.utc) if produced else None,
            "stale": stale,
            "just_now": bool(produced) and time.time() - produced < 60,
            "refresh_url": f"{request.path}?{params.urlencode()}",
        },
    )


def _idle(request, *, prompt: str):
    """Render an on-demand card that has not been asked yet.

    Args:
        request: The current request.
        prompt: One line on what the analysis will tell.

    Returns:
        The HTTP response.
    """
    params = request.GET.copy()
    params["run"] = "1"
    return render(
        request,
        "web/ai/_slot_idle.html",
        {
            "prompt": prompt,
            "run_url": f"{request.path}?{params.urlencode()}",
        },
    )


def _answer(
    request,
    *,
    kind: str,
    workspace,
    build,
    ready,
    label: str,
    carry: dict | None = None,
    title: str = "",
    nothing: str = "",
    on_demand: str = "",
):
    """Resolve one lazy AI fragment into a panel, a poller, a note or nothing.

    Args:
        request: The current request.
        kind: Feature name; a poll's key must belong to it.
        workspace: Workspace the content belongs to, for the switch.
        build: Zero-argument callable returning a ``Prepared`` or ``None``.
        ready: Callable turning the cached value into a response.
        label: What the placeholder says while the model works.
        carry: Extra query parameters ``build`` worked out that the poll
            URL must keep, filled in by ``build`` itself.
        title: An insight card's title. When set, a failure or an empty
            result renders a note instead of an empty body.
        nothing: The note's text when ``build`` finds nothing to ask about.
        on_demand: When set, the card never asks the model by itself: it
            shows the stored answer (the current one, or else the last one
            with its age) or a button whose text this is, and asks only
            when the reader clicks (``run=1``; ``fresh=1`` asks again).

    Returns:
        The HTTP response.
    """
    if not switch.allowed_for(workspace) or not switch.feature_on(request.user, FEATURE_OF_KIND.get(kind, kind)):
        return _empty()
    request.ai_on_demand = bool(on_demand)
    params = request.GET.copy()
    if not switch.enabled_for(workspace):
        return _failed(request, title=title, reason="down", params=params) if title else _empty()
    try:
        polls = int(request.GET.get("n") or 0)
    except ValueError:
        polls = 0
    if polls > MAX_POLLS:
        return _failed(request, title=title, reason="timeout", params=params) if title else _empty()
    key = request.GET.get("k") or ""
    state = value = None
    if key.startswith(f"ai:v1:{kind}:"):
        if request.GET.get("retry"):
            runner.forget_failure(key)
        state, value = runner.peek(key)
    if state is None:
        prepared = build()
        if prepared is None:
            return _note(request, title=title, text=nothing) if title and nothing else _empty()
        key = prepared.key
        if on_demand and request.GET.get("fresh"):
            runner.forget(key)
        if on_demand and not request.GET.get("run"):
            state, value = runner.peek(key)
            if state not in (runner.READY, runner.PENDING):
                last = cache.get(_last_key(request, kind, workspace))
                last_state, last_value = runner.peek(last) if last else (None, None)
                if last_state == runner.READY:
                    return _with_age(request, ready(last_value), key=last, stale=True)
                return _idle(request, prompt=on_demand)
        else:
            state, value = runner.fetch(key, prepared.job)
    for name in ("retry", "fresh"):
        params.pop(name, None)
    params["k"] = key
    for name, extra in (carry or {}).items():
        params[name] = extra
    if state == runner.READY:
        if on_demand:
            cache.set(_last_key(request, kind, workspace), key, runner.READY_TTL)
            return _with_age(request, ready(value), key=key, stale=False)
        return ready(value)
    if state != runner.PENDING:
        if title:
            return _failed(request, title=title, reason=runner.failure_reason(key), params=params)
        return _empty()
    if on_demand:
        params["run"] = "1"
    params["n"] = str(polls + 1)
    return render(
        request,
        "web/ai/_pending.html",
        {
            "poll_url": f"{request.path}?{params.urlencode()}",
            "label": label,
            "delay": 2 if polls < FAST_POLLS else 5,
        },
    )


@require_GET
@login_required
def task_tldr_fragment(request, slug_prefix, number):
    """Render the TL;DR at the top of a task or an epic.

    Args:
        request: The current request.
        slug_prefix: Project prefix from the URL.
        number: Task number.

    Returns:
        The panel, a poller, or an empty body.
    """
    task = _get_user_task_or_404(request.user, slug_prefix, number)
    return _answer(
        request,
        kind="tldr",
        workspace=task.project.workspace,
        build=lambda: features.prepare_task_tldr(task, user=request.user),
        ready=lambda text: render(request, "web/ai/_tldr.html", {"text": text}),
        label=_("Summarising…"),
    )


@require_GET
@login_required
def task_discussion_fragment(request, slug_prefix, number):
    """Render "what was decided" for a task's comment thread.

    Args:
        request: The current request.
        slug_prefix: Project prefix from the URL.
        number: Task number.

    Returns:
        The summary, a poller, or an empty body.
    """
    task = _get_user_task_or_404(request.user, slug_prefix, number)
    return _answer(
        request,
        kind="discussion",
        workspace=task.project.workspace,
        build=lambda: features.prepare_discussion(task, user=request.user),
        ready=lambda text: render(
            request,
            "web/ai/_discussion.html",
            {"text": text},
        ),
        label=_("Reading the discussion…"),
    )


@require_GET
@login_required
def milestone_ai_fragment(request, pk):
    """Render a milestone's TL;DR with its risk badge and what slows it.

    The badge level is computed here without the model and travels in the
    poll URL, so the panel can show it even while the text is pending.

    Args:
        request: The current request.
        pk: Milestone id.

    Returns:
        The panel, a poller, or an empty body.
    """
    milestone = _get_milestone_or_404(request, pk)
    carry = {"level": request.GET.get("level") or ""}

    def build():
        """Compute the badge, then the prompt that explains it."""
        chart = milestone_services.burndown(milestone)
        risk_rows = milestone_services.at_risk(milestone)
        carry["level"] = features.milestone_risk(
            warning=milestone_services.forecast_warning(milestone),
            burndown=chart,
            risk_count=len(risk_rows),
            closed=milestone.is_closed,
        )
        return features.prepare_milestone_tldr(
            milestone,
            burndown=chart,
            risk_rows=risk_rows,
            level=carry["level"],
            user=request.user,
        )

    def ready(value):
        """Render the summary under the badge the arithmetic chose."""
        level = carry["level"] if carry["level"] in ("ok", "watch", "risk") else ""
        return render(
            request,
            "web/ai/_milestone.html",
            {
                "tldr": value.get("tldr", ""),
                "slowdown": value.get("slowdown", "") if level in ("risk", "watch") else "",
                "facts": value.get("facts") or {},
                "level": level,
            },
        )

    return _answer(
        request,
        kind="milestone",
        workspace=milestone.workspace,
        build=build,
        ready=ready,
        label=_("Summarising…"),
        carry=carry,
    )


@require_GET
@login_required
def create_suggestions_fragment(request):
    """Render the create dialog's AI row: where it goes, why look-alikes match.

    Reads the title, description, picked project and the slugs of the
    similar tasks the embedding hint already found, so the model explains
    the same neighbours the person is looking at.

    Args:
        request: The current request.

    Returns:
        The suggestions, a poller, or an empty body.
    """
    project = (
        Project.objects.filter(
            slug_prefix=(request.GET.get("project") or "").strip(),
            workspace__memberships__user=request.user,
        )
        .select_related("workspace")
        .first()
    )
    if project is None:
        return _empty()
    slugs = [s for s in request.GET.getlist("m") if s][:3]

    def build():
        """Load the look-alikes the hint showed, then build the prompt."""
        matches = []
        for slug in slugs:
            prefix, _sep, number = slug.rpartition("-")
            if not number.isdigit():
                continue
            task = (
                _user_task_qs(request.user)
                .filter(project__slug_prefix=prefix, number=int(number), project__workspace_id=project.workspace_id)
                .select_related("project")
                .first()
            )
            if task is not None:
                matches.append(task)
        return features.prepare_create_suggestions(
            title=request.GET.get("title") or "",
            description=request.GET.get("description") or "",
            project=project,
            matches=matches,
            user=request.user,
        )

    def ready(value):
        """Resolve the suggested ids against the workspace and render."""
        labels = list(project.workspace.labels.filter(name__in=value.get("labels") or []))
        target = None
        if value.get("project"):
            target = Project.objects.filter(
                workspace_id=project.workspace_id,
                slug_prefix=value["project"],
                archived=False,
            ).first()
        priority = value.get("priority") or 0
        why = value.get("why") or {}
        if not (labels or target or priority or why):
            return _empty()
        return render(
            request,
            "web/ai/_create_suggestions.html",
            {
                "suggested_project": target,
                "suggested_priority": priority,
                "suggested_priority_label": dict(Task.PRIORITY_CHOICES).get(priority, ""),
                "suggested_labels": labels,
                "why": sorted(why.items()),
            },
        )

    return _answer(
        request,
        kind="create",
        workspace=project.workspace,
        build=build,
        ready=ready,
        label=_("Thinking where this belongs…"),
    )


@require_GET
@login_required
def ai_search(request):
    """Turn a plain-words request into All Tasks filters, then go there.

    Lives on the All Tasks page as a banner while the model works. When it
    answers, the response tells HTMX to navigate to the filtered list; when
    it cannot, the banner offers the ordinary text search instead, because
    the person did ask for something.

    Args:
        request: The current request.

    Returns:
        A poller, a redirect for HTMX, or the fallback banner.
    """
    workspace = resolve_active_workspace(request)
    query = (request.GET.get("q") or "").strip()[:300]
    base = section_path("all_tasks", workspace)
    fallback = render(
        request,
        "web/ai/_search_fallback.html",
        {
            "query": query,
            "text_url": f"{base}?{urlencode({'q': query})}" if query else base,
        },
    )
    if not query or not switch.enabled_for(workspace) or not switch.feature_on(request.user, "search"):
        return fallback

    def ready(value):
        """Send the browser to the filtered list."""
        params = list(value.get("params") or [])
        if not params:
            return fallback
        params += [("ai", query), ("ai_note", value.get("explain") or "")]
        response = HttpResponse("")
        response["HX-Redirect"] = f"{base}?{urlencode(params)}"
        return response

    response = _answer(
        request,
        kind="search",
        workspace=workspace,
        build=lambda: features.prepare_search(query, workspace=workspace, user=request.user),
        ready=ready,
        label=_("Turning your words into filters…"),
    )
    if response.content or response.has_header("HX-Redirect"):
        return response
    return fallback


def _ai_settings_context(workspace, *, viewer_is_admin: bool) -> dict:
    """Build the AI settings card's context.

    Args:
        workspace: The workspace being configured.
        viewer_is_admin: Whether the viewer may change it.

    Returns:
        Template context.
    """
    return {
        "workspace": workspace,
        "viewer_is_admin": viewer_is_admin,
        "ai_status": switch.status(workspace),
    }


@require_POST
@login_required
def set_workspace_ai(request, slug):
    """Turn the workspace's AI extras on or off from the settings card.

    Args:
        request: The current request; ``ai_enabled`` present means on.
        slug: Workspace slug.

    Returns:
        The re-rendered card for HTMX, or a redirect.
    """
    workspace = _get_user_workspace_or_404(request.user, slug)
    if not _user_is_workspace_admin(request.user, workspace):
        return HttpResponseForbidden("admin only")
    workspace.ai_enabled = bool(request.POST.get("ai_enabled"))
    workspace.save(
        update_fields=[
            "ai_enabled",
        ],
    )
    if request.headers.get("HX-Request"):
        import json

        response = HttpResponse(
            render_to_string(
                "web/workspaces/_settings_ai.html",
                _ai_settings_context(workspace, viewer_is_admin=True),
                request=request,
            ),
        )
        response["HX-Trigger"] = json.dumps(
            {
                "acta:toast": {
                    "message": str(_("AI extras turned on.") if workspace.ai_enabled else _("AI extras turned off.")),
                    "level": "success",
                },
            },
        )
        return response
    return redirect(reverse("web:workspace_settings", kwargs={"slug": workspace.slug}))
