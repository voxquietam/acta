"""AI insight cards on the Dashboard, My Work, the Inbox and the task page.

Each card must vanish when AI is off, say in one line why it has nothing
when the model fails or finds nothing, keep only answers that name real
rows, and count whatever is countable itself.
"""

import json
from unittest import mock

from django.core.cache import cache

import pytest

from apps.accounts.tests.factories import UserFactory
from apps.ai import insights
from apps.ai.tests.test_ai import ON, answer, unreachable
from apps.comments.models import Comment
from apps.comments.tests.factories import CommentFactory
from apps.milestones.tests.factories import MilestoneFactory
from apps.notifications.models import Notification
from apps.notifications.tests.factories import NotificationFactory
from apps.projects.tests.factories import ProjectFactory
from apps.tasks.models import Task
from apps.tasks.tests.factories import TaskFactory
from apps.workspaces.models import WorkspaceMember
from apps.workspaces.tests.factories import WorkspaceFactory


@pytest.fixture(autouse=True)
def fresh_cache():
    """Start every test with no cached answers and a closed breaker."""
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def ai_on(settings):
    """Configure a model, run jobs inline (classes can't take ``override_settings``)."""
    settings.ACTA_AI_ENABLED = True
    settings.ACTA_AI_MODEL = "test-model"
    settings.ACTA_AI_URL = "http://llm.test/v1"
    settings.ACTA_AI_INLINE = True


@pytest.fixture
def setup(db, client):
    """A workspace, its owner (logged in), a second member and two projects."""
    workspace = WorkspaceFactory()
    owner = workspace.owner
    other = UserFactory(username="olena", first_name="Олена")
    WorkspaceMember.objects.create(user=other, workspace=workspace)
    edbo = ProjectFactory(workspace=workspace, slug_prefix="EDBO")
    hrw = ProjectFactory(workspace=workspace, slug_prefix="HRW")
    client.force_login(owner)
    return workspace, owner, other, edbo, hrw


def get(client, url):
    """Return the decoded body of a GET."""
    return client.get(url).content.decode()


class TestOff:
    def test_cards_absent_and_endpoints_empty(self, client, setup):
        assert "ai/dashboard/" not in get(client, "/")
        assert "ai/my-work/" not in get(client, "/my-work/")
        assert "ai/inbox/" not in get(client, "/inbox/")
        assert get(client, "/ai/dashboard/themes/") == ""
        assert get(client, "/ai/inbox/urgent/") == ""

    @ON
    def test_shells_render_when_on(self, client, setup):
        assert "/ai/dashboard/themes/?days=" in get(client, "/")
        assert "/ai/my-work/before-start/" in get(client, "/my-work/")
        assert "/ai/inbox/urgent/" in get(client, "/inbox/")

    @ON
    def test_a_dead_model_leaves_a_note_and_hides_new_cards(self, client, setup):
        _, owner, _, edbo, _ = setup
        TaskFactory(project=edbo, assignee=owner, description="Do the thing")
        with unreachable():
            body = get(client, "/ai/my-work/before-start/")
        assert "Before you start" in body and "not reachable" in body
        assert "Try again" not in body
        assert "/ai/inbox/urgent/" not in get(client, "/inbox/")


@pytest.mark.usefixtures("ai_on")
class TestNotes:
    def test_a_slow_model_offers_a_retry_that_works(self, client, setup):
        _, owner, _, edbo, _ = setup
        task = TaskFactory(project=edbo, assignee=owner, status=Task.STATUS_TODO, description="Do the thing")
        with mock.patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")):
            body = get(client, "/ai/my-work/before-start/")
        assert "took too long" in body and "Try again" in body and "retry=1" in body
        retry = body.split('hx-get="', 1)[1].split('"', 1)[0].replace("&amp;", "&")
        reply = {"tasks": [{"key": task.slug, "gaps": ["Who signs it off?"]}]}
        with answer(json.dumps(reply)):
            assert "Who signs it off?" in get(client, retry)

    def test_a_poll_that_waited_too_long_says_so(self, client, setup):
        body = get(client, "/ai/inbox/urgent/?n=999")
        assert "took too long" in body and "Urgent by the wording" not in body

    def test_an_answer_with_nothing_in_it_says_so(self, client, setup):
        _, owner, _, edbo, _ = setup
        NotificationFactory(recipient=owner, workspace=edbo.workspace)
        with answer(json.dumps({"urgent": []})):
            body = get(client, "/ai/inbox/urgent/?run=1")
        assert "Nothing urgent" in body

    def test_a_poll_after_the_host_went_down_says_so(self, client, setup):
        from apps.ai import client as ai_client

        ai_client.trip()
        body = get(client, "/ai/dashboard/links/?k=ai%3Av1%3Alinks%3Aabc&n=3")
        assert "not reachable" in body


@pytest.mark.usefixtures("ai_on")
class TestOnDemand:
    def _themes(self, edbo, hrw):
        """Ten tasks and a model answer that groups six of them."""
        tasks = [TaskFactory(project=edbo if i % 2 else hrw) for i in range(10)]
        return tasks, {"themes": [{"name": "Imports", "keys": [t.slug for t in tasks[:6]]}]}

    def test_opening_the_page_does_not_ask_the_model(self, client, setup):
        _, _, _, edbo, hrw = setup
        self._themes(edbo, hrw)
        with mock.patch("urllib.request.urlopen") as call:
            body = get(client, "/ai/dashboard/themes/?days=14d")
        call.assert_not_called()
        assert "Analyse" in body and "run=1" in body

    def test_a_click_asks_and_the_answer_is_kept_with_its_age(self, client, setup):
        _, _, _, edbo, hrw = setup
        tasks, reply = self._themes(edbo, hrw)
        with answer(json.dumps(reply)):
            first = get(client, "/ai/dashboard/themes/?days=14d&run=1")
        assert "Imports" in first and "Updated" in first and "fresh=1" in first
        with mock.patch("urllib.request.urlopen") as call:
            again = get(client, "/ai/dashboard/themes/?days=14d")
        call.assert_not_called()
        assert "Imports" in again and "Analyse" not in again
        tasks[0].title = "Renamed so the prompt changes"
        tasks[0].save()
        with mock.patch("urllib.request.urlopen") as call:
            stale = get(client, "/ai/dashboard/themes/?days=14d")
        call.assert_not_called()
        assert "Imports" in stale and "changed since" in stale

    def test_refresh_asks_again(self, client, setup):
        _, _, _, edbo, hrw = setup
        _, reply = self._themes(edbo, hrw)
        with answer(json.dumps(reply)):
            get(client, "/ai/dashboard/themes/?days=14d&run=1")
        reply["themes"][0]["name"] = "Imports again"
        with answer(json.dumps(reply)) as call:
            body = get(client, "/ai/dashboard/themes/?days=14d&run=1&fresh=1")
        call.assert_called_once()
        assert "Imports again" in body

    def test_pages_render_one_tabbed_panel(self, client, setup):
        body = get(client, "/")
        assert "acta:ai-tab:dashboard" in body and body.count('hx-trigger="intersect once"') == 3
        assert "acta:ai-tab:inbox" in get(client, "/inbox/")


@pytest.mark.usefixtures("ai_on")
class TestDashboard:
    def test_themes_are_counted_here(self, client, setup):
        _, _, _, edbo, hrw = setup
        tasks = [TaskFactory(project=edbo if i % 2 else hrw) for i in range(10)]
        keys = [t.slug for t in tasks]
        reply = {
            "themes": [
                {"name": "Imports", "keys": keys[:6] + ["NOPE-1"], "note": "Mostly imports."},
                {"name": "Again", "keys": keys[:2]},
                {"name": "Staff", "keys": keys[6:8]},
            ],
        }
        with answer(json.dumps(reply)):
            body = get(client, "/ai/dashboard/themes/?days=14d&run=1")
        assert "Imports" in body and "6 · 60%" in body
        assert "Staff" in body and "2 · 20%" in body
        assert "Again" not in body

    def test_quiet_period_asks_nothing(self, client, setup):
        _, _, _, edbo, _ = setup
        TaskFactory(project=edbo)
        with mock.patch("urllib.request.urlopen") as call:
            assert "Too little work" in get(client, "/ai/dashboard/themes/")
        call.assert_not_called()

    def test_links_keep_only_real_pairs(self, client, setup):
        _, _, _, edbo, hrw = setup
        a = TaskFactory(project=edbo, title="Import staff from EDBO")
        b = TaskFactory(project=hrw, title="Staff import rules")
        c = TaskFactory(project=hrw, title="Staff list export")
        pairs = [
            (a.pk, b.pk, 0.8),
            (a.pk, c.pk, 0.7),
        ]
        reply = {
            "pairs": [
                {"n": 1, "kind": "same", "why": "Both import staff."},
                {"n": 2, "kind": "none"},
                {"n": 9, "kind": "same"},
            ],
        }
        with mock.patch("apps.tasks.similarity.close_pairs", return_value=pairs), answer(json.dumps(reply)):
            body = get(client, "/ai/dashboard/links/?run=1")
        assert a.slug in body and b.slug in body and "Both import staff." in body
        assert c.slug not in body

    def test_drift_verdicts(self, client, setup):
        workspace, _, _, edbo, _ = setup
        milestone = MilestoneFactory(workspace=workspace, description="Ship the staff import")
        for _ in range(3):
            TaskFactory(project=edbo, milestone=milestone)
        reply = {"milestones": [{"id": milestone.pk, "verdict": "drifting", "note": "Work is about exports."}]}
        with answer(json.dumps(reply)):
            body = get(client, "/ai/dashboard/drift/?run=1")
        assert milestone.name in body and "Work is about exports." in body


@pytest.mark.usefixtures("ai_on")
class TestMyWork:
    def test_gaps_and_splits(self, client, setup):
        _, owner, _, edbo, _ = setup
        vague = TaskFactory(project=edbo, assignee=owner, status=Task.STATUS_TODO, description="Fix import")
        big = TaskFactory(project=edbo, assignee=owner, status=Task.STATUS_READY, description="Everything")
        parent = TaskFactory(project=edbo, assignee=owner, status=Task.STATUS_TODO)
        TaskFactory(project=edbo, parent=parent)
        reply = {
            "tasks": [
                {"key": vague.slug, "gaps": ["Which import?"], "split": []},
                {"key": big.slug, "gaps": [], "split": ["Part one", "Part two"], "split_why": "Two things."},
                {"key": parent.slug, "gaps": [], "split": ["A", "B"]},
                {"key": "NOPE-1", "gaps": ["x"]},
            ],
        }
        with answer(json.dumps(reply)):
            body = get(client, "/ai/my-work/before-start/")
        assert "Which import?" in body
        assert "Part one" in body and "Two things." in body
        assert parent.slug not in body

    def test_split_creates_subtasks(self, client, setup):
        _, owner, _, edbo, _ = setup
        big = TaskFactory(project=edbo, assignee=owner, status=Task.STATUS_READY)
        response = client.post(f"/projects/EDBO/{big.number}/ai/split/", {"title": ["Part one", "Part two", " "]})
        assert response.status_code == 200
        kids = list(big.subtasks.order_by("number"))
        assert [k.title for k in kids] == [
            "Part one",
            "Part two",
        ]
        assert all(k.assignee == owner and k.project == edbo for k in kids)
        assert kids[0].slug in response.content.decode()

    def test_split_refuses_a_subtask(self, client, setup):
        _, owner, _, edbo, _ = setup
        parent = TaskFactory(project=edbo)
        child = TaskFactory(project=edbo, parent=parent)
        response = client.post(f"/projects/EDBO/{child.number}/ai/split/", {"title": ["x"]})
        assert response.status_code == 400

    def test_prep_without_similar_tasks(self, client, setup):
        _, owner, _, edbo, _ = setup
        task = TaskFactory(project=edbo, assignee=owner)
        body = get(client, f"/projects/EDBO/{task.number}/ai/prep/")
        assert "No similar finished tasks" in body

    def test_prep_brief(self, client, setup):
        _, owner, _, edbo, _ = setup
        task = TaskFactory(project=edbo, assignee=owner)
        done = TaskFactory(project=edbo, status=Task.STATUS_DONE, title="Old import")
        CommentFactory(task=done, author=owner, body="Watch the encoding")
        with mock.patch("apps.tasks.similarity.stored_neighbours_of_task", return_value=[(done.pk, 0.9)]):
            with answer(f"- {done.slug}: watch the encoding\n- Reuse the parser"):
                body = get(client, f"/projects/EDBO/{task.number}/ai/prep/")
        assert "watch the encoding" in body and "Reuse the parser" in body


@pytest.mark.usefixtures("ai_on")
class TestInbox:
    def test_urgent_keeps_real_ids(self, client, setup):
        workspace, owner, other, edbo, _ = setup
        hot = NotificationFactory(recipient=owner, workspace=workspace, actor=other, preview="Prod is down, help")
        NotificationFactory(recipient=owner, workspace=workspace, actor=other, preview="When you have time")
        reply = {"urgent": [{"id": hot.pk, "why": "prod is down"}, {"id": 999999, "why": "x"}]}
        with answer(json.dumps(reply)):
            body = get(client, "/ai/inbox/urgent/?run=1")
        assert "prod is down" in body and f"/inbox/{hot.pk}/open/" in body

    def test_questions_skip_mentions_and_own(self, client, setup):
        workspace, owner, other, edbo, _ = setup
        task = TaskFactory(project=edbo)
        asked = CommentFactory(task=task, author=other, body="Who handles the EDBO token?")
        CommentFactory(task=task, author=owner, body="My own question?")
        tagged = CommentFactory(task=task, author=other, body="Can you look?")
        NotificationFactory(
            recipient=owner,
            workspace=workspace,
            kind=Notification.Kind.MENTION,
            comment=tagged,
        )
        candidates = insights.question_candidates(
            Comment.objects.all(),
            user=owner,
        )
        assert [c.pk for c in candidates] == [
            asked.pk,
        ]
        reply = {"questions": [{"id": asked.pk, "why": "you own EDBO tokens"}]}
        with answer(json.dumps(reply)):
            body = get(client, "/ai/inbox/questions/?run=1")
        assert "you own EDBO tokens" in body

    def test_decisions(self, client, setup):
        _, owner, other, edbo, _ = setup
        task = TaskFactory(project=edbo, assignee=owner, description="Import by CSV")
        for text in ("CSV or API?", "Let's use the API", "Agreed, API"):
            CommentFactory(task=task, author=other, body=text)
        reply = {"tasks": [{"key": task.slug, "decisions": ["Import goes through the API, not CSV"]}]}
        with answer(json.dumps(reply)):
            body = get(client, "/ai/inbox/decisions/?run=1")
        assert "Import goes through the API, not CSV" in body
