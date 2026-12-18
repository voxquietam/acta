"""Template helpers for agent questions in the inbox."""

from django import template

from apps.agents.models import AgentDecision

register = template.Library()


@register.simple_tag
def decision_for(notification):
    """Return the agent question a ``decision`` notification points at.

    The inbox preview renders one notification at a time, so this is one
    query per opened row, not per list row.

    Args:
        notification: A :class:`Notification` of kind ``decision``.

    Returns:
        The :class:`AgentDecision`, or ``None`` when it is gone.
    """
    decision_id = (notification.payload or {}).get("decision_id")
    if not decision_id:
        return None
    return (
        AgentDecision.objects.select_related("task__project__workspace", "asked_by", "answered_by", "session")
        .filter(pk=decision_id)
        .first()
    )
