"""Turn plain task keys in an update's Markdown into task mentions.

People and models write "HRW-138" as text. Acta's Markdown has a mention
form, ``[HRW-138](task:<id>)``, that renders as a link chip on every page
and in email. Rewriting keys into it when an update is stored keeps the
link working after a later rename of the text and costs one query.
"""

from __future__ import annotations

import re

from apps.ai.render import TASK_KEY

#: Spans left alone: inline code and links that already exist.
_SKIP = re.compile(r"(`[^`\n]*`|\[[^\]\n]*\]\([^)\n]*\))")


def link_task_keys(text: str, workspace) -> str:
    """Rewrite the task keys of ``workspace`` found in ``text`` as mentions.

    Keys of tasks that do not exist, or belong to another workspace, stay
    plain text. Inline code and existing links are not touched.

    Args:
        text: Markdown.
        workspace: The workspace whose tasks the keys name.

    Returns:
        The Markdown with known keys as ``[KEY](task:<id>)``.
    """
    from apps.tasks.models import Task

    keys = set(TASK_KEY.findall(text or ""))
    if not keys:
        return text
    pairs = [key.rsplit("-", 1) for key in keys]
    ids = {
        f"{prefix}-{number}": pk
        for pk, prefix, number in Task.objects.filter(
            project__workspace=workspace,
            project__slug_prefix__in={prefix for prefix, _n in pairs},
            number__in={int(number) for _p, number in pairs},
        ).values_list("id", "project__slug_prefix", "number")
    }

    def mention(match: re.Match) -> str:
        """Return the mention for a known key, the key itself otherwise."""
        key = match.group(1)
        return f"[{key}](task:{ids[key]})" if key in ids else key

    parts = _SKIP.split(text)
    return "".join(part if index % 2 else TASK_KEY.sub(mention, part) for index, part in enumerate(parts))
