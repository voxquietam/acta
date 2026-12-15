"""SSE bench: Postgres connections held by N open event streams.

Opens N ``/events/stream`` connections (one per simulated tab, the same
channels a tab subscribes to) against a live server, and counts the
server's backends in ``pg_stat_activity`` before, while the streams are
open, and after they are closed. While they are open it also broadcasts
one event on the workspace channel and checks that every stream received
it, and that delivering it left no connection behind either. That part
needs ``REDIS_URL``, the same bus the server listens on; without it the
event is skipped.

Usage::

    DJANGO_SETTINGS_MODULE=acta.settings.bench \\
        python scripts/perf/bench_sse.py --url http://127.0.0.1:8765 --cookie sessionid=abc
"""

import argparse
import json
import socket
import threading
import time
from urllib.parse import urlparse

import perf_common


def count_backends():
    """Count client backends connected to the app database, excluding this one.

    Returns:
        The number of other client connections in ``pg_stat_activity``.
    """
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM pg_stat_activity "
            "WHERE datname = current_database() AND pid <> pg_backend_pid() "
            "AND backend_type = 'client backend'",
        )
        return cursor.fetchone()[0]


class Stream:
    """One raw SSE connection whose body is drained on a background thread."""

    def __init__(self, base_url, path, cookie):
        """Open the connection and send the request.

        Args:
            base_url: Server origin, e.g. ``http://127.0.0.1:8765``.
            path: Stream path including the channel querystring.
            cookie: ``name=value`` session cookie header value.
        """
        parsed = urlparse(base_url)
        self.sock = socket.create_connection((parsed.hostname, parsed.port or 80))
        request = (
            f"GET {path} HTTP/1.1\r\nHost: {parsed.hostname}\r\nCookie: {cookie}\r\n"
            "Accept: text/event-stream\r\nConnection: keep-alive\r\n\r\n"
        )
        self.sock.sendall(request.encode())
        self.first_bytes = b""
        self.tail = b""
        self.got_ping = False
        self.thread = threading.Thread(target=self._drain, daemon=True)
        self.thread.start()

    def _drain(self):
        """Read and discard the stream until the socket closes."""
        try:
            while True:
                chunk = self.sock.recv(4096)
                if not chunk:
                    return
                if len(self.first_bytes) < 64:
                    self.first_bytes += chunk
                self.tail = (self.tail + chunk)[-4096:]
                if PING_EVENT.encode() in self.tail:
                    self.got_ping = True
        except OSError:
            return

    def close(self):
        """Drop the connection, as a closed browser tab would."""
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()


PING_EVENT = "perf.ping"


def broadcast_ping(channel):
    """Send one event the way the app does, through the shared Redis bus.

    Args:
        channel: Channel to broadcast on.

    Returns:
        True if the event was sent, False when ``REDIS_URL`` is not set.
    """
    from django.conf import settings

    if not getattr(settings, "EVENTSTREAM_REDIS", None):
        return False
    import django_eventstream

    django_eventstream.send_event(
        channel,
        PING_EVENT,
        {
            "at": time.time(),
        },
    )
    return True


def run(base_url, cookie, workspace, username, tabs, settle):
    """Open ``tabs`` streams and sample Postgres connections around them.

    Args:
        base_url: Server origin.
        cookie: ``name=value`` session cookie header value.
        workspace: Slug of the bench workspace.
        username: Bench user whose channels the streams subscribe to.
        tabs: Number of streams to open.
        settle: Seconds to wait after opening and after closing.

    Returns:
        A dict with the backend counts and the per-tab delta.
    """
    from apps.workspaces.models import Workspace

    user = perf_common.bench_user(username)
    ws_id = Workspace.objects.values_list("pk", flat=True).get(slug=workspace)
    path = f"/events/stream?channel=workspace-{ws_id}&channel=user-{user.pk}"

    before = count_backends()
    streams = [Stream(base_url, path, cookie) for _ in range(tabs)]
    time.sleep(settle)
    during = count_backends()
    ok = sum(1 for s in streams if s.first_bytes.startswith(b"HTTP/1.1 200"))
    pinged = broadcast_ping(f"workspace-{ws_id}")
    if pinged:
        deadline = time.time() + settle
        while time.time() < deadline and not all(s.got_ping for s in streams):
            time.sleep(0.05)
        time.sleep(0.5)
    received = sum(1 for s in streams if s.got_ping) if pinged else None
    after_event = count_backends() if pinged else None
    for stream in streams:
        stream.close()
    time.sleep(settle)
    after = count_backends()
    return {
        "tabs": tabs,
        "streams_ok": ok,
        "backends_before": before,
        "backends_during": during,
        "event_received": received,
        "backends_after_event": after_event,
        "backends_after": after,
        "held_per_tab": (during - before) / tabs if tabs else 0,
        "leaked_after_close": after - before,
    }


def print_report(data):
    """Print the SSE bench as a Markdown table.

    Args:
        data: The dict returned by :func:`run`.
    """
    perf_common.print_table(
        [
            "Measurement",
            "Value",
        ],
        [
            [
                "Streams answered 200",
                f"{data['streams_ok']} / {data['tabs']}",
            ],
            [
                "Postgres backends: before / open / after close",
                f"{data['backends_before']} / {data['backends_during']} / {data['backends_after']}",
            ],
            [
                "Live event received by open streams",
                "—" if data.get("event_received") is None else f"{data['event_received']} / {data['tabs']}",
            ],
            [
                "Postgres backends right after the live event",
                "—" if data.get("backends_after_event") is None else str(data["backends_after_event"]),
            ],
            [
                f"Connections held by {data['tabs']} open tabs",
                f"+{data['backends_during'] - data['backends_before']}",
            ],
            [
                "Connections left after tabs closed",
                f"{data['leaked_after_close']:+d}",
            ],
        ],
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
        "--user",
        default=perf_common.DEFAULT_USER,
    )
    parser.add_argument(
        "--tabs",
        type=int,
        default=10,
    )
    parser.add_argument(
        "--settle",
        type=float,
        default=3.0,
        help="Seconds to wait after opening and after closing the streams",
    )
    parser.add_argument(
        "--json",
        help="Write raw results to this file",
    )
    args = parser.parse_args()
    perf_common.setup_django()
    data = run(args.url.rstrip("/"), args.cookie, args.workspace, args.user, args.tabs, args.settle)
    print_report(data)
    if args.json:
        with open(args.json, "w") as fh:
            json.dump(data, fh, indent=2)


if __name__ == "__main__":
    main()
