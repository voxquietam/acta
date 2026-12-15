"""Compact JSON rows for the virtualised task table (ADR 0039).

The task table used to ship every row as server-rendered HTML: about
5 KB a task, 13 MB and 85k DOM nodes on a 3000-task All Tasks. The table
now renders an empty shell and fetches this payload instead; the browser
keeps the rows as data and builds only the ones in view.

The payload is columnar so a task costs a JSON array, not an object with
repeated keys, and everything a row only points at (people, projects,
labels, epics, milestones, cycles) travels once in a lookup table keyed by
id. The number of queries is fixed whatever the row count: the task query
itself, the task-label pairs, and one query per lookup table.
"""

import datetime
import hashlib
import json

from django.contrib.auth import get_user_model
from django.db.models import Exists, Max, OuterRef, Q
from django.http import HttpResponse, HttpResponseNotModified
from django.templatetags.static import static
from django.urls import reverse
from django.utils import dateformat, timezone
from django.utils.html import _json_script_escapes
from django.utils.safestring import mark_safe
from django.utils.translation import gettext, ngettext

from apps.activity.models import ActivityLog
from apps.cycles.models import Cycle
from apps.labels.models import Label
from apps.milestones.models import Milestone
from apps.projects.models import Project
from apps.tasks.models import Task

#: Bump when the shape of a row or a lookup table changes, so a client
#: built for another shape can refuse the payload instead of misreading it.
PAYLOAD_VERSION = 1

#: Row columns, in order. The client reads them by these names.
COLUMNS = [
    "id",
    "number",
    "title",
    "status",
    "priority",
    "size",
    "assignee",
    "project",
    "epic",
    "milestone",
    "cycle",
    "labels",
    "due",
    "updated",
    "created",
    "completed",
    "flags",
    "text",
]

#: Bits of the ``flags`` column.
FLAG_ARCHIVED = 1
FLAG_RECURRING = 2
FLAG_BLOCKED = 4
FLAG_BLOCKING = 8
FLAG_SIZE_AGENT = 16

#: Stand-in number for URL templates; the client swaps the real one in.
URL_NUMBER_PLACEHOLDER = 987654321

#: Characters of the description that feed the client-side search, the
#: same cut ``task_filter_attrs`` uses for the old row's haystack.
SEARCH_DESCRIPTION_CHARS = 160


def _blocked_annotations():
    """Return ``Exists`` annotations for the blocked / blocking flags.

    Mirrors :attr:`Task.is_blocked` and :attr:`Task.is_blocking` as two
    correlated subqueries, so the flags cost nothing per row.

    Returns:
        A dict of annotation name to ``Exists`` expression.
    """
    through = Task.blocks.through
    open_task = ~Q(status=Task.STATUS_DONE) & Q(archived_at__isnull=True)
    blockers = through.objects.filter(
        to_task_id=OuterRef("pk"),
        from_task__in=Task.objects.filter(open_task),
    )
    blocked = through.objects.filter(
        from_task_id=OuterRef("pk"),
        to_task__in=Task.objects.filter(open_task),
    )
    return {
        "row_is_blocked": Exists(blockers),
        "row_is_blocking": Exists(blocked),
    }


def _local_day(value):
    """Return the local ``YYYY-MM-DD`` of a datetime, or ``""``.

    Args:
        value: An aware datetime or ``None``.

    Returns:
        The ISO date in the active time zone, or an empty string.
    """
    if not value:
        return ""
    return timezone.localtime(value).date().isoformat()


def _task_rows(qs):
    """Evaluate ``qs`` into row arrays plus the ids the lookups need.

    Args:
        qs: A filtered, ordered Task queryset. Its ``select_related`` and
            ``prefetch_related`` are dropped: rows are read with
            ``values_list``.

    Returns:
        A tuple ``(rows, refs)`` where ``rows`` is a list of row arrays in
        :data:`COLUMNS` order (``labels`` still empty) and ``refs`` maps
        each lookup name to the set of ids the rows point at.
    """
    fields = [
        "id",
        "number",
        "title",
        "status",
        "priority",
        "size",
        "assignee_id",
        "project_id",
        "epic_id",
        "milestone_id",
        "cycle_id",
        "due_date",
        "updated_at",
        "created_at",
        "completed_at",
        "archived_at",
        "recurrence_id",
        "size_source",
        "row_is_blocked",
        "row_is_blocking",
        "description",
    ]
    values = qs.select_related(None).prefetch_related(None).annotate(**_blocked_annotations()).values_list(*fields)
    rows = []
    refs = {
        "users": set(),
        "projects": set(),
        "epics": set(),
        "milestones": set(),
        "cycles": set(),
    }
    for (
        pk,
        number,
        title,
        status,
        priority,
        size,
        assignee_id,
        project_id,
        epic_id,
        milestone_id,
        cycle_id,
        due_date,
        updated_at,
        created_at,
        completed_at,
        archived_at,
        recurrence_id,
        size_source,
        is_blocked,
        is_blocking,
        description,
    ) in values:
        flags = (
            (FLAG_ARCHIVED if archived_at else 0)
            | (FLAG_RECURRING if recurrence_id else 0)
            | (FLAG_BLOCKED if is_blocked else 0)
            | (FLAG_BLOCKING if is_blocking else 0)
            | (FLAG_SIZE_AGENT if size_source == "agent" else 0)
        )
        rows.append(
            [
                pk,
                number,
                title,
                status,
                priority or 0,
                size,
                assignee_id,
                project_id,
                epic_id,
                milestone_id,
                cycle_id,
                [],
                due_date.isoformat() if due_date else "",
                int(updated_at.timestamp()) if updated_at else 0,
                _local_day(created_at),
                _local_day(completed_at),
                flags,
                (description or "")[:SEARCH_DESCRIPTION_CHARS].lower(),
            ],
        )
        if assignee_id:
            refs["users"].add(assignee_id)
        refs["projects"].add(project_id)
        if epic_id:
            refs["epics"].add(epic_id)
        if milestone_id:
            refs["milestones"].add(milestone_id)
        if cycle_id:
            refs["cycles"].add(cycle_id)
    return rows, refs


def _attach_labels(rows):
    """Fill each row's ``labels`` column and return the label ids used.

    One query over the M2M table, ordered the way ``Label.Meta.ordering``
    orders a task's labels everywhere else.

    Args:
        rows: Row arrays from :func:`_task_rows`; changed in place.

    Returns:
        The set of label ids the rows carry.
    """
    if not rows:
        return set()
    by_id = {row[0]: row for row in rows}
    label_col = COLUMNS.index("labels")
    pairs = (
        Task.labels.through.objects.filter(task_id__in=list(by_id))
        .order_by(
            "label__position",
            "label__name",
        )
        .values_list(
            "task_id",
            "label_id",
        )
    )
    used = set()
    for task_id, label_id in pairs:
        by_id[task_id][label_col].append(label_id)
        used.add(label_id)
    return used


def _project_lookup(ids):
    """Return the projects table: name, key, icon and the row URL templates.

    Args:
        ids: Project ids the rows point at.

    Returns:
        ``{id: [name, slug_prefix, workspace_name, icon, icon_class, task_url, menu_url]}``.
    """
    out = {}
    for project in Project.objects.filter(id__in=ids).select_related("workspace"):
        task_url = reverse(
            "web_ws:task_detail",
            kwargs={
                "workspace": project.workspace.slug,
                "slug_prefix": project.slug_prefix,
                "number": URL_NUMBER_PLACEHOLDER,
            },
        )
        menu_url = reverse(
            "web:task_context_menu",
            kwargs={
                "slug_prefix": project.slug_prefix,
                "number": URL_NUMBER_PLACEHOLDER,
            },
        )
        out[project.id] = [
            project.name,
            project.slug_prefix,
            project.workspace.name,
            project.icon or "folder",
            project.icon_color_class,
            task_url,
            menu_url,
        ]
    return out


def _user_lookup(ids):
    """Return the people table: display name, avatar version and colour.

    Args:
        ids: User ids the rows point at.

    Returns:
        ``{id: [display_name, avatar_version, avatar_color]}``; an empty
        version means the person has no photo.
    """
    return {
        user.id: [
            user.display_name,
            user.avatar_version,
            user.avatar_color,
        ]
        for user in get_user_model().objects.filter(id__in=ids)
    }


def _epic_lookup(ids):
    """Return the epics table: title and detail URL.

    Args:
        ids: Epic (task) ids the rows point at.

    Returns:
        ``{id: [title, url]}``.
    """
    out = {}
    epics = Task.objects.filter(id__in=ids).values_list(
        "id",
        "title",
        "number",
        "project__slug_prefix",
        "project__workspace__slug",
    )
    for pk, title, number, prefix, workspace in epics:
        out[pk] = [
            title,
            reverse(
                "web_ws:task_detail",
                kwargs={
                    "workspace": workspace,
                    "slug_prefix": prefix,
                    "number": number,
                },
            ),
        ]
    return out


def _milestone_lookup(ids):
    """Return the milestones table: name, detail URL, date and state.

    Args:
        ids: Milestone ids the rows point at.

    Returns:
        ``{id: [name, url, target_date, is_closed]}``; the date is ISO.
    """
    out = {}
    for pk, name, workspace, target_date, closed_at in Milestone.objects.filter(id__in=ids).values_list(
        "id",
        "name",
        "workspace__slug",
        "target_date",
        "closed_at",
    ):
        out[pk] = [
            name,
            reverse(
                "web_ws:milestone_detail",
                kwargs={
                    "workspace": workspace,
                    "pk": pk,
                },
            ),
            target_date.isoformat() if target_date else "",
            closed_at is not None,
        ]
    return out


def _cycle_lookup(ids):
    """Return the cycles table: number, display name and lifecycle state.

    Args:
        ids: Cycle ids the rows point at.

    Returns:
        ``{id: [number, display_name, status]}``.
    """
    return {
        cycle.id: [
            cycle.number,
            str(cycle.display_name),
            cycle.status,
        ]
        for cycle in Cycle.objects.filter(id__in=ids)
    }


def _status_since(rows):
    """Return the day each task last changed status, for the aging bar.

    The same source as the ``status_since`` annotation of the project board
    (the task's latest ``task.status_changed`` activity row), read as one
    grouped query over the rows' ids instead of a subquery per row. Tasks
    that never changed status are left out; the bar is then absent, as on
    the server-rendered card.

    Args:
        rows: Row arrays in :data:`COLUMNS` order.

    Returns:
        A dict of task id to the UTC ``YYYY-MM-DD`` of that change.
    """
    ids = [row[0] for row in rows]
    if not ids:
        return {}
    changes = (
        ActivityLog.objects.filter(
            target_type=ActivityLog.TARGET_TASK,
            target_id__in=ids,
            event_type="task.status_changed",
        )
        .values("target_id")
        .annotate(at=Max("created_at"))
        .values_list(
            "target_id",
            "at",
        )
    )
    return {target_id: at.date().isoformat() for target_id, at in changes}


def _month_names():
    """Return the twelve short month names of the active language.

    The table prints dates as Django's ``M j`` (``Dec 15``). Building
    them client-side with these names keeps the output identical to the
    server-rendered rows in every language.

    Returns:
        A list of twelve strings, January first.
    """
    return [dateformat.format(datetime.date(2000, month, 1), "M") for month in range(1, 13)]


def build_payload(qs, aging=False):
    """Build the table payload for a filtered, ordered task queryset.

    Args:
        qs: The queryset the table would have rendered, in table order.
        aging: Also send ``since``, the day each task last changed status,
            for the aging bar of a project's board.

    Returns:
        A JSON-serialisable dict: ``rows`` in :data:`COLUMNS` order plus the
        lookup tables they point into.
    """
    rows, refs = _task_rows(qs)
    label_ids = _attach_labels(rows)
    labels = {label.id: [label.name, label.color] for label in Label.objects.filter(id__in=label_ids)}
    payload = {
        "v": PAYLOAD_VERSION,
        "today": timezone.localdate().isoformat(),
        "months": _month_names(),
        "avatar_url": reverse(
            "accounts:serve_avatar",
            kwargs={
                "user_id": URL_NUMBER_PLACEHOLDER,
            },
        ),
        "placeholder": str(URL_NUMBER_PLACEHOLDER),
        "cols": COLUMNS,
        "rows": rows,
        "users": _user_lookup(refs["users"]),
        "projects": _project_lookup(refs["projects"]),
        "labels": labels,
        "epics": _epic_lookup(refs["epics"]),
        "milestones": _milestone_lookup(refs["milestones"]),
        "cycles": _cycle_lookup(refs["cycles"]),
    }
    if aging:
        payload["since"] = _status_since(rows)
    return payload


def payload_response(request, qs):
    """Return the table payload as JSON, honouring ``If-None-Match``.

    The ETag hashes the body, so it changes whenever anything a row shows
    changes — including a renamed person or label, which leaves the task's
    own ``updated_at`` alone. A matching revalidation answers 304 and the
    browser reuses the body it already has.

    ``?ids=1,2,3`` narrows the answer to those tasks, still through every
    filter of the page. The client uses it to patch rows after a live
    event: a task that comes back is upserted, one that does not has left
    the view. ``?aging=1`` adds the ``since`` table (see :func:`build_payload`).

    Args:
        request: The active request.
        qs: The filtered, ordered task queryset of the page.

    Returns:
        A JSON ``HttpResponse`` or ``HttpResponseNotModified``.
    """
    raw_ids = request.GET.get("ids")
    if raw_ids is not None:
        ids = [int(part) for part in raw_ids.split(",") if part.strip().isdigit()][:500]
        qs = qs.filter(id__in=ids)
    body = json.dumps(
        build_payload(qs, aging=request.GET.get("aging") == "1"),
        separators=(
            ",",
            ":",
        ),
        ensure_ascii=False,
    ).encode("utf-8")
    etag = '"' + hashlib.blake2b(body, digest_size=12).hexdigest() + '"'
    if request.headers.get("If-None-Match") == etag:
        response = HttpResponseNotModified()
    else:
        response = HttpResponse(
            body,
            content_type="application/json",
        )
    response["ETag"] = etag
    response["Cache-Control"] = "private, no-cache"
    response["Vary"] = "Cookie"
    return response


def _order_clauses(order):
    """Parse a ``?order=``-shaped string into client sort clauses.

    Args:
        order: Comma-separated keys, ``-`` prefix for descending.

    Returns:
        A list of ``{"key", "dir"}`` dicts, most significant first.
    """
    clauses = []
    for token in (order or "").split(","):
        token = token.strip()
        if token:
            clauses.append(
                {
                    "key": token.lstrip("-"),
                    "dir": "desc" if token.startswith("-") else "asc",
                },
            )
    return clauses


def page_rows_url(request):
    """Return the ``?panel=rows`` URL of the page a shell is rendered for.

    The browser cannot always derive it from the address bar: a boosted
    htmx navigation settles (and mounts the surface) before it pushes the
    new URL, so ``window.location`` still names the previous page. The
    shell carries this URL instead; ``panel`` is forced to ``rows`` and
    the fragment-only parameters are dropped.

    Args:
        request: The request the shell is rendered for, or ``None``.

    Returns:
        Path and query, or ``""`` without a request.
    """
    if request is None:
        return ""
    params = request.GET.copy()
    for key in (
        "axis_only",
        "ids",
        "aging",
    ):
        params.pop(key, None)
    params["panel"] = "rows"
    return f"{request.path}?{params.urlencode()}"


def table_config(context):
    """Return the static half of the virtual table: labels, classes, columns.

    Rendered once into the table shell, so the per-row payload carries data
    only. Every string is an existing msgid of ``_table_row.html``.

    Args:
        context: The template context of ``_table.html``.

    Returns:
        A JSON-serialisable dict read by ``static_src/js/task_table.js``.
    """
    from apps.web.templatetags.web_extras import _PRIORITY_TEXT_CLASSES, _STATUS_BADGE_CLASSES

    request = context.get("request")
    priority_classes = {
        0: "text-zinc-600 hover:ring-zinc-600/40",
    }
    priority_classes.update(_PRIORITY_TEXT_CLASSES)
    return {
        "strings": {
            "filterPriority": gettext("Filter by priority"),
            "noPriority": gettext("No priority"),
            "archived": gettext("Archived"),
            "recurring": gettext("Recurring task"),
            "blocked": gettext("Blocked by open tasks"),
            "blocking": gettext("Blocking other tasks"),
            "cycle": gettext("Cycle"),
            "filterStatus": gettext("Filter by status"),
            "filterSize": gettext("Filter by size"),
            "filterAssignee": gettext("Filter by assignee"),
            "unassigned": gettext("Unassigned"),
            "filterProject": gettext("Filter by project"),
            "empty": gettext("No tasks."),
        },
        "statusLabels": {key: str(label) for key, label in Task.STATUS_LABELS.items()},
        "statusClasses": _STATUS_BADGE_CLASSES,
        "priorityLabels": {value: str(label) for value, label in Task.PRIORITY_CHOICES},
        "priorityClasses": priority_classes,
        "sprite": static("sprites/lucide.svg"),
        "showLabels": bool(context.get("show_labels")),
        "showProject": bool(context.get("show_project")),
        "showEpic": bool(context.get("epics_enabled")),
        "showMilestone": bool(context.get("milestones_enabled")),
        "colspan": context.get("table_colspan") or 9,
        "meId": request.user.id if request and request.user.is_authenticated else None,
        "rowsUrl": page_rows_url(request),
        "defaultOrder": _order_clauses(context.get("default_order")),
    }


def _plural_forms(singular, plural):
    """Return a msgid pair's translations keyed by CLDR plural category.

    The client picks the category with ``Intl.PluralRules`` and fills the
    number in. The sample numbers hit each category in every language the
    app ships (English: one / other; Ukrainian: one / few / many).

    Args:
        singular: The singular msgid, with its ``%(...)`` placeholder.
        plural: The plural msgid.

    Returns:
        ``{"one", "few", "many", "other"}`` to the unformatted translation.
    """
    return {
        "one": ngettext(singular, plural, 1),
        "few": ngettext(singular, plural, 2),
        "many": ngettext(singular, plural, 5),
        "other": ngettext(singular, plural, 5),
    }


def _row_strings():
    """Return the strings every JSON-rendered task surface shares.

    Returns:
        A dict of client key to translated string.
    """
    return {
        "filterPriority": gettext("Filter by priority"),
        "noPriority": gettext("No priority"),
        "archived": gettext("Archived"),
        "recurring": gettext("Recurring task"),
        "blocked": gettext("Blocked by open tasks"),
        "blocking": gettext("Blocking other tasks"),
        "cycle": gettext("Cycle"),
        "filterStatus": gettext("Filter by status"),
        "filterSize": gettext("Filter by size"),
        "filterAssignee": gettext("Filter by assignee"),
        "unassigned": gettext("Unassigned"),
        "filterProject": gettext("Filter by project"),
        "agentSize": gettext("Estimated by an agent"),
        "epic": gettext("Epic"),
        "milestone": gettext("Milestone"),
    }


def _shared_config(context):
    """Return the config keys the table, the list and the board share.

    Args:
        context: The template context of the surface's shell.

    Returns:
        A JSON-serialisable dict.
    """
    request = context.get("request")
    return {
        "statusLabels": {key: str(label) for key, label in Task.STATUS_LABELS.items()},
        "priorityLabels": {value: str(label) for value, label in Task.PRIORITY_CHOICES},
        "sprite": static("sprites/lucide.svg"),
        "meId": request.user.id if request and request.user.is_authenticated else None,
        "rowsUrl": page_rows_url(request),
        "lang": getattr(request, "LANGUAGE_CODE", None) or "en",
        "statusOrder": list(Task.STATUS_VALUES),
    }


def list_config(context):
    """Return the static half of the JSON list view: labels, axes, classes.

    Every string is an existing msgid of ``_task_row.html``,
    ``_list_axis_section.html`` or ``apps/web/grouping.py``.

    Args:
        context: The template context of ``_list_panel.html``.

    Returns:
        A JSON-serialisable dict read by ``static_src/js/task_list_view.js``.
    """
    from apps.web.grouping import _PRIORITY_TONES, _STATUS_TONES
    from apps.web.templatetags.web_extras import _NEXT_STATUS, _PRIORITY_TEXT_CLASSES, _STATUS_DOT_CLASSES

    strings = _row_strings()
    strings.update(
        {
            "selectTask": gettext("Select task"),
            "selectSection": gettext("Select all tasks in this section"),
            "promoteTo": gettext("Promote to %(label)s"),
            "overWip": gettext("Over your WIP limit"),
            "overWipShort": gettext("over WIP"),
            "emptyTitle": gettext("No tasks match these filters"),
            "emptyHint": gettext("Try a different group axis or clear filters."),
            "overdue": gettext("Overdue"),
            "today": gettext("Today"),
            "week": gettext("This week"),
            "later": gettext("Later"),
            "noDeadline": gettext("No deadline"),
            "recentlyDone": gettext("Recently done"),
            "backlog": gettext("Backlog"),
            "noMilestone": gettext("No milestone"),
            "noEpic": gettext("No epic"),
        },
    )
    config = _shared_config(context)
    config.update(
        {
            "strings": strings,
            "past": _plural_forms("%(counter)s past", "%(counter)s past"),
            "statusTones": _STATUS_TONES,
            "priorityTones": {str(key): tone for key, tone in _PRIORITY_TONES.items()},
            "statusDotClasses": _STATUS_DOT_CLASSES,
            "priorityClasses": _PRIORITY_TEXT_CLASSES,
            "nextStatus": _NEXT_STATUS,
            "axis": context.get("list_axis") or "project",
            "axes": [option["key"] for option in context.get("list_axis_options") or []],
            "keepEmpty": list(context.get("list_keep_empty") or []),
            "wipOver": context.get("wip_self_over") or {},
            "defaultOrder": _order_clauses(context.get("default_order")),
        },
    )
    return config


def _timesince_strings():
    """Return Django's ``timesince`` unit strings by plural category.

    Returns:
        ``{"units": {unit: forms}, "sep": ", "}`` for the client port.
    """
    from django.utils.timesince import TIME_STRINGS

    units = {}
    for name, lazy in TIME_STRINGS.items():
        units[name] = {
            "one": lazy % {"num": 1},
            "few": lazy % {"num": 2},
            "many": lazy % {"num": 5},
            "other": lazy % {"num": 5},
        }
        for key, sample in (("one", "1"), ("few", "2"), ("many", "5"), ("other", "5")):
            units[name][key] = units[name][key].replace(sample, "{n}", 1)
    return {
        "units": units,
        "sep": gettext(", "),
    }


def board_config(context):
    """Return the static half of the JSON board: labels and card classes.

    Args:
        context: The template context of ``_kanban.html``.

    Returns:
        A JSON-serialisable dict read by ``static_src/js/task_board_view.js``.
    """
    strings = _row_strings()
    strings.update(
        {
            "sizeEstimate": gettext("Size estimate"),
            "due": gettext("Due"),
            "empty": gettext("empty"),
            "overWipLimit": gettext("over WIP limit"),
        },
    )
    config = _shared_config(context)
    if context.get("vboard_aging"):
        config["aging"] = _plural_forms("%(days)s day in this column", "%(days)s days in this column")
    config.update(
        {
            "strings": strings,
            "timesince": _timesince_strings(),
            "showProject": bool(context.get("show_project")),
            "statuses": [column["key"] for column in context.get("columns") or []],
            "overMembers": {
                column["key"]: {str(user_id): count for user_id, count in column.get("over_members_map", {}).items()}
                for column in context.get("columns") or []
            },
        },
    )
    return config


def config_script(data):
    """Return a view config as an inert ``<script type="application/json">``.

    Escaped like Django's ``json_script`` so a label or status name can
    never close the tag.

    Args:
        data: A JSON-serialisable config dict.

    Returns:
        Safe HTML for the shell.
    """
    body = json.dumps(
        data,
        separators=(
            ",",
            ":",
        ),
        ensure_ascii=False,
    ).translate(_json_script_escapes)
    return mark_safe(f'<script type="application/json" data-vtable-config>{body}</script>')


def table_config_script(context):
    """Return :func:`table_config` as an inert ``<script type="application/json">``.

    Args:
        context: The template context of ``_table.html``.

    Returns:
        Safe HTML for the shell.
    """
    return config_script(table_config(context))
