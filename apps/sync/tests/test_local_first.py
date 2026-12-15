"""Opt-in and page config of the local-first All Tasks (ADR 0042)."""

from django.urls import reverse

import pytest

from apps.accounts.tests.factories import UserFactory
from apps.projects.tests.factories import ProjectFactory
from apps.sync import local_first, tokens
from apps.tasks.tests.factories import TaskFactory
from apps.workspaces.tests.factories import WorkspaceFactory, WorkspaceMemberFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def signing_key(settings):
    """Turn sync on with a fresh key.

    Args:
        settings: pytest-django settings fixture.
    """
    settings.POWERSYNC_JWT_PRIVATE_KEY = tokens.generate_private_key_pem()
    settings.POWERSYNC_URL = "https://sync.example.test"


@pytest.fixture
def member_client(client):
    """A signed-in member of one workspace with one task.

    Args:
        client: Django test client.

    Returns:
        ``(client, workspace)``.
    """
    user = UserFactory()
    workspace = WorkspaceFactory()
    WorkspaceMemberFactory(
        workspace=workspace,
        user=user,
    )
    TaskFactory(
        project=ProjectFactory(
            workspace=workspace,
        ),
    )
    client.force_login(user)
    return client, workspace


def _tasks_url(workspace):
    """All Tasks of a workspace.

    Args:
        workspace: The workspace.

    Returns:
        The URL path.
    """
    return reverse(
        "web_ws:all_tasks",
        kwargs={
            "workspace": workspace.slug,
        },
    )


def test_beta_sets_cookie_and_marks_table(signing_key, member_client):
    """``?beta=1`` opts in: the cookie is set and the table body reads locally."""
    client, workspace = member_client
    response = client.get(_tasks_url(workspace) + "?beta=1&view=table")
    assert response.status_code == 200
    assert response.cookies[local_first.COOKIE_NAME].value == "1"
    body = response.content.decode()
    assert 'data-vtable-source="local"' in body
    assert 'id="local-first-config"' in body
    assert "js/local_first.bundle.js" in body


def test_cookie_keeps_the_choice_and_beta_0_clears_it(signing_key, member_client):
    """The cookie alone keeps the mode; ``?beta=0`` turns it off."""
    client, workspace = member_client
    client.cookies[local_first.COOKIE_NAME] = "1"
    assert 'data-vtable-source="local"' in client.get(_tasks_url(workspace) + "?view=table").content.decode()
    response = client.get(_tasks_url(workspace) + "?beta=0&view=table")
    assert 'data-vtable-source="local"' not in response.content.decode()
    assert response.cookies[local_first.COOKIE_NAME].value == ""


def test_never_on_without_a_signing_key(settings, member_client):
    """With sync unconfigured the opt-in is ignored."""
    settings.POWERSYNC_JWT_PRIVATE_KEY = ""
    client, workspace = member_client
    response = client.get(_tasks_url(workspace) + "?beta=1&view=table")
    assert 'data-vtable-source="local"' not in response.content.decode()
    assert local_first.COOKIE_NAME not in response.cookies


def test_client_config_matches_the_rows_payload(signing_key, member_client, rf):
    """The config carries the server payload's constants and fillable URL templates."""
    _, workspace = member_client
    request = rf.get("/")
    request.user = UserFactory()
    cfg = local_first.client_config(request, workspace)
    assert cfg["workspaceId"] == workspace.id
    assert cfg["userId"] == request.user.id
    assert cfg["payload"]["v"] == 1
    assert "rows" not in cfg["payload"]
    assert cfg["payload"]["cols"][0] == "id"
    task_url = (
        cfg["urls"]["task"]
        .replace(cfg["urls"]["workspace"], workspace.slug)
        .replace(cfg["urls"]["prefix"], "ABC")
        .replace(cfg["payload"]["placeholder"], "7")
    )
    assert task_url == reverse(
        "web_ws:task_detail",
        kwargs={
            "workspace": workspace.slug,
            "slug_prefix": "ABC",
            "number": 7,
        },
    )
    assert cfg["tokenUrl"] == reverse("api_v1:sync-token")
