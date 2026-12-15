"""Shared helpers for the performance bench scripts in ``scripts/perf/``.

Every bench script measures the same pages of the ``seed_perf`` workspace,
so the page list, the Django bootstrap and the session cookie live here.
"""

import os
from pathlib import Path
import statistics
import sys

REPO_ROOT = Path(__file__).resolve().parents[2]

DEFAULT_WORKSPACE = "perf"
DEFAULT_USER = "perf-1"
TASK_DETAIL_PROJECT = "PLT"
TASK_DETAIL_NUMBER = 42


def pages(workspace=DEFAULT_WORKSPACE):
    """Return the key pages measured by every bench, as ``(key, label, path)``.

    Args:
        workspace: Slug of the seeded bench workspace.

    Returns:
        A list of ``(key, label, path)`` tuples, All Tasks table first.
    """
    ws = f"/{workspace}"
    project = f"{ws}/projects/{TASK_DETAIL_PROJECT}"
    return [
        (
            "all_tasks_table",
            "All Tasks · table",
            f"{ws}/tasks/?view=table",
        ),
        (
            "all_tasks_kanban",
            "All Tasks · kanban",
            f"{ws}/tasks/?view=kanban",
        ),
        (
            "all_tasks_list",
            "All Tasks · list",
            f"{ws}/tasks/?view=list",
        ),
        (
            "project_board",
            "Project board (600)",
            f"{project}/?view=kanban",
        ),
        (
            "project_list",
            "Project list (600)",
            f"{project}/?view=list",
        ),
        (
            "project_table",
            "Project table (600)",
            f"{project}/?view=table",
        ),
        (
            "task_detail",
            "Task detail",
            f"{project}/{TASK_DETAIL_NUMBER}/",
        ),
        (
            "my_work",
            "My Work",
            f"{ws}/my-work/",
        ),
        (
            "inbox",
            "Inbox",
            f"{ws}/inbox/",
        ),
    ]


def data_endpoints(workspace=DEFAULT_WORKSPACE):
    """Return the JSON endpoints the server bench measures next to the pages.

    The task tables, the All Tasks list and board and My Work's list fetch
    their rows as JSON after the page (ADR 0039), so the page's own server
    time no longer covers them.

    Args:
        workspace: Slug of the seeded bench workspace.

    Returns:
        A list of ``(key, label, path)`` tuples.
    """
    ws = f"/{workspace}"
    return [
        (
            "all_tasks_rows",
            "All Tasks · rows JSON",
            f"{ws}/tasks/?view=table&panel=rows",
        ),
        (
            "project_rows",
            "Project table · rows JSON",
            f"{ws}/projects/{TASK_DETAIL_PROJECT}/?view=table&panel=rows",
        ),
        (
            "my_work_rows",
            "My Work · rows JSON",
            f"{ws}/my-work/?panel=rows",
        ),
    ]


def nav_scenarios(workspace=DEFAULT_WORKSPACE):
    """Return the in-app navigation cases of the browser bench (stream S5).

    Each case starts on ``from`` and clicks the first element matching
    ``selector``: ``page`` cases are sidebar links swapped into
    ``#app-content``, ``modal`` cases are task links opened into
    ``#modal-root``. ``sweep`` names the sidebar links the pointer passes
    over to count requests sent by plain mouse movement.

    Args:
        workspace: Slug of the seeded bench workspace.

    Returns:
        A dict ``{"scenarios": [...], "sweep": {...}}`` for ``bench_browser.js --nav``.
    """
    ws = f"/{workspace}"
    project_table = f"{ws}/projects/{TASK_DETAIL_PROJECT}/?view=table"
    return {
        "scenarios": [
            {
                "key": "inbox_to_my_work",
                "label": "Sidebar: Inbox → My Work",
                "kind": "page",
                "from": f"{ws}/inbox/",
                "selector": f'aside a[href="{ws}/my-work/"]',
            },
            {
                "key": "my_work_to_inbox",
                "label": "Sidebar: My Work → Inbox",
                "kind": "page",
                "from": f"{ws}/my-work/",
                "selector": f'aside a[href="{ws}/inbox/"]',
            },
            {
                "key": "inbox_to_projects",
                "label": "Sidebar: Inbox → Projects",
                "kind": "page",
                "from": f"{ws}/inbox/",
                "selector": f'aside a[href="{ws}/projects/"]',
            },
            {
                "key": "my_work_modal",
                "label": "My Work → task modal",
                "kind": "modal",
                "from": f"{ws}/my-work/",
                "selector": "#app-content a[data-task-modal] >> visible=true",
            },
            {
                "key": "project_table_modal",
                "label": "Project table → task modal",
                "kind": "modal",
                "from": project_table,
                "selector": "#app-content tr.acta-row a[data-task-modal] >> visible=true",
            },
        ],
        "sweep": {
            "from": f"{ws}/inbox/",
            "selector": "aside a.acta-rail-link[href]",
        },
    }


def setup_django(settings_module="acta.settings.bench"):
    """Put the repo on ``sys.path`` and initialise Django.

    Args:
        settings_module: Settings used unless ``DJANGO_SETTINGS_MODULE`` is already set.
    """
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", settings_module)
    import django

    django.setup()


def bench_user(username=DEFAULT_USER):
    """Return the seeded bench user.

    Must be called after :func:`setup_django`.

    Args:
        username: Username of the seeded user.

    Returns:
        The user instance.

    Raises:
        SystemExit: If the bench data has not been seeded yet.
    """
    from django.contrib.auth import get_user_model

    try:
        return get_user_model().objects.get(username=username)
    except get_user_model().DoesNotExist:
        raise SystemExit(f"User {username!r} not found: run `python manage.py seed_perf` first")


def session_cookie(username=DEFAULT_USER):
    """Log the bench user in and return the session cookie for HTTP clients.

    Must be called after :func:`setup_django`. The session is written to the
    configured session backend, so a live server sharing the database (or
    the cache) accepts it.

    Args:
        username: Username of the seeded user.

    Returns:
        A ``(cookie_name, cookie_value)`` pair.
    """
    from django.conf import settings
    from django.test import Client

    client = Client()
    client.force_login(bench_user(username))
    name = settings.SESSION_COOKIE_NAME
    return name, client.cookies[name].value


def median(values):
    """Return the median of ``values`` or ``None`` for an empty list.

    Args:
        values: Numbers to summarise.

    Returns:
        The median, or ``None``.
    """
    return statistics.median(values) if values else None


def fmt_ms(value):
    """Format milliseconds for the report table.

    Args:
        value: Milliseconds, or ``None``.

    Returns:
        ``"1.23 s"`` above a second, ``"123 ms"`` otherwise, ``"—"`` for ``None``.
    """
    if value is None:
        return "—"
    if value >= 1000:
        return f"{value / 1000:.2f} s"
    return f"{value:.0f} ms"


def fmt_bytes(value):
    """Format a byte count for the report table.

    Args:
        value: Number of bytes, or ``None``.

    Returns:
        A human-readable size such as ``"12.8 MB"``.
    """
    if value is None:
        return "—"
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f} MB"
    if value >= 1_000:
        return f"{value / 1_000:.0f} KB"
    return f"{value} B"


def print_table(headers, rows):
    """Print a Markdown table, so the output pastes straight into a PR.

    Args:
        headers: Column titles.
        rows: Iterable of row value lists, already formatted as strings.
    """
    rows = [[str(c) for c in row] for row in rows]
    widths = [max(len(h), *(len(r[i]) for r in rows)) if rows else len(h) for i, h in enumerate(headers)]
    print("| " + " | ".join(h.ljust(w) for h, w in zip(headers, widths)) + " |")
    print("|" + "|".join("-" * (w + 2) for w in widths) + "|")
    for row in rows:
        print("| " + " | ".join(c.ljust(w) for c, w in zip(row, widths)) + " |")
