"""Concurrency bench: a light page while several heavy pages render at once.

Reproduces the audit's "one heavy request slows everyone" finding against a
live Uvicorn: first Inbox alone, then Inbox polled in a loop while N
clients open All Tasks at the same moment.

Usage::

    python scripts/perf/bench_load.py --url http://127.0.0.1:8765 --cookie sessionid=abc
"""

import argparse
import json
import threading
import time
import urllib.request

import perf_common


def fetch(url, cookie):
    """GET ``url`` with the session cookie and return the elapsed milliseconds.

    Args:
        url: Absolute URL to request.
        cookie: ``name=value`` session cookie header value.

    Returns:
        Milliseconds until the full body was read.

    Raises:
        RuntimeError: If the server does not answer 200.
    """
    request = urllib.request.Request(
        url,
        headers={
            "Cookie": cookie,
        },
    )
    start = time.perf_counter()
    with urllib.request.urlopen(request, timeout=300) as response:
        response.read()
        if response.status != 200:
            raise RuntimeError(f"{url} answered {response.status}")
    return (time.perf_counter() - start) * 1000


def run(base_url, cookie, workspace, heavy_clients, probe_gap=0.5, count_backends=None):
    """Measure Inbox idle and under ``heavy_clients`` concurrent All Tasks loads.

    Args:
        base_url: Server origin, e.g. ``http://127.0.0.1:8765``.
        cookie: ``name=value`` session cookie header value.
        workspace: Slug of the bench workspace.
        heavy_clients: How many All Tasks requests start at once.
        probe_gap: Seconds between Inbox probes. Back-to-back probes would
            themselves load the server and inflate the heavy timings.
        count_backends: Optional callable returning the number of Postgres
            client backends. When given, it is sampled before and during the
            load, so the report shows whether connections stay bounded.

    Returns:
        A dict with idle Inbox latency, Inbox latencies under load, the
        per-client All Tasks times and, with ``count_backends``, the
        Postgres backends before and at peak under load.
    """
    paths = {key: path for key, _label, path in perf_common.pages(workspace)}
    inbox = base_url + paths["inbox"]
    heavy = base_url + paths["all_tasks_table"]

    fetch(inbox, cookie)
    fetch(heavy, cookie)
    idle = [fetch(inbox, cookie) for _ in range(5)]
    backends_before = count_backends() if count_backends else None

    heavy_times = []
    lock = threading.Lock()
    barrier = threading.Barrier(heavy_clients + 1)

    def heavy_client():
        """Open All Tasks once, in step with the other heavy clients."""
        barrier.wait()
        elapsed = fetch(heavy, cookie)
        with lock:
            heavy_times.append(elapsed)

    threads = [threading.Thread(target=heavy_client) for _ in range(heavy_clients)]
    for thread in threads:
        thread.start()
    barrier.wait()
    time.sleep(0.05)
    loaded = []
    backends_peak = backends_before
    while any(t.is_alive() for t in threads):
        loaded.append(fetch(inbox, cookie))
        if count_backends:
            backends_peak = max(backends_peak, count_backends())
        time.sleep(probe_gap)
    for thread in threads:
        thread.join()

    return {
        "heavy_clients": heavy_clients,
        "inbox_idle_ms": perf_common.median(idle),
        "inbox_under_load_ms": loaded,
        "inbox_under_load_median_ms": perf_common.median(loaded),
        "inbox_under_load_max_ms": max(loaded) if loaded else None,
        "all_tasks_concurrent_ms": sorted(heavy_times),
        "backends_before": backends_before,
        "backends_peak": backends_peak,
    }


def print_report(data):
    """Print the concurrency bench as a Markdown table.

    Args:
        data: The dict returned by :func:`run`.
    """
    loaded = data["inbox_under_load_ms"]
    heavy = data["all_tasks_concurrent_ms"]
    fastest = perf_common.fmt_ms(min(loaded) if loaded else None)
    slowest = perf_common.fmt_ms(max(loaded) if loaded else None)
    rows = [
        [
            "Inbox, idle (median)",
            perf_common.fmt_ms(data["inbox_idle_ms"]),
        ],
        [
            f"Inbox while {data['heavy_clients']}× All Tasks (min–max, n={len(loaded)})",
            f"{fastest} – {slowest}",
        ],
        [
            f"{data['heavy_clients']}× All Tasks in parallel (each)",
            ", ".join(perf_common.fmt_ms(v) for v in heavy),
        ],
    ]
    if data.get("backends_before") is not None:
        rows.append(
            [
                "Postgres backends: idle / peak under load",
                f"{data['backends_before']} / {data['backends_peak']}",
            ],
        )
    perf_common.print_table(
        [
            "Measurement",
            "Value",
        ],
        rows,
    )


def main():
    """Parse arguments, run the bench and print or save the results."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--url",
        required=True,
        help="Server origin, e.g. http://127.0.0.1:8765",
    )
    parser.add_argument(
        "--cookie",
        required=True,
        help="Session cookie as name=value",
    )
    parser.add_argument(
        "--workspace",
        default=perf_common.DEFAULT_WORKSPACE,
    )
    parser.add_argument(
        "--clients",
        type=int,
        default=3,
    )
    parser.add_argument(
        "--probe-gap",
        type=float,
        default=0.5,
        help="Seconds between Inbox probes while the heavy pages render",
    )
    parser.add_argument(
        "--json",
        help="Write raw results to this file",
    )
    args = parser.parse_args()
    data = run(args.url.rstrip("/"), args.cookie, args.workspace, args.clients, args.probe_gap)
    print_report(data)
    if args.json:
        with open(args.json, "w") as fh:
            json.dump(data, fh, indent=2)


if __name__ == "__main__":
    main()
