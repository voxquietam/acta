"""Run model calls off the request path and keep their answers.

Under ASGI every synchronous view of a worker shares one thread, so a
view that waited thirty seconds on the model would freeze that worker for
everyone. Views therefore never call the model. They ask :func:`fetch`,
which answers at once from the cache — ``ready`` with a value, ``pending``
while a background thread works, or ``failed`` — and the page polls a
pending panel until it settles.

The cache key is a hash of the exact prompt. When anything the prompt is
built from changes — a status, a comment, the language — the key changes
and the panel is regenerated; when nothing changed, every viewer gets the
stored answer for free and the gateway is not asked again.

The background pool is per process and small on purpose: the gateway is
shared and throttles, and a queue longer than a few jobs would only
produce answers nobody waits for any more.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import logging
import threading
import time
from typing import Any, Callable

from django.conf import settings
from django.core.cache import cache

from apps.ai.client import AIUnavailable

logger = logging.getLogger(__name__)

READY = "ready"
PENDING = "pending"
FAILED = "failed"

#: Seconds a finished answer is kept. Long, because the key changes by
#: itself whenever the input does.
READY_TTL = 60 * 60 * 24 * 14

#: Seconds a job may stay "pending" before another request may start it
#: again (the worker died, the process restarted). It covers the wait in
#: the queue plus one call with its retries; the marker is renewed when the
#: job actually starts.
PENDING_TTL = 600

#: Seconds a failure is remembered, so a broken prompt is not retried by
#: every poll of every viewer.
FAILED_TTL = 300

#: Jobs waiting beyond the running ones before new work is refused.
MAX_BACKLOG = 6

#: Failure reasons the runner adds to the client's ``REASON_*`` keys.
REASON_QUEUE_FULL = "busy"
REASON_ERROR = "error"

_lock = threading.Lock()
_executor: ThreadPoolExecutor | None = None
_inflight = 0


def key_for(kind: str, payload: Any) -> str:
    """Return the cache key for one prompt.

    Args:
        kind: Feature name, part of the key so features never collide.
        payload: Anything JSON-serialisable that fully determines the
            answer — normally the messages plus the model name.

    Returns:
        A short, cache-safe key.
    """
    blob = json.dumps(
        [
            kind,
            getattr(settings, "ACTA_AI_MODEL", ""),
            payload,
        ],
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    return f"ai:v1:{kind}:{hashlib.sha256(blob.encode('utf-8')).hexdigest()[:32]}"


def failure_reason(key: str) -> str:
    """Return why the job behind ``key`` failed, for the page to name.

    Args:
        key: From :func:`key_for`.

    Returns:
        A ``client.REASON_*`` key, ``"error"`` for a crash, or ``""``.
    """
    try:
        entry = cache.get(key) or {}
    except Exception:  # noqa: BLE001
        return ""
    return entry.get("r", "") if entry.get("s") == FAILED else ""


def forget_failure(key: str) -> None:
    """Drop a stored failure so the next :func:`fetch` asks the model again.

    Only a failure is dropped: a finished or running job is left alone, so
    a "try again" click cannot start a second copy of work in progress.

    Args:
        key: From :func:`key_for`.
    """
    if peek(key)[0] != FAILED:
        return
    try:
        cache.delete(key)
    except Exception:  # noqa: BLE001
        pass


def ready_at(key: str) -> float | None:
    """Return when the answer behind ``key`` was produced, as a Unix time.

    Args:
        key: From :func:`key_for`.

    Returns:
        Seconds since the epoch, or ``None`` when not ready or unknown.
    """
    try:
        entry = cache.get(key) or {}
    except Exception:  # noqa: BLE001
        return None
    return entry.get("t") if entry.get("s") == READY else None


def forget(key: str) -> None:
    """Drop a finished answer or a failure so the next fetch asks again.

    A job still running is left alone, so "refresh" cannot start a copy.

    Args:
        key: From :func:`key_for`.
    """
    if peek(key)[0] in (READY, FAILED):
        try:
            cache.delete(key)
        except Exception:  # noqa: BLE001
            pass


def peek(key: str) -> tuple[str | None, Any]:
    """Return the stored state for ``key`` without starting anything.

    Args:
        key: From :func:`key_for`.

    Returns:
        ``(state, value)``; ``(None, None)`` when nothing is stored.
    """
    try:
        entry = cache.get(key)
    except Exception:  # noqa: BLE001 — a broken cache reads as "nothing yet"
        return None, None
    if not entry:
        return None, None
    return entry.get("s"), entry.get("v")


def fetch(key: str, job: Callable[[], Any]) -> tuple[str, Any]:
    """Return the answer for ``key``, starting ``job`` if nobody has.

    ``job`` runs on a background thread and must not touch the database:
    build everything it needs from the ORM before calling this, and close
    over plain data only.

    Args:
        key: From :func:`key_for`.
        job: Zero-argument callable that returns a cacheable value or
            raises.

    Returns:
        ``(state, value)`` with state ``ready``, ``pending`` or ``failed``.
    """
    state, value = peek(key)
    if state is not None:
        return state, value
    try:
        claimed = cache.add(key, {"s": PENDING}, PENDING_TTL)
    except Exception:  # noqa: BLE001
        return FAILED, None
    if not claimed:
        state, value = peek(key)
        return state or PENDING, value
    if getattr(settings, "ACTA_AI_INLINE", False):
        _run(key, job)
        state, value = peek(key)
        return state or FAILED, value
    if not _submit(key, job):
        _store(key, {"s": FAILED, "r": REASON_QUEUE_FULL}, 30)
        return FAILED, None
    return PENDING, None


def _submit(key: str, job: Callable[[], Any]) -> bool:
    """Queue ``job`` on the process pool unless the backlog is full.

    Args:
        key: Cache key the result goes to.
        job: The work.

    Returns:
        Whether the job was queued.
    """
    global _executor, _inflight
    workers = max(1, int(getattr(settings, "ACTA_AI_CONCURRENCY", 2) or 2))
    with _lock:
        if _inflight >= workers + MAX_BACKLOG:
            return False
        if _executor is None:
            _executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="acta-ai")
        _inflight += 1
    try:
        _executor.submit(_run_counted, key, job)
    except RuntimeError:
        with _lock:
            _inflight -= 1
        return False
    return True


def _run_counted(key: str, job: Callable[[], Any]) -> None:
    """Run one queued job and release its backlog slot.

    Args:
        key: Cache key the result goes to.
        job: The work.
    """
    global _inflight
    try:
        _run(key, job)
    finally:
        with _lock:
            _inflight -= 1


def _run(key: str, job: Callable[[], Any]) -> None:
    """Run ``job`` and store what it produced, or that it failed.

    Args:
        key: Cache key the result goes to.
        job: The work.
    """
    _store(key, {"s": PENDING}, PENDING_TTL)
    try:
        value = job()
    except AIUnavailable as exc:
        logger.warning("ai: %s failed (%s): %s", key, exc.reason, exc)
        _store(key, {"s": FAILED, "r": exc.reason}, FAILED_TTL)
        return
    except Exception:  # noqa: BLE001 — a bug in a feature must not escape the pool
        logger.exception("ai: %s crashed", key)
        _store(key, {"s": FAILED, "r": REASON_ERROR}, FAILED_TTL)
        return
    _store(key, {"s": READY, "v": value, "t": time.time()}, READY_TTL)


def _store(key: str, entry: dict, ttl: int) -> None:
    """Write one cache entry, swallowing cache errors.

    Args:
        key: Cache key.
        entry: The state dict.
        ttl: Seconds to keep it.
    """
    try:
        cache.set(key, entry, ttl)
    except Exception:  # noqa: BLE001
        logger.warning("ai: could not store %s", key)
