"""Server-side page bench: response time, DB queries and HTML size.

Renders every key page in-process through the Django test client, so the
numbers isolate Django (views, ORM, templates) from the network and the
browser. Also times one inline status change, the most common write.

Usage::

    DJANGO_SETTINGS_MODULE=acta.settings.bench python scripts/perf/bench_server.py
    python scripts/perf/bench_server.py --runs 5 --json out.json
"""

import argparse
import gzip
import json
import time

import perf_common


def measure_get(client, path, runs):
    """Time ``runs`` GETs of ``path`` after one warm-up request.

    Args:
        client: A logged-in Django test client.
        path: URL path to request.
        runs: Number of measured requests.

    Returns:
        A dict with median ``server_ms`` and ``db_ms``, the query count,
        raw and gzip HTML size, and the HTTP status.
    """
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    response = client.get(path)
    times = []
    db_times = []
    queries = 0
    for _ in range(runs):
        with CaptureQueriesContext(connection) as ctx:
            start = time.perf_counter()
            response = client.get(path)
            times.append((time.perf_counter() - start) * 1000)
        db_times.append(sum(float(q["time"]) for q in ctx.captured_queries) * 1000)
        queries = len(ctx.captured_queries)
    body = response.content
    return {
        "status": response.status_code,
        "server_ms": perf_common.median(times),
        "db_ms": perf_common.median(db_times),
        "queries": queries,
        "html_bytes": len(body),
        "html_gzip_bytes": len(gzip.compress(body, compresslevel=6)),
    }


def measure_status_change(client, workspace, runs):
    """Time the inline status change endpoint, flipping one task back and forth.

    Args:
        client: A logged-in Django test client.
        workspace: Slug of the bench workspace.
        runs: Number of measured status changes.

    Returns:
        A dict with median ``server_ms`` and the query count of one change.
    """
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    path = f"/{workspace}/projects/{perf_common.TASK_DETAIL_PROJECT}/{perf_common.TASK_DETAIL_NUMBER}/status/"
    targets = [
        "in-progress",
        "to-do",
    ]
    client.post(path, {"status": targets[1]})
    times = []
    queries = 0
    for i in range(runs):
        with CaptureQueriesContext(connection) as ctx:
            start = time.perf_counter()
            response = client.post(path, {"status": targets[i % 2]})
            times.append((time.perf_counter() - start) * 1000)
        queries = len(ctx.captured_queries)
    client.post(path, {"status": targets[1]})
    return {
        "status": response.status_code,
        "server_ms": perf_common.median(times),
        "queries": queries,
    }


def run(workspace, username, runs):
    """Measure every key page plus the status change.

    Args:
        workspace: Slug of the bench workspace.
        username: Bench user to log in as.
        runs: Measured requests per page.

    Returns:
        ``{"pages": {key: metrics}, "status_change": metrics}``.
    """
    from django.test import Client

    client = Client(SERVER_NAME="localhost")
    client.force_login(perf_common.bench_user(username))
    results = {}
    for key, _label, path in perf_common.pages(workspace) + perf_common.data_endpoints(workspace):
        results[key] = measure_get(client, path, runs)
    return {
        "pages": results,
        "status_change": measure_status_change(client, workspace, runs),
    }


def print_report(data, workspace):
    """Print the server bench as a Markdown table.

    Args:
        data: The dict returned by :func:`run`.
        workspace: Slug of the bench workspace.
    """
    rows = []
    for key, label, _path in perf_common.pages(workspace) + perf_common.data_endpoints(workspace):
        m = data["pages"].get(key)
        if not m:
            continue
        rows.append(
            [
                label,
                m["status"],
                perf_common.fmt_ms(m["server_ms"]),
                perf_common.fmt_ms(m["db_ms"]),
                m["queries"],
                perf_common.fmt_bytes(m["html_bytes"]),
                perf_common.fmt_bytes(m["html_gzip_bytes"]),
            ],
        )
    sc = data["status_change"]
    rows.append(
        [
            "Status change (POST)",
            sc["status"],
            perf_common.fmt_ms(sc["server_ms"]),
            "—",
            sc["queries"],
            "—",
            "—",
        ],
    )
    perf_common.print_table(
        [
            "Page",
            "HTTP",
            "Server",
            "DB",
            "Queries",
            "HTML",
            "gzip",
        ],
        rows,
    )


def main():
    """Parse arguments, run the bench and print or save the results."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--workspace",
        default=perf_common.DEFAULT_WORKSPACE,
    )
    parser.add_argument(
        "--user",
        default=perf_common.DEFAULT_USER,
    )
    parser.add_argument(
        "--runs",
        type=int,
        default=3,
    )
    parser.add_argument(
        "--json",
        help="Write raw results to this file",
    )
    args = parser.parse_args()
    perf_common.setup_django()
    data = run(args.workspace, args.user, args.runs)
    print_report(data, args.workspace)
    if args.json:
        with open(args.json, "w") as fh:
            json.dump(data, fh, indent=2)


if __name__ == "__main__":
    main()
