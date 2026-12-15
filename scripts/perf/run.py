"""Run the whole performance bench (S0) and print one report.

Steps, each skippable:

1. ``seed_perf`` (idempotent) so the bench workspace exists.
2. Server bench in-process (time, queries, HTML size per key page).
3. Start Uvicorn with ``acta.settings.bench`` (or use ``--url``).
4. Concurrency bench (Inbox while three All Tasks render).
5. SSE bench (Postgres connections held by open tabs).
6. Browser bench (Playwright + Chromium).

The report starts with the headline metrics of the speed-up plan next to
the December 2026 audit baseline, then the detailed tables. Absolute times
depend on the CPU; compare runs from the same machine.

Usage::

    python scripts/perf/run.py                 # everything, own Uvicorn on :8765
    python scripts/perf/run.py --workers 3     # same, three Uvicorn workers
    python scripts/perf/run.py --url http://127.0.0.1:8001 --skip-sse
    python scripts/perf/run.py --json perf.json
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

import bench_load
import bench_server
import bench_sse
import perf_common

AUDIT_BASELINE = {
    "all_tasks_dcl_ms": 8600,
    "all_tasks_ready_ms": 8600,
    "all_tasks_server_ms": 2000,
    "all_tasks_html_bytes": 12_800_000,
    "all_tasks_dom_nodes": 82_000,
    "checkbox_click_ms": 130,
    "status_change_ms": 110,
    "inbox_under_load_max_ms": 1070,
    "pg_connections_per_10_tabs": 10,
}


def start_server(port, workers, env):
    """Start Uvicorn with the bench settings and wait until it answers.

    Args:
        port: TCP port to bind on 127.0.0.1.
        workers: Number of Uvicorn worker processes.
        env: Environment for the server process.

    Returns:
        The running :class:`subprocess.Popen`.

    Raises:
        SystemExit: If the server does not come up within 60 seconds.
    """
    log = open(os.path.join(perf_common.REPO_ROOT, ".perf-uvicorn.log"), "w")
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "acta.asgi:application",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--workers",
            str(workers),
            "--log-level",
            "warning",
        ],
        cwd=perf_common.REPO_ROOT,
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    deadline = time.time() + 60
    while time.time() < deadline:
        if proc.poll() is not None:
            raise SystemExit("Uvicorn exited early, see .perf-uvicorn.log")
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/accounts/login/", timeout=2)
            return proc
        except (urllib.error.URLError, ConnectionError, OSError):
            time.sleep(0.5)
    proc.terminate()
    raise SystemExit("Uvicorn did not answer within 60 s, see .perf-uvicorn.log")


def run_browser(base_url, cookie, workspace, runs, nav_runs=5):
    """Run ``bench_browser.js`` under Node and return its parsed results.

    Args:
        base_url: Server origin.
        cookie: ``name=value`` session cookie.
        workspace: Slug of the bench workspace.
        runs: Measured loads per page.
        nav_runs: Measured clicks per navigation case and pointer mode.

    Returns:
        The browser results, or ``None`` when Node or Playwright is missing.
    """
    node = shutil.which("node")
    if node is None:
        print("! node not found, skipping the browser bench", file=sys.stderr)
        return None
    page_list = [
        {
            "key": key,
            "label": label,
            "path": path,
        }
        for key, label, path in perf_common.pages(workspace)
    ]
    result = subprocess.run(
        [
            node,
            os.path.join(perf_common.REPO_ROOT, "scripts", "perf", "bench_browser.js"),
            "--url",
            base_url,
            "--cookie",
            cookie,
            "--runs",
            str(runs),
            "--pages",
            json.dumps(page_list),
            "--nav",
            json.dumps(
                dict(
                    perf_common.nav_scenarios(workspace),
                    runs=nav_runs,
                ),
            ),
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        print(f"! browser bench failed, skipping it:\n{result.stderr[-2000:]}", file=sys.stderr)
        return None
    return json.loads(result.stdout)


def headline(server, load, sse, browser):
    """Collect the plan's headline metrics from the individual benches.

    Args:
        server: Server bench results or ``None``.
        load: Concurrency bench results or ``None``.
        sse: SSE bench results or ``None``.
        browser: Browser bench results or ``None``.

    Returns:
        A dict keyed like :data:`AUDIT_BASELINE`; missing benches give ``None``.
    """
    at_server = server["pages"]["all_tasks_table"] if server else {}
    at_browser = (browser or {}).get("all_tasks_table", {})
    clicks = at_browser.get("clicks", {})
    per_10 = None
    if sse:
        per_10 = (sse["backends_during"] - sse["backends_before"]) * 10 / sse["tabs"]
    return {
        "all_tasks_dcl_ms": at_browser.get("dcl"),
        "all_tasks_ready_ms": at_browser.get("ready"),
        "all_tasks_server_ms": at_server.get("server_ms"),
        "all_tasks_html_bytes": at_server.get("html_bytes"),
        "all_tasks_dom_nodes": at_browser.get("domNodes"),
        "checkbox_click_ms": clicks.get("rowInteraction"),
        "status_change_ms": server["status_change"]["server_ms"] if server else None,
        "inbox_under_load_max_ms": load["inbox_under_load_max_ms"] if load else None,
        "pg_connections_per_10_tabs": per_10,
    }


def print_headline(metrics):
    """Print the headline table with the audit baseline and the deviation.

    Args:
        metrics: The dict returned by :func:`headline`.
    """
    labels = [
        (
            "all_tasks_dcl_ms",
            "All Tasks: DOMContentLoaded",
            perf_common.fmt_ms,
        ),
        (
            "all_tasks_ready_ms",
            "All Tasks: rows on screen",
            perf_common.fmt_ms,
        ),
        (
            "all_tasks_server_ms",
            "All Tasks: server time",
            perf_common.fmt_ms,
        ),
        (
            "all_tasks_html_bytes",
            "All Tasks: HTML",
            perf_common.fmt_bytes,
        ),
        (
            "all_tasks_dom_nodes",
            "All Tasks: DOM nodes",
            lambda v: "—" if v is None else f"{v:,.0f}",
        ),
        (
            "checkbox_click_ms",
            "Row checkbox click (input → paint)",
            perf_common.fmt_ms,
        ),
        (
            "status_change_ms",
            "Status change, server",
            perf_common.fmt_ms,
        ),
        (
            "inbox_under_load_max_ms",
            "Inbox while 3× All Tasks (worst)",
            perf_common.fmt_ms,
        ),
        (
            "pg_connections_per_10_tabs",
            "Postgres connections per 10 open tabs",
            lambda v: "—" if v is None else f"+{v:.0f}",
        ),
    ]
    rows = []
    for key, label, fmt in labels:
        value = metrics[key]
        base = AUDIT_BASELINE[key]
        delta = "—" if value is None else f"{(value - base) / base * 100:+.0f}%"
        rows.append(
            [
                label,
                fmt(value),
                fmt(base),
                delta,
            ],
        )
    perf_common.print_table(
        [
            "Metric",
            "Now",
            "Audit (Dec 2026)",
            "Δ",
        ],
        rows,
    )


def print_browser(browser, workspace):
    """Print the browser bench as a Markdown table.

    Args:
        browser: Browser bench results.
        workspace: Slug of the bench workspace.
    """
    rows = []
    for key, label, _path in perf_common.pages(workspace):
        m = browser.get(key)
        if not m:
            continue
        rows.append(
            [
                label,
                perf_common.fmt_ms(m["ttfb"]),
                perf_common.fmt_ms(m["dcl"]),
                perf_common.fmt_ms(m.get("ready")),
                perf_common.fmt_ms(m["load"]),
                f"{m['domNodes']:,.0f}",
                f"{m['longTaskCount']:.0f}",
                perf_common.fmt_ms(m["longTaskMax"]),
                perf_common.fmt_ms(m["tbt"]),
            ],
        )
    perf_common.print_table(
        [
            "Page",
            "TTFB",
            "DCL",
            "Rows on screen",
            "Load",
            "DOM nodes",
            "Long tasks",
            "Longest",
            "TBT",
        ],
        rows,
    )
    clicks = browser.get("all_tasks_table", {}).get("clicks")
    if clicks:
        row = clicks["rowInteraction"]
        row_text = perf_common.fmt_ms(row) if row is not None else "< 16 ms"
        print()
        perf_common.print_table(
            [
                "All Tasks interaction",
                "Input → paint",
                "Handler",
            ],
            [
                [
                    f"Row checkbox (median of {clicks['rowsClicked']})",
                    row_text,
                    perf_common.fmt_ms(clicks["rowHandler"]),
                ],
                [
                    "Select all",
                    perf_common.fmt_ms(clicks["selectAllInteraction"]) if clicks["selectAllInteraction"] else "< 16 ms",
                    perf_common.fmt_ms(clicks["selectAllHandler"]),
                ],
            ],
        )


def print_navigation(nav):
    """Print the navigation timings and the pointer-sweep request counts.

    Args:
        nav: The ``navigation`` part of the browser bench results.
    """
    rows = []
    for result in nav["scenarios"].values():
        rows.append(
            [
                result["label"],
                perf_common.fmt_ms(result["fastMedian"]),
                perf_common.fmt_ms(result["aimedMedian"]),
            ],
        )
    perf_common.print_table(
        [
            "Navigation (click → paint, median)",
            "Fast click",
            "Aim 300 ms, click",
        ],
        rows,
    )
    sweep = nav.get("sweep")
    if sweep:
        print()
        perf_common.print_table(
            [
                f"Pointer over {sweep['links']} sidebar links, no click",
                "Page requests",
            ],
            [
                [
                    "Passing (40 ms per link)",
                    str(sweep["passing"]["requests"]),
                ],
                [
                    "Resting (300 ms per link)",
                    str(sweep["resting"]["requests"]),
                ],
            ],
        )


def main():
    """Parse arguments, run the selected benches and print the report."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--url",
        help="Measure an already running server instead of starting Uvicorn",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8765,
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=int(os.environ.get("UVICORN_WORKERS", "1")),
        help="Uvicorn workers for the server this script starts (default: UVICORN_WORKERS or 1)",
    )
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
        help="Measured requests per page in the server bench",
    )
    parser.add_argument(
        "--browser-runs",
        type=int,
        default=2,
        help="Measured loads per page in the browser bench",
    )
    parser.add_argument(
        "--nav-runs",
        type=int,
        default=5,
        help="Measured clicks per navigation case and pointer mode in the browser bench",
    )
    parser.add_argument(
        "--sse-tabs",
        type=int,
        default=10,
    )
    for name in [
        "seed",
        "server",
        "load",
        "sse",
        "browser",
    ]:
        parser.add_argument(
            f"--skip-{name}",
            action="store_true",
        )
    parser.add_argument(
        "--json",
        help="Write every raw result to this file",
    )
    args = parser.parse_args()

    perf_common.setup_django()
    if not args.skip_seed:
        from django.core.management import call_command

        call_command("seed_perf", workspace=args.workspace)
    name, value = perf_common.session_cookie(args.user)
    cookie = f"{name}={value}"

    server = None
    if not args.skip_server:
        print("· server bench", file=sys.stderr)
        server = bench_server.run(args.workspace, args.user, args.runs)

    proc = None
    base_url = (args.url or f"http://127.0.0.1:{args.port}").rstrip("/")
    load = sse = browser = None
    need_live = not (args.skip_load and args.skip_sse and args.skip_browser)
    try:
        if need_live and not args.url:
            print(f"· starting Uvicorn ({args.workers} worker(s)) on :{args.port}", file=sys.stderr)
            env = dict(
                os.environ,
                DJANGO_SETTINGS_MODULE=os.environ["DJANGO_SETTINGS_MODULE"],
            )
            proc = start_server(args.port, args.workers, env)
        if not args.skip_load:
            print("· concurrency bench", file=sys.stderr)
            load = bench_load.run(
                base_url,
                cookie,
                args.workspace,
                3,
                count_backends=bench_sse.count_backends,
            )
        if not args.skip_sse:
            print("· SSE bench", file=sys.stderr)
            sse = bench_sse.run(base_url, cookie, args.workspace, args.user, args.sse_tabs, 3.0)
        if not args.skip_browser:
            print("· browser bench", file=sys.stderr)
            browser = run_browser(base_url, cookie, args.workspace, args.browser_runs, args.nav_runs)
    finally:
        if proc is not None:
            proc.terminate()
            proc.wait(timeout=30)

    metrics = headline(server, load, sse, browser)
    print("## Headline metrics\n")
    print_headline(metrics)
    if server:
        print("\n## Server (in-process, median)\n")
        bench_server.print_report(server, args.workspace)
    if load:
        print("\n## Concurrency (live Uvicorn)\n")
        bench_load.print_report(load)
    if sse:
        print("\n## SSE and Postgres connections\n")
        bench_sse.print_report(sse)
    if browser:
        print("\n## Browser (Chromium, median)\n")
        print_browser(browser, args.workspace)
        if browser.get("navigation"):
            print("\n## Navigation (Chromium)\n")
            print_navigation(browser["navigation"])

    if args.json:
        with open(args.json, "w") as fh:
            json.dump(
                {
                    "headline": metrics,
                    "server": server,
                    "load": load,
                    "sse": sse,
                    "browser": browser,
                },
                fh,
                indent=2,
            )


if __name__ == "__main__":
    main()
