"""Server-side AI extras: the switch, the runner, and every fragment.

The headline property is the owner's hard requirement: when the model is
off, killed, unreachable or throttling, nothing breaks and nothing shows —
pages render exactly as they did before AI existed. Most tests here pin
that down; the rest check that a working model's answers are cleaned,
cached, validated against real data, and rendered escaped.
"""

import json
from unittest import mock
import urllib.error

from django.core.cache import cache
from django.test import override_settings

import pytest

from apps.ai import client, features, runner, switch
from apps.comments.tests.factories import CommentFactory
from apps.labels.tests.factories import LabelFactory
from apps.milestones.tests.factories import MilestoneFactory
from apps.projects.tests.factories import ProjectFactory
from apps.tasks.models import Task
from apps.tasks.tests.factories import TaskFactory
from apps.workspaces.tests.factories import WorkspaceFactory

ON = override_settings(
    ACTA_AI_ENABLED=True,
    ACTA_AI_MODEL="test-model",
    ACTA_AI_URL="http://llm.test/v1",
    ACTA_AI_INLINE=True,
)

LONG = "Background and the constraints we agreed on. " * 10


@pytest.fixture(autouse=True)
def fresh_cache():
    """Start every test with no cached answers and a closed breaker."""
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def setup(db):
    """A workspace, its owner and a project."""
    workspace = WorkspaceFactory()
    project = ProjectFactory(workspace=workspace, slug_prefix="AIX")
    return workspace, project, workspace.owner


def answer(text):
    """Patch the HTTP call so the model answers ``text``."""
    body = json.dumps(
        {
            "choices": [
                {
                    "message": {
                        "content": text,
                    },
                    "finish_reason": "stop",
                },
            ],
        },
    ).encode("utf-8")
    response = mock.MagicMock()
    response.read.return_value = body
    response.__enter__.return_value = response
    return mock.patch("urllib.request.urlopen", return_value=response)


def unreachable():
    """Patch the HTTP call so the host cannot be reached."""
    return mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("refused"))


class TestClient:
    def test_reasoning_is_stripped(self):
        assert client.clean("<think>long reasoning</think>\n\nShort answer.") == "Short answer."

    def test_unfinished_reasoning_is_a_failure(self):
        with pytest.raises(client.AIUnavailable):
            client.clean("<think>still going and out of tokens")

    def test_json_is_found_inside_a_code_fence(self):
        assert client.parse_json('Here you go:\n```json\n{"a": 1}\n```') == {"a": 1}

    def test_off_without_a_model(self):
        with pytest.raises(client.AIUnavailable):
            client.complete([{"role": "user", "content": "hi"}])

    @ON
    def test_a_dead_host_trips_the_breaker(self):
        with unreachable():
            with pytest.raises(client.AIUnavailable):
                client.complete([{"role": "user", "content": "hi"}])
        assert client.tripped()
        with mock.patch("urllib.request.urlopen") as call:
            with pytest.raises(client.AIUnavailable):
                client.complete([{"role": "user", "content": "hi"}])
        call.assert_not_called()

    @ON
    def test_throttling_is_retried_then_trips_it_briefly(self):
        error = urllib.error.HTTPError("http://llm.test", 429, "Too Many", {}, None)
        with (
            mock.patch("urllib.request.urlopen", side_effect=error) as call,
            mock.patch.object(
                client,
                "trip",
            ) as trip,
        ):
            with pytest.raises(client.AIUnavailable) as failure:
                client.complete([{"role": "user", "content": "hi"}])
        assert call.call_count == client.BUSY_RETRIES + 1
        assert failure.value.reason == client.REASON_BUSY
        trip.assert_called_once_with(client.BUSY_SECONDS, client.BREAKER_BUSY)

    @ON
    def test_a_throttled_call_that_succeeds_on_retry_counts(self):
        error = urllib.error.HTTPError("http://llm.test", 429, "Too Many", {}, None)
        with answer("Fine.") as ok:
            response = ok.return_value
            ok.side_effect = [error, response]
            assert client.complete([{"role": "user", "content": "hi"}]) == "Fine."
        assert not client.tripped()

    @ON
    def test_a_busy_breaker_keeps_the_extras_on(self, db):
        workspace = WorkspaceFactory()
        client.trip(client.BUSY_SECONDS, client.BREAKER_BUSY)
        assert switch.enabled_for(workspace)
        assert switch.status(workspace) == switch.STATUS_ON

    @ON
    def test_one_slow_answer_does_not_trip_the_breaker(self):
        slow = urllib.error.URLError(TimeoutError("timed out"))
        with mock.patch("urllib.request.urlopen", side_effect=slow):
            with pytest.raises(client.AIUnavailable) as failure:
                client.complete([{"role": "user", "content": "hi"}])
        assert failure.value.reason == client.REASON_TIMEOUT
        assert not client.tripped()

    @ON
    def test_several_slow_answers_in_a_row_do(self):
        with mock.patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")):
            for _ in range(client.TIMEOUTS_TO_TRIP):
                with pytest.raises(client.AIUnavailable):
                    client.complete([{"role": "user", "content": "hi"}])
        assert client.is_down()

    @ON
    def test_simple_jobs_ask_without_thinking(self):
        with answer("ok") as call:
            client.complete([{"role": "user", "content": "hi"}], think=False)
            client.complete([{"role": "user", "content": "hi"}])
        sent = [json.loads(c.args[0].data) for c in call.call_args_list]
        assert sent[0]["chat_template_kwargs"] == {"enable_thinking": False}
        assert "chat_template_kwargs" not in sent[1]

    @ON
    def test_a_gateway_that_refuses_the_switch_is_asked_again_without_it(self):
        refused = urllib.error.HTTPError("http://llm.test", 400, "Bad", {}, None)
        with answer("ok") as call:
            call.side_effect = [refused, call.return_value]
            assert client.complete([{"role": "user", "content": "hi"}], think=False) == "ok"
        assert "chat_template_kwargs" not in json.loads(call.call_args_list[1].args[0].data)
        assert not client.tripped()
        with answer("ok") as call:
            client.complete([{"role": "user", "content": "hi"}], think=False)
        assert "chat_template_kwargs" not in json.loads(call.call_args.args[0].data)

    def test_a_budget_spent_on_thinking_is_named(self):
        with pytest.raises(client.AIUnavailable) as failure:
            client.clean("", finish_reason="length")
        assert failure.value.reason == client.REASON_UNFINISHED

    @override_settings(ACTA_AI_MODEL="m", ACTA_AI_URL="", ACTA_EMBEDDING_URL="http://gw.test/v1")
    def test_url_falls_back_to_the_embedding_gateway(self):
        assert client.base_url() == "http://gw.test/v1"

    @override_settings(ACTA_AI_MODEL="m", ACTA_AI_URL="", ACTA_EMBEDDING_URL="http://ollama.test:11434")
    def test_an_ollama_embedding_host_is_not_a_chat_gateway(self):
        assert client.base_url() == ""
        assert not client.configured()


@pytest.mark.django_db
class TestSwitch:
    def test_off_when_the_server_has_no_model(self, setup):
        workspace, _, _ = setup
        assert not switch.enabled_for(workspace)
        assert switch.status(workspace) == switch.STATUS_OFF_SERVER

    @ON
    def test_the_workspace_can_turn_it_off(self, setup):
        workspace, _, _ = setup
        assert switch.enabled_for(workspace)
        workspace.ai_enabled = False
        assert not switch.enabled_for(workspace)
        assert switch.status(workspace) == switch.STATUS_OFF_WORKSPACE

    @ON
    @override_settings(ACTA_AI_ENABLED=False)
    def test_the_env_kill_switch_wins(self, setup):
        workspace, _, _ = setup
        assert not switch.enabled_for(workspace)

    @ON
    def test_off_while_the_breaker_is_open(self, setup):
        workspace, _, _ = setup
        client.trip()
        assert not switch.enabled_for(workspace)
        assert switch.status(workspace) == switch.STATUS_DOWN


class TestRunner:
    @override_settings(ACTA_AI_INLINE=False, ACTA_AI_CONCURRENCY=1)
    def test_a_job_runs_off_the_request_and_is_cached(self):
        key = runner.key_for("t", ["x"])
        with mock.patch.object(runner, "_submit", return_value=True) as submit:
            assert runner.fetch(key, lambda: "done") == (runner.PENDING, None)
        job = submit.call_args.args[1]
        runner._run(key, job)
        assert runner.fetch(key, lambda: pytest.fail("must not run again")) == (runner.READY, "done")

    @override_settings(ACTA_AI_INLINE=False)
    def test_a_pending_job_is_not_started_twice(self):
        key = runner.key_for("t", ["y"])
        with mock.patch.object(runner, "_submit", return_value=True) as submit:
            runner.fetch(key, lambda: "a")
            runner.fetch(key, lambda: "b")
        assert submit.call_count == 1

    @override_settings(ACTA_AI_INLINE=True)
    def test_a_crashing_job_is_remembered_as_failed(self):
        key = runner.key_for("t", ["z"])

        def boom():
            raise ValueError("bug")

        assert runner.fetch(key, boom) == (runner.FAILED, None)

    def test_the_key_changes_with_the_prompt(self):
        assert runner.key_for("t", ["a"]) != runner.key_for("t", ["b"])

    @override_settings(ACTA_AI_INLINE=False, ACTA_AI_CONCURRENCY=1)
    def test_a_full_backlog_refuses_instead_of_queueing(self):
        with mock.patch.object(runner, "_inflight", 1 + runner.MAX_BACKLOG):
            assert runner.fetch(runner.key_for("t", ["full"]), lambda: "x") == (runner.FAILED, None)


@pytest.mark.django_db
class TestPagesWithAIOff:
    """With no model configured the pages carry no AI element at all."""

    def test_task_page_has_no_ai_shell(self, client, setup):
        _, project, user = setup
        task = TaskFactory(project=project, description=LONG)
        for _ in range(6):
            CommentFactory(task=task, author=user)
        client.force_login(user)
        body = client.get(f"/projects/{project.slug_prefix}/{task.number}/").content.decode()
        assert "/ai/tldr/" not in body
        assert "/ai/discussion/" not in body

    def test_fragments_answer_empty(self, client, setup):
        _, project, user = setup
        task = TaskFactory(project=project, description=LONG)
        client.force_login(user)
        response = client.get(f"/projects/{project.slug_prefix}/{task.number}/ai/tldr/")
        assert response.status_code == 200
        assert response.content == b""

    @ON
    def test_a_dead_model_hides_the_panel_and_keeps_the_page(self, client, setup):
        _, project, user = setup
        task = TaskFactory(project=project, description=LONG)
        client.force_login(user)
        with unreachable():
            fragment = client.get(f"/projects/{project.slug_prefix}/{task.number}/ai/tldr/")
        assert fragment.status_code == 200
        assert fragment.content == b""
        page = client.get(f"/projects/{project.slug_prefix}/{task.number}/")
        assert page.status_code == 200
        assert "/ai/tldr/" not in page.content.decode()

    @ON
    def test_workspace_switch_off_hides_everything(self, client, setup):
        workspace, project, user = setup
        workspace.ai_enabled = False
        workspace.save()
        task = TaskFactory(project=project, description=LONG)
        client.force_login(user)
        assert "/ai/tldr/" not in client.get(f"/projects/{project.slug_prefix}/{task.number}/").content.decode()
        assert client.get(f"/projects/{project.slug_prefix}/{task.number}/ai/tldr/").content == b""


@pytest.mark.django_db
class TestTaskTldr:
    @ON
    def test_task_page_offers_the_shell(self, client, setup):
        _, project, user = setup
        task = TaskFactory(project=project, description=LONG)
        client.force_login(user)
        assert "/ai/tldr/" in client.get(f"/projects/{project.slug_prefix}/{task.number}/").content.decode()

    @ON
    def test_renders_the_summary_escaped(self, client, setup):
        _, project, user = setup
        task = TaskFactory(project=project, description=LONG)
        client.force_login(user)
        with answer("<think>hm</think>Almost done <b>now</b>."):
            body = client.get(f"/projects/{project.slug_prefix}/{task.number}/ai/tldr/").content.decode()
        assert "Almost done now." in body and "<b>" not in body
        assert "hm" not in body

    @ON
    def test_cached_answer_is_reused(self, client, setup):
        _, project, user = setup
        task = TaskFactory(project=project, description=LONG)
        client.force_login(user)
        url = f"/projects/{project.slug_prefix}/{task.number}/ai/tldr/"
        with answer("First."):
            client.get(url)
        with unreachable() as call:
            body = client.get(url).content.decode()
        call.assert_not_called()
        assert "First." in body

    @ON
    def test_a_short_task_gets_nothing(self, client, setup):
        _, project, user = setup
        task = TaskFactory(project=project, description="Short.")
        client.force_login(user)
        with mock.patch("urllib.request.urlopen") as call:
            body = client.get(f"/projects/{project.slug_prefix}/{task.number}/ai/tldr/").content
        assert body == b""
        call.assert_not_called()

    @ON
    @override_settings(ACTA_AI_INLINE=False)
    def test_pending_answer_polls_with_its_key(self, client, setup):
        _, project, user = setup
        task = TaskFactory(project=project, description=LONG)
        client.force_login(user)
        with mock.patch.object(runner, "_submit", return_value=True):
            body = client.get(f"/projects/{project.slug_prefix}/{task.number}/ai/tldr/").content.decode()
        assert 'hx-trigger="load delay:2s"' in body
        assert "k=ai%3Av1%3Atldr%3A" in body
        assert "n=1" in body

    @ON
    def test_gives_up_after_too_many_polls(self, client, setup):
        _, project, user = setup
        task = TaskFactory(project=project, description=LONG)
        client.force_login(user)
        url = f"/projects/{project.slug_prefix}/{task.number}/ai/tldr/?n=999"
        assert client.get(url).content == b""

    @ON
    def test_no_access_to_a_foreign_task(self, client, setup):
        _, project, _ = setup
        task = TaskFactory(project=project, description=LONG)
        stranger = WorkspaceFactory().owner
        client.force_login(stranger)
        assert client.get(f"/projects/{project.slug_prefix}/{task.number}/ai/tldr/").status_code == 404

    @ON
    def test_epic_summary_is_built_from_its_work(self, setup):
        _, project, _ = setup
        epic = TaskFactory(project=project, kind=Task.KIND_EPIC, title="Migrate auth")
        TaskFactory(project=project, epic=epic, title="Move sessions", status=Task.STATUS_DONE)
        TaskFactory(project=project, epic=epic, title="Drop old tables", status=Task.STATUS_IN_PROGRESS)
        with mock.patch.object(client, "complete", return_value="ok") as complete:
            features.prepare_task_tldr(epic).job()
        prompt = complete.call_args.args[0][1]["content"]
        assert "1 of 2 done" in prompt
        assert "Drop old tables" in prompt


@pytest.mark.django_db
class TestLanguage:
    @ON
    def test_answer_follows_the_task_not_the_interface(self, setup):
        _, project, _ = setup
        task = TaskFactory(project=project, title="Імпорт вступників", description=LONG)
        with mock.patch.object(client, "complete", return_value="ok") as complete:
            features.prepare_task_tldr(task).job()
        system = complete.call_args.args[0][0]["content"]
        assert "Answer in Ukrainian or English only" in system
        assert "has no prose of its own, answer in English" in system

    @ON
    def test_a_pinned_language_wins(self, setup):
        _, project, user = setup
        user.ai_language = "uk"
        task = TaskFactory(project=project, title="Import applicants", description=LONG)
        with mock.patch.object(client, "complete", return_value="ok") as complete:
            features.prepare_task_tldr(task, user=user).job()
        assert "Always answer in Ukrainian" in complete.call_args.args[0][0]["content"]

    @ON
    def test_the_setting_changes_the_cache_key(self, setup):
        _, project, user = setup
        task = TaskFactory(project=project, description=LONG)
        auto = features.prepare_task_tldr(task, user=user).key
        user.ai_language = "en"
        assert features.prepare_task_tldr(task, user=user).key != auto

    @ON
    def test_saved_from_account_settings(self, client, setup):
        _, _, user = setup
        client.force_login(user)
        assert "AI answer language" in client.get("/accounts/settings/").content.decode()
        client.post("/accounts/settings/", {"ai_language": "en"})
        user.refresh_from_db()
        assert user.ai_language == "en"
        client.post("/accounts/settings/", {"ai_language": "ru"})
        user.refresh_from_db()
        assert user.ai_language == "en"
        client.post("/accounts/settings/", {"ai_language": ""})
        user.refresh_from_db()
        assert user.ai_language == ""

    def test_setting_hidden_without_a_model(self, client, setup):
        _, _, user = setup
        client.force_login(user)
        assert "AI answer language" not in client.get("/accounts/settings/").content.decode()


@pytest.mark.django_db
class TestDiscussion:
    @ON
    def test_offered_only_on_a_long_thread(self, client, setup):
        _, project, user = setup
        task = TaskFactory(project=project)
        client.force_login(user)
        url = f"/projects/{project.slug_prefix}/{task.number}/"
        assert "/ai/discussion/" not in client.get(url).content.decode()
        for _ in range(features.DISCUSSION_MIN_COMMENTS):
            CommentFactory(task=task, author=user)
        assert "/ai/discussion/" in client.get(url).content.decode()

    @ON
    def test_lines_are_rendered(self, client, setup):
        _, project, user = setup
        task = TaskFactory(project=project)
        for _ in range(features.DISCUSSION_MIN_COMMENTS):
            CommentFactory(task=task, author=user)
        client.force_login(user)
        with answer("Decided: ship on Friday.\n- Open: who reviews?"):
            body = client.get(f"/projects/{project.slug_prefix}/{task.number}/ai/discussion/").content.decode()
        assert "<li>Decided: ship on Friday.</li>" in body
        assert "<li>Open: who reviews?</li>" in body
        assert "acta-ai-text" in body


@pytest.mark.django_db
class TestMilestone:
    def test_risk_badge_needs_no_model(self):
        assert (
            features.milestone_risk(warning={"reason": "overdue"}, burndown=None, risk_count=0, closed=False) == "risk"
        )
        assert (
            features.milestone_risk(warning=None, burndown={"reading": "coin"}, risk_count=0, closed=False) == "watch"
        )
        assert (
            features.milestone_risk(warning=None, burndown={"reading": "likely"}, risk_count=2, closed=False) == "watch"
        )
        assert features.milestone_risk(warning=None, burndown={"reading": "likely"}, risk_count=0, closed=False) == "ok"
        assert features.milestone_risk(warning={"reason": "overdue"}, burndown=None, risk_count=0, closed=True) == ""

    @ON
    def test_summary_and_badge(self, client, setup):
        workspace, project, user = setup
        milestone = MilestoneFactory(workspace=workspace)
        TaskFactory(project=project, milestone=milestone, title="Ship it")
        client.force_login(user)
        page = client.get(f"/milestones/{milestone.pk}/").content.decode()
        assert f"/milestones/{milestone.pk}/ai/" in page
        reply = "- **Status:** One task left.\n- **Do:** give it an owner."
        with answer(reply) as call, mock.patch.object(features, "milestone_risk", return_value="risk"):
            body = client.get(f"/milestones/{milestone.pk}/ai/").content.decode()
        prompt = json.loads(call.call_args.args[0].data)["messages"][1]["content"]
        assert "Counted by Acta:" in prompt and "unassigned open tasks: 1" in prompt
        assert "<strong>Status:</strong> One task left." in body
        assert "1 without an assignee" in body
        assert "At risk" in body


@pytest.mark.django_db
class TestCreateSuggestions:
    @ON
    def test_only_real_projects_and_labels_survive(self, client, setup):
        workspace, project, user = setup
        other = ProjectFactory(workspace=workspace, slug_prefix="OPS")
        label = LabelFactory(workspace=workspace, name="backend")
        twin = TaskFactory(project=other, title="Rotate the backup keys")
        client.force_login(user)
        reply = json.dumps(
            {
                "project": "ops",
                "priority": 2,
                "labels": ["Backend", "made-up"],
                "why": {twin.slug: "same key rotation", "NOPE-1": "invented"},
            },
        )
        with answer(reply):
            body = client.get(
                "/ai/create-suggestions/",
                {"title": "Rotate backup encryption keys", "project": "AIX", "m": [twin.slug]},
            ).content.decode()
        assert "pickProjectSlug(&#x27;OPS&#x27;)" in body or "pickProjectSlug('OPS')" in body
        assert f"pickValue('labels', '{label.id}')" in body
        assert "pickValue('priority', '2')" in body
        assert "same key rotation" in body
        assert "invented" not in body
        assert "made-up" not in body

    @ON
    def test_hint_carries_the_ai_shell_only_when_on(self, client, setup):
        workspace, _, user = setup
        client.force_login(user)
        body = client.get("/tasks/similar/", {"title": "Rotate backup keys", "project": "AIX"}).content.decode()
        assert "/ai/create-suggestions/" in body
        workspace.ai_enabled = False
        workspace.save()
        body = client.get("/tasks/similar/", {"title": "Rotate backup keys", "project": "AIX"}).content.decode()
        assert "/ai/create-suggestions/" not in body


@pytest.mark.django_db
class TestSearch:
    def test_params_are_validated(self):
        result = features.search_params(
            {
                "projects": ["edbo", "NOPE"],
                "assignees": ["@katya", "ghost", "me"],
                "labels": ["Urgent fix"],
                "status": ["in-progress", "stuck"],
                "priority": [1, 9],
                "date_field": "updated",
                "date_before": "2026-12-11",
                "date_after": "not a date",
                "text": "",
                "explain": "Stuck at Katya in EDBO",
            },
            by_prefix={"EDBO": 7},
            by_username={"katya": 3},
            by_label={"urgent fix": 11},
        )
        assert result["params"] == [
            ("project", "7"),
            ("assignee", "3"),
            ("assignee", "me"),
            ("label", "11"),
            ("status", "in-progress"),
            ("priority", "1"),
            ("date_field", "updated"),
            ("date_before", "2026-12-11"),
        ]
        assert result["explain"] == "Stuck at Katya in EDBO"

    def test_deeper_keys_are_validated(self):
        result = features.search_params(
            {
                "exclude_projects": ["EDBO"],
                "exclude_assignees": ["katya"],
                "sizes": [8, 7],
                "milestones": [5, 6, "none"],
                "epics": ["edbo-3", "EDBO-99"],
                "reporters": ["me", "ghost"],
                "missing": ["size", "soul"],
                "has": ["blockers", "wings"],
                "comments_min": 5,
                "agent": True,
                "touched_after": "2026-12-01",
                "order": "-updated",
            },
            by_prefix={"EDBO": 7},
            by_username={"katya": 3},
            by_label={},
            by_epic={"EDBO-3": 40},
            by_milestone={5},
        )
        assert result["params"] == [
            ("xproject", "7"),
            ("xassignee", "3"),
            ("size", "8"),
            ("milestone", "5"),
            ("milestone", "none"),
            ("epic", "40"),
            ("reporter", "me"),
            ("missing", "size"),
            ("has", "blockers"),
            ("comments_min", "5"),
            ("agent", "1"),
            ("touched_after", "2026-12-01"),
            ("order", "-updated"),
        ]

    @ON
    def test_redirects_to_filtered_list(self, client, setup):
        _, project, user = setup
        client.force_login(user)
        reply = json.dumps({"projects": ["AIX"], "status": ["in-progress"], "explain": "In progress in AIX"})
        with answer(reply):
            response = client.get("/ai/search/", {"q": "what is moving in aix"})
        target = response["HX-Redirect"]
        assert f"project={project.pk}" in target
        assert "status=in-progress" in target
        assert "ai_note=" in target

    @ON
    def test_prompt_lists_project_descriptions(self, setup):
        workspace, project, user = setup
        project.description = "Працівники: кадри, накази, звільнення\nДеталі нижче"
        project.save(update_fields=["description"])
        prepared = features.prepare_search("що застряло по працівниках", workspace=workspace, user=user)
        with mock.patch.object(client, "complete", return_value="{}") as complete:
            prepared.job()
        prompt = complete.call_args.args[0][1]["content"]
        assert f"{project.slug_prefix}: {project.name} — Працівники: кадри, накази, звільнення" in prompt
        assert "Деталі нижче" not in prompt
        assert "list only the open statuses" in prompt

    @ON
    def test_falls_back_to_text_search_when_the_model_fails(self, client, setup):
        _, _, user = setup
        client.force_login(user)
        with unreachable():
            body = client.get("/ai/search/", {"q": "backup keys please"}).content.decode()
        assert "q=backup+keys+please" in body

    @ON
    def test_palette_offers_it_for_a_request(self, client, setup):
        _, _, user = setup
        client.force_login(user)
        data = client.get("/palette/search/", {"q": "stuck tasks of katya"}).json()
        ai = next(s for s in data["sections"] if s["kind"] == "ai")
        assert ai["items"] and "ai=stuck+tasks+of+katya" in ai["items"][0]["url"]

    def test_palette_stays_quiet_with_ai_off(self, client, setup):
        _, _, user = setup
        client.force_login(user)
        data = client.get("/palette/search/", {"q": "stuck tasks of katya"}).json()
        assert "ai" not in [s["kind"] for s in data["sections"]]


@pytest.mark.django_db
class TestSettings:
    @ON
    def test_admin_turns_it_off(self, client, setup):
        workspace, _, user = setup
        client.force_login(user)
        response = client.post(f"/workspaces/{workspace.slug}/ai/", {}, HTTP_HX_REQUEST="true")
        assert response.status_code == 200
        workspace.refresh_from_db()
        assert workspace.ai_enabled is False
        client.post(f"/workspaces/{workspace.slug}/ai/", {"ai_enabled": "on"})
        workspace.refresh_from_db()
        assert workspace.ai_enabled is True

    def test_settings_page_shows_the_card(self, client, setup):
        workspace, _, user = setup
        client.force_login(user)
        body = client.get(f"/workspaces/{workspace.slug}/settings/").content.decode()
        assert 'id="workspace-ai"' in body


@pytest.mark.django_db
class TestPersonalSwitches:
    @ON
    def test_saved_from_account_settings(self, client, setup):
        _, _, user = setup
        client.force_login(user)
        body = client.get("/accounts/settings/").content.decode()
        assert body.count('name="ai_feature"') == len(switch.FEATURES)
        kept = [key for key, _label, _hint in switch.FEATURES if key not in {"tldr", "inbox"}]
        client.post("/accounts/settings/", {"ai_features_form": "1", "ai_feature": kept})
        user.refresh_from_db()
        assert user.ai_off == ["inbox", "tldr"]
        client.post("/accounts/settings/", {"ai_features_form": "1", "ai_feature": kept + ["tldr", "bogus"]})
        user.refresh_from_db()
        assert user.ai_off == ["inbox"]

    def test_hidden_without_a_model(self, client, setup):
        _, _, user = setup
        client.force_login(user)
        assert 'name="ai_feature"' not in client.get("/accounts/settings/").content.decode()

    @ON
    def test_a_switched_off_feature_is_gone_for_that_user_only(self, client, setup):
        _, project, user = setup
        task = TaskFactory(project=project, description=LONG)
        page = f"/projects/{project.slug_prefix}/{task.number}/"
        client.force_login(user)
        assert "/ai/tldr/" in client.get(page).content.decode()
        user.ai_off = ["tldr", "search"]
        user.save()
        assert "/ai/tldr/" not in client.get(page).content.decode()
        with mock.patch("urllib.request.urlopen") as call:
            assert client.get(f"{page}ai/tldr/").content == b""
        call.assert_not_called()
        data = client.get("/palette/search/", {"q": "stuck tasks of katya"}).json()
        assert "ai" not in [s["kind"] for s in data["sections"]]

    @ON
    def test_cards_follow_the_switch(self, client, setup):
        _, _, user = setup
        client.force_login(user)
        user.ai_off = ["dashboard", "inbox"]
        user.save()
        assert "/ai/dashboard/" not in client.get("/").content.decode()
        assert "/ai/inbox/" not in client.get("/inbox/").content.decode()
        assert client.get("/ai/dashboard/themes/").content == b""
        assert "/ai/my-work/before-start/" in client.get("/my-work/").content.decode()


class TestTrim:
    def test_keeps_whole_sentences(self):
        text = "First point is short. Second one runs on and on past the cap"
        assert features.trim_to_sentence(text, 40) == "First point is short."

    def test_cuts_at_a_word_when_no_sentence_fits(self):
        assert features.trim_to_sentence("one two three four five", 12) == "one two…"

    def test_leaves_short_text_alone(self):
        assert features.trim_to_sentence("  Short.\n- Two\n", 100) == "Short.\n- Two"
