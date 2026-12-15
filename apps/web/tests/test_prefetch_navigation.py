"""Server side of prefetch-on-intent navigation (speed-up stream S5).

The client (``static/js/acta.js``, rules in ``static_src/js/lib/prefetch.js``)
loads a sidebar page or a task modal before the click and swaps the
stored response in place of htmx's own request. These tests pin what
that relies on:

* A page prefetch (``HX-Boosted`` + ``HX-Preloaded``) gets the full
  page, so ``select: #app-content`` finds the element to swap.
* A modal prefetch gets the same modal fragment the click would get.
* A modal prefetch does not switch the active workspace.
* All Tasks opts out of hover prefetch with ``data-preload="off"``.

See docs/decisions/0024-client-history-navigation.md, "Prefetch on intent".
"""

import re

from django.urls import reverse

import pytest

from apps.projects.tests.factories import ProjectFactory
from apps.tasks.tests.factories import TaskFactory
from apps.workspaces.tests.factories import WorkspaceFactory

PAGE_HEADERS = {
    "HTTP_HX_REQUEST": "true",
    "HTTP_HX_BOOSTED": "true",
    "HTTP_HX_PRELOADED": "true",
}
MODAL_HEADERS = {
    "HTTP_HX_REQUEST": "true",
    "HTTP_HX_TARGET": "modal-root",
    "HTTP_HX_PRELOADED": "true",
}


@pytest.fixture
def member(db):
    """Workspace owner with one project and one task.

    Returns:
        Tuple of ``(user, workspace, project, task)``.
    """
    ws = WorkspaceFactory()
    project = ProjectFactory(
        workspace=ws,
    )
    task = TaskFactory(
        project=project,
        reporter=ws.owner,
    )
    return ws.owner, ws, project, task


def _sidebar_links(html):
    """Return the opening tags of the sidebar's rail links.

    Args:
        html: Rendered page.

    Returns:
        A list of ``<a ...>`` opening tags carrying ``acta-rail-link``.
    """
    return [tag for tag in re.findall(r"<a\s[^>]*>", html) if "acta-rail-link" in tag]


@pytest.mark.django_db
class TestPagePrefetch:
    """Boosted prefetch requests get a page the client can swap."""

    def test_boosted_prefetch_returns_full_page(self, client, member):
        """The response carries ``#app-content`` and the shell around it."""
        user, _ws, _project, _task = member
        client.force_login(user)
        resp = client.get(reverse("web:inbox"), **PAGE_HEADERS)
        assert resp.status_code == 200
        body = resp.content.decode()
        assert 'id="app-content"' in body
        assert "<title>" in body

    def test_all_tasks_link_opts_out(self, client, member):
        """Only the All Tasks rail link carries ``data-preload="off"``."""
        user, ws, _project, _task = member
        client.force_login(user)
        body = client.get(reverse("web:inbox")).content.decode()
        all_tasks = f"/{ws.slug}/tasks/"
        links = _sidebar_links(body)
        opted_out = [tag for tag in links if 'data-preload="off"' in tag]
        assert len(opted_out) == 1
        assert f'href="{all_tasks}"' in opted_out[0]
        assert len(links) > 1


@pytest.mark.django_db
class TestModalPrefetch:
    """Modal prefetch requests get the modal fragment, side-effect free."""

    def _url(self, ws, project, task):
        """Return the canonical task URL with ``?modal=1``.

        Args:
            ws: The task's workspace.
            project: The task's project.
            task: The task.

        Returns:
            The modal URL of the task.
        """
        path = reverse(
            "web:task_detail",
            kwargs={
                "slug_prefix": project.slug_prefix,
                "number": task.number,
            },
        )
        return f"{path}?modal=1"

    def test_modal_prefetch_renders_modal_template(self, client, member):
        """``?modal=1`` with prefetch headers renders the modal shell."""
        user, ws, project, task = member
        client.force_login(user)
        resp = client.get(self._url(ws, project, task), **MODAL_HEADERS)
        assert resp.status_code == 200
        names = [t.name for t in resp.templates if t.name]
        assert "web/projects/task_detail_modal.html" in names

    def test_modal_prefetch_keeps_active_workspace(self, client, member):
        """Prefetching a modal of another workspace leaves the active one alone."""
        user, ws, project, task = member
        other = WorkspaceFactory(
            owner=user,
        )
        user.active_workspace = other
        user.save(
            update_fields=[
                "active_workspace",
            ],
        )
        client.force_login(user)
        resp = client.get(self._url(ws, project, task), **MODAL_HEADERS)
        assert resp.status_code == 200
        user.refresh_from_db()
        assert user.active_workspace_id == other.pk
