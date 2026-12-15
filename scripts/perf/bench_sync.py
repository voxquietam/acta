"""Local-first spike bench (S7): what PowerSync costs and how fast it is.

Talks to a running PowerSync service through its raw HTTP sync protocol
(``POST /sync/stream``, newline-delimited JSON), the same requests the
browser SDK makes, so the numbers do not depend on a client library.

It measures, against the ``perf`` workspace from ``seed_perf``:

* initial sync: time to the first complete checkpoint, bytes on the wire
  (plain and gzip), rows per table and bucket count;
* the write path: an inline status change through the existing DRF endpoint
  (so ``log_event`` and ``actor = request.user`` stay as they are), and the
  time until a second user's open sync stream receives the new row;
* access control: an outsider receives nothing, and removing a member drops
  that member's buckets on the next checkpoint;
* Postgres connections PowerSync holds while N clients are connected.

Usage (Django on :8765 with ``POWERSYNC_JWT_PRIVATE_KEY`` set, PowerSync on
:8080, see docs/operations.md "Local-first sync spike")::

    DJANGO_SETTINGS_MODULE=acta.settings.bench POSTGRES_PORT=5433 \\
        python scripts/perf/bench_sync.py --app http://127.0.0.1:8765 --powersync http://127.0.0.1:8080
"""

import argparse
import collections
import gzip
import http.client
import json
import socket
import threading
import time
import urllib.error
from urllib.parse import urlparse
import urllib.request

import perf_common

OUTSIDER = "sync-outsider"
JOINER = "sync-joiner"
KNOWN_LINES = {
    "token_expires_in",
    "partial_checkpoint_complete",
}


def http_json(method, url, headers=None, body=None):
    """Send one JSON request and decode the answer.

    Args:
        method: HTTP method.
        url: Absolute URL.
        headers: Extra request headers.
        body: Object sent as the JSON body, or ``None``.

    Returns:
        ``(status, decoded_json, elapsed_seconds)``.
    """
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Content-Type": "application/json",
            "Host": "localhost",
            **(headers or {}),
        },
    )
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(request) as response:
            payload = response.read()
            status = response.status
    except urllib.error.HTTPError as error:
        payload = error.read()
        status = error.code
    elapsed = time.perf_counter() - started
    return status, (json.loads(payload) if payload else None), elapsed


def api_token(username):
    """Create a throwaway DRF API token for ``username``.

    Args:
        username: Seeded user.

    Returns:
        The plain token secret for ``Authorization: Token ...``.
    """
    from apps.accounts.models import ApiToken

    _, secret = ApiToken.generate(
        user=perf_common.bench_user(username),
        name="bench_sync",
    )
    return secret


def sync_token(app_url, secret):
    """Ask Django for a PowerSync token, as the browser would.

    Args:
        app_url: Django origin.
        secret: DRF API token of the user.

    Returns:
        ``(jwt, elapsed_seconds)``.

    Raises:
        SystemExit: If the endpoint is off or refuses.
    """
    status, payload, elapsed = http_json(
        "GET",
        f"{app_url}/api/v1/sync/token/",
        headers={
            "Authorization": f"Token {secret}",
        },
    )
    if status != 200:
        raise SystemExit(f"/api/v1/sync/token/ answered {status}: is POWERSYNC_JWT_PRIVATE_KEY set?")
    return payload["token"], elapsed


class SyncStream:
    """One client's open sync stream, decoded on a background thread."""

    def __init__(self, powersync_url, token, compress=False):
        """Open ``/sync/stream`` and start reading it.

        Args:
            powersync_url: PowerSync origin.
            token: JWT from :func:`sync_token`.
            compress: Ask for a gzip-encoded response.
        """
        self.started = time.perf_counter()
        self.first_complete = None
        self.wire_bytes = 0
        self.rows = collections.defaultdict(set)
        self.buckets = []
        self.removed_buckets = []
        self.errors = []
        self.seen = {}
        self.checkpoints = 0
        self._compress = compress
        self._ready = threading.Event()
        self._closed = False
        headers = {
            "Authorization": f"Token {token}",
            "Content-Type": "application/json",
            "Accept": "application/x-ndjson",
        }
        if compress:
            headers["Accept-Encoding"] = "gzip"
        body = {
            "buckets": [],
            "include_checksum": True,
            "raw_data": True,
            "client_id": f"bench-{id(self)}",
            "streams": {
                "include_defaults": True,
                "subscriptions": [],
            },
        }
        origin = urlparse(powersync_url)
        self._conn = http.client.HTTPConnection(origin.hostname, origin.port or 80)
        self._conn.request(
            "POST",
            "/sync/stream",
            body=json.dumps(body).encode(),
            headers=headers,
        )
        self._response = self._conn.getresponse()
        if self._response.status != 200:
            raise SystemExit(f"/sync/stream answered {self._response.status}: {self._response.read()[:300]!r}")
        self._thread = threading.Thread(
            target=self._read,
            daemon=True,
        )
        self._thread.start()

    def _lines(self):
        """Yield decoded protocol lines, counting bytes as they arrive on the wire.

        Yields:
            Each JSON line of the stream as a dict.
        """
        raw = _CountingReader(self._response, self)
        source = gzip.GzipFile(fileobj=raw) if self._compress else raw
        buffer = b""
        while True:
            chunk = source.read1(65536) if self._compress else source.read1()
            if not chunk:
                return
            buffer += chunk
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                if line.strip():
                    yield json.loads(line)

    def _read(self):
        """Consume the stream until it closes, recording what arrives."""
        try:
            for line in self._lines():
                self._handle(line)
        except Exception as error:  # noqa: BLE001 — surfaced in the report, not raised on a thread
            if not self._closed:
                self.errors.append(repr(error))
        finally:
            self._ready.set()

    def _handle(self, line):
        """Apply one protocol line.

        Args:
            line: Decoded protocol message.
        """
        now = time.perf_counter()
        if "checkpoint" in line:
            self.buckets = [bucket["bucket"] for bucket in line["checkpoint"]["buckets"]]
        elif "checkpoint_diff" in line:
            diff = line["checkpoint_diff"]
            self.removed_buckets.extend(diff.get("removed_buckets", []))
            known = set(self.buckets) - set(diff.get("removed_buckets", []))
            known |= {bucket["bucket"] for bucket in diff.get("updated_buckets", [])}
            self.buckets = sorted(known)
        elif "data" in line:
            for op in line["data"]["data"]:
                if op["op"] == "PUT":
                    self.rows[op["object_type"]].add(op["object_id"])
                    self.seen[(op["object_type"], op["object_id"])] = (now, op.get("data"))
                elif op["op"] == "REMOVE":
                    self.rows[op["object_type"]].discard(op["object_id"])
        elif "checkpoint_complete" in line:
            self.checkpoints += 1
            if self.first_complete is None:
                self.first_complete = now - self.started
                self._ready.set()
        elif not line.keys() & KNOWN_LINES:
            self.errors.append(json.dumps(line)[:300])

    def wait_ready(self, timeout=120):
        """Block until the first checkpoint is complete or the stream ends.

        Args:
            timeout: Seconds to wait.

        Returns:
            ``True`` if a complete checkpoint arrived.
        """
        self._ready.wait(timeout)
        return self.first_complete is not None

    def wait_for(self, object_type, object_id, predicate, since, timeout=30):
        """Wait until a row arrives that satisfies ``predicate``.

        Args:
            object_type: Table name as synced.
            object_id: Row id as text.
            predicate: Called with the row's decoded data.
            since: ``perf_counter`` value the arrival must be later than.
            timeout: Seconds to wait.

        Returns:
            Seconds from ``since`` to arrival, or ``None`` on timeout.
        """
        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            hit = self.seen.get((object_type, object_id))
            if hit and hit[0] > since and predicate(json.loads(hit[1]) if isinstance(hit[1], str) else hit[1]):
                return hit[0] - since
            time.sleep(0.002)
        return None

    def wait_bucket_removed(self, timeout=30):
        """Wait until a checkpoint drops at least one bucket.

        Args:
            timeout: Seconds to wait.

        Returns:
            ``True`` if buckets were removed in time.
        """
        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            if self.removed_buckets:
                return True
            time.sleep(0.01)
        return False

    def wait_buckets(self, timeout=30):
        """Wait until the stream has at least one bucket.

        A membership created a moment ago reaches PowerSync through logical
        replication, so the first checkpoint of a new member can be empty.

        Args:
            timeout: Seconds to wait.

        Returns:
            Seconds waited, or ``None`` on timeout.
        """
        started = time.perf_counter()
        while time.perf_counter() - started < timeout:
            if self.buckets and self.checkpoints:
                return time.perf_counter() - started
            time.sleep(0.005)
        return None

    def row_counts(self):
        """Count distinct rows received per table.

        Returns:
            ``{table: rows}``.
        """
        return {table: len(ids) for table, ids in self.rows.items()}

    def close(self):
        """Tear the connection down without waiting for the server to end it."""
        self._closed = True
        try:
            self._conn.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._conn.close()


class _CountingReader:
    """File-like wrapper that counts bytes read from an HTTP response."""

    def __init__(self, response, stream):
        """Wrap ``response`` and report into ``stream.wire_bytes``.

        Args:
            response: The open HTTP response.
            stream: The :class:`SyncStream` that owns the counter.
        """
        self._response = response
        self._stream = stream

    def read(self, size=-1):
        """Read and count up to ``size`` bytes.

        Args:
            size: Maximum bytes, ``-1`` for one chunk.

        Returns:
            The bytes read.
        """
        data = self._response.read1(65536 if size is None or size < 0 else size)
        self._stream.wire_bytes += len(data)
        return data

    def read1(self, size=-1):
        """Alias of :meth:`read`, which already returns one chunk.

        Args:
            size: Maximum bytes.

        Returns:
            The bytes read.
        """
        return self.read(size)


def powersync_connections():
    """Count Postgres backends opened by PowerSync's roles.

    Returns:
        ``{usename: count}`` for the replication and storage roles.
    """
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT usename, count(*) FROM pg_stat_activity "
            "WHERE usename IN ('powersync_role', 'powersync_storage_user') GROUP BY usename",
        )
        return dict(cursor.fetchall())


def ensure_user(username, workspace=None):
    """Create a bench-only user, optionally as a member of ``workspace``.

    Args:
        username: Username to create or reuse.
        workspace: Workspace to join, or ``None`` for no membership.

    Returns:
        The user.
    """
    from django.contrib.auth import get_user_model

    from apps.workspaces.models import WorkspaceMember

    user, _ = get_user_model().objects.get_or_create(
        username=username,
        defaults={
            "email": f"{username}@bench.invalid",
        },
    )
    WorkspaceMember.objects.filter(user=user).delete()
    if workspace is not None:
        WorkspaceMember.objects.create(
            user=user,
            workspace=workspace,
            role=WorkspaceMember.MEMBER,
        )
    return user


def bench_initial(args, report):
    """Measure a cold initial sync, plain and gzip.

    Args:
        args: Parsed CLI arguments.
        report: Dict the results are written into.
    """
    secret = api_token(perf_common.DEFAULT_USER)
    token, token_elapsed = sync_token(args.app, secret)
    report["token_endpoint"] = token_elapsed
    for compress in (False, True):
        stream = SyncStream(args.powersync, token, compress=compress)
        if not stream.wait_ready():
            raise SystemExit(f"initial sync did not complete: {stream.errors}")
        time.sleep(0.2)
        stream.close()
        key = "gzip" if compress else "plain"
        report[f"initial_{key}"] = {
            "seconds": stream.first_complete,
            "bytes": stream.wire_bytes,
            "rows": stream.row_counts(),
            "buckets": len(stream.buckets),
            "bucket_names": stream.buckets,
            "errors": stream.errors,
        }


def bench_write_path(args, report):
    """Change a status as one user and time its arrival at another.

    Args:
        args: Parsed CLI arguments.
        report: Dict the results are written into.
    """
    from apps.tasks.models import Task

    writer = api_token(perf_common.DEFAULT_USER)
    reader_token, _ = sync_token(args.app, api_token("perf-2"))
    reader = SyncStream(args.powersync, reader_token)
    reader.wait_ready()
    task = (
        Task.objects.filter(
            project__workspace__slug=perf_common.DEFAULT_WORKSPACE,
            kind=Task.KIND_TASK,
            status__in=[
                "to-do",
                "in-progress",
            ],
        )
        .order_by("id")
        .first()
    )
    samples = []
    for _ in range(args.rounds):
        target = "in-progress" if task.status == "to-do" else "to-do"
        sent = time.perf_counter()
        status, payload, api_elapsed = http_json(
            "PATCH",
            f"{args.app}/api/v1/tasks/{task.pk}/",
            headers={
                "Authorization": f"Token {writer}",
            },
            body={
                "status": target,
            },
        )
        if status != 200:
            raise SystemExit(f"PATCH /api/v1/tasks/{task.pk}/ answered {status}: {payload}")
        arrival = reader.wait_for(
            "tasks_task",
            str(task.pk),
            lambda row, target=target: row.get("status") == target,
            since=sent,
        )
        samples.append((api_elapsed, arrival))
        task.status = target
        time.sleep(0.3)
    reader.close()
    report["write_path"] = {
        "api": [sample[0] for sample in samples],
        "visible_to_other_user": [sample[1] for sample in samples],
    }


def bench_bulk(args, report):
    """Change many tasks in one bulk PATCH and time their arrival at another user.

    Args:
        args: Parsed CLI arguments.
        report: Dict the results are written into.
    """
    from apps.tasks.models import Task

    writer = api_token(perf_common.DEFAULT_USER)
    reader = SyncStream(args.powersync, sync_token(args.app, api_token("perf-2"))[0])
    reader.wait_ready()
    ids = list(
        Task.objects.filter(
            project__workspace__slug=perf_common.DEFAULT_WORKSPACE,
            kind=Task.KIND_TASK,
        )
        .order_by("id")
        .values_list(
            "id",
            flat=True,
        )[: args.bulk]
    )
    priority = 1 if Task.objects.get(pk=ids[0]).priority != 1 else 2
    sent = time.perf_counter()
    status, payload, api_elapsed = http_json(
        "PATCH",
        f"{args.app}/api/v1/tasks/bulk/",
        headers={
            "Authorization": f"Token {writer}",
        },
        body={
            "ids": ids,
            "updates": {
                "priority": priority,
            },
        },
    )
    if status != 200:
        raise SystemExit(f"PATCH /api/v1/tasks/bulk/ answered {status}: {payload}")
    last = None
    for task_id in ids:
        last = reader.wait_for(
            "tasks_task",
            str(task_id),
            lambda row: row.get("priority") == priority,
            since=sent,
        )
        if last is None:
            break
    reader.close()
    report["bulk"] = {
        "tasks": len(ids),
        "api": api_elapsed,
        "all_visible": last,
    }


def bench_access(args, report):
    """Check that outsiders get nothing and removed members lose their buckets.

    Args:
        args: Parsed CLI arguments.
        report: Dict the results are written into.
    """
    from apps.workspaces.models import Workspace, WorkspaceMember

    workspace = Workspace.objects.get(slug=perf_common.DEFAULT_WORKSPACE)
    ensure_user(OUTSIDER)
    outsider = SyncStream(args.powersync, sync_token(args.app, api_token(OUTSIDER))[0])
    outsider.wait_ready()
    time.sleep(0.2)
    outsider.close()
    report["outsider"] = {
        "rows": outsider.row_counts(),
        "buckets": outsider.buckets,
    }

    ensure_user(JOINER)
    joiner = SyncStream(args.powersync, sync_token(args.app, api_token(JOINER))[0])
    joiner.wait_ready()
    joined_at = time.perf_counter()
    WorkspaceMember.objects.create(
        user=perf_common.bench_user(JOINER),
        workspace=workspace,
        role=WorkspaceMember.MEMBER,
    )
    access_after = joiner.wait_buckets()
    time.sleep(1)
    before = len(joiner.buckets)
    rows_before = sum(joiner.row_counts().values())
    removed_at = time.perf_counter()
    WorkspaceMember.objects.filter(
        user__username=JOINER,
    ).delete()
    dropped = joiner.wait_bucket_removed()
    report["member_added"] = {
        "seconds": access_after,
        "rows": rows_before,
        "since": joined_at,
    }
    report["member_removed"] = {
        "buckets_before": before,
        "buckets_removed": len(set(joiner.removed_buckets)),
        "buckets_after": len(joiner.buckets),
        "seconds": (time.perf_counter() - removed_at) if dropped else None,
    }
    joiner.close()


def bench_connections(args, report):
    """Count PowerSync's Postgres connections with 0 and N open clients.

    Args:
        args: Parsed CLI arguments.
        report: Dict the results are written into.
    """
    token, _ = sync_token(args.app, api_token(perf_common.DEFAULT_USER))
    idle = powersync_connections()
    streams = [SyncStream(args.powersync, token) for _ in range(args.clients)]
    for stream in streams:
        stream.wait_ready()
    busy = powersync_connections()
    for stream in streams:
        stream.close()
    report["connections"] = {
        "clients": args.clients,
        "idle": idle,
        "with_clients": busy,
    }


def _ms(seconds):
    """Format a duration measured in seconds.

    Args:
        seconds: Duration in seconds, or ``None``.

    Returns:
        The text from :func:`perf_common.fmt_ms`.
    """
    return perf_common.fmt_ms(None if seconds is None else seconds * 1000)


def print_report(report):
    """Print the results as Markdown.

    Args:
        report: Dict filled by the bench functions.
    """
    plain, packed = report["initial_plain"], report["initial_gzip"]
    print("## Initial sync (perf-1, cold)\n")
    perf_common.print_table(
        [
            "Encoding",
            "Time to complete checkpoint",
            "Bytes on wire",
            "Buckets",
        ],
        [
            [
                "plain",
                _ms(plain["seconds"]),
                perf_common.fmt_bytes(plain["bytes"]),
                plain["buckets"],
            ],
            [
                "gzip",
                _ms(packed["seconds"]),
                perf_common.fmt_bytes(packed["bytes"]),
                packed["buckets"],
            ],
        ],
    )
    print()
    perf_common.print_table(
        [
            "Table",
            "Rows",
        ],
        [[table, count] for table, count in sorted(plain["rows"].items())],
    )
    print(f"\nBuckets: {', '.join(plain['bucket_names'])}")
    print(f"\nToken endpoint: {_ms(report['token_endpoint'])}")
    write = report["write_path"]
    print("\n## Write path (perf-1 PATCHes status, perf-2 listens)\n")
    perf_common.print_table(
        [
            "Measurement",
            "Median",
            "Max",
        ],
        [
            [
                "DRF PATCH round trip",
                _ms(perf_common.median(write["api"])),
                _ms(max(write["api"])),
            ],
            [
                "Visible in other user's stream (from send)",
                _ms(perf_common.median([v for v in write["visible_to_other_user"] if v is not None])),
                _ms(max((v for v in write["visible_to_other_user"] if v is not None), default=None)),
            ],
        ],
    )
    missed = sum(1 for value in write["visible_to_other_user"] if value is None)
    print(f"\nRounds: {len(write['api'])}, not delivered within 30 s: {missed}")
    bulk = report["bulk"]
    print(
        f"\nBulk PATCH of {bulk['tasks']} tasks: API {_ms(bulk['api'])}, "
        f"all of them in the other user's stream after {_ms(bulk['all_visible'])} (from send)"
    )
    print("\n## Access control\n")
    print(
        f"- Outsider (no membership): rows {sum(report['outsider']['rows'].values())}, "
        f"buckets {len(report['outsider']['buckets'])}"
    )
    added = report["member_added"]
    print(f"- Member added while connected: rows arrive after {_ms(added['seconds'])} ({added['rows']} rows)")
    removed = report["member_removed"]
    print(
        f"- Member removed while connected: buckets {removed['buckets_before']} -> {removed['buckets_after']}, "
        f"dropped after {_ms(removed['seconds'])}"
    )
    conns = report["connections"]
    print("\n## Postgres connections held by PowerSync\n")
    print(f"- idle: {conns['idle']}")
    print(f"- with {conns['clients']} clients connected: {conns['with_clients']}")


def cleanup():
    """Delete the users and API tokens the bench created."""
    from django.contrib.auth import get_user_model

    from apps.accounts.models import ApiToken

    ApiToken.objects.filter(
        name="bench_sync",
    ).delete()
    get_user_model().objects.filter(
        username__in=[
            OUTSIDER,
            JOINER,
        ],
    ).delete()


def main():
    """Run every measurement and print the report."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--app", default="http://127.0.0.1:8765")
    parser.add_argument("--powersync", default="http://127.0.0.1:8080")
    parser.add_argument("--rounds", type=int, default=10)
    parser.add_argument("--clients", type=int, default=10)
    parser.add_argument("--bulk", type=int, default=500, help="Tasks changed by the bulk PATCH")
    parser.add_argument("--json", help="Also write the raw results to this file")
    args = parser.parse_args()
    perf_common.setup_django()
    report = {}
    try:
        bench_initial(args, report)
        bench_write_path(args, report)
        bench_bulk(args, report)
        bench_access(args, report)
        bench_connections(args, report)
    finally:
        cleanup()
    print_report(report)
    if args.json:
        with open(args.json, "w") as handle:
            json.dump(report, handle, indent=2, default=str)


if __name__ == "__main__":
    main()
