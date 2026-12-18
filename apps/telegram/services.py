"""Account-linking + inbound-update handling for the Telegram bot.

Linking is a deep-link dance: Acta mints a short-lived token (a
``TelegramLinkToken`` row — short + URL-safe to fit Telegram's 64-char,
``[A-Za-z0-9_-]`` ``start`` parameter), embeds it in
``t.me/<bot>?start=<token>``, and the user tapping it makes Telegram send
the bot ``/start <token>``. The bot backend (webhook in prod, the
``telegram_poll`` command in dev) routes that update through
:func:`process_update`, which resolves + consumes the token and binds the
chat. Outbound notifications go the other way via :func:`notify_via_telegram`.
"""

from __future__ import annotations

import datetime
import logging
import re
import secrets

from django.conf import settings
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.html import escape
from django.utils.translation import gettext as _

from . import client
from .models import TelegramAccount, TelegramLinkToken, TelegramMessageTemplate, TelegramQueuedNotification

_PLACEHOLDER_RE = re.compile(r"\{(\w+)\}")

# Single source of truth for the ``{token}`` set ``_template_context``
# returns. ``TelegramMessageTemplate.clean()`` validates admin-entered
# bodies against this set so a typo like ``{statua}`` is rejected at
# save time rather than rendering as the literal token in a DM. Update
# both sides if a new placeholder is added.
KNOWN_PLACEHOLDERS = frozenset(
    {
        "actor",
        "slug",
        "task",
        "title",
        "preview",
        "quote",
        "priority",
        "due",
        "meta",
        "status",
        "status_from",
        "status_to",
        "status_change",
        "priority_from",
        "priority_to",
        "priority_change",
        "due_from",
        "due_to",
        "due_change",
        "project",
        "health",
        "cycle",
        "headline",
    },
)

_PREVIEW_LIMIT = 200
_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK_TOKEN_RE = re.compile(r"\[([^\]]+)\]\((?:mention|task):\d+\)")
_MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_EMPHASIS_RE = re.compile(r"[*_`~]{1,3}")
_HEADING_RE = re.compile(r"(?m)^\s{0,3}#{1,6}\s*")
_WHITESPACE_RE = re.compile(r"\s+")

logger = logging.getLogger(__name__)

LINK_TOKEN_MAX_AGE = 900  # 15 minutes


def make_link_token(user) -> str:
    """Return a stable short link token for ``user`` (reused until expiry).

    Stored in the DB (not a signed string): Telegram's ``start`` deep-link
    parameter caps at 64 chars and only allows ``[A-Za-z0-9_-]``, which a
    Django signed token violates. ``token_urlsafe(16)`` is 22 chars in the
    allowed set.

    Crucially this **reuses** the user's current non-expired token instead
    of minting a fresh one each call — the settings page re-renders the
    deep link on every status poll, and regenerating would invalidate the
    very token the user is about to tap. Only mints a new one when none is
    live.
    """
    cutoff = timezone.now() - datetime.timedelta(seconds=LINK_TOKEN_MAX_AGE)
    existing = TelegramLinkToken.objects.filter(user=user, created_at__gte=cutoff).first()
    if existing is not None:
        return existing.token
    TelegramLinkToken.objects.filter(user=user).delete()  # clear any expired rows
    token = secrets.token_urlsafe(16)
    TelegramLinkToken.objects.create(token=token, user=user)
    return token


def resolve_link_token(token: str):
    """Return the :class:`User` for a valid token and consume it, or ``None``.

    ``None`` covers an unknown or expired token (older than
    :data:`LINK_TOKEN_MAX_AGE`). On success the user's tokens are deleted
    so the link is single-use.
    """
    if not token:
        return None
    cutoff = timezone.now() - datetime.timedelta(seconds=LINK_TOKEN_MAX_AGE)
    row = TelegramLinkToken.objects.filter(token=token, created_at__gte=cutoff).select_related("user").first()
    if row is None:
        return None
    user = row.user
    TelegramLinkToken.objects.filter(user=user).delete()
    return user


def link_deep_link(user) -> str | None:
    """Return the ``t.me`` deep link for ``user`` to start the bot.

    ``None`` when the bot username isn't configured (integration off), so
    the settings template can show a "not configured" state instead.
    """
    bot = getattr(settings, "TELEGRAM_BOT_USERNAME", "")
    if not bot:
        return None
    return f"https://t.me/{bot}?start={make_link_token(user)}"


def _link_user(user, chat_id: int, username: str) -> None:
    """Bind ``chat_id`` to ``user`` (token already resolved by the caller).

    A chat maps to exactly one account: steal the chat_id from any stale
    link and (re)create this user's account. ``enabled`` resets to True so
    re-linking re-enables delivery.
    """
    TelegramAccount.objects.filter(chat_id=chat_id).exclude(user=user).delete()
    TelegramAccount.objects.update_or_create(
        user=user,
        defaults={"chat_id": chat_id, "username": username or "", "enabled": True},
    )


def _chat_language(chat_id, user=None) -> str:
    """Best-guess UI language for replies to a chat.

    Prefers the just-resolved ``user``, then any account already linked to
    this chat, then the project default. Lets bot replies match the
    member's Acta language even though the webhook has no session.
    """
    if user is not None:
        return getattr(user, "language", "") or settings.LANGUAGE_CODE
    account = TelegramAccount.objects.filter(chat_id=chat_id).select_related("user").first()
    if account is not None:
        return getattr(account.user, "language", "") or settings.LANGUAGE_CODE
    return settings.LANGUAGE_CODE


def process_update(update: dict) -> None:
    """Handle one inbound Telegram update (link / unlink commands).

    Recognises ``/start <token>`` (link this chat to the token's Acta
    user) and ``/stop`` (unlink). Everything else gets a short hint.
    Replies are rendered in the linked member's language when known, and
    sent best-effort via :mod:`apps.telegram.client`.
    """
    message = (update or {}).get("message") or {}
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    if chat_id is None:
        return
    text = (message.get("text") or "").strip()
    username = (message.get("from") or {}).get("username") or ""

    if text.startswith("/start"):
        parts = text.split(maxsplit=1)
        token = parts[1].strip() if len(parts) > 1 else ""
        linked_user = resolve_link_token(token) if token else None
        if linked_user is not None:
            _link_user(linked_user, chat_id, username)
        with translation.override(_chat_language(chat_id, linked_user)):
            if linked_user is not None:
                client.send_message(chat_id, _("✅ Linked to Acta. You'll get notifications here."))
            else:
                client.send_message(
                    chat_id,
                    _("This link is invalid or expired. Open Acta settings and start the connection again."),
                )
        return

    if text.startswith("/stop"):
        with translation.override(_chat_language(chat_id)):
            deleted, _count = TelegramAccount.objects.filter(chat_id=chat_id).delete()
            if deleted:
                client.send_message(chat_id, _("Disconnected. You won't get Acta notifications here anymore."))
        return

    with translation.override(_chat_language(chat_id)):
        client.send_message(chat_id, _("Connect this chat from Acta → Settings → Telegram."))


def _task_url(task) -> str | None:
    """Absolute URL to a task, or ``None`` when no public base URL is set.

    Uses the canonical workspace-scoped path (ADR 0031). These links leave
    the app for good — a Telegram message is read weeks later, forwarded,
    bookmarked — so they must never be the ambiguous kind that sends the
    reader to a different task than the one the notification was about.
    """
    from apps.web.url_scoping import task_path

    base = getattr(settings, "ACTA_PUBLIC_BASE_URL", "")
    if not base or task is None:
        return None
    return base.rstrip("/") + task_path(task)


def _meeting_url(meeting) -> str | None:
    """Absolute URL to a meeting's detail page, or ``None`` with no base URL."""
    base = getattr(settings, "ACTA_PUBLIC_BASE_URL", "")
    if not base or meeting is None:
        return None
    return base.rstrip("/") + reverse("web:call_detail", kwargs={"pk": meeting.id})


def _clean_preview(text: str, recipient_id: int | None = None, *, limit: int = _PREVIEW_LIMIT) -> str:
    """Reduce a raw-markdown snippet to a short plain-text Telegram preview.

    Comment previews are stored as raw markdown, so without cleanup a DM
    would leak ``[@user](mention:id)`` tokens, image markdown, and emphasis
    markers. This drops the recipient's own mention (the headline already
    says they were tagged), removes images, unwraps the remaining
    mention/task tokens and links to their labels, strips emphasis/heading
    markers, and collapses whitespace. Truncates on a word boundary with an
    ellipsis. Falls back to an image marker when an image-only snippet
    leaves no text.

    Args:
        text: Raw markdown preview (already length-capped upstream).
        recipient_id: Notification recipient; their own mention is dropped.
        limit: Max characters before truncating with ``…``.

    Returns:
        Clean plain text; the caller is responsible for HTML-escaping it.
    """
    if not text:
        return ""
    if recipient_id is not None:
        text = re.sub(r"\[[^\]]*\]\(mention:%d\)" % recipient_id, "", text)
    had_image = bool(_IMAGE_RE.search(text))
    cleaned = _IMAGE_RE.sub("", text)
    cleaned = _LINK_TOKEN_RE.sub(r"\1", cleaned)
    cleaned = _MARKDOWN_LINK_RE.sub(r"\1", cleaned)
    cleaned = _HEADING_RE.sub("", cleaned)
    cleaned = _EMPHASIS_RE.sub("", cleaned)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if not cleaned:
        return _("🖼 image") if had_image else ""
    if len(cleaned) > limit:
        cleaned = (cleaned[:limit].rsplit(" ", 1)[0] or cleaned[:limit]).rstrip() + "…"
    return cleaned


def _blockquote(text: str) -> str:
    """Wrap text in an expandable Telegram blockquote, or ``""`` when empty.

    ``expandable`` lets a long quote collapse with a "show more" affordance
    in modern Telegram clients (older ones just show it in full).
    """
    return f"<blockquote expandable>{text}</blockquote>" if text else ""


# Priority value → (emoji, label) for the {priority} chip. ``NO_PRIORITY`` (0)
# is intentionally absent so it renders empty rather than as noise.
_PRIORITY_EMOJI = {
    1: "🔴",
    2: "🟠",
    3: "🟡",
    4: "🔵",
}


def _priority_chip(priority, *, show_none: bool = False) -> str:
    """Return a localized ``emoji Label`` priority chip.

    Empty for ``NO_PRIORITY`` by default (so it adds no noise to the assigned
    meta line). ``show_none=True`` renders ``⚪ No priority`` instead — wanted
    when displaying a priority *change* to/from "no priority".
    """
    from apps.tasks.models import Task

    labels = {
        Task.URGENT: _("Urgent"),
        Task.HIGH: _("High"),
        Task.MEDIUM: _("Medium"),
        Task.LOW: _("Low"),
    }
    label = labels.get(priority)
    if label:
        return f"{_PRIORITY_EMOJI[priority]} {label}"
    if show_none and priority == Task.NO_PRIORITY:
        return f"⚪ {_('No priority')}"
    return ""


# Status key → dot emoji, tracking the kanban palette. Cyan (ready) has no
# circle emoji, so it borrows blue; the label always disambiguates.
_STATUS_EMOJI = {
    "planned": "⚪",
    "ready": "🔵",
    "to-do": "🔵",
    "in-progress": "🟣",
    "in-review": "🟠",
    "done": "🟢",
    "cancelled": "⚫",
}


def _status_chip(status_key) -> str:
    """Return a localized ``<dot> Label`` status chip, ``""`` when unknown."""
    from apps.tasks.models import Task

    label = Task.STATUS_LABELS.get(status_key) if status_key else None
    return f"{_STATUS_EMOJI.get(status_key, '⚪')} {label}" if label else ""


# Project-update health key → dot emoji, tracking the health-pill palette.
_HEALTH_EMOJI = {
    "on_track": "🟢",
    "at_risk": "🟡",
    "off_track": "🔴",
    "completed": "✅",
}


def _health_chip(health) -> str:
    """Return a localized ``<emoji> Label`` project-health chip, ``""`` if unknown."""
    from apps.projects.models import ProjectUpdate

    label = dict(ProjectUpdate.HEALTH_CHOICES).get(health) if health else None
    return f"{_HEALTH_EMOJI.get(health, '')} {label}".strip() if label else ""


def _due_chip(due) -> str:
    """Return a localized ``📅 due <date>`` chip, ``""`` when there's no date."""
    if not due:
        return ""
    from django.utils.formats import date_format

    return _("📅 due %(date)s") % {"date": date_format(due, "j M")}


def _parse_date(value):
    """Parse an ISO date string (a payload value) to a date, or ``None``."""
    if not value:
        return None
    try:
        return datetime.date.fromisoformat(value)
    except (ValueError, TypeError):
        return None


def _due_date(value) -> str:
    """Bare ``📅 <date>`` from a date or ISO string, ``""`` when empty."""
    date = value if hasattr(value, "year") else _parse_date(value)
    if not date:
        return ""
    from django.utils.formats import date_format

    return f"📅 {date_format(date, 'j M')}"


def _due_change(payload) -> str:
    """Describe a due-date change from a ``{from, to}`` (ISO) payload.

    Three cases: a first-time set (``📅 due <to>``), a change between two
    dates (``📅 <from> → <to>``), and a removal (``📅 due date removed``).
    Empty when the payload carries no parseable dates.
    """
    from_date = _parse_date(payload.get("from"))
    to_date = _parse_date(payload.get("to"))
    if from_date and to_date:
        from django.utils.formats import date_format

        return f"📅 {date_format(from_date, 'j M')} → {date_format(to_date, 'j M')}"
    if to_date:
        return _due_chip(to_date)
    if from_date:
        return _("📅 due date removed")
    return ""


def _tidy(text: str) -> str:
    """Drop blank lines (e.g. from an empty placeholder) and trim the edges."""
    return "\n".join(line for line in text.split("\n") if line.strip())


def _template_context(notification) -> dict:
    """Build the ``{placeholder}`` values for a notification.

    ``{preview}`` is the cleaned snippet inline; ``{quote}`` wraps it in a
    Telegram blockquote. ``{priority}`` / ``{due}`` are per-task chips and
    ``{meta}`` joins the non-empty ones with `` · `` (so a task with no due
    date doesn't leave a dangling separator). All empty when not applicable.
    """
    if notification.actor:
        actor = notification.actor.display_name
    elif notification.project_update_id and notification.project_update.by_ai:
        actor = _("Acta AI")
    else:
        actor = _("Someone")
    task = notification.task
    slug = task.slug if task is not None else ""
    url = _task_url(task) if task is not None else None
    task_ref = (f'<a href="{url}">{escape(slug)}</a>' if url else escape(slug)) if slug else ""
    preview = escape(_clean_preview(notification.preview, notification.recipient_id))
    priority = _priority_chip(task.priority) if task is not None else ""
    due = _due_chip(task.due_date) if task is not None else ""
    meta = " · ".join(chip for chip in (priority, due) if chip)
    payload = notification.payload or {}
    status_to = _status_chip(payload.get("to") or (task.status if task is not None else ""))
    status_from = _status_chip(payload.get("from"))
    status_change = f"{status_from} → {status_to}" if status_from and status_to else status_to
    priority_from = _priority_chip(payload.get("from"), show_none=True)
    priority_to = _priority_chip(payload.get("to"), show_none=True)
    priority_change = f"{priority_from} → {priority_to}" if priority_from and priority_to else priority_to
    due_from = _due_date(payload.get("from"))
    due_to = _due_date(payload.get("to"))
    update = notification.project_update if notification.project_update_id else None
    if update is not None:
        project_name = update.project.name
    elif task is not None:
        project_name = task.project.name
    else:
        project_name = ""
    health = _health_chip(update.health) if update is not None else ""
    return {
        "actor": escape(actor),
        "slug": escape(slug),
        "task": task_ref,
        "title": escape(task.title) if task is not None else "",
        "preview": preview,
        "quote": _blockquote(preview),
        "priority": priority,
        "due": due,
        "meta": meta,
        "status": status_to,
        "status_from": status_from,
        "status_to": status_to,
        "status_change": status_change,
        "priority_from": priority_from,
        "priority_to": priority_to,
        "priority_change": priority_change,
        "due_from": due_from,
        "due_to": due_to,
        "due_change": _due_change(payload),
        "project": escape(project_name),
        "health": health,
        "cycle": escape(str(payload.get("title") or "")),
        "headline": escape(str(payload.get("title") or "")),
    }


def _render_template(body: str, context: dict) -> str:
    """Substitute ``{key}`` tokens from ``context``; leave unknown ones as-is.

    Regex-based (not ``str.format``) so a stray brace or unknown placeholder
    in admin-entered text never raises.
    """
    return _PLACEHOLDER_RE.sub(lambda m: context.get(m.group(1), m.group(0)), body)


def _format_notification(notification) -> str:
    """Render a notification as a compact HTML message for Telegram.

    Uses an admin-edited :class:`TelegramMessageTemplate` for the kind when
    one exists; otherwise the built-in localized default (a bold headline,
    the task linked when a public base URL is set, and the preview).
    Assumes the caller has activated the recipient's language.
    """
    from apps.notifications.models import Notification

    custom = TelegramMessageTemplate.objects.filter(kind=notification.kind).first()
    if custom is not None and custom.body.strip():
        return _tidy(_render_template(custom.body, _template_context(notification)))

    actor = notification.actor.display_name if notification.actor else _("Someone")
    kind = notification.kind
    K = Notification.Kind
    if kind == K.MENTION:
        head = _("%(actor)s mentioned you") % {"actor": actor}
    elif kind == K.ASSIGNED:
        head = _("%(actor)s assigned you a task") % {"actor": actor}
    elif kind == K.COMMENT:
        head = _("%(actor)s commented") % {"actor": actor}
    elif kind == K.STATUS_CHANGE:
        head = _("%(actor)s changed a task's status") % {"actor": actor}
    elif kind == K.PRIORITY_CHANGE:
        head = _("%(actor)s changed a task's priority") % {"actor": actor}
    elif kind == K.DUE:
        head = _("Task due soon")
    elif kind == K.PROJECT_UPDATE:
        head = _("%(actor)s posted a project update") % {"actor": actor}
    elif kind == K.MEETING:
        head = _("%(actor)s logged a call") % {"actor": actor}
    elif kind == K.CYCLE:
        head = notification.payload.get("title") or _("Cycle update")
    elif kind == K.ANNOUNCEMENT:
        head = "📣 " + (notification.payload.get("title") or _("Announcement"))
    else:
        head = _("Update in Acta")

    lines = [f"<b>{escape(head)}</b>"]
    task = notification.task
    if task is not None:
        url = _task_url(task)
        slug = escape(task.slug)
        slug_html = f'<a href="{url}">{slug}</a>' if url else slug
        lines.append(f"{slug_html} {escape(task.title)}")
    meeting = notification.meeting
    if meeting is not None:
        url = _meeting_url(meeting)
        title = escape(meeting.title)
        lines.append(f'<a href="{url}">{title}</a>' if url else title)
    preview = _clean_preview(notification.preview, notification.recipient_id)
    skip_preview = (task is not None and notification.preview == task.title) or (
        meeting is not None and notification.preview == meeting.title
    )
    if preview and not skip_preview:
        lines.append(_blockquote(escape(preview)))
    if task is not None and kind == K.ASSIGNED:
        meta = " · ".join(chip for chip in (_priority_chip(task.priority), _due_chip(task.due_date)) if chip)
        if meta:
            lines.append(meta)
    return "\n".join(lines)


def is_in_quiet_hours(start: datetime.time | None, end: datetime.time | None, now_time: datetime.time) -> bool:
    """Return whether ``now_time`` falls inside the quiet window ``[start, end)``.

    Handles the wrap-past-midnight case (``end < start`` — e.g. 18:00 → 08:00)
    and the zero-width edge (``start == end`` is never silent). Callers
    decide whether to evaluate at all — typically gated by
    ``account.quiet_hours_enabled`` and both endpoints being set.

    Args:
        start: Local time the window opens.
        end: Local time the window closes.
        now_time: Local time to test.

    Returns:
        ``True`` when ``now_time`` is inside the window, ``False`` otherwise
        (or when ``start`` / ``end`` is ``None``, or they coincide).
    """
    if start is None or end is None or start == end:
        return False
    if start < end:
        return start <= now_time < end
    # Wrap past midnight: window is (now >= start) OR (now < end).
    return now_time >= start or now_time < end


def _account_in_quiet_hours(account, now=None) -> bool:
    """Convenience wrapper that consults the account's stored window."""
    if not account.quiet_hours_enabled:
        return False
    local_time = timezone.localtime(now).time()
    return is_in_quiet_hours(account.quiet_hours_start, account.quiet_hours_end, local_time)


def notify_via_telegram(notification) -> bool:
    """Deliver a notification to the recipient's Telegram, if linked + enabled.

    Best-effort and silent when the recipient has no linked chat or has
    muted the kind. Announcements are force-delivered: members can't mute
    them and there's no sender opt-out — only unlinking / disabling Telegram
    stops them. Renders the message in the recipient's language.

    Quiet hours: when the recipient's window is open the rendered body is
    queued on :class:`TelegramQueuedNotification` and the function returns
    ``True`` (delivery is deferred, not skipped); the
    ``flush_telegram_quiet_digests`` scheduler drains the queue into a
    single batched DM the first tick after the window closes.

    Returns:
        Whether the message was sent live OR queued for digest. ``False``
        only when the recipient isn't reachable (no account, account
        disabled, or the kind is muted).
    """
    from apps.notifications.models import Notification

    # ``user__is_active`` gates deactivated accounts: an offboarded (fired)
    # user keeps their linked, ``enabled`` TelegramAccount, but must stop
    # receiving DMs the moment they're marked inactive in the admin. Checked
    # at send time so it holds however the deactivation happened.
    account = (
        TelegramAccount.objects.filter(user_id=notification.recipient_id, enabled=True, user__is_active=True)
        .select_related("user")
        .first()
    )
    if account is None:
        return False
    if notification.kind != Notification.Kind.ANNOUNCEMENT and notification.kind in (account.muted_kinds or []):
        return False
    lang = getattr(account.user, "language", "") or settings.LANGUAGE_CODE
    with translation.override(lang):
        text = _format_notification(notification)
    if _account_in_quiet_hours(account):
        TelegramQueuedNotification.objects.create(
            account=account,
            kind=notification.kind,
            task_id=notification.task_id,
            body=text,
        )
        return True
    return client.send_message(account.chat_id, text)
