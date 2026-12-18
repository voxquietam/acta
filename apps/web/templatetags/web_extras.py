"""Small template filters used by the ``web`` app templates."""

import datetime
from functools import lru_cache
import html
import json
from pathlib import Path
import re

from django import template
from django.conf import settings
from django.contrib.staticfiles import finders
from django.urls import reverse
from django.utils import timezone
from django.utils.safestring import mark_safe
from django.utils.translation import gettext_lazy as _

from apps.common.markdown import render_markdown

register = template.Library()


@lru_cache(maxsize=32)
def _read_static_file(relative_path: str) -> str:
    """Cache static file contents in memory for ``inline_static``.

    LRU-cached so repeated dashboard renders don't re-hit disk; the cache
    survives across requests within one worker but is rebuilt on reload,
    which matches the lifecycle of any other in-process cache.
    """
    found = finders.find(relative_path)
    if not found:
        return ""
    return Path(found).read_text(encoding="utf-8")


@register.filter(name="labels_grouped")
def labels_grouped(labels):
    """Bucket an iterable of ``Label`` objects by their group.

    Same shape as :func:`apps.labels.services.grouped_labels` but for an
    already-loaded label collection (e.g. ``task.labels.all``). Lets the
    label-chip surfaces on a task render group structure without an extra
    query: named groups come first alphabetically by name, then an
    Ungrouped bucket if any label has no group.

    Pair with ``{% if labels|labels_grouped|length > 1 %}`` to decide
    whether to render the grouped layout — a single bucket means there
    is no axis to communicate, so a flat chip row stays compact.

    Args:
        labels: Iterable of :class:`apps.labels.models.Label` instances
            (typically a queryset's ``.all()`` result).

    Returns:
        Ordered list of ``{"group", "labels"}`` dicts.
    """
    by_group: dict[int | None, dict] = {}
    for label in labels or []:
        gid = label.group_id
        if gid not in by_group:
            by_group[gid] = {"group": label.group, "labels": []}
        by_group[gid]["labels"].append(label)
    named = sorted(
        (entry for gid, entry in by_group.items() if gid is not None),
        key=lambda e: e["group"].name.lower(),
    )
    out = list(named)
    if None in by_group:
        out.append(by_group[None])
    return out


@register.simple_tag
def inline_static(relative_path: str, *, tag: str = "style") -> str:
    """Inline the contents of a static file in a ``<style>`` / ``<script>`` tag.

    Used for assets that need to apply synchronously after an
    ``innerHTML`` swap (notably ``dashboard.css``). A ``<link
    rel="stylesheet">`` inserted via innerHTML does NOT render-block, so
    the swap content paints unstyled — grids collapse, sparkline SVGs
    expand to their default 300x150, and the dashboard looks "blown up"
    for the duration of the CSS fetch. Inlining the file embeds the
    rules in the same HTML chunk, so they apply on the first paint.

    Args:
        relative_path: Path relative to a ``STATICFILES_DIRS`` entry
            (e.g. ``"css/dashboard.css"``).
        tag: ``"style"`` (default) or ``"script"``.

    Returns:
        Safe HTML — the tag wrapping the file contents, or empty if the
        file can't be located.
    """
    if settings.DEBUG:
        _read_static_file.cache_clear()
    content = _read_static_file(relative_path)
    if not content:
        return ""
    return mark_safe(f"<{tag}>{content}</{tag}>")


_STATUS_DOT_CLASSES = {
    "planned": "bg-zinc-500 hover:ring-zinc-500/40",
    "ready": "bg-cyan-500 hover:ring-cyan-500/40",
    "to-do": "bg-blue-500 hover:ring-blue-500/40",
    "in-progress": "bg-violet-500 hover:ring-violet-500/40",
    "in-review": "bg-amber-500 hover:ring-amber-500/40",
    "done": "bg-emerald-500 hover:ring-emerald-500/40",
    "cancelled": "bg-zinc-600 hover:ring-zinc-600/40",
}


@register.filter(name="status_dot_classes")
def status_dot_classes(status_key) -> str:
    """Return ``bg-<colour>-500 hover:ring-<colour>-500/40`` for a status key.

    Single source of truth for the kanban dot palette mirrored across
    the row partials. Wave 3 PR-1 / D4 §F1 — previously inlined as a
    7-branch ``{% if %}`` block in ``_task_row.html`` and friends,
    repeated 260+ times per list render. The dict lookup is O(1) and
    runs once per template interpolation.

    Args:
        status_key: ``Task.status`` value (``planned``, ``in-progress``…).

    Returns:
        A class string ready for ``class="… {{ task.status|status_dot_classes }}"``.
        Falls back to ``bg-zinc-700`` styling for unknown statuses (matches
        the previous default branch).
    """
    return _STATUS_DOT_CLASSES.get(status_key, "bg-zinc-700 hover:ring-zinc-700/40")


_NEXT_STATUS = {
    "planned": "ready",
    "ready": "to-do",
    "to-do": "in-progress",
    "in-progress": "in-review",
    "in-review": "done",
}


@register.filter(name="next_status")
def next_status(status_key) -> str:
    """Return the next forward status in the linear flow, or ``""``.

    Drives the row-level promote chip. ``done`` and ``cancelled`` are
    terminal — the filter returns an empty string and the template skips
    the chip render. Cycle / cancellation paths are handled elsewhere
    (status picker dropdown), not by the inline chip.
    """
    return _NEXT_STATUS.get(status_key, "")


_STATUS_BADGE_CLASSES = {
    "planned": "bg-muted text-subtle-foreground hover:ring-zinc-500/40",
    "ready": "bg-cyan-100 dark:bg-cyan-900 text-cyan-700 dark:text-cyan-300 hover:ring-cyan-500/40",
    "to-do": "bg-blue-100 dark:bg-blue-900 text-blue-700 dark:text-blue-300 hover:ring-blue-500/40",
    "in-progress": "bg-violet-100 dark:bg-violet-900 text-violet-700 dark:text-violet-300 hover:ring-violet-500/40",
    "in-review": "bg-amber-100 dark:bg-amber-900 text-amber-700 dark:text-amber-300 hover:ring-amber-500/40",
    "done": "bg-emerald-100 dark:bg-emerald-900 text-emerald-700 dark:text-emerald-300 hover:ring-emerald-500/40",
    "cancelled": "bg-zinc-100 dark:bg-zinc-800 text-zinc-500 dark:text-zinc-500 line-through hover:ring-zinc-500/40",
}


@register.filter(name="status_badge_classes")
def status_badge_classes(status_key) -> str:
    """Return badge background + text classes for a status key.

    Single source of truth for the table-row status badge — collapses a
    7-branch ``{% if %}`` block previously inlined in
    ``_table_row.html`` (Wave 4 §F1, follow-up to PR-1's
    ``status_dot_classes``). The dict lookup is O(1) per row.

    Args:
        status_key: ``Task.status`` value (``planned``, ``in-progress``…).

    Returns:
        A class string ready for ``class="… {{ task.status|status_badge_classes }}"``.
        Falls back to empty for unknown statuses (matches the previous
        no-default branch — the cell stays unstyled).
    """
    return _STATUS_BADGE_CLASSES.get(status_key, "")


_STATUS_SORT_RANK = {
    "planned": "0",
    "ready": "1",
    "to-do": "2",
    "in-progress": "3",
    "in-review": "4",
    "done": "5",
}


@register.filter(name="status_sort_rank")
def status_sort_rank(status_key) -> str:
    """Return the numeric sort rank for a status key as a string.

    Used by ``data-sort-status="…"`` on table rows so the client-side
    sort handler can compare without parsing the badge label. Collapses
    the 7-branch inline ``{% if %}`` previously inlined in
    ``_table_row.html`` (Wave 4 §F3). ``cancelled`` and any unknown
    status sink to ``99`` so they land last regardless of direction.

    Args:
        status_key: ``Task.status`` value.

    Returns:
        ``"0"`` … ``"5"`` for known statuses, ``"99"`` otherwise.
    """
    return _STATUS_SORT_RANK.get(status_key, "99")


_PRIORITY_TEXT_CLASSES = {
    1: "text-red-400 hover:ring-red-400/40",
    2: "text-orange-400 hover:ring-orange-400/40",
    3: "text-amber-400 hover:ring-amber-400/40",
    4: "text-[#a5b4d9] hover:ring-[#a5b4d9]/40",
}


@register.filter(name="priority_text_classes")
def priority_text_classes(priority) -> str:
    """Return ``text-<colour>-400 hover:ring-<colour>-400/40`` for a priority.

    Single source of truth for the priority chevron palette. Collapses
    the 5-branch ``{% if %}`` block previously inlined in
    ``_table_row.html`` and ``_task_row.html`` (Wave 4 §F2). ``None`` /
    ``0`` (no priority) falls back to ``text-zinc-600``.

    Args:
        priority: Integer 1..4 or ``None`` / ``0`` for no priority.

    Returns:
        A class string for the priority cell wrapper.
    """
    return _PRIORITY_TEXT_CLASSES.get(priority, "text-zinc-600 hover:ring-zinc-600/40")


_PRIORITY_ICONS = {
    1: "chevrons-up",
    2: "chevron-up",
    3: "minus",
    4: "chevron-down",
}


@register.simple_tag(takes_context=True)
def optimistic_meta(context):
    """Emit the JSON the optimistic inline edits rebuild task rows from.

    A picked status / priority shows on every row and card at once, before
    the POST answers (see ``static_src/js/lib/optimistic.js``). The client
    needs the label, class set and icon of each value to do that; they come
    from the same tables the row templates use, so the guess matches what
    the server renders a moment later.

    Args:
        context: Template context; ``request.user`` names the viewer.

    Returns:
        A ``<script type="application/json">`` element, or ``""`` for an
        anonymous visitor.
    """
    from django.utils.html import json_script

    from apps.tasks.models import Task
    from apps.web.templatetags.lucide import lucide

    request = context.get("request")
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return ""
    meta = {
        "me": user.id,
        "status": {
            key: {
                "label": str(label),
                "badge": status_badge_classes(key),
                "dot": status_dot_classes(key),
                "rank": status_sort_rank(key),
            }
            for key, label in Task.STATUS_LABELS.items()
        },
        "priority": {
            str(key): {
                "label": str(label),
                "text": priority_text_classes(key),
                "icon": str(lucide(_PRIORITY_ICONS[key], "w-3 h-3")) if key in _PRIORITY_ICONS else "",
            }
            for key, label in Task.PRIORITY_CHOICES
        },
        "priority_none_icon": str(lucide("circle-dashed", "w-3 h-3")),
    }
    return json_script(meta, "acta-optimistic-meta")


@register.simple_tag(takes_context=True)
def task_filter_attrs(context, task):
    """Emit ``data-*`` attributes that drive client-side filtering.

    The client-side filter handler (acta.js) reads these attributes
    off each task row / card / list-item to decide visibility without
    a server round-trip. The same attribute set is rendered on every
    surface a task appears on — kanban card, table row, list row —
    so the filter logic stays single-pass.

    Attribute set, mirroring ``apply_task_filters`` in
    ``apps/web/filters.py``:

    * ``data-status`` — internal status key (``planned`` / ``to-do``…)
    * ``data-priority`` — integer 0..4
    * ``data-size`` — Fibonacci estimate or empty (no size)
    * ``data-context-menu-url`` — URL of the right-click menu fragment
    * ``data-assignee-id`` — ``Task.assignee_id`` or empty
    * ``data-milestone-id`` — ``Task.milestone_id``, omitted when none
      (the matcher reads a missing attribute as "no milestone")
    * ``data-assignee-me`` — ``"1"`` when assigned to ``request.user``
    * ``data-project-id`` — ``Task.project_id``
    * ``data-workspace-id`` — ``Task.project.workspace_id``
    * ``data-label-ids`` — space-separated label PKs
    * ``data-archived`` — ``"1"`` if ``archived_at`` is set
    * ``data-overdue`` — ``"1"`` when ``due_date < today`` and not done
    * ``data-done-this-week`` — ``"1"`` when ``status == 'done'`` and
      ``updated_at`` within the last 7 days (for the Done column's
      "++ N this week" substatus recompute on client-side filter)
    * ``data-completed-at`` / ``data-created-at`` / ``data-updated-at`` /
      ``data-due-at`` — local ``YYYY-MM-DD`` for each date (empty when
      unset); the date-range filter compares the one ``date_field`` picks
    * ``data-search-haystack`` — lowercased title + first 160 chars
      of description, used for substring search

    Args:
        context: Template context (carries ``request``).
        task: A :class:`Task` instance (with ``labels`` prefetched).

    Returns:
        A safe HTML string with all attributes; drop into any task
        wrapper as ``{% task_filter_attrs task %}``.
    """
    request = context.get("request")
    me_id = request.user.id if request and request.user.is_authenticated else None
    is_me = "1" if me_id and task.assignee_id == me_id else "0"
    label_ids = " ".join(str(label.id) for label in task.labels.all())
    description = (task.description or "")[:160]
    haystack = ((task.title or "") + " " + description).lower()
    today = timezone.localdate()
    week_cutoff = timezone.now() - datetime.timedelta(days=7)
    is_overdue = "1" if (task.due_date and task.due_date < today and task.status != "done") else "0"
    is_done_this_week = "1" if (task.status == "done" and task.updated_at and task.updated_at >= week_cutoff) else "0"
    completed_on = timezone.localtime(task.completed_at).date().isoformat() if task.completed_at else ""
    created_on = timezone.localtime(task.created_at).date().isoformat() if task.created_at else ""
    updated_on = timezone.localtime(task.updated_at).date().isoformat() if task.updated_at else ""
    due_on = task.due_date.isoformat() if task.due_date else ""
    menu_url = reverse(
        "web:task_context_menu",
        kwargs={"slug_prefix": task.project.slug_prefix, "number": task.number},
    )
    attrs = (
        f'data-status="{html.escape(task.status or "")}" '
        f'data-priority="{task.priority or 0}" '
        f'data-size="{task.size or ""}" '
        f'data-context-menu-url="{menu_url}" '
        f'data-assignee-id="{task.assignee_id or ""}" '
        # Printed only when there is one: a row with no attribute is the
        # "no milestone" bucket, which is what the matcher reads, and
        # most rows on most boards carry no milestone at all.
        + (f'data-milestone-id="{task.milestone_id}" ' if task.milestone_id else "") + f'data-assignee-me="{is_me}" '
        f'data-project-id="{task.project_id}" '
        f'data-workspace-id="{task.project.workspace_id}" '
        f'data-label-ids="{html.escape(label_ids)}" '
        f'data-archived="{"1" if task.archived_at else "0"}" '
        f'data-overdue="{is_overdue}" '
        f'data-done-this-week="{is_done_this_week}" '
        f'data-completed-at="{completed_on}" '
        f'data-created-at="{created_on}" '
        f'data-updated-at="{updated_on}" '
        f'data-due-at="{due_on}" '
        f'data-search-haystack="{html.escape(haystack, quote=True)}"'
    )
    return mark_safe(attrs)


@register.inclusion_tag("web/projects/_project_favourite_star.html")
def project_star(project, favourite_ids):
    """Render the project favourite-star toggle for a list card.

    ``favourite_ids`` is the set of project ids the current user has
    starred — passed once from the view (``ProjectListView`` adds
    ``favourite_project_ids`` to context) so each card's render is a
    set membership check, not a separate ``filter().exists()`` query.

    Args:
        project: The :class:`Project` being rendered.
        favourite_ids: Iterable of project ids the user has favourited.

    Returns:
        Context dict for ``_project_favourite_star.html``.
    """
    return {
        "project": project,
        "is_favourite": project.id in (favourite_ids or set()),
    }


@register.simple_tag
def open_task_modal_attrs(task):
    """Mark an element to open the task in a modal overlay on click.

    Emits a single ``data-task-modal`` marker. The delegated listener in
    acta.js reads the element's ``href`` (task-detail ``<a>`` links) or
    ``data-task-url`` (kanban cards), appends ``?modal=1``, and swaps the
    response into ``#modal-root`` on a plain left-click; Ctrl/Cmd/Shift/
    middle-clicks fall through to the element's own href / new-tab handler.

    Replaces four ``hx-*`` attributes (~120 B) with one marker (~16 B) on
    every row / card / link — see the ``data-task-modal`` handler. The
    overlay never touches the address bar (htmx history off — ADR 0024); a
    shareable URL comes from the modal's expand button or a new tab.

    Args:
        task: A :class:`Task` instance. Kept for call-site clarity and
            future use; the URL now comes from the element's own
            href / data-task-url.

    Returns:
        Safe ``data-task-modal`` marker string for any task-linking element.
    """
    del task  # URL now resolved client-side from href / data-task-url
    return mark_safe("data-task-modal")


@register.simple_tag
def url_replace(request, key, value):
    """Return the current querystring with one key replaced.

    Used for pagination links that need to keep every other filter
    param intact while bumping ``page``.

    Args:
        request: The active ``HttpRequest``.
        key: Querystring key to overwrite.
        value: New value for that key.

    Returns:
        URL-encoded querystring (no leading ``?``).
    """
    params = request.GET.copy()
    params[key] = value
    return params.urlencode()


@register.simple_tag
def url_drop(request, key):
    """Return the current querystring with one key removed.

    The companion to :func:`url_replace`: a filter chip that is already
    on has to offer the way back off it, and that is the same URL minus
    its own key rather than the key set to some empty sentinel.

    Args:
        request: The active ``HttpRequest``.
        key: Querystring key to drop.

    Returns:
        URL-encoded querystring (no leading ``?``).
    """
    params = request.GET.copy()
    params.pop(key, None)
    return params.urlencode()


@register.simple_tag
def sort_url(request, key):
    """Build the ``?order=`` URL for clicking a sortable column header.

    Cycles the column's state on each click: not-active → asc → desc →
    not-active. All other querystring params (filters, view mode) are
    preserved.

    Args:
        request: The active ``HttpRequest``.
        key: Column key from ``apps.web.filters.SORTABLE_COLUMNS``.

    Returns:
        Relative URL with the new ``order`` querystring applied.
    """
    current = request.GET.get("order", "")
    current_key = current.lstrip("-")
    current_dir = "desc" if current.startswith("-") else "asc"

    if current_key != key:
        next_order = key
    elif current_dir == "asc":
        next_order = f"-{key}"
    else:
        next_order = ""

    params = request.GET.copy()
    if next_order:
        params["order"] = next_order
    else:
        params.pop("order", None)
    qs = params.urlencode()
    return f"?{qs}" if qs else request.path


@register.simple_tag
def sort_indicator(request, key):
    """Return ``↑``/``↓`` for the active sort column, empty otherwise.

    Used inside sortable ``<th>`` blocks alongside the column label so
    users can spot the current sort direction at a glance.

    Args:
        request: The active ``HttpRequest``.
        key: Column key being rendered.

    Returns:
        ``"↑"`` if the column is sorted ascending, ``"↓"`` if descending,
        ``""`` if this column is not the active sort.
    """
    current = request.GET.get("order", "")
    if current.lstrip("-") != key:
        return ""
    return "↓" if current.startswith("-") else "↑"


_EVENT_LABELS = {
    "task.created": _("created the task"),
    "task.status_changed": _("changed status"),
    "task.assigned": _("changed assignee"),
    "task.start_changed": _("changed start date"),
    "task.due_changed": _("changed due date"),
    "task.end_changed": _("changed end date"),
    "task.priority_changed": _("changed priority"),
    "task.labels_changed": _("changed labels"),
    "task.parent_changed": _("changed parent"),
    "task.epic_changed": _("changed epic"),
    "task.turned_into_epic": _("turned into an epic"),
    "task.turned_into_task": _("turned back into a task"),
    "task.updated": _("updated fields"),
    "task.archived": _("archived the task"),
    "task.unarchived": _("unarchived the task"),
    "task.link_added": _("added a link"),
    "task.link_removed": _("removed a link"),
    "task.deleted": _("deleted the task"),
    "comment.created": _("added a comment"),
    "comment.edited": _("edited a comment"),
    "comment.deleted": _("deleted a comment"),
    "attachment.created": _("attached a file"),
    "attachment.deleted": _("removed an attachment"),
    "member.added": _("added a member"),
    "member.removed": _("removed a member"),
    "member.role_changed": _("changed a member role"),
}


@register.filter(name="get_item")
def get_item(mapping, key):
    """Return ``mapping[key]`` from inside a template.

    Django's template engine cannot index dicts by a dynamic variable
    using ``{{ d.key }}`` when ``key`` is a string variable, so this
    filter wraps the lookup. Used in the project table view to render
    status / priority display names from the ``STATUS_LABELS`` and
    ``PRIORITY_CHOICES`` dicts passed in context.

    Args:
        mapping: A dict-like object.
        key: The key to look up. Returns an empty string when missing.

    Returns:
        The mapped value, or an empty string if ``key`` is not present.
    """
    if mapping is None:
        return ""
    try:
        return mapping[key]
    except (KeyError, TypeError, IndexError):
        # ``IndexError`` covers the edge case where ``mapping`` falls
        # back to Django's default ``string_if_invalid`` empty string
        # and ``key`` is an integer — ``"" [1]`` raises IndexError, not
        # the usual KeyError. Treat any "no such entry" outcome the
        # same way: render nothing.
        return ""


@register.filter(name="markdown", is_safe=True)
def markdown_filter(text):
    """Render a Markdown string to sanitized HTML, ready to inject as-is.

    Thin wrapper over :func:`apps.common.markdown.render_markdown`
    marked as safe so the template doesn't need an additional
    ``|safe``. ``bleach`` has already enforced the tag/attribute
    allowlist server-side, so the output is XSS-safe.

    Args:
        text: Raw Markdown source. ``None`` is treated as empty.

    Returns:
        A :class:`SafeString` containing sanitized HTML.
    """
    return mark_safe(render_markdown(text))


@register.filter(name="event_label")
def event_label(event_type):
    """Return a human-readable label for an :class:`ActivityLog` event_type.

    Falls back to the raw event_type when the mapping has no entry, so a
    new event_type never breaks the template — it just shows the code
    until a translation is added.

    Args:
        event_type: The ``ActivityLog.event_type`` string, e.g.
            ``"task.status_changed"``.

    Returns:
        A translated, lowercase verb phrase suitable for the timeline.
    """
    return _EVENT_LABELS.get(event_type, event_type)


@register.filter(name="status_label")
def status_label(value):
    """Return the human label for a task status key.

    Args:
        value: A ``Task.STATUS_*`` key, e.g. ``"in_review"``.

    Returns:
        The translated label, or the raw key if unknown.
    """
    from apps.tasks.models import Task

    return Task.STATUS_LABELS.get(value, value)


@register.filter(name="priority_label")
def priority_label(value):
    """Return the human label for a task priority value.

    Args:
        value: A ``Task.PRIORITY_*`` integer (or its string form).

    Returns:
        The translated label, or the raw value if unknown.
    """
    from apps.tasks.models import Task

    try:
        return dict(Task.PRIORITY_CHOICES).get(int(value), value)
    except (TypeError, ValueError):
        return value


# Status badge / priority text classes mirror ``_status_cell.html`` and
# ``_priority_cell.html`` so the activity-feed diff highlights a status
# or priority exactly like it renders on the task itself.
_STATUS_BADGE_CLASS = {
    "planned": "bg-muted text-subtle-foreground",
    "ready": "bg-cyan-100 dark:bg-cyan-900 text-cyan-700 dark:text-cyan-300",
    "to-do": "bg-blue-100 dark:bg-blue-900 text-blue-700 dark:text-blue-300",
    "in-progress": "bg-violet-100 dark:bg-violet-900 text-violet-700 dark:text-violet-300",
    "in-review": "bg-amber-100 dark:bg-amber-900 text-amber-700 dark:text-amber-300",
    "done": "bg-emerald-100 dark:bg-emerald-900 text-emerald-700 dark:text-emerald-300",
    "cancelled": "bg-zinc-100 dark:bg-zinc-800 text-zinc-500 dark:text-zinc-500 line-through",
}
_PRIORITY_TEXT_CLASS = {
    1: "text-red-400",
    2: "text-orange-400",
    3: "text-amber-400",
    4: "text-[#a5b4d9]",
    5: "text-placeholder-foreground",
}


@register.filter(name="status_badge_class")
def status_badge_class(value):
    """Return the badge bg+text classes for a status key.

    Args:
        value: A ``Task.STATUS_*`` key.

    Returns:
        A Tailwind class string matching the task's status badge.
    """
    return _STATUS_BADGE_CLASS.get(value, "bg-muted text-subtle-foreground")


_LINK_TOKEN_RE = re.compile(r"\[([^\]]+)\]\((?:mention|task):\d+\)")


@register.filter(name="strip_link_tokens")
def strip_link_tokens(text):
    """Collapse mention / task markdown tokens to their visible label.

    ``[@admin](mention:1)`` → ``@admin``; ``[VND-2](task:5)`` → ``VND-2``.
    Used for plain-text comment previews so the raw token doesn't leak.

    Args:
        text: Raw markdown snippet.

    Returns:
        The text with mention / task link tokens reduced to their label.
    """
    if not text:
        return text
    return _LINK_TOKEN_RE.sub(r"\1", text)


@register.filter(name="task_url_from_slug")
def task_url_from_slug(slug):
    """Build a task-detail URL from a ``PREFIX-NUMBER`` slug.

    Used by activity link events whose payload only carries the linked
    task's slug. Returns ``"#"`` for a malformed slug.

    Args:
        slug: A task slug, e.g. ``"VND-2"``.

    Returns:
        ``/projects/<prefix>/<number>/`` or ``"#"``.
    """
    if not slug or "-" not in slug:
        return "#"
    prefix, _, number = slug.rpartition("-")
    if not prefix or not number.isdigit():
        return "#"
    return f"/projects/{prefix}/{number}/"


@register.filter(name="priority_text_class")
def priority_text_class(value):
    """Return the text-colour class for a priority value.

    Args:
        value: A ``Task.PRIORITY_*`` integer (or its string form).

    Returns:
        A Tailwind text-colour class matching the priority cell.
    """
    try:
        return _PRIORITY_TEXT_CLASS.get(int(value), "text-placeholder-foreground")
    except (TypeError, ValueError):
        return "text-placeholder-foreground"


@register.simple_tag(name="task_url")
def task_url(task) -> str:
    """Return an unambiguous detail URL for ``task``.

    A slug prefix is unique per workspace, not globally, so the legacy
    ``/projects/SER/2/`` can name two different tasks for someone who
    belongs to both workspaces. Links generated inside the app always know
    which one they mean, so they use the canonical workspace-scoped route
    (ADR 0031) — ordinary clicks, including cross-workspace boards like All
    Tasks, land exactly where they point.

    Links that arrive without a workspace (older ones, pasted from chat, a
    bookmark) stay ambiguous by nature, and the detail view answers those
    with a disambiguation page instead of guessing.

    Args:
        task: The :class:`Task` to link to.

    Returns:
        The task's canonical, workspace-scoped detail path.
    """
    from apps.web.url_scoping import task_path

    return task_path(task)


@register.simple_tag(name="project_url")
def project_url(project) -> str:
    """Return an unambiguous detail URL for ``project``.

    Companion to :func:`task_url` — project keys collide the same way, so
    a link built inside the app names the workspace it means.

    Args:
        project: The :class:`Project` to link to.

    Returns:
        The project's canonical, workspace-scoped detail path.
    """
    from apps.web.url_scoping import project_path

    return project_path(project)


@register.simple_tag(takes_context=True, name="wurl")
def wurl(context, name, **kwargs):
    """Reverse a web URL under the workspace currently in view.

    The canonical route carries the workspace as its first segment
    (ADR 0031), which would otherwise mean passing it explicitly at every
    single ``{% url %}`` call site. This reads it from the page context
    instead, so templates say ``{% wurl 'inbox' %}`` and get
    ``/ksu24/inbox/``.

    Falls back to the legacy, workspace-less route when there is no active
    workspace — a brand-new account with no memberships yet, or a page
    rendered outside the workspace context processor. Those paths still
    resolve, so the link works either way.

    Args:
        context: Template context; supplies ``active_workspace``.
        name: URL name without the namespace, e.g. ``"inbox"``.
        **kwargs: Any further URL kwargs the pattern needs.

    Returns:
        The resolved path.
    """
    workspace = context.get("active_workspace")
    if workspace is None:
        return reverse(f"web:{name}", kwargs=kwargs)
    return reverse(f"web_ws:{name}", kwargs={"workspace": workspace.slug, **kwargs})


@register.filter(name="labels_payload")
def labels_payload(labels) -> str:
    """Serialise labels to the payload the table's hover popover is built from.

    The table row used to render a full pill per label into a popover
    that stays hidden until the row is hovered. Across the whole All
    Tasks page that markup was a third of the HTML — 5.4 MB at 777 rows
    — for something only one row ever shows. The row now ships names and
    colours and the page's one shared popover (``labelsPopover`` in
    ``acta.js``) builds the pills on hover.

    Django escapes the quotes when this lands in an attribute and the
    browser decodes them again, so the result must NOT be marked safe.

    Args:
        labels: An iterable of :class:`~apps.labels.models.Label`.

    Returns:
        A JSON array of ``{"n": name, "c": color}`` objects.
    """
    return json.dumps(
        [{"n": label.name, "c": label.color} for label in labels],
        separators=(",", ":"),
        ensure_ascii=False,
    )


#: What each kind of event looks like at a glance. A feed of thirty rows
#: is read by shape before it is read by word, and without this they are
#: thirty identical grey lines.
_EVENT_ICONS = {
    "task.created": "plus",
    "task.assigned": "user",
    "task.labels_changed": "tag",
    "task.due_changed": "calendar",
    "task.start_changed": "calendar",
    "task.end_changed": "calendar",
    "task.milestone_changed": "diamond",
    "milestone.created": "diamond",
    "milestone.closed": "diamond",
    "milestone.reopened": "diamond",
    "task.cycle_changed": "refresh-cw",
    "task.epic_changed": "layers",
    "task.parent_changed": "git-branch",
    "task.project_changed": "folder",
    "task.link_added": "link",
    "task.link_removed": "unlink",
    "task.updated": "pencil",
    "task.archived": "archive",
    "task.unarchived": "archive-restore",
    "system.task.archived": "archive",
    "task.turned_into_epic": "layers",
    "task.turned_into_task": "square-check",
    "comment.created": "message-square",
    "comment.edited": "message-square",
    "comment.deleted": "message-square",
    "attachment.created": "paperclip",
    "attachment.deleted": "paperclip",
    "meeting.created": "phone",
    "meeting.deleted": "phone",
}


@register.filter(name="event_icon")
def event_icon(event) -> str:
    """Return the icon name that stands for one activity event.

    A status change is the one kind that cannot be read off the type
    alone: landing in done, going out for review and being reopened are
    three different pieces of news, and the payload is what tells them
    apart.

    Args:
        event: An :class:`~apps.activity.models.ActivityLog` row.

    Returns:
        A lucide icon name, falling back to a neutral dot.
    """
    from apps.tasks.models import Task

    event_type = getattr(event, "event_type", "")
    if event_type == "task.status_changed":
        payload = getattr(event, "payload", None) or {}
        if payload.get("from") == Task.STATUS_DONE and payload.get("to") != Task.STATUS_DONE:
            return "rotate-ccw"
        return {
            Task.STATUS_DONE: "circle-check",
            Task.STATUS_IN_REVIEW: "eye",
            Task.STATUS_CANCELLED: "circle-slash",
        }.get(payload.get("to"), "circle-dot")
    return _EVENT_ICONS.get(event_type, "circle-dot")


@register.simple_tag(takes_context=True)
def task_table_config(context):
    """Print the virtual task table's config script (ADR 0039).

    Args:
        context: Template context of ``_table.html``.

    Returns:
        Safe ``<script type="application/json" data-vtable-config>`` markup.
    """
    from apps.web.task_rows import table_config_script

    return table_config_script(context)


@register.simple_tag(takes_context=True)
def task_list_config(context):
    """Print the JSON list view's config script (ADR 0039).

    Args:
        context: Template context of ``_list_panel.html``.

    Returns:
        Safe ``<script type="application/json" data-vtable-config>`` markup.
    """
    from apps.web.task_rows import config_script, list_config

    return config_script(list_config(context))


@register.simple_tag(takes_context=True)
def task_board_config(context):
    """Print the JSON board's config script (ADR 0039).

    Args:
        context: Template context of ``_kanban.html``.

    Returns:
        Safe ``<script type="application/json" data-vtable-config>`` markup.
    """
    from apps.web.task_rows import board_config, config_script

    return config_script(board_config(context))


@register.filter
def ai_on(workspace) -> bool:
    """Return whether the AI extras may render for ``workspace`` right now.

    Templates gate every AI shell on this, so with the model off, killed
    or down the shell is never emitted and the page is the page it was
    before AI existed. See ``apps.ai.switch`` and ADR 0047.

    Args:
        workspace: A ``Workspace`` or ``None``.

    Returns:
        True when the server, the workspace and the circuit breaker all
        allow it.
    """
    from apps.ai import switch

    return switch.enabled_for(workspace)


@register.simple_tag(takes_context=True)
def ai_text(context, text):
    """Render a model answer as formatted text, linking the tasks it names.

    Task keys become links only for tasks that exist and the reader may
    open; everything else in the answer is sanitised Markdown (lists, bold,
    code). One query for the whole answer.

    Args:
        context: Template context, for ``request.user``.
        text: The model's answer.

    Returns:
        Safe HTML.
    """
    from apps.ai import render
    from apps.web.views_common import _user_task_qs

    keys = render.keys_in(text)
    urls = {}
    request = context.get("request")
    user = getattr(request, "user", None)
    if keys and user is not None and user.is_authenticated:
        pairs = [key.rsplit("-", 1) for key in keys]
        found = (
            _user_task_qs(user)
            .select_related("project__workspace")
            .prefetch_related(None)
            .filter(
                project__slug_prefix__in={prefix for prefix, _n in pairs},
                number__in={int(number) for _p, number in pairs},
            )
        )
        for task in found:
            urls.setdefault(task.slug, task_url(task))
    return render.render(text, link=urls.get)


@register.filter
def ai_inline(text):
    """Render one short model-written line: bold, italic and code only.

    Args:
        text: A line from a model answer, such as an insight card's note.

    Returns:
        Safe HTML without block elements or links.
    """
    from apps.ai import render

    return render.render(text, inline=True)


@register.filter
def ai_wants(user, key: str) -> bool:
    """Return whether ``user`` kept the AI feature ``key`` on in their settings.

    Pair it with :func:`ai_on`: ``workspace|ai_on and request.user|ai_wants:"tldr"``.

    Args:
        user: The reader.
        key: One of ``apps.ai.switch.FEATURE_KEYS``.

    Returns:
        False when the user switched the feature off.
    """
    from apps.ai import switch

    return switch.feature_on(user, key)


@register.filter
def ai_discussion_size(task) -> int:
    """Return the comment count when a task's thread is worth summarising.

    Args:
        task: The task.

    Returns:
        The number of comments, or 0 below the threshold.
    """
    from apps.ai.features import DISCUSSION_MIN_COMMENTS

    count = task.comments.count()
    return count if count >= DISCUSSION_MIN_COMMENTS else 0


@register.simple_tag(takes_context=True)
def ai_hidden_filters(context) -> list[str]:
    """Return the AI-only filters in force on this page, named in words.

    Args:
        context: The template context (needs ``request``).

    Returns:
        Phrases for the AI search banner; empty when none apply.
    """
    from apps.web.filters import describe_ai_only_filters

    request = context.get("request")
    if request is None:
        return []
    return describe_ai_only_filters(
        request.GET,
        request_user=request.user,
        workspace=context.get("active_workspace"),
    )
