"""Phone layout: which list views a phone gets, and the shell it renders in."""

from django.urls import reverse

import pytest

from apps.projects.tests.factories import ProjectFactory
from apps.workspaces.tests.factories import WorkspaceFactory


@pytest.fixture
def member_user(db):
    """Create a workspace owner with one project.

    Returns:
        A tuple ``(user, workspace, project)``.
    """
    ws = WorkspaceFactory()
    project = ProjectFactory(workspace=ws)
    return ws.owner, ws, project


@pytest.mark.django_db
class TestPhoneViewModes:
    """A phone never lands on a view that needs a wide screen."""

    @pytest.mark.parametrize(
        "wide_view",
        [
            "kanban",
            "table",
            "plan",
            "timeline",
            "graph",
        ],
    )
    def test_project_wide_view_falls_back_to_list(self, client, member_user, wide_view):
        """An explicit wide ``?view=`` on a phone renders the list."""
        user, _, project = member_user
        client.force_login(user)
        client.cookies["acta_phone"] = "1"
        resp = client.get(
            reverse("web:project_detail", kwargs={"slug_prefix": project.slug_prefix}),
            data={
                "view": wide_view,
            },
        )
        assert resp.context["view_mode"] == "list"

    def test_project_default_is_list_on_phone(self, client, member_user):
        """With no choice made, a phone opens a project as a list, not a board."""
        user, _, project = member_user
        client.force_login(user)
        client.cookies["acta_phone"] = "1"
        resp = client.get(reverse("web:project_detail", kwargs={"slug_prefix": project.slug_prefix}))
        assert resp.context["view_mode"] == "list"

    def test_phone_keeps_views_that_fit(self, client, member_user):
        """Overview and backlog stay available on a phone."""
        user, _, project = member_user
        client.force_login(user)
        client.cookies["acta_phone"] = "1"
        url = reverse("web:project_detail", kwargs={"slug_prefix": project.slug_prefix})
        for view in ["overview", "backlog"]:
            resp = client.get(
                url,
                data={
                    "view": view,
                },
            )
            assert resp.context["view_mode"] == view

    def test_desktop_cookie_view_ignored_on_phone(self, client, member_user):
        """A remembered ``table`` choice gives way to the list on a phone."""
        user, _, _ = member_user
        client.force_login(user)
        client.cookies["acta_phone"] = "1"
        client.cookies["acta_view_mode"] = "table"
        resp = client.get(reverse("web:all_tasks"))
        assert resp.context["view_mode"] == "list"

    def test_desktop_unchanged(self, client, member_user):
        """Without the phone cookie a wide view is served as before."""
        user, _, project = member_user
        client.force_login(user)
        client.cookies["acta_phone"] = "0"
        resp = client.get(
            reverse("web:project_detail", kwargs={"slug_prefix": project.slug_prefix}),
            data={
                "view": "table",
            },
        )
        assert resp.context["view_mode"] == "table"


@pytest.mark.django_db
def test_shell_renders_phone_tab_bar(client, member_user):
    """Every app page carries the phone tab bar and the safe-area viewport."""
    user, _, _ = member_user
    client.force_login(user)
    body = client.get(reverse("web:my_work")).content.decode()
    assert 'class="acta-tabbar md:hidden"' in body
    assert "viewport-fit=cover" in body
    assert "acta-shell" in body
