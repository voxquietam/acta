"""Semantic neighbours: what gets embedded, what gets compared, what never does.

The embedding host is stubbed throughout — these tests are about the
rules around the model, not the model. The interesting cases are the
ones where a naive implementation quietly lies: vectors built by a
different model, copies a recurring rule stamped out, and a host that is
simply not there.
"""

from django.test import override_settings

import pytest

from apps.projects.tests.factories import ProjectFactory
from apps.recurring.tests.factories import RecurringTaskFactory
from apps.tasks import similarity
from apps.tasks.models import Task, TaskEmbedding
from apps.tasks.tests.factories import TaskFactory
from apps.workspaces.tests.factories import WorkspaceFactory

ENABLED = override_settings(
    ACTA_EMBEDDING_URL="http://embed.test:11434",
    ACTA_EMBEDDING_MODEL="test-model",
)


def fake_embed(vectors_by_text):
    """Return a stub for :func:`similarity.embed` driven by a lookup table."""

    def _embed(texts, timeout=None, retries=0):
        return [vectors_by_text[text.split("\n")[0]] for text in texts]

    return _embed


@pytest.fixture
def setup(db):
    """A workspace with a project to hang tasks on."""
    workspace = WorkspaceFactory()
    project = ProjectFactory(workspace=workspace, slug_prefix="SIM")
    return workspace, project


@pytest.fixture(autouse=True)
def clear_cache():
    """Drop the per-workspace matrix cache between tests."""
    similarity._CACHE.clear()
    yield
    similarity._CACHE.clear()


def embed_tasks(monkeypatch, mapping, tasks):
    """Store vectors for ``tasks`` using a stubbed model."""
    monkeypatch.setattr(similarity, "embed", fake_embed(mapping))
    return similarity.store(tasks)


@pytest.mark.django_db
class TestStoring:

    @ENABLED
    def test_a_vector_is_written_once_and_not_again(self, setup, monkeypatch):
        _, project = setup
        task = TaskFactory(project=project, title="alpha")
        assert embed_tasks(monkeypatch, {"alpha": [1.0, 0.0]}, [task]) == 1
        assert TaskEmbedding.objects.get(task=task).dimensions == 2
        # Same text, so the second pass must not spend a round trip.
        assert embed_tasks(monkeypatch, {"alpha": [1.0, 0.0]}, [task]) == 0

    @ENABLED
    def test_editing_the_title_rebuilds_the_vector(self, setup, monkeypatch):
        _, project = setup
        task = TaskFactory(project=project, title="alpha")
        embed_tasks(monkeypatch, {"alpha": [1.0, 0.0]}, [task])
        first = TaskEmbedding.objects.get(task=task).text_hash
        task.title = "beta"
        task.save(update_fields=["title"])
        assert embed_tasks(monkeypatch, {"beta": [0.0, 1.0]}, [task]) == 1
        assert TaskEmbedding.objects.get(task=task).text_hash != first

    @ENABLED
    def test_archived_tasks_are_not_embedded(self, setup, monkeypatch):
        from django.utils import timezone

        _, project = setup
        task = TaskFactory(project=project, title="alpha", archived_at=timezone.now())
        assert embed_tasks(monkeypatch, {"alpha": [1.0, 0.0]}, [task]) == 0
        assert not TaskEmbedding.objects.exists()

    def test_nothing_is_embedded_without_a_host(self, setup, monkeypatch):
        _, project = setup
        task = TaskFactory(project=project, title="alpha")
        with override_settings(ACTA_EMBEDDING_URL=""):
            with pytest.raises(similarity.EmbeddingUnavailable):
                similarity.store([task])


@pytest.mark.django_db
class TestNeighbours:

    @ENABLED
    def test_the_closest_task_comes_first(self, setup, monkeypatch):
        workspace, project = setup
        near = TaskFactory(project=project, title="near")
        far = TaskFactory(project=project, title="far")
        vectors = {"near": [1.0, 0.0], "far": [0.0, 1.0], "query": [0.96, 0.28]}
        embed_tasks(monkeypatch, vectors, [near, far])
        monkeypatch.setattr(similarity, "embed", fake_embed(vectors))
        found = similarity.neighbours_of_text("query", workspace_id=workspace.id, limit=5)
        assert [task_id for task_id, _ in found] == [near.pk]

    @ENABLED
    def test_a_recurring_copy_is_never_a_neighbour(self, setup, monkeypatch):
        workspace, project = setup
        rule = RecurringTaskFactory(project=project, title="weekly")
        generated = TaskFactory(project=project, title="near", recurrence=rule)
        ordinary = TaskFactory(project=project, title="near-too")
        vectors = {"near": [1.0, 0.0], "near-too": [0.99, 0.14], "query": [1.0, 0.0]}
        embed_tasks(monkeypatch, vectors, [generated, ordinary])
        monkeypatch.setattr(similarity, "embed", fake_embed(vectors))
        found = similarity.neighbours_of_text("query", workspace_id=workspace.id, limit=5)
        # The generated copy is the better match and still must not appear:
        # a weekly task has dozens of identical siblings by design.
        assert [task_id for task_id, _ in found] == [ordinary.pk]

    @ENABLED
    def test_vectors_from_another_model_are_ignored(self, setup, monkeypatch):
        workspace, project = setup
        task = TaskFactory(project=project, title="near")
        vectors = {"near": [1.0, 0.0], "query": [1.0, 0.0]}
        embed_tasks(monkeypatch, vectors, [task])
        TaskEmbedding.objects.update(model="some-other-model")
        monkeypatch.setattr(similarity, "embed", fake_embed(vectors))
        assert similarity.neighbours_of_text("query", workspace_id=workspace.id) == []

    @ENABLED
    def test_a_task_is_not_its_own_neighbour(self, setup, monkeypatch):
        _, project = setup
        task = TaskFactory(project=project, title="near")
        other = TaskFactory(project=project, title="near-too")
        vectors = {"near": [1.0, 0.0], "near-too": [0.99, 0.14]}
        embed_tasks(monkeypatch, vectors, [task, other])
        monkeypatch.setattr(similarity, "embed", fake_embed(vectors))
        found = similarity.neighbours_of_task(task)
        assert [task_id for task_id, _ in found] == [other.pk]

    @ENABLED
    def test_stored_lookup_uses_the_saved_vector(self, setup, monkeypatch):
        """A task with a current vector gets neighbours with no call to the model."""
        _, project = setup
        task = TaskFactory(project=project, title="near")
        other = TaskFactory(project=project, title="near-too")
        vectors = {"near": [1.0, 0.0], "near-too": [0.99, 0.14]}
        embed_tasks(monkeypatch, vectors, [task, other])

        def refuse(texts, timeout=None):
            """Fail the test if the model is asked."""
            raise AssertionError("the embedding host must not be called")

        monkeypatch.setattr(similarity, "embed", refuse)
        task.refresh_from_db()
        found = similarity.stored_neighbours_of_task(task)
        assert [task_id for task_id, _ in found] == [other.pk]

    @ENABLED
    def test_stored_lookup_without_a_vector_queues_a_rebuild(self, setup, monkeypatch):
        """A task with no vector answers at once and asks for one in the background."""
        _, project = setup
        task = TaskFactory(project=project, title="never embedded")
        TaskEmbedding.objects.filter(task=task).delete()
        task.refresh_from_db()
        queued = []

        def refuse(texts, timeout=None):
            """Fail the test if the model is asked."""
            raise AssertionError("the embedding host must not be called")

        monkeypatch.setattr(similarity, "embed", refuse)
        monkeypatch.setattr(similarity, "schedule", queued.append)
        assert similarity.stored_neighbours_of_task(task) == []
        assert queued == [
            task,
        ]

    @ENABLED
    def test_an_unreachable_host_is_not_an_error(self, setup, monkeypatch):
        workspace, project = setup
        task = TaskFactory(project=project, title="near")
        embed_tasks(monkeypatch, {"near": [1.0, 0.0]}, [task])

        def _boom(texts, timeout=None):
            raise similarity.EmbeddingUnavailable("connection refused")

        monkeypatch.setattr(similarity, "embed", _boom)
        # A side feature must not take the page down with it.
        assert similarity.neighbours_of_text("query", workspace_id=workspace.id) == []

    def test_the_feature_is_silent_when_off(self, setup):
        workspace, _ = setup
        with override_settings(ACTA_EMBEDDING_URL=""):
            assert similarity.neighbours_of_text("anything", workspace_id=workspace.id) == []

    @ENABLED
    def test_a_new_vector_invalidates_the_cached_matrix(self, setup, monkeypatch):
        workspace, project = setup
        first = TaskFactory(project=project, title="near")
        vectors = {"near": [1.0, 0.0], "near-too": [1.0, 0.0], "query": [1.0, 0.0]}
        embed_tasks(monkeypatch, vectors, [first])
        monkeypatch.setattr(similarity, "embed", fake_embed(vectors))
        assert len(similarity.neighbours_of_text("query", workspace_id=workspace.id, limit=5)) == 1

        second = TaskFactory(project=project, title="near-too")
        embed_tasks(monkeypatch, vectors, [second])
        monkeypatch.setattr(similarity, "embed", fake_embed(vectors))
        assert len(similarity.neighbours_of_text("query", workspace_id=workspace.id, limit=5)) == 2


@pytest.mark.django_db
class TestRebuildTrigger:
    """Which saves are worth a worker job and which are not."""

    @ENABLED
    def test_a_text_edit_queues_a_rebuild(self, setup, monkeypatch):
        _, project = setup
        task = TaskFactory(project=project)
        queued = []
        monkeypatch.setattr(similarity, "schedule", lambda t: queued.append(t.pk))
        similarity.on_task_saved(Task, task, created=False, update_fields={"title"})
        assert queued == [task.pk]

    @ENABLED
    def test_a_status_change_does_not(self, setup, monkeypatch):
        _, project = setup
        task = TaskFactory(project=project)
        queued = []
        monkeypatch.setattr(similarity, "schedule", lambda t: queued.append(t.pk))
        # A kanban drag writes status and order dozens of times a minute;
        # each would otherwise cost a job whose outcome is "unchanged".
        similarity.on_task_saved(Task, task, created=False, update_fields={"status", "order"})
        assert queued == []

    @ENABLED
    def test_a_save_that_names_no_fields_is_assumed_to_touch_the_text(self, setup, monkeypatch):
        _, project = setup
        task = TaskFactory(project=project)
        queued = []
        monkeypatch.setattr(similarity, "schedule", lambda t: queued.append(t.pk))
        similarity.on_task_saved(Task, task, created=False, update_fields=None)
        assert queued == [task.pk]

    def test_nothing_is_queued_when_the_feature_is_off(self, setup, monkeypatch):
        _, project = setup
        task = TaskFactory(project=project)
        queued = []
        monkeypatch.setattr(similarity, "schedule", lambda t: queued.append(t.pk))
        with override_settings(ACTA_EMBEDDING_URL=""):
            similarity.on_task_saved(Task, task, created=True)
        assert queued == []


@pytest.mark.django_db
class TestLikelyAssignees:
    """Who usually takes work like this — counted off the near neighbours."""

    @ENABLED
    def test_a_person_who_did_two_similar_tasks_is_suggested(self, setup, monkeypatch):
        from apps.accounts.tests.factories import UserFactory

        _, project = setup
        regular = UserFactory()
        first = TaskFactory(project=project, title="near", assignee=regular)
        second = TaskFactory(project=project, title="near-too", assignee=regular)
        anchor = TaskFactory(project=project, title="asking")
        vectors = {"near": [1.0, 0.0], "near-too": [1.0, 0.0], "asking": [1.0, 0.0]}
        embed_tasks(monkeypatch, vectors, [first, second, anchor])
        monkeypatch.setattr(similarity, "embed", fake_embed(vectors))
        assert similarity.likely_assignees(anchor) == [(regular.pk, 2)]

    @ENABLED
    def test_one_coincidence_is_not_a_pattern(self, setup, monkeypatch):
        from apps.accounts.tests.factories import UserFactory

        _, project = setup
        once = TaskFactory(project=project, title="near", assignee=UserFactory())
        anchor = TaskFactory(project=project, title="asking")
        vectors = {"near": [1.0, 0.0], "asking": [1.0, 0.0]}
        embed_tasks(monkeypatch, vectors, [once, anchor])
        monkeypatch.setattr(similarity, "embed", fake_embed(vectors))
        assert similarity.likely_assignees(anchor) == []

    @ENABLED
    def test_distant_tasks_do_not_count(self, setup, monkeypatch):
        from apps.accounts.tests.factories import UserFactory

        _, project = setup
        stranger = UserFactory()
        far_one = TaskFactory(project=project, title="far", assignee=stranger)
        far_two = TaskFactory(project=project, title="far-too", assignee=stranger)
        anchor = TaskFactory(project=project, title="asking")
        vectors = {"far": [0.0, 1.0], "far-too": [0.0, 1.0], "asking": [1.0, 0.0]}
        embed_tasks(monkeypatch, vectors, [far_one, far_two, anchor])
        monkeypatch.setattr(similarity, "embed", fake_embed(vectors))
        assert similarity.likely_assignees(anchor) == []

    @ENABLED
    def test_neighbours_of_a_stored_task_cost_no_round_trip(self, setup, monkeypatch):
        _, project = setup
        anchor = TaskFactory(project=project, title="asking")
        other = TaskFactory(project=project, title="near")
        vectors = {"asking": [1.0, 0.0], "near": [0.99, 0.14]}
        embed_tasks(monkeypatch, vectors, [anchor, other])

        def _never(texts, timeout=None):
            raise AssertionError("the task's own vector is already stored")

        monkeypatch.setattr(similarity, "embed", _never)
        anchor.refresh_from_db()
        found = similarity.neighbours_of_task(anchor)
        assert [task_id for task_id, _ in found] == [other.pk]


@pytest.mark.django_db
class TestLikelyLabels:
    """Which labels the near neighbours carry."""

    @ENABLED
    def test_a_label_on_two_neighbours_is_suggested(self, setup, monkeypatch):
        from apps.labels.tests.factories import LabelFactory

        workspace, project = setup
        label = LabelFactory(workspace=workspace, name="backend")
        first = TaskFactory(project=project, title="near")
        second = TaskFactory(project=project, title="near-too")
        first.labels.add(label)
        second.labels.add(label)
        anchor = TaskFactory(project=project, title="asking")
        vectors = {"near": [1.0, 0.0], "near-too": [1.0, 0.0], "asking": [1.0, 0.0]}
        embed_tasks(monkeypatch, vectors, [first, second, anchor])
        monkeypatch.setattr(similarity, "embed", fake_embed(vectors))
        found = similarity.neighbours_of_task(anchor, limit=12, min_score=similarity.ASSIGNEE_MIN_SCORE)
        assert similarity.labels_of(found) == [(label.pk, 2)]

    @ENABLED
    def test_a_label_the_task_already_carries_is_not_suggested(self, setup, monkeypatch):
        from apps.labels.tests.factories import LabelFactory

        workspace, project = setup
        label = LabelFactory(workspace=workspace, name="backend")
        first = TaskFactory(project=project, title="near")
        second = TaskFactory(project=project, title="near-too")
        first.labels.add(label)
        second.labels.add(label)
        anchor = TaskFactory(project=project, title="asking")
        anchor.labels.add(label)
        vectors = {"near": [1.0, 0.0], "near-too": [1.0, 0.0], "asking": [1.0, 0.0]}
        embed_tasks(monkeypatch, vectors, [first, second, anchor])
        monkeypatch.setattr(similarity, "embed", fake_embed(vectors))
        found = similarity.neighbours_of_task(anchor, limit=12, min_score=similarity.ASSIGNEE_MIN_SCORE)
        assert similarity.labels_of(found, skip_label_ids=[label.pk]) == []

    @ENABLED
    def test_one_middling_neighbour_is_not_enough(self, setup, monkeypatch):
        from apps.labels.tests.factories import LabelFactory

        workspace, project = setup
        label = LabelFactory(workspace=workspace, name="backend")
        only = TaskFactory(project=project, title="near")
        only.labels.add(label)
        anchor = TaskFactory(project=project, title="asking")
        # Close enough to be a neighbour, not close enough to carry a
        # label on its own (cos ≈ 0.71 against LABEL_STRONG_SCORE).
        vectors = {"near": [0.71, 0.71], "asking": [1.0, 0.0]}
        embed_tasks(monkeypatch, vectors, [only, anchor])
        monkeypatch.setattr(similarity, "embed", fake_embed(vectors))
        found = similarity.neighbours_of_task(anchor, limit=12, min_score=similarity.ASSIGNEE_MIN_SCORE)
        assert similarity.labels_of(found) == []

    @ENABLED
    def test_one_very_close_neighbour_is_enough(self, setup, monkeypatch):
        from apps.labels.tests.factories import LabelFactory

        workspace, project = setup
        label = LabelFactory(workspace=workspace, name="backend")
        only = TaskFactory(project=project, title="near")
        only.labels.add(label)
        anchor = TaskFactory(project=project, title="asking")
        vectors = {"near": [1.0, 0.0], "asking": [1.0, 0.0]}
        embed_tasks(monkeypatch, vectors, [only, anchor])
        monkeypatch.setattr(similarity, "embed", fake_embed(vectors))
        found = similarity.neighbours_of_task(anchor, limit=12, min_score=similarity.ASSIGNEE_MIN_SCORE)
        # A near-identical task is evidence on its own; a person would
        # still be held to the two-task rule.
        assert similarity.labels_of(found) == [(label.pk, 1)]


@pytest.mark.django_db
class TestWhyItFoundNothing:
    """An empty result is four different pieces of news.

    The MCP tool tells agents to check for duplicates before creating a
    task. If "the check could not run" looks exactly like "nothing
    matched", the agent creates the duplicate it was told to prevent —
    so every case where the comparison did not actually happen has to be
    able to say so.
    """

    def test_a_deployment_with_no_host_says_the_feature_is_off(self, setup):
        workspace, _project = setup

        _found, reason = similarity.neighbours_with_reason("шукаємо щось", workspace_id=workspace.id)

        assert reason is not None
        assert "no embedding host" in reason

    @ENABLED
    def test_an_unreachable_host_is_not_an_answer_about_duplicates(self, setup, monkeypatch):
        workspace, _project = setup

        def refuse(texts, timeout=None):
            raise similarity.EmbeddingUnavailable("connection refused")

        monkeypatch.setattr(similarity, "embed", refuse)
        _found, reason = similarity.neighbours_with_reason("шукаємо щось", workspace_id=workspace.id)

        assert reason is not None
        assert "did not answer" in reason
        assert "treat that half as unknown" in reason

    @ENABLED
    def test_a_workspace_with_no_vectors_names_the_command_that_builds_them(self, setup, monkeypatch):
        workspace, _project = setup
        monkeypatch.setattr(similarity, "embed", fake_embed({"шукаємо щось": [1.0, 0.0]}))

        _found, reason = similarity.neighbours_with_reason("шукаємо щось", workspace_id=workspace.id)

        assert reason is not None
        assert "backfill_embeddings" in reason

    @ENABLED
    def test_vectors_from_another_model_read_as_a_model_change(self, setup, monkeypatch):
        """Changing ACTA_EMBEDDING_MODEL strands every vector already built."""
        workspace, project = setup
        task = TaskFactory(project=project, title="alpha")
        monkeypatch.setattr(similarity, "embed", fake_embed({"alpha": [1.0, 0.0], "шукаємо щось": [1.0, 0.0]}))
        similarity.rebuild_one(task.pk)
        TaskEmbedding.objects.filter(task=task).update(model="an-older-model")

        _found, reason = similarity.neighbours_with_reason("шукаємо щось", workspace_id=workspace.id)

        assert reason is not None
        assert "another model" in reason

    @ENABLED
    def test_a_real_answer_of_nothing_carries_no_excuse(self, setup, monkeypatch):
        """The comparison ran and nothing was close. That is an answer."""
        workspace, project = setup
        task = TaskFactory(project=project, title="alpha")
        monkeypatch.setattr(similarity, "embed", fake_embed({"alpha": [1.0, 0.0], "шукаємо щось": [1.0, 0.0]}))
        similarity.rebuild_one(task.pk)

        _found, reason = similarity.neighbours_with_reason("alpha", workspace_id=workspace.id)

        assert reason is None


class FakeResponse:
    """Minimal stand-in for the object ``urlopen`` yields."""

    def __init__(self, body):
        """Hold the JSON body to return."""
        self.body = body

    def __enter__(self):
        """Return self as the context value."""
        return self

    def __exit__(self, *exc):
        """Close nothing."""
        return False

    def read(self):
        """Return the encoded JSON body."""
        import json

        return json.dumps(self.body).encode()


def capture_urlopen(monkeypatch, body):
    """Stub ``urlopen`` with ``body`` and return the list of requests sent."""
    sent = []

    def _urlopen(request, timeout=None):
        sent.append(request)
        return FakeResponse(body)

    monkeypatch.setattr(similarity.urllib.request, "urlopen", _urlopen)
    return sent


class TestWireProtocol:

    @override_settings(
        ACTA_EMBEDDING_URL="http://gw.test:4000/v1",
        ACTA_EMBEDDING_MODEL="ai-ksu-bge-m3",
        ACTA_EMBEDDING_API="",
        ACTA_EMBEDDING_API_KEY="secret",
    )
    def test_a_v1_url_speaks_openai_with_a_bearer_key(self, monkeypatch):
        sent = capture_urlopen(
            monkeypatch,
            {
                "data": [
                    {"index": 1, "embedding": [0.0, 2.0]},
                    {"index": 0, "embedding": [3.0, 0.0]},
                ],
            },
        )
        vectors = similarity.embed(["a", "b"])
        assert sent[0].full_url == "http://gw.test:4000/v1/embeddings"
        assert sent[0].get_header("Authorization") == "Bearer secret"
        # The gateway may answer out of order; ``index`` puts it back.
        assert vectors == [[1.0, 0.0], [0.0, 1.0]]

    @override_settings(
        ACTA_EMBEDDING_URL="http://embed.test:11434",
        ACTA_EMBEDDING_MODEL="bge-m3",
        ACTA_EMBEDDING_API="",
        ACTA_EMBEDDING_API_KEY="",
    )
    def test_a_bare_host_still_speaks_ollama_without_a_key(self, monkeypatch):
        sent = capture_urlopen(monkeypatch, {"embeddings": [[0.0, 5.0]]})
        assert similarity.embed(["a"]) == [[0.0, 1.0]]
        assert sent[0].full_url == "http://embed.test:11434/api/embed"
        assert sent[0].get_header("Authorization") is None

    @override_settings(
        ACTA_EMBEDDING_URL="http://gw.test:4000",
        ACTA_EMBEDDING_API="openai",
    )
    def test_the_explicit_setting_overrides_the_url_guess(self):
        assert similarity.api_flavour() == "openai"

    @override_settings(
        ACTA_EMBEDDING_URL="http://gw.test:4000/v1",
        ACTA_EMBEDDING_API="",
    )
    def test_an_error_body_is_unavailable_not_a_crash(self, monkeypatch):
        capture_urlopen(
            monkeypatch,
            {
                "error": {
                    "message": "invalid key",
                },
            },
        )
        with pytest.raises(similarity.EmbeddingUnavailable):
            similarity.embed(["a"])


class TestThrottling:

    @override_settings(
        ACTA_EMBEDDING_URL="http://gw.test:4000/v1",
        ACTA_EMBEDDING_API="",
    )
    def test_a_429_is_waited_out_when_retries_are_allowed(self, monkeypatch):
        import urllib.error

        calls = []
        slept = []

        def _urlopen(request, timeout=None):
            calls.append(request)
            if len(calls) == 1:
                raise urllib.error.HTTPError(request.full_url, 429, "Too Many Requests", {"Retry-After": "3"}, None)
            return FakeResponse(
                {
                    "data": [
                        {"index": 0, "embedding": [1.0, 0.0]},
                    ],
                },
            )

        monkeypatch.setattr(similarity.urllib.request, "urlopen", _urlopen)
        monkeypatch.setattr(similarity.time, "sleep", slept.append)
        assert similarity.embed(["a"], retries=2) == [[1.0, 0.0]]
        assert slept == [3.0]

    @override_settings(
        ACTA_EMBEDDING_URL="http://gw.test:4000/v1",
        ACTA_EMBEDDING_API="",
    )
    def test_the_interactive_path_does_not_wait(self, monkeypatch):
        import urllib.error

        def _urlopen(request, timeout=None):
            raise urllib.error.HTTPError(request.full_url, 429, "Too Many Requests", {}, None)

        monkeypatch.setattr(similarity.urllib.request, "urlopen", _urlopen)
        monkeypatch.setattr(similarity.time, "sleep", lambda s: pytest.fail("slept"))
        with pytest.raises(similarity.EmbeddingUnavailable):
            similarity.embed(["a"])
