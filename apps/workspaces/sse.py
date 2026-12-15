"""SSE channel authorization.

Per docs/decisions/0015-real-time.md, only workspace members may
subscribe to the workspace SSE stream. ``django_eventstream`` invokes
:meth:`WorkspaceChannelManager.can_read_channel` both on initial
connect and on every event filter pass, so a revoked membership
terminates the stream on the next poll.
"""

from __future__ import annotations

from django.db import connections

from asgiref.sync import sync_to_async
from django_eventstream.channelmanager import DefaultChannelManager
from django_eventstream.views import events as eventstream_events

from .models import WorkspaceMember


class WorkspaceChannelManager(DefaultChannelManager):
    """Restrict SSE channel reads to authenticated workspace members.

    Channels are named ``workspace-<id>``. ``can_read_channel`` parses
    the id, checks ``WorkspaceMember`` for the requesting user, and
    returns False (which ``django_eventstream`` turns into a 403) when
    membership is missing — be it a non-member trying to subscribe,
    an anonymous request, or a previously-valid session whose
    membership was revoked mid-stream.
    """

    def can_read_channel(self, user, channel: str) -> bool:
        """Return True iff ``user`` may read the channel.

        Two channel families are authorized:

        * ``workspace-<id>`` — readable by any member of that workspace.
        * ``user-<id>`` — the private per-user notification stream,
          readable only by the user whose id matches.
        """
        if user is None or not getattr(user, "is_authenticated", False):
            return False
        if channel.startswith("user-"):
            try:
                target_user_id = int(channel.split("-", 1)[1])
            except (ValueError, IndexError):
                return False
            return target_user_id == user.id
        if not channel.startswith("workspace-"):
            return False
        try:
            workspace_id = int(channel.split("-", 1)[1])
        except (ValueError, IndexError):
            return False
        return WorkspaceMember.objects.filter(
            user=user,
            workspace_id=workspace_id,
        ).exists()


def release_db_connections() -> None:
    """Close this thread's open database connections, outside transactions.

    A connection inside an atomic block is left alone: closing it would
    abort the transaction, and the only caller that streams inside one is
    a test wrapped in a transaction of its own.
    """
    for conn in connections.all(initialized_only=True):
        if not conn.in_atomic_block:
            conn.close()


async def _release_db_between_chunks(content):
    """Pass an SSE body through, closing the stream's DB connection before each chunk.

    ``django_eventstream`` reads storage and authorizes channels with
    ``sync_to_async`` on the request's own thread (ASGI gives every
    request a thread-sensitive context of its own). Django closes that
    thread's connection only on ``request_finished``, which a stream never
    reaches while the tab is open, so every tab pinned a Postgres
    connection. By the time a chunk comes out, the reads behind it are
    done; closing then runs on the same thread, so it closes the very
    connection the view and those reads opened, and the stream goes back
    to waiting without one. The next read, if any, reconnects.

    Args:
        content: The stream's async iterator of body chunks.

    Yields:
        The same chunks, unchanged.
    """
    release = sync_to_async(release_db_connections)
    async for chunk in content:
        await release()
        yield chunk


def events(request, **kwargs):
    """Serve an SSE stream without holding a database connection open.

    Wraps ``django_eventstream``'s view. Refusals and errors come back as
    they are; a live stream gets its body wrapped by
    :func:`_release_db_between_chunks`. See ADR 0015, amendment
    2026-12-15.

    Args:
        request: The incoming request.
        **kwargs: Route kwargs, e.g. ``format-channels``.

    Returns:
        The eventstream response.
    """
    response = eventstream_events(request, **kwargs)
    if getattr(response, "is_async", False):
        response.streaming_content = _release_db_between_chunks(response.streaming_content)
    return response
