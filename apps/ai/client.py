"""Talk to the chat model: one OpenAI-compatible ``/chat/completions`` call.

Everything here assumes the model can vanish at any moment — the gateway
is a shared box on the network, it throttles (429) under load, and the
model behind it may be retired. So:

- every failure is one exception, :class:`AIUnavailable`, which callers
  turn into "show nothing";
- a host that cannot be reached trips a short circuit breaker in the
  shared cache, so for the next two minutes nobody even tries; a host that
  is merely slow (a read timed out) trips it only after several timeouts
  in a row, and a throttled call (429/503) is retried a couple of times
  before it counts as "busy";
- every failure carries a short ``reason`` the page can name instead of
  silently dropping a panel;
- the answer of a thinking model is cleaned of its reasoning before it is
  returned, and an answer that is still reasoning when the budget ran out
  counts as a failure rather than as text.

Nothing in this module touches the database.
"""

from __future__ import annotations

import json
import logging
import re
import socket
import time
import urllib.error
import urllib.request

from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

#: Cache key of the circuit breaker. Its presence means "do not call".
DOWN_KEY = "ai:down"

#: Seconds the breaker stays open after the host failed or timed out.
DOWN_SECONDS = 120

#: Seconds it stays open after the gateway asked us to slow down.
BUSY_SECONDS = 20

#: Cache key counting read timeouts in a row.
TIMEOUTS_KEY = "ai:timeouts"

#: Timeouts in a row after which the host counts as down.
TIMEOUTS_TO_TRIP = 3

#: Retries of a throttled (429/503) call before it gives up as "busy".
BUSY_RETRIES = 2

#: Longest single wait between those retries, in seconds.
BUSY_WAIT_CAP = 20

#: Cache key set when the gateway rejected the "no thinking" knobs, so
#: they are not sent again for a day.
NO_THINK_REJECTED_KEY = "ai:no-think-rejected"

#: Breaker values: why nobody should call right now.
BREAKER_DOWN = "down"
BREAKER_BUSY = "busy"

#: Failure reasons a page may name (see ``AIUnavailable.reason``).
REASON_OFF = "off"
REASON_DOWN = "down"
REASON_BUSY = "busy"
REASON_TIMEOUT = "timeout"
REASON_UNFINISHED = "unfinished"
REASON_INVALID = "invalid"

_THINK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


class _BadRequest(Exception):
    """The gateway refused the request body itself (HTTP 400/422)."""


class AIUnavailable(RuntimeError):
    """The chat model is off, unreachable, throttling, or answered nonsense."""

    def __init__(self, message: str, reason: str = REASON_INVALID):
        """Keep the message for the log and a short reason for the page.

        Args:
            message: What happened, for the server log.
            reason: One of the ``REASON_*`` keys.
        """
        super().__init__(message)
        self.reason = reason


#: How the client waits between retries; tests swap it for a no-op.
_sleep = time.sleep


def base_url() -> str:
    """Return the gateway's base URL, falling back to the embedding gateway.

    Returns:
        The URL without a trailing slash, or ``""`` when none is usable.
    """
    url = (getattr(settings, "ACTA_AI_URL", "") or "").strip()
    if url:
        return url.rstrip("/")
    from apps.tasks import similarity

    if similarity.is_enabled() and similarity.api_flavour() == "openai":
        return settings.ACTA_EMBEDDING_URL.rstrip("/")
    return ""


def api_key() -> str:
    """Return the bearer key, falling back to the embedding gateway's."""
    return getattr(settings, "ACTA_AI_API_KEY", "") or getattr(settings, "ACTA_EMBEDDING_API_KEY", "") or ""


def configured() -> bool:
    """Return whether the server is set up to use a chat model at all."""
    return bool(getattr(settings, "ACTA_AI_ENABLED", False) and getattr(settings, "ACTA_AI_MODEL", "") and base_url())


def breaker() -> str | None:
    """Return why the circuit breaker is open, or ``None`` when it is closed.

    Returns:
        ``BREAKER_DOWN``, ``BREAKER_BUSY`` or ``None``.
    """
    try:
        value = cache.get(DOWN_KEY)
    except Exception:  # noqa: BLE001 — a broken cache must not break pages
        return None
    if not value:
        return None
    return BREAKER_BUSY if value == BREAKER_BUSY else BREAKER_DOWN


def tripped() -> bool:
    """Return whether the circuit breaker is open right now, for any reason."""
    return breaker() is not None


def is_down() -> bool:
    """Return whether the breaker says the host is unreachable (not just busy)."""
    return breaker() == BREAKER_DOWN


def trip(seconds: int = DOWN_SECONDS, why: str = BREAKER_DOWN) -> None:
    """Open the circuit breaker for ``seconds``.

    Args:
        seconds: How long nobody should call the model.
        why: ``BREAKER_DOWN`` or ``BREAKER_BUSY``.
    """
    try:
        cache.set(DOWN_KEY, why, seconds)
    except Exception:  # noqa: BLE001
        logger.warning("ai: could not record the circuit breaker")


def _count_timeout() -> None:
    """Count one read timeout; trip the breaker after several in a row."""
    try:
        cache.add(TIMEOUTS_KEY, 0, DOWN_SECONDS * 5)
        count = cache.incr(TIMEOUTS_KEY)
    except Exception:  # noqa: BLE001
        return
    if count >= TIMEOUTS_TO_TRIP:
        trip()
        _reset_timeouts()


def _reset_timeouts() -> None:
    """Forget the timeouts in a row after a call that came back."""
    try:
        cache.delete(TIMEOUTS_KEY)
    except Exception:  # noqa: BLE001
        pass


def _wait_out_busy() -> None:
    """Wait while the breaker only says "busy", as background jobs can afford to.

    Raises:
        AIUnavailable: The breaker says the host is down.
    """
    for _ in range(BUSY_SECONDS // 2 + 3):
        state = breaker()
        if state is None:
            return
        if state == BREAKER_DOWN:
            raise AIUnavailable("circuit breaker open", REASON_DOWN)
        _sleep(2)
    raise AIUnavailable("gateway still busy", REASON_BUSY)


def _is_timeout(exc: BaseException) -> bool:
    """Return whether a urllib failure was a timeout rather than a refusal.

    Args:
        exc: The exception urllib raised.

    Returns:
        True for socket and read timeouts, however urllib wrapped them.
    """
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    reason = getattr(exc, "reason", None)
    return isinstance(reason, (TimeoutError, socket.timeout))


def _retry_after(exc: urllib.error.HTTPError, attempt: int) -> float:
    """Return how long to wait before retrying a throttled call.

    Args:
        exc: The 429/503 error, whose ``Retry-After`` header wins if present.
        attempt: Zero-based retry number, for the fallback backoff.

    Returns:
        Seconds, capped at ``BUSY_WAIT_CAP``.
    """
    try:
        header = float((exc.headers or {}).get("Retry-After") or 0)
    except (TypeError, ValueError):
        header = 0
    return min(header or 5 * (attempt + 1), BUSY_WAIT_CAP)


def _no_think_body() -> dict:
    """Return the request keys that switch a thinking model's reasoning off.

    Comes from ``ACTA_AI_NO_THINK_BODY``; empty when unset, malformed, or
    when the gateway already rejected it today.

    Returns:
        Keys to merge into the request body.
    """
    raw = (getattr(settings, "ACTA_AI_NO_THINK_BODY", "") or "").strip()
    if not raw:
        return {}
    try:
        if cache.get(NO_THINK_REJECTED_KEY):
            return {}
    except Exception:  # noqa: BLE001
        pass
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        logger.warning("ai: ACTA_AI_NO_THINK_BODY is not a JSON object; ignored")
        return {}
    return value if isinstance(value, dict) else {}


def complete(
    messages: list[dict],
    *,
    max_tokens: int | None = None,
    timeout: float | None = None,
    think: bool = True,
) -> str:
    """Send one chat completion and return the model's answer text.

    Args:
        messages: OpenAI-style ``[{"role": ..., "content": ...}]``.
        max_tokens: Output budget; defaults to ``ACTA_AI_MAX_TOKENS``.
        timeout: Seconds to wait; defaults to ``ACTA_AI_TIMEOUT``.
        think: Let a thinking model reason before answering. Simple jobs
            (condense, pick, classify) pass False: the answer comes many
            times sooner. If the gateway rejects the switch, the call is
            repeated without it and the switch is not sent for a day.

    Returns:
        The answer with any reasoning block removed, stripped.

    Raises:
        AIUnavailable: Not configured, breaker open, host unreachable,
            throttled, timed out, or the answer was empty or unfinished.
    """
    if not configured():
        raise AIUnavailable("no chat model configured", REASON_OFF)
    _wait_out_busy()

    body = {
        "model": settings.ACTA_AI_MODEL,
        "messages": messages,
        "max_tokens": max_tokens or settings.ACTA_AI_MAX_TOKENS,
        "temperature": 0.2,
    }
    extra = (getattr(settings, "ACTA_AI_EXTRA_BODY", "") or "").strip()
    if extra:
        try:
            body.update(json.loads(extra))
        except (ValueError, TypeError):
            logger.warning("ai: ACTA_AI_EXTRA_BODY is not a JSON object; ignored")

    headers = {"Content-Type": "application/json"}
    key = api_key()
    if key:
        headers["Authorization"] = f"Bearer {key}"
    wait = settings.ACTA_AI_TIMEOUT if timeout is None else timeout
    no_think = {} if think else _no_think_body()
    if no_think:
        try:
            payload = _post(json.dumps({**body, **no_think}).encode("utf-8"), headers, wait, refusable=True)
        except _BadRequest:
            logger.warning("ai: the gateway rejected ACTA_AI_NO_THINK_BODY; asking with thinking on")
            try:
                cache.set(NO_THINK_REJECTED_KEY, True, 60 * 60 * 24)
            except Exception:  # noqa: BLE001
                pass
            payload = _post(json.dumps(body).encode("utf-8"), headers, wait)
    else:
        payload = _post(json.dumps(body).encode("utf-8"), headers, wait)

    try:
        choice = payload["choices"][0]
        text = choice["message"].get("content") or ""
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        raise AIUnavailable("model answered without a message") from exc
    return clean(text, finish_reason=choice.get("finish_reason"))


def _post(data: bytes, headers: dict, wait: float, *, refusable: bool = False) -> dict:
    """POST one completion request, retrying a throttled call a few times.

    Args:
        data: The encoded request body.
        headers: Request headers.
        wait: Seconds to wait for each attempt.
        refusable: Raise ``_BadRequest`` on HTTP 400/422 instead of
            tripping the breaker, so the caller can retry with a plainer body.

    Returns:
        The decoded response payload.

    Raises:
        AIUnavailable: Unreachable, timed out, still throttled, or not JSON.
    """
    for attempt in range(BUSY_RETRIES + 1):
        request = urllib.request.Request(
            f"{base_url()}/chat/completions",
            data=data,
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=wait) as response:  # noqa: S310 — URL from settings
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 503):
                if attempt < BUSY_RETRIES:
                    _sleep(_retry_after(exc, attempt))
                    continue
                trip(BUSY_SECONDS, BREAKER_BUSY)
                raise AIUnavailable(f"model host answered HTTP {exc.code}", REASON_BUSY) from exc
            if refusable and exc.code in (400, 422):
                raise _BadRequest(str(exc.code)) from exc
            trip()
            raise AIUnavailable(f"model host answered HTTP {exc.code}", REASON_DOWN) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if _is_timeout(exc):
                _count_timeout()
                raise AIUnavailable(f"model did not answer within {wait:.0f} s", REASON_TIMEOUT) from exc
            trip()
            raise AIUnavailable(f"model host unreachable: {exc}", REASON_DOWN) from exc
        except ValueError as exc:
            raise AIUnavailable("model host answered something that is not JSON") from exc
        _reset_timeouts()
        return payload
    raise AIUnavailable("model host stayed busy", REASON_BUSY)


def clean(text: str, *, finish_reason: str | None = None) -> str:
    """Strip a thinking model's reasoning and reject unfinished answers.

    Args:
        text: Raw ``message.content``.
        finish_reason: The choice's ``finish_reason``, if any.

    Returns:
        The answer alone.

    Raises:
        AIUnavailable: Empty, or cut off while still reasoning.
    """
    text = _THINK.sub("", text or "")
    if "<think>" in text.lower():
        raise AIUnavailable("model ran out of budget while thinking", REASON_UNFINISHED)
    text = text.strip()
    if not text:
        reason = REASON_UNFINISHED if finish_reason == "length" else REASON_INVALID
        raise AIUnavailable(f"model returned no answer (finish_reason={finish_reason})", reason)
    return text


def parse_json(text: str) -> dict:
    """Pull the first JSON object out of a model answer.

    Models wrap JSON in code fences or a sentence however firmly they are
    told not to, so this looks for the outermost braces rather than
    trusting the whole string.

    Args:
        text: A cleaned model answer.

    Returns:
        The decoded object.

    Raises:
        AIUnavailable: No JSON object could be decoded.
    """
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise AIUnavailable("model answer holds no JSON object")
    try:
        snippet = text[start:]
        value = json.loads(snippet[: end - start + 1])
    except ValueError as exc:
        raise AIUnavailable("model answer is not valid JSON") from exc
    if not isinstance(value, dict):
        raise AIUnavailable("model answer is not a JSON object")
    return value
