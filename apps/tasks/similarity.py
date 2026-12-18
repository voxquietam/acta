"""Semantic neighbours: "something that looks like this already exists".

Acta's tasks are written in Ukrainian, Russian and English at once, often
inside one project, and people search in whichever language they think
in. Substring search cannot cross that gap — ``ILIKE`` will never match
"аудит сегментации сети" against *Network segmentation audit* — so the
text is turned into a vector by a multilingual embedding model and
compared by angle instead of by letters.

The model runs on a host on the network (``ACTA_EMBEDDING_URL``), either
Ollama or an OpenAI-compatible gateway (``ACTA_EMBEDDING_API``); nothing is
loaded into this process. Measured on the production database
(945 tasks, ``bge-m3``): 14 ms to embed one task, 26 ms for a query,
3.9 MB for every vector in the workspace. Of the links people had made
themselves, 70% of ``related`` pairs came back inside the top ten.

Three rules this module keeps:

- **It is optional.** With no URL configured — or with the host down —
  every entry point returns nothing. Creating a task must never fail
  because a side feature could not reach a box on the network.
- **Only like-for-like is compared.** Rows carry the model that built
  them; after a model change the old vectors are invisible rather than
  wrong, until the backfill command rebuilds them.
- **Recurring instances are not neighbours.** A weekly task has dozens of
  identical copies by design; offering them as duplicates would make the
  warning worthless. Production had five "Експорт працівників з ІАС" at
  cosine 1.000, all of them generated.

See ``docs/decisions/0034-task-similarity.md``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from typing import Iterable, Sequence
import urllib.error
import urllib.request

from django.conf import settings
from django.db import transaction
from django.db.models import Count, Max

logger = logging.getLogger(__name__)

#: Longest slice of a description that travels with the title. The model
#: window is far wider (8k tokens), but a long text averages out into a
#: vector that matches nothing in particular; production's 90th percentile
#: description is 379 characters, so this cuts almost nothing.
MAX_TEXT = 2000

#: Texts per HTTP call during a backfill. Keeps one request well under the
#: batch timeout on a host that may be busy with other models.
BATCH = 32

#: Below this cosine two tasks are not worth showing each other. Deliberately
#: low: the caller asks for a handful and the ranking does the work, while a
#: strict threshold would depend on the model's own scale.
#:
#: Both numbers are provisional and want calibrating against real
#: judgements — on bge-m3 a true match has measured anywhere from 0.55 to
#: 0.88, which is why nothing here treats the score as a verdict.
MIN_SCORE = 0.45

#: The create dialog is stricter than the MCP tool: a client reads the
#: titles and discards a bad suggestion for free, whereas a box of three
#: weak guesses under the title field is noise on every keystroke.
HINT_MIN_SCORE = 0.55

#: Suggesting a person is the strictest of the three. Being told the
#: wrong colleague usually does this is worse than being told nothing,
#: so the neighbours have to be close and the person has to recur.
ASSIGNEE_MIN_SCORE = 0.62
ASSIGNEE_MIN_HITS = 2

#: A label on a single neighbour counts when that neighbour is this
#: close. Labels are cheaper to be wrong about than people — ignoring a
#: suggested label costs a glance — and demanding two carriers made the
#: suggestion almost never fire on boards that label sparsely.
LABEL_STRONG_SCORE = 0.8


class EmbeddingUnavailable(RuntimeError):
    """The embedding host could not be reached or refused the request."""


def is_enabled() -> bool:
    """Return whether an embedding host is configured at all."""
    return bool(getattr(settings, "ACTA_EMBEDDING_URL", ""))


def text_for(task) -> str:
    """Return the text that represents ``task`` to the model."""
    description = (task.description or "").strip()
    return f"{task.title}\n{description}".strip()[:MAX_TEXT]


def digest(text: str) -> str:
    """Return the hash recorded alongside a vector to detect edits."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


#: Attempts per HTTP call when the host says "slow down" (429 / 503).
#: Only the batch path retries; a user's request must fail fast instead.
RETRIES = 6

#: Longest single wait between retries, in seconds, whatever the host asks.
MAX_BACKOFF = 60.0


def embed(texts: Sequence[str], *, timeout: float | None = None, retries: int = 0) -> list[list[float]]:
    """Embed every text through the configured host, normalised.

    Args:
        texts: Raw strings to embed.
        timeout: Seconds to wait; defaults to the read timeout.
        retries: Extra attempts per call after a 429 or 503 answer.

    Returns:
        One unit-length vector per input, in the same order.

    Raises:
        EmbeddingUnavailable: No host configured, or it could not be
            reached, or it answered something that is not a vector.
    """
    if not is_enabled():
        raise EmbeddingUnavailable("no embedding host configured")
    if not texts:
        return []

    import numpy as np

    host = settings.ACTA_EMBEDDING_URL.rstrip("/")
    wait = settings.ACTA_EMBEDDING_TIMEOUT if timeout is None else timeout
    openai = api_flavour() == "openai"
    headers = {
        "Content-Type": "application/json",
    }
    api_key = getattr(settings, "ACTA_EMBEDDING_API_KEY", "")
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    vectors: list[list[float]] = []
    for start in range(0, len(texts), BATCH):
        end = start + BATCH
        payload = json.dumps(
            {"model": settings.ACTA_EMBEDDING_MODEL, "input": list(texts[start:end])},
        ).encode()
        request = urllib.request.Request(
            f"{host}/embeddings" if openai else f"{host}/api/embed",
            data=payload,
            headers=headers,
        )
        body = _post(request, wait=wait, retries=retries, host=host)
        raw = _vectors_from(body, openai=openai)
        if not raw or len(raw) != len(texts[start:end]):
            raise EmbeddingUnavailable(f"{host}: answered {len(raw or [])} vectors for {end - start} texts")
        matrix = np.asarray(raw, dtype=np.float32)
        matrix /= np.clip(np.linalg.norm(matrix, axis=1, keepdims=True), 1e-9, None)
        vectors.extend(matrix.tolist())
    return vectors


def _post(request, *, wait: float, retries: int, host: str):
    """Send one embedding request, backing off while the host is throttling.

    Args:
        request: The prepared ``urllib`` request.
        wait: Socket timeout per attempt, in seconds.
        retries: Extra attempts allowed after a 429 or 503.
        host: Base URL, for error messages.

    Returns:
        The decoded JSON body.

    Raises:
        EmbeddingUnavailable: Any other failure, or still throttled after
            the last attempt.
    """
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(request, timeout=wait) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as exc:
            if exc.code not in {429, 503} or attempt == retries:
                raise EmbeddingUnavailable(f"{host}: {exc}") from exc
            delay = _retry_after(exc.headers.get("Retry-After") if exc.headers else None, attempt)
            logger.info("embedding host throttled (%s), retrying in %.1fs", exc.code, delay)
            time.sleep(delay)
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
            raise EmbeddingUnavailable(f"{host}: {exc}") from exc
    raise EmbeddingUnavailable(f"{host}: no attempts made")


def _retry_after(header: str | None, attempt: int) -> float:
    """Return how long to wait before the next attempt.

    Args:
        header: The ``Retry-After`` value in seconds, if the host sent one.
        attempt: Zero-based number of the attempt that just failed.

    Returns:
        Seconds to sleep, capped at :data:`MAX_BACKOFF`.
    """
    try:
        asked = float(header) if header else 0.0
    except ValueError:
        asked = 0.0
    return min(max(asked, 2.0 * 2**attempt), MAX_BACKOFF)


def api_flavour() -> str:
    """Return which wire protocol the embedding host speaks.

    ``ACTA_EMBEDDING_API`` wins when set. Otherwise a URL ending in
    ``/v1`` is taken for an OpenAI-compatible gateway and anything else
    for Ollama, which keeps an old ``.env`` working unchanged.

    Returns:
        ``"openai"`` or ``"ollama"``.
    """
    explicit = (getattr(settings, "ACTA_EMBEDDING_API", "") or "").strip().lower()
    if explicit in {"openai", "ollama"}:
        return explicit
    return "openai" if settings.ACTA_EMBEDDING_URL.rstrip("/").endswith("/v1") else "ollama"


def _vectors_from(body, *, openai: bool) -> list | None:
    """Pull the list of vectors out of a host's JSON answer.

    Args:
        body: Decoded JSON response.
        openai: Whether the body has the OpenAI ``data[]`` shape rather
            than Ollama's ``embeddings``.

    Returns:
        Vectors in input order, or ``None`` when the body has none.
    """
    if not isinstance(body, dict):
        return None
    if not openai:
        return body.get("embeddings")
    data = body.get("data")
    if not isinstance(data, list):
        return None
    try:
        rows = sorted(data, key=lambda row: row.get("index", 0))
        return [row["embedding"] for row in rows]
    except (AttributeError, KeyError, TypeError):
        return None


def store(tasks: Iterable, *, force: bool = False) -> int:
    """Rebuild the stored vectors for ``tasks``; return how many changed.

    Tasks whose text has not changed since their vector was built are
    skipped, so this is cheap to call on a whole project.

    Args:
        tasks: Task instances with ``project__workspace_id`` available.
        force: Rebuild even when the hash and model still match.

    Returns:
        The number of vectors written.

    Raises:
        EmbeddingUnavailable: The host could not be reached.
    """
    import numpy as np

    from apps.tasks.models import TaskEmbedding

    tasks = [task for task in tasks if task.archived_at is None]
    if not tasks:
        return 0
    model = settings.ACTA_EMBEDDING_MODEL
    existing = {row.task_id: row for row in TaskEmbedding.objects.filter(task_id__in=[task.pk for task in tasks])}

    pending = []
    for task in tasks:
        text = text_for(task)
        if not text:
            continue
        row = existing.get(task.pk)
        if not force and row and row.model == model and row.text_hash == digest(text):
            continue
        pending.append((task, text))
    if not pending:
        return 0

    vectors = embed(
        [text for _, text in pending],
        timeout=settings.ACTA_EMBEDDING_BATCH_TIMEOUT,
        retries=RETRIES,
    )
    written = 0
    touched = set()
    for (task, text), vector in zip(pending, vectors):
        packed = np.asarray(vector, dtype=np.float32).tobytes()
        TaskEmbedding.objects.update_or_create(
            task=task,
            defaults={
                "workspace_id": task.project.workspace_id,
                "vector": packed,
                "dimensions": len(vector),
                "model": model,
                "text_hash": digest(text),
            },
        )
        written += 1
        touched.add(task.project.workspace_id)
    for workspace_id in touched:
        _CACHE.pop(workspace_id, None)
    return written


def schedule(task) -> None:
    """Queue a rebuild of one task's vector, after the transaction commits.

    The embedding host is a network hop and the caller is usually a web
    request, so the work goes to django-q exactly the way Telegram
    delivery does. Nothing is queued when the feature is off.
    """
    if not is_enabled():
        return

    def _enqueue():
        from django_q.tasks import async_task

        async_task("apps.tasks.similarity.rebuild_one", task.pk)

    transaction.on_commit(_enqueue)


def rebuild_one(task_id: int) -> None:
    """django-q entry point — rebuild one task's vector by id.

    Top-level so django-q can resolve the dotted path, and best-effort:
    a task deleted between enqueue and pickup, or an unreachable host,
    must not turn into a failed job that someone has to look at.
    """
    from apps.tasks.models import Task

    task = Task.objects.select_related("project").filter(pk=task_id).first()
    if task is None:
        return
    try:
        store([task])
    except EmbeddingUnavailable as exc:
        logger.warning("embedding unavailable for task %s: %s", task_id, exc)


# ---- reading -------------------------------------------------------------

#: One matrix per workspace, kept between requests. Rebuilt when the row
#: count or the newest ``updated_at`` moves, which one cheap aggregate
#: answers — far cheaper than shipping 4 MB of vectors on every keystroke
#: in the create dialog.
_CACHE: dict[int, tuple[tuple, list[int], object]] = {}


def _stamp(workspace_id: int) -> tuple:
    """Return a cheap fingerprint of a workspace's stored vectors."""
    from apps.tasks.models import TaskEmbedding

    row = TaskEmbedding.objects.filter(
        workspace_id=workspace_id,
        model=settings.ACTA_EMBEDDING_MODEL,
    ).aggregate(n=Count("id"), last=Max("updated_at"))
    return (row["n"], row["last"])


def _matrix(workspace_id: int):
    """Return ``(task_ids, matrix)`` for a workspace, from cache when fresh."""
    import numpy as np

    from apps.tasks.models import Task, TaskEmbedding

    stamp = _stamp(workspace_id)
    cached = _CACHE.get(workspace_id)
    if cached and cached[0] == stamp:
        return cached[1], cached[2]

    rows = list(
        TaskEmbedding.objects.filter(
            workspace_id=workspace_id,
            model=settings.ACTA_EMBEDDING_MODEL,
            task__archived_at__isnull=True,
            # A recurring rule stamps out identical copies by design; they
            # are not duplicates of each other and must not be offered.
            task__recurrence__isnull=True,
            # An epic describes a body of work rather than a piece of it,
            # so it reads as a near-duplicate of everything inside it.
            # "Does this already exist" is a question about tasks; "which
            # epic does this belong to" is a different feature.
            task__kind=Task.KIND_TASK,
        ).values_list("task_id", "vector", "dimensions")
    )
    if not rows:
        empty = np.zeros((0, 0), dtype=np.float32)
        _CACHE[workspace_id] = (stamp, [], empty)
        return [], empty

    width = rows[0][2]
    ids = [task_id for task_id, _, dims in rows if dims == width]
    matrix = np.vstack(
        [np.frombuffer(vector, dtype="<f4") for _, vector, dims in rows if dims == width],
    )
    _CACHE[workspace_id] = (stamp, ids, matrix)
    return ids, matrix


def neighbours_of_text(
    text: str,
    *,
    workspace_id: int,
    limit: int = 5,
    exclude_ids: Sequence[int] = (),
    min_score: float = MIN_SCORE,
) -> list[tuple[int, float]]:
    """Return ``(task_id, score)`` for the tasks closest to ``text``.

    Returns an empty list when the feature is off, the host is
    unreachable, or the workspace has no vectors yet — every caller
    treats "no neighbours" and "no answer" the same way, because there is
    nothing useful to tell a user about an embedding host.
    """
    import numpy as np

    text = (text or "").strip()
    if not text or not is_enabled():
        return []
    try:
        query = embed([text[:MAX_TEXT]])[0]
    except EmbeddingUnavailable as exc:
        logger.info("similarity lookup skipped: %s", exc)
        return []

    return _rank(
        np.asarray(query, dtype=np.float32),
        workspace_id=workspace_id,
        limit=limit,
        exclude_ids=exclude_ids,
        min_score=min_score,
    )


def _rank(query, *, workspace_id: int, limit: int, exclude_ids: Sequence[int], min_score: float):
    """Score one vector against a workspace's matrix and take the top of it."""
    import numpy as np

    ids, matrix = _matrix(workspace_id)
    if not ids or matrix.shape[1] != len(query):
        return []

    scores = matrix @ query
    skip = set(exclude_ids)
    order = np.argsort(-scores)[: limit + len(skip)]
    found = []
    for position in order:
        task_id = ids[int(position)]
        score = float(scores[int(position)])
        if task_id in skip or score < min_score:
            continue
        found.append((task_id, score))
        if len(found) >= limit:
            break
    return found


def labels_of(
    found: Sequence[tuple[int, float]],
    *,
    limit: int = 3,
    skip_label_ids: Sequence[int] = (),
) -> list[tuple[int, int]]:
    """Return ``(label_id, how many)`` for the labels the neighbours carry.

    Only the close end of the list counts, as in :func:`assignees_of`,
    but the bar is lower in one specific way: a label qualifies either by
    appearing on two neighbours or by sitting on a single one that is
    very close (:data:`LABEL_STRONG_SCORE`). Being handed the wrong label
    costs a glance; being handed none because the board labels sparsely
    costs the whole feature.

    Labels the task already carries are passed in as ``skip_label_ids``
    rather than filtered afterwards, so the limit is spent on useful rows.
    """
    from apps.tasks.models import Task

    close = {task_id: score for task_id, score in found if score >= ASSIGNEE_MIN_SCORE}
    if not close:
        return []
    skip = set(skip_label_ids)
    counts: dict[int, int] = {}
    best: dict[int, float] = {}
    rows = Task.labels.through.objects.filter(task_id__in=close).values_list("task_id", "label_id")
    for task_id, label_id in rows:
        if label_id in skip:
            continue
        counts[label_id] = counts.get(label_id, 0) + 1
        best[label_id] = max(best.get(label_id, 0.0), close[task_id])
    ranked = sorted(
        (
            (label_id, hits)
            for label_id, hits in counts.items()
            if hits >= ASSIGNEE_MIN_HITS or best[label_id] >= LABEL_STRONG_SCORE
        ),
        # Shared by several neighbours first, then by how close the best
        # carrier was — a label two tasks agree on beats one lucky match.
        key=lambda pair: (-pair[1], -best[pair[0]]),
    )
    return ranked[:limit]


def stored_vector(task):
    """Return ``task``'s own vector if it is current, else ``None``.

    An existing task has already been through the model, so asking for
    its neighbours should cost no round trip at all — which matters,
    because the task page asks on every load.
    """
    import numpy as np

    row = getattr(task, "embedding", None)
    if row is None or row.model != settings.ACTA_EMBEDDING_MODEL:
        return None
    if row.text_hash != digest(text_for(task)):
        return None
    return np.frombuffer(row.vector, dtype="<f4")


def neighbours_of_task(task, *, limit: int = 5, min_score: float = MIN_SCORE) -> list[tuple[int, float]]:
    """Return the tasks closest to ``task``, itself excluded."""
    vector = stored_vector(task)
    if vector is not None:
        return _rank(
            vector,
            workspace_id=task.project.workspace_id,
            limit=limit,
            exclude_ids=[task.pk],
            min_score=min_score,
        )
    return neighbours_of_text(
        text_for(task),
        workspace_id=task.project.workspace_id,
        limit=limit,
        exclude_ids=[task.pk],
        min_score=min_score,
    )


def stored_neighbours_of_task(task, *, limit: int = 5, min_score: float = MIN_SCORE) -> list[tuple[int, float]]:
    """Return the tasks closest to ``task`` without ever calling the model.

    For pages that render on every open (the task page and modal): a task
    whose vector is missing or stale would otherwise wait on the embedding
    host inside the request, up to ``ACTA_EMBEDDING_TIMEOUT``. Such a task
    gets no suggestions this time and a rebuild is queued, so the next
    open has them.

    Args:
        task: The task whose neighbours to find.
        limit: Most neighbours to return.
        min_score: Lowest similarity worth returning.

    Returns:
        ``(task_id, score)`` pairs, best first; empty when the task has no
        current vector.
    """
    if not is_enabled():
        return []
    vector = stored_vector(task)
    if vector is None:
        schedule(task)
        return []
    return _rank(
        vector,
        workspace_id=task.project.workspace_id,
        limit=limit,
        exclude_ids=[task.pk],
        min_score=min_score,
    )


def likely_assignees(task, *, limit: int = 2, pool: int = 12) -> list[tuple[int, int]]:
    """Return ``(user_id, how many)`` for the people who do work like this.

    Derived from who the near neighbours were given to. One shared
    assignee on one similar task is a coincidence, so a person has to
    appear at least twice before they are worth suggesting, and the
    neighbours themselves are taken at a stricter cut than the board
    uses — a wrong name next to someone's work is more annoying than no
    name at all.

    Args:
        task: The task being assigned.
        limit: How many people to return, most frequent first.
        pool: How many neighbours to count over.

    Returns:
        ``(user_id, count)`` pairs, or an empty list when nothing is
        frequent enough to mean anything.
    """
    found = neighbours_of_task(task, limit=pool, min_score=ASSIGNEE_MIN_SCORE)
    return assignees_of(found, limit=limit, skip_user_id=task.assignee_id)


def assignees_of(
    found: Sequence[tuple[int, float]],
    *,
    limit: int = 2,
    skip_user_id: int | None = None,
) -> list[tuple[int, int]]:
    """Count who owns the tasks in ``found`` and return the recurring names.

    Split out from :func:`likely_assignees` because the create dialog has
    no task yet: it already holds the neighbours of what is being typed
    and must not pay for a second lookup to ask who usually takes them.
    Pairs below :data:`ASSIGNEE_MIN_SCORE` are dropped here rather than
    by the caller, so every entry point applies the same stricter cut.
    """
    from apps.tasks.models import Task

    close = [task_id for task_id, score in found if score >= ASSIGNEE_MIN_SCORE]
    if not close:
        return []
    counts: dict[int, int] = {}
    rows = Task.objects.work().filter(pk__in=close, assignee__isnull=False).values_list("assignee_id", flat=True)
    for assignee_id in rows:
        counts[assignee_id] = counts.get(assignee_id, 0) + 1
    ranked = sorted(
        ((user_id, hits) for user_id, hits in counts.items() if hits >= ASSIGNEE_MIN_HITS and user_id != skip_user_id),
        key=lambda pair: -pair[1],
    )
    return ranked[:limit]


# ---- keeping the vectors current -----------------------------------------

#: Saving a task is not the same as changing what it says. A kanban drag
#: writes ``status`` and ``order`` twenty times a minute; re-queueing a
#: vector for each of those would fill the worker queue with jobs whose
#: only outcome is "the hash still matches".
TEXT_FIELDS = {"title", "description"}


def on_task_saved(sender, instance, created, update_fields=None, **kwargs):
    """Queue a rebuild when a task's text may have changed.

    Connected in :class:`apps.tasks.apps.TasksConfig`. A save that names
    its ``update_fields`` and touches neither the title nor the
    description is ignored; anything else goes to the worker, which skips
    the HTTP call itself if the text turns out to be unchanged.
    """
    if not is_enabled() or instance.archived_at is not None:
        return
    if not created and update_fields is not None and not (set(update_fields) & TEXT_FIELDS):
        return
    schedule(instance)


def neighbours_with_reason(
    text: str,
    *,
    workspace_id: int,
    limit: int = 5,
    exclude_ids: Sequence[int] = (),
    min_score: float = MIN_SCORE,
) -> tuple[list[tuple[int, float]], str | None]:
    """Return neighbours, and why the meaning side could not answer.

    :func:`neighbours_of_text` swallows every failure, which is right for
    a box of suggestions nobody promised. A duplicate check is a promise,
    and a caller told "nothing matched" by a search that never ran will
    file the duplicate. So this reports the failure instead of hiding it
    — and reports it even when something *was* found another way, since
    half a check is not a check.

    Args:
        text: What to look for.
        workspace_id: The workspace to search.
        limit: Most neighbours to return.
        exclude_ids: Tasks to leave out.
        min_score: Cosine below which two tasks are not worth showing.

    Returns:
        ``(neighbours, reason)``. ``reason`` is ``None`` when the
        comparison genuinely ran.
    """
    import numpy as np

    text = (text or "").strip()
    if not text:
        return [], None
    if not is_enabled():
        return [], "This Acta has no embedding host configured, so nothing was compared by meaning."
    try:
        query = embed([text[:MAX_TEXT]])[0]
    except EmbeddingUnavailable as exc:
        logger.warning("similarity host unreachable: %s", exc)
        return [], (
            "The embedding host did not answer, so nothing was compared by meaning. "
            "This is not an answer about duplicates — treat that half as unknown."
        )
    found = _rank(
        np.asarray(query, dtype=np.float32),
        workspace_id=workspace_id,
        limit=limit,
        exclude_ids=exclude_ids,
        min_score=min_score,
    )
    if found:
        return found, None
    return [], _no_vectors_reason(workspace_id)


def _no_vectors_reason(workspace_id: int) -> str | None:
    """Return why a workspace has nothing to compare against, if so.

    Args:
        workspace_id: The workspace that came back empty.

    Returns:
        A sentence, or ``None`` when vectors exist and nothing was close.
    """
    from apps.tasks.models import TaskEmbedding

    vectors = TaskEmbedding.objects.filter(workspace_id=workspace_id)
    if vectors.filter(model=settings.ACTA_EMBEDDING_MODEL).exists():
        return None
    if vectors.exists():
        # Vectors exist under another model's name: the setting changed
        # and the old ones can no longer be compared against the new one.
        return (
            f"No vectors for model {settings.ACTA_EMBEDDING_MODEL!r} in this workspace, though vectors from "
            "another model are stored. Re-run 'manage.py backfill_embeddings' after a model change."
        )
    return (
        "This workspace has no vectors yet, so nothing was compared by meaning. Run "
        "'manage.py backfill_embeddings' (and check the worker that builds them is running)."
    )


def close_pairs(
    workspace_id: int,
    *,
    among: dict[int, int],
    min_score: float,
    limit: int,
    skip: set[tuple[int, int]] | None = None,
) -> list[tuple[int, int, float]]:
    """Return the closest pairs of tasks that sit in different projects.

    Reads only stored vectors — never calls the embedding host — so it is
    safe from a background job and cheap enough for a dashboard card.

    Args:
        workspace_id: Workspace whose vectors to use.
        among: ``task id -> project id`` of the tasks to pair up; tasks
            without a stored vector are left out.
        min_score: Lowest similarity worth returning.
        limit: Most pairs to return.
        skip: ``(low id, high id)`` pairs already linked, left out.

    Returns:
        ``(task id, task id, score)``, best first, lower id first.
    """
    import numpy as np

    if not among or not is_enabled():
        return []
    ids, matrix = _matrix(workspace_id)
    picked = [(position, task_id) for position, task_id in enumerate(ids) if task_id in among]
    if len(picked) < 2:
        return []
    rows = matrix[[position for position, _ in picked]]
    task_ids = [task_id for _, task_id in picked]
    scores = rows @ rows.T
    np.fill_diagonal(scores, -1.0)
    skip = skip or set()
    found = []
    flat = np.argsort(-scores, axis=None)
    for index in flat:
        i, j = divmod(int(index), len(task_ids))
        if i >= j:
            continue
        score = float(scores[i, j])
        if score < min_score:
            break
        a, b = sorted((task_ids[i], task_ids[j]))
        if among[a] == among[b] or (a, b) in skip:
            continue
        found.append((a, b, score))
        if len(found) >= limit:
            break
    return found
