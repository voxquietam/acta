"""Layout fixes for Markdown written by the AI.

The model is asked for one bullet per labelled point (``- **Done:** ...``)
but sometimes writes every label into a single paragraph, which renders as
one run-on block. :func:`split_labelled_bullets` puts each label on its own
bullet again; it runs when an AI update is written and when an older one is
shown, so updates stored before the fix read the same way.
"""

from __future__ import annotations

import re

#: A bold label at the start of a point: ``**Done:**`` or ``**Done**:``.
LABEL = re.compile(r"\*\*[^*\n]{1,40}?(?::\*\*|\*\*:)")

#: A Markdown list item marker at the start of a line.
LIST_MARKER = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")


def split_labelled_bullets(text: str) -> str:
    """Turn a line that holds several bold-labelled points into one bullet per point.

    A line is split only when it carries two or more labels, so a single
    labelled sentence and every manual layout stay as they were. Text
    before the first label stays as its own line, followed by a blank line
    so Markdown starts a list after it.

    Args:
        text: Markdown, usually the model's answer.

    Returns:
        The Markdown with each labelled point on its own ``- `` line.
    """
    out: list[str] = []
    for line in text.splitlines():
        body = LIST_MARKER.sub("", line, count=1)
        starts = [match.start() for match in LABEL.finditer(body)]
        if len(starts) < 2:
            out.append(line)
            continue
        lead = body[: starts[0]].strip()
        if lead:
            out.append(lead)
            out.append("")
        elif out and out[-1].strip() and not LIST_MARKER.match(out[-1]):
            out.append("")
        bounds = starts + [len(body)]
        for begin, end in zip(bounds, bounds[1:]):
            out.append(f"- {body[begin:end].strip()}")
    return "\n".join(out)
