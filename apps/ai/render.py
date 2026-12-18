"""Turn a model's answer into a little safe HTML (ADR 0047).

The model is asked for a small Markdown subset — short lines, ``- `` lists,
``**bold**`` labels and ``code`` in backticks — because a wall of plain
text is hard to read. What comes back is still untrusted: anything beyond
that subset (links, images, headings, raw HTML) is stripped to its text,
and task keys are turned into links only when the caller confirms the task
exists and the reader may open it.
"""

from __future__ import annotations

import re
from typing import Callable

from django.utils.html import escape
from django.utils.safestring import SafeString, mark_safe

import bleach
import markdown

#: Tags a block answer may keep.
BLOCK_TAGS = [
    "br",
    "code",
    "em",
    "li",
    "ol",
    "p",
    "strong",
    "ul",
]

#: Tags an inline answer (one line inside a card) may keep.
INLINE_TAGS = [
    "code",
    "em",
    "strong",
]

#: A task key as people write it: PREFIX-NUMBER.
TASK_KEY = re.compile(r"(?<![\w/-])([A-Z][A-Z0-9]{0,11}-\d{1,6})(?![\w-])")

_TAG_OR_TEXT = re.compile(r"(<[^>]+>)")

#: A code span holding nothing but a task key: models put keys in backticks.
_CODE_KEY = re.compile(r"<code>([A-Z][A-Z0-9]{0,11}-\d{1,6})</code>")

_BULLET = re.compile(r"^\s*(?:[-*•–]|\d+[.)])\s+")


def _normalise(text: str) -> str:
    """Make a model's loose line layout parse as the Markdown it meant.

    Models write "Decided: …" on one line and "- Open: …" on the next, or
    use "•" for bullets. Markdown would glue such lines into one paragraph,
    so: "•", "*" and "–" bullets become "- "; when bullets and plain lines
    are mixed with no blank line anywhere, every line is a bullet; and a
    list that follows a paragraph line gets the blank line it needs.

    Args:
        text: The stripped answer.

    Returns:
        Markdown source.
    """
    lines = [re.sub(r"^\s*[•*–]\s+", "- ", line) for line in text.splitlines()]
    bullets = [bool(_BULLET.match(line)) for line in lines]
    if any(bullets) and not all(bullets) and all(line.strip() for line in lines):
        return "\n".join(line if bullet else f"- {line.strip()}" for line, bullet in zip(lines, bullets))
    out = []
    for index, line in enumerate(lines):
        if index and bullets[index] and not bullets[index - 1] and lines[index - 1].strip():
            out.append("")
        out.append(line)
    return "\n".join(out)


def keys_in(text: str) -> set[str]:
    """Return the task keys mentioned in ``text``.

    Args:
        text: A model answer.

    Returns:
        Keys such as ``{"EDBO-12"}``.
    """
    return set(TASK_KEY.findall(text or ""))


def render(text: str, *, link: Callable[[str], str | None] | None = None, inline: bool = False) -> SafeString:
    """Render a model answer as sanitised HTML.

    Args:
        text: The answer, Markdown-ish.
        link: Maps a task key to its URL, or ``None`` when the key must
            stay plain text (unknown task, no access).
        inline: Keep only bold, italic and code, without paragraphs, for
            one line inside a card.

    Returns:
        HTML safe to put in a template as is.
    """
    if not (text or "").strip():
        return mark_safe("")
    html = markdown.markdown(
        _normalise(text.strip()),
        extensions=[
            "sane_lists",
            "nl2br",
        ],
        output_format="html",
    )
    html = bleach.clean(
        html,
        tags=INLINE_TAGS if inline else BLOCK_TAGS,
        attributes={},
        protocols=[],
        strip=True,
    ).strip()
    if inline:
        html = html.replace("\n", " ")
    if link is not None:
        html = _link_keys(html, link)
    return mark_safe(html)


def _link_keys(html: str, link: Callable[[str], str | None]) -> str:
    """Wrap task keys in links, outside ``<code>`` and only where ``link`` agrees.

    Args:
        html: Sanitised HTML with no anchors in it.
        link: Maps a key to a URL or ``None``.

    Returns:
        The HTML with known keys linked.
    """
    html = _CODE_KEY.sub(lambda match: _anchor(match.group(1), link, code=True), html)
    out = []
    in_code = False
    for part in _TAG_OR_TEXT.split(html):
        if part.startswith("<"):
            name = part.strip("</>").split()[0].lower() if part.strip("</>") else ""
            if name == "code":
                in_code = not part.startswith("</")
            out.append(part)
            continue
        if in_code or not part:
            out.append(part)
            continue
        out.append(TASK_KEY.sub(lambda match: _anchor(match.group(1), link), part))
    return "".join(out)


def _anchor(key: str, link: Callable[[str], str | None], *, code: bool = False) -> str:
    """Return a link for ``key``, or the key itself when it has no URL.

    Args:
        key: A task key.
        link: Maps a key to a URL or ``None``.
        code: The key came as a code span; an unknown one stays one.

    Returns:
        HTML for the key.
    """
    url = link(key)
    if not url:
        return f"<code>{key}</code>" if code else key
    return f'<a class="acta-task-mention" href="{escape(url)}">{key}</a>'
