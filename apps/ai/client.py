"""Talk to the chat model: one OpenAI-compatible ``/chat/completions`` call.

Everything here assumes the model can vanish at any moment — the gateway
is a shared box on the network, it throttles (429) under load, and the
model behind it may be retired. So:

- every failure is one exception, :class:`AIUnavailable`, which callers
  turn into "show nothing";
- a failure trips a short circuit breaker in the shared cache, so for the
  next minute or two nobody even tries, and a dead host costs one timeout
  rather than one per page view;
- the answer of a thinking model is cleaned of its reasoning before it is
  returned, and an answer that is still reasoning when the budget ran out
  counts as a failure rather than as text.

Nothing in this module touches the database.
"""

from __future__ import annotations

import json
import logging
import re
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

_THINK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


class AIUnavailable(RuntimeError):
    """The chat model is off, unreachable, throttling, or answered nonsense."""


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


def tripped() -> bool:
    """Return whether the circuit breaker is open right now."""
    try:
        return bool(cache.get(DOWN_KEY))
    except Exception:  # noqa: BLE001 — a broken cache must not break pages
        return False


def trip(seconds: int = DOWN_SECONDS) -> None:
    """Open the circuit breaker for ``seconds``.

    Args:
        seconds: How long nobody should call the model.
    """
    try:
        cache.set(DOWN_KEY, True, seconds)
    except Exception:  # noqa: BLE001
        logger.warning("ai: could not record the circuit breaker")


def complete(messages: list[dict], *, max_tokens: int | None = None, timeout: float | None = None) -> str:
    """Send one chat completion and return the model's answer text.

    Args:
        messages: OpenAI-style ``[{"role": ..., "content": ...}]``.
        max_tokens: Output budget; defaults to ``ACTA_AI_MAX_TOKENS``.
        timeout: Seconds to wait; defaults to ``ACTA_AI_TIMEOUT``.

    Returns:
        The answer with any reasoning block removed, stripped.

    Raises:
        AIUnavailable: Not configured, breaker open, host unreachable,
            throttled, timed out, or the answer was empty or unfinished.
    """
    if not configured():
        raise AIUnavailable("no chat model configured")
    if tripped():
        raise AIUnavailable("circuit breaker open")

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
    request = urllib.request.Request(
        f"{base_url()}/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    wait = settings.ACTA_AI_TIMEOUT if timeout is None else timeout
    try:
        with urllib.request.urlopen(request, timeout=wait) as response:  # noqa: S310 — URL from settings
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        trip(BUSY_SECONDS if exc.code in (429, 503) else DOWN_SECONDS)
        raise AIUnavailable(f"model host answered HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        trip()
        raise AIUnavailable(f"model host unreachable: {exc}") from exc

    try:
        choice = payload["choices"][0]
        text = choice["message"].get("content") or ""
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        raise AIUnavailable("model answered without a message") from exc
    return clean(text, finish_reason=choice.get("finish_reason"))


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
        raise AIUnavailable("model ran out of budget while thinking")
    text = text.strip()
    if not text:
        raise AIUnavailable(f"model returned no answer (finish_reason={finish_reason})")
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
