"""End-to-end tests for the ``create_task`` web endpoint.

Covers GET (form rendering with pre-fills) and POST (validation,
membership enforcement, activity event, HTMX redirect).
"""

import datetime
import json

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

import pytest

from apps.activity.models import ActivityLog
from apps.attachments.models import Attachment
from apps.attachments.tests.factories import png_upload, text_upload
from apps.cycles.services import current_cycle, ensure_cycles
from apps.labels.tests.factories import LabelFactory
from apps.projects.tests.factories import ProjectFactory
from apps.tasks.models import Task
from apps.tasks.tests.factories import TaskFactory
from apps.workspaces.tests.factories import WorkspaceFactory, WorkspaceMemberFactory


@pytest.fixture
def setup(db):
    """Workspace + project + member user fixture."""
    ws = WorkspaceFactory()
    project = ProjectFactory(workspace=ws)
    return ws, project, ws.owner


def rail_of(body):
    """Return the rail payload embedded in a rendered dialog.

    The rail is drawn from one ``json_script`` rather than from markup
    (eleven rows of members and labels would be most of the dialog's
    weight), so a pre-fill test asserts on the payload — that is what the
    user ends up seeing.
    """
    import re

    match = re.search(r'<script id="create-task-data" type="application/json">(.*?)</script>', body, re.S)
    assert match, "the dialog carries no rail payload"
    return json.loads(match.group(1))


def field_of(body, key):
    """Return one rail field from a rendered dialog's payload."""
    data = rail_of(body)
    return next((f for f in data["fields"] if f["key"] == key), None)


def picked(field):
    """Return the values currently on in a rail field."""
    return [o["v"] for o in field["options"] if o["on"]]


@pytest.mark.django_db
class TestCreateTaskGet:
    """GET ``/tasks/new/`` renders the modal with pre-fills."""

    def test_renders_form_for_member(self, client, setup):
        ws, project, user = setup
        client.force_login(user)
        resp = client.get(reverse("web:create_task"))
        assert resp.status_code == 200
        body = resp.content.decode()
        assert "New task" in body
        # Project should appear as an option.
        assert project.slug_prefix in body

    def test_project_prefill_selects_dropdown(self, client, setup):
        ws, project, user = setup
        client.force_login(user)
        resp = client.get(reverse("web:create_task"), {"project": project.slug_prefix})
        data = rail_of(resp.content.decode())
        # The header combobox starts on the pre-filled project.
        assert data["project"]["v"] == project.slug_prefix

    def test_invalid_status_prefill_falls_back_to_planned(self, client, setup):
        ws, project, user = setup
        client.force_login(user)
        resp = client.get(reverse("web:create_task"), {"status": "garbage"})
        # ``planned`` is the default backlog status (Vox: status default
        # = Planned everywhere except the kanban + which passes ?status=).
        assert picked(field_of(resp.content.decode(), "status")) == ["planned"]

    def test_assignee_prefills_to_current_user(self, client, setup):
        """When the logged-in user is a member of the selected project's
        workspace, the form pre-selects them as assignee."""
        ws, project, user = setup
        client.force_login(user)
        resp = client.get(reverse("web:create_task"))
        assert picked(field_of(resp.content.decode(), "assignee")) == [str(user.id)]

    def test_unauthenticated_redirects(self, client):
        resp = client.get(reverse("web:create_task"))
        assert resp.status_code in (302, 301)

    def test_guard_panel_when_no_accessible_projects(self, client):
        """User whose active workspace has no projects sees a guard panel
        with a "Create project" CTA instead of the (dead-end) task form."""
        ws = WorkspaceFactory()
        # ``ws.owner`` is the only member; no projects yet.
        client.force_login(ws.owner)
        resp = client.get(reverse("web:create_task"))
        assert resp.status_code == 200
        body = resp.content.decode()
        # Guard copy + CTA must be present.
        assert "Create a project first" in body or "Tasks live inside projects" in body
        assert reverse("web:create_project") in body
        # The task form fields must NOT render — no project picker, no
        # title input, no description editor.
        assert 'name="title"' not in body
        assert "data-description-editor" not in body
        assert 'name="project"' not in body

    def test_title_prefilled_from_querystring(self, client, setup):
        """``?title=`` survives the project-switch HTMX re-render."""
        _, _, user = setup
        client.force_login(user)
        resp = client.get(reverse("web:create_task"), {"title": "Carry me"})
        assert b'value="Carry me"' in resp.content

    def test_description_prefilled_from_querystring(self, client, setup):
        """Description value lands in the hidden editor-output input AND
        the TipTap source textarea so the editor seeds with it."""
        _, _, user = setup
        client.force_login(user)
        resp = client.get(
            reverse("web:create_task"),
            {"description": "**bold** text"},
        )
        body = resp.content.decode()
        # Hidden input form-submit carrier.
        assert 'value="**bold** text"' in body
        # TipTap source textarea (HTML-escaped between tags).
        assert "**bold** text" in body

    def test_priority_prefilled_from_querystring(self, client, setup):
        _, _, user = setup
        client.force_login(user)
        resp = client.get(reverse("web:create_task"), {"priority": "2"})
        assert picked(field_of(resp.content.decode(), "priority")) == ["2"]

    def test_invalid_priority_falls_back_to_no_priority(self, client, setup):
        _, _, user = setup
        client.force_login(user)
        resp = client.get(reverse("web:create_task"), {"priority": "abc"})
        # No crash — page renders with priority 0 selected.
        assert resp.status_code == 200

    def test_due_date_prefilled_from_querystring(self, client, setup):
        _, _, user = setup
        client.force_login(user)
        resp = client.get(reverse("web:create_task"), {"due_date": "2026-12-31"})
        assert field_of(resp.content.decode(), "due")["value"] == "2026-12-31"

    def test_assignee_preserved_when_member_of_new_project(self, client, setup):
        """When the assignee is in the newly-picked project's workspace,
        their id stays selected — typical project-switch flow."""
        ws, project, user = setup
        client.force_login(user)
        resp = client.get(
            reverse("web:create_task"),
            {"project": project.slug_prefix, "assignee": str(user.id)},
        )
        assert picked(field_of(resp.content.decode(), "assignee")) == [str(user.id)]

    def test_assignee_dropped_when_not_in_new_workspace(self, client, setup):
        """If the assignee isn't a member of the new project's workspace,
        the pre-fill silently drops it (submit would 400 otherwise)."""
        ws, project, user = setup
        # Foreign workspace + user who's only in that one.
        from apps.workspaces.tests.factories import WorkspaceFactory

        foreign_ws = WorkspaceFactory()
        client.force_login(user)
        resp = client.get(
            reverse("web:create_task"),
            {"project": project.slug_prefix, "assignee": str(foreign_ws.owner.id)},
        )
        body = resp.content.decode()
        # The foreign user's id is NOT a member of ``ws`` so it can't be
        # the selected option. The fallback (current user, who *is* a
        # member) takes the selection instead.
        # Just sanity-check no crash + the foreign id isn't selected.
        assert resp.status_code == 200
        # foreign user not in members list at all, so won't appear as
        # ``selected``.
        assert f'value="{foreign_ws.owner.id}" selected' not in body

    def test_labels_preserved_for_workspace(self, client, setup):
        """Labels from the project's workspace stay pre-checked."""
        ws, project, user = setup
        from apps.labels.tests.factories import LabelFactory

        label = LabelFactory(workspace=ws)
        client.force_login(user)
        resp = client.get(
            reverse("web:create_task"),
            {"project": project.slug_prefix, "labels": str(label.id)},
        )
        # The rail row starts with that label on, so it is a chip in the
        # row and a tick in the popover.
        assert picked(field_of(resp.content.decode(), "labels")) == [str(label.id)]


@pytest.mark.django_db
class TestCreateTaskPost:
    """POST creates the task, logs an event, and tells HTMX to redirect."""

    def test_minimal_form_creates_task(self, client, setup):
        """Default flow: no ``open_after_create`` flag → 204 + HX-Trigger.

        The status defaults to ``planned`` (backlog) per the post-rework
        product spec; clients pre-fill ``?status=`` from the kanban
        column when they want the new task to land in something else.
        """
        ws, project, user = setup
        client.force_login(user)
        resp = client.post(
            reverse("web:create_task"),
            data={"project": project.slug_prefix, "title": "First task"},
            HTTP_HX_CURRENT_URL="http://localhost:8001/tasks/?view=kanban",
        )
        assert resp.status_code == 204
        # ``open_after_create`` defaults off → no full-page HX-Redirect. The
        # response is a 204 carrying everything on the immediate ``HX-Trigger``;
        # the new card is inserted client-side from the ``acta:card-insert``
        # payload (best-effort — a missing column is a no-op), so the modal
        # always closes and the loader always clears regardless of the
        # current DOM. No server-driven swap → no ``HX-Retarget``.
        assert "HX-Redirect" not in resp.headers
        assert "HX-Retarget" not in resp.headers
        assert "HX-Trigger-After-Settle" not in resp.headers
        trigger = json.loads(resp.headers.get("HX-Trigger", "{}"))
        assert "acta:toast" in trigger
        assert "acta:task-created" in trigger
        card = trigger["acta:card-insert"]
        assert card["target"] == f"#kanban-col-{Task.STATUS_PLANNED}"
        assert card["position"] == "beforeend"
        assert "data-kanban-card" in card["html"]
        # ``acta:task-created`` empties ``#modal-root`` (detaching the form),
        # so it must be the LAST key — the insert has to run while the form
        # is still attached and before the column recount keys off it.
        keys = list(trigger.keys())
        assert keys[-1] == "acta:task-created"
        assert keys.index("acta:card-insert") < keys.index("acta:task-created")
        task = Task.objects.get(project=project, title="First task")
        assert task.reporter == user
        assert task.status == Task.STATUS_PLANNED

    def test_table_view_inserts_table_row(self, client, setup):
        """``HX-Current-URL?view=table`` → ``acta:card-insert`` with a ``<tr>``.

        View-aware routing — the form has no idea which surface (kanban /
        table / etc.) the user is on; htmx tells us via ``HX-Current-URL``
        and the server picks the right template + insert target.
        """
        _ws, project, user = setup
        client.force_login(user)
        resp = client.post(
            reverse("web:create_task"),
            data={"project": project.slug_prefix, "title": "Row task"},
            HTTP_HX_CURRENT_URL="http://localhost:8001/tasks/?view=table",
        )
        assert resp.status_code == 204
        assert "HX-Retarget" not in resp.headers
        assert "HX-Trigger-After-Settle" not in resp.headers
        trigger = json.loads(resp.headers.get("HX-Trigger", "{}"))
        assert "acta:task-created" in trigger
        card = trigger["acta:card-insert"]
        assert card["target"] == "#task-table-body"
        assert card["position"] == "beforeend"
        assert card["task_id"] == Task.objects.get(title="Row task").id
        assert "html" not in card

    def test_list_view_skips_swap_but_keeps_toast(self, client, setup):
        """``?view=list`` → 204 + toast + ``acta:list-insert-row`` payload.

        The list panel pre-renders every axis, so a single insert target
        can't reach all of them. The client-side handler in ``acta.js``
        listens for ``acta:list-insert-row`` and injects the pre-rendered
        row into the matching section per axis.
        """
        _ws, project, user = setup
        client.force_login(user)
        resp = client.post(
            reverse("web:create_task"),
            data={"project": project.slug_prefix, "title": "List task"},
            HTTP_HX_CURRENT_URL="http://localhost:8001/tasks/?view=list",
        )
        assert resp.status_code == 204
        assert "HX-Retarget" not in resp.headers
        trigger_raw = resp.headers.get("HX-Trigger", "")
        assert "acta:toast" in trigger_raw
        assert "acta:task-created" in trigger_raw
        assert "acta:card-insert" not in trigger_raw
        assert "HX-Trigger-After-Settle" not in resp.headers
        # List view also ships row HTML + per-axis section keys so the
        # client can insert the new row without a panel refetch.
        trigger = json.loads(trigger_raw)
        assert "acta:list-insert-row" in trigger
        list_insert = trigger["acta:list-insert-row"]
        assert list_insert["row_html"].lstrip().startswith("<")
        keys = list_insert["section_keys"]
        # status axis is stable — always resolves to the new task's status.
        # ``_create_task_post`` defaults missing status to ``planned`` (the
        # form's status field stays empty when the user doesn't pick one).
        assert keys["status"] == "planned"

    def test_timeline_view_skips_swap_no_list_insert(self, client, setup):
        """``?view=timeline`` / ``?view=backlog`` → toast-only, no list payload."""
        _ws, project, user = setup
        client.force_login(user)
        resp = client.post(
            reverse("web:create_task"),
            data={"project": project.slug_prefix, "title": "T task"},
            HTTP_HX_CURRENT_URL="http://localhost:8001/tasks/?view=timeline",
        )
        assert resp.status_code == 204
        trigger = json.loads(resp.headers.get("HX-Trigger", "{}"))
        assert "acta:list-insert-row" not in trigger
        assert "acta:task-created" in trigger

    def test_backlog_panel_with_table_view_is_toast_only(self, client, setup):
        """``?view=table&panel=backlog`` must NOT emit a table-body insert.

        Regression: the backlog tab can render as a table (``?view=table``),
        but ``#task-table-body`` only exists on the real table panel — not
        inside the backlog panel. Keying the insert off ``view`` there would
        aim ``acta:card-insert`` at a DOM node that isn't on screen. The
        active *panel* must win: backlog → toast-only, no card-insert (the
        modal still closes on the immediate ``acta:task-created``).
        """
        _ws, project, user = setup
        client.force_login(user)
        resp = client.post(
            reverse("web:create_task"),
            data={"project": project.slug_prefix, "title": "Backlog task"},
            HTTP_HX_CURRENT_URL="http://localhost:8001/tasks/?view=table&panel=backlog",
        )
        assert resp.status_code == 204
        assert "HX-Retarget" not in resp.headers
        assert "HX-Trigger-After-Settle" not in resp.headers
        trigger = json.loads(resp.headers.get("HX-Trigger", "{}"))
        assert "acta:task-created" in trigger
        assert "acta:card-insert" not in trigger

    def test_non_board_page_is_toast_only(self, client, setup):
        """Creating from the dashboard (or any non-board page) is toast-only.

        Regression: the dashboard / inbox / settings have no kanban column,
        table body, or list axis to insert into. Defaulting to a kanban
        insert there would aim ``acta:card-insert`` at ``#kanban-col-…``
        which isn't on screen. Non-board pages must be toast-only: 204,
        modal-close on the immediate ``acta:task-created``, no card-insert.
        """
        _ws, project, user = setup
        client.force_login(user)
        resp = client.post(
            reverse("web:create_task"),
            data={"project": project.slug_prefix, "title": "Dashboard task"},
            HTTP_HX_CURRENT_URL="http://localhost:8001/",
        )
        assert resp.status_code == 204
        assert "HX-Retarget" not in resp.headers
        assert "HX-Trigger-After-Settle" not in resp.headers
        trigger = json.loads(resp.headers.get("HX-Trigger", "{}"))
        assert "acta:task-created" in trigger
        assert "acta:card-insert" not in trigger

    def test_open_after_create_navigates_boosted(self, client, setup):
        ws, project, user = setup
        client.force_login(user)
        resp = client.post(
            reverse("web:create_task"),
            data={
                "project": project.slug_prefix,
                "title": "Open me",
                "open_after_create": "1",
            },
        )
        assert resp.status_code in (200, 204)
        # Boosted client-side nav (no full-page HX-Redirect) + modal close.
        assert "HX-Redirect" not in resp.headers
        loc = resp.headers["HX-Location"]
        task = Task.objects.get(title="Open me")
        assert task.project.slug_prefix in loc
        assert str(task.number) in loc
        assert "#app-content" in loc
        # HX-Boosted so the GET returns the full shell (with #app-content),
        # not the inner partial — otherwise the swap lands empty.
        assert "HX-Boosted" in loc
        # ``open_after_create=on`` navigates away (HX-Location); the modal-close
        # event lives in plain ``HX-Trigger`` here because there's no settle to
        # wait on — we're leaving the page.
        assert "acta:task-created" in resp.headers.get("HX-Trigger", "")

    def test_creates_activity_event(self, client, setup):
        ws, project, user = setup
        client.force_login(user)
        client.post(
            reverse("web:create_task"),
            data={"project": project.slug_prefix, "title": "Logged"},
        )
        task = Task.objects.get(title="Logged")
        events = ActivityLog.objects.filter(target_id=task.id, event_type="task.created")
        assert events.count() == 1
        assert events.first().actor_id == user.id

    def test_full_form_persists_every_field(self, client, setup):
        ws, project, user = setup
        label = LabelFactory(workspace=ws)
        client.force_login(user)
        resp = client.post(
            reverse("web:create_task"),
            data={
                "project": project.slug_prefix,
                "title": "Big task",
                "description": "details here",
                "status": Task.STATUS_IN_PROGRESS,
                "priority": Task.HIGH,
                "due_date": "2026-06-01",
                "assignee": user.id,
                "labels": [label.id],
            },
        )
        assert resp.status_code in (200, 204)
        task = Task.objects.get(title="Big task")
        assert task.description == "details here"
        assert task.status == Task.STATUS_IN_PROGRESS
        assert task.priority == Task.HIGH
        assert task.due_date == datetime.date(2026, 6, 1)
        assert task.assignee_id == user.id
        assert set(task.labels.values_list("id", flat=True)) == {label.id}

    def test_in_progress_create_stamps_start_date(self, client, setup):
        # A task born in-progress never passes through the status transition
        # that sets start_date, so the create path must stamp it (the timeline
        # needs a start to draw the bar).
        ws, project, user = setup
        client.force_login(user)
        client.post(
            reverse("web:create_task"),
            data={"project": project.slug_prefix, "title": "Started now", "status": Task.STATUS_IN_PROGRESS},
        )
        task = Task.objects.get(title="Started now")
        assert task.start_date == timezone.localdate()

    def test_planned_create_leaves_start_date_unset(self, client, setup):
        ws, project, user = setup
        client.force_login(user)
        client.post(
            reverse("web:create_task"),
            data={"project": project.slug_prefix, "title": "Backlog item", "status": Task.STATUS_PLANNED},
        )
        task = Task.objects.get(title="Backlog item")
        assert task.start_date is None

    def test_rejects_empty_title(self, client, setup):
        ws, project, user = setup
        client.force_login(user)
        resp = client.post(
            reverse("web:create_task"),
            data={"project": project.slug_prefix, "title": "   "},
        )
        assert resp.status_code == 400
        assert not Task.objects.filter(project=project).exists()

    def test_rejects_missing_project(self, client, setup):
        ws, project, user = setup
        client.force_login(user)
        resp = client.post(reverse("web:create_task"), data={"title": "no project"})
        assert resp.status_code == 400

    def test_foreign_project_returns_404(self, client, setup):
        """A project the user doesn't belong to is invisible — 404, not 403."""
        _, _, user = setup
        other_ws = WorkspaceFactory()
        other_project = ProjectFactory(workspace=other_ws)
        client.force_login(user)
        resp = client.post(
            reverse("web:create_task"),
            data={"project": other_project.slug_prefix, "title": "sneaky"},
        )
        assert resp.status_code == 404
        assert not Task.objects.filter(project=other_project).exists()

    def test_assignee_must_be_workspace_member(self, client, setup):
        ws, project, user = setup
        outsider = WorkspaceFactory().owner
        client.force_login(user)
        resp = client.post(
            reverse("web:create_task"),
            data={
                "project": project.slug_prefix,
                "title": "x",
                "assignee": outsider.id,
            },
        )
        assert resp.status_code == 400
        assert not Task.objects.filter(project=project).exists()

    def test_assignee_who_is_workspace_member_is_accepted(self, client, setup):
        ws, project, user = setup
        teammate = WorkspaceMemberFactory(workspace=ws).user
        client.force_login(user)
        resp = client.post(
            reverse("web:create_task"),
            data={
                "project": project.slug_prefix,
                "title": "x",
                "assignee": teammate.id,
            },
        )
        assert resp.status_code in (200, 204)
        task = Task.objects.get(title="x")
        assert task.assignee_id == teammate.id

    def test_invalid_status_rejected(self, client, setup):
        ws, project, user = setup
        client.force_login(user)
        resp = client.post(
            reverse("web:create_task"),
            data={"project": project.slug_prefix, "title": "x", "status": "bogus"},
        )
        assert resp.status_code == 400

    def test_invalid_priority_rejected(self, client, setup):
        ws, project, user = setup
        client.force_login(user)
        resp = client.post(
            reverse("web:create_task"),
            data={"project": project.slug_prefix, "title": "x", "priority": "9"},
        )
        assert resp.status_code == 400

    def test_invalid_due_date_rejected(self, client, setup):
        ws, project, user = setup
        client.force_login(user)
        resp = client.post(
            reverse("web:create_task"),
            data={"project": project.slug_prefix, "title": "x", "due_date": "not a date"},
        )
        assert resp.status_code == 400

    def test_foreign_workspace_label_rejected(self, client, setup):
        ws, project, user = setup
        foreign_label = LabelFactory(workspace=WorkspaceFactory())
        client.force_login(user)
        resp = client.post(
            reverse("web:create_task"),
            data={
                "project": project.slug_prefix,
                "title": "x",
                "labels": [foreign_label.id],
            },
        )
        assert resp.status_code == 400
        assert not Task.objects.filter(project=project).exists()

    def test_title_max_length_enforced(self, client, setup):
        ws, project, user = setup
        client.force_login(user)
        resp = client.post(
            reverse("web:create_task"),
            data={"project": project.slug_prefix, "title": "x" * 201},
        )
        assert resp.status_code == 400

    def test_unauthenticated_post_redirects(self, client, setup):
        ws, project, _ = setup
        resp = client.post(
            reverse("web:create_task"),
            data={"project": project.slug_prefix, "title": "x"},
        )
        assert resp.status_code in (302, 301)


@pytest.mark.django_db
class TestCreateTaskActiveWorkspaceScoping:
    """The picker + POST are confined to the user's ACTIVE workspace."""

    def _two_ws(self):
        ws1 = WorkspaceFactory()
        ws2 = WorkspaceFactory()
        user = ws1.owner
        WorkspaceMemberFactory(user=user, workspace=ws2)
        user.active_workspace = ws1
        user.save(update_fields=["active_workspace"])
        proj_a = ProjectFactory(workspace=ws1)
        proj_b = ProjectFactory(workspace=ws2)
        return user, proj_a, proj_b

    def test_picker_only_shows_active_workspace_projects(self, client):
        user, proj_a, proj_b = self._two_ws()
        client.force_login(user)
        body = client.get(reverse("web:create_task")).content.decode()
        assert proj_a.slug_prefix in body
        assert proj_b.slug_prefix not in body

    def test_cannot_create_in_non_active_workspace(self, client):
        user, proj_a, proj_b = self._two_ws()
        client.force_login(user)
        resp = client.post(reverse("web:create_task"), data={"project": proj_b.slug_prefix, "title": "x"})
        assert resp.status_code == 404
        assert not Task.objects.filter(project=proj_b).exists()

    def test_can_create_in_active_workspace(self, client):
        user, proj_a, proj_b = self._two_ws()
        client.force_login(user)
        resp = client.post(reverse("web:create_task"), data={"project": proj_a.slug_prefix, "title": "ok"})
        assert resp.status_code in (200, 204)
        assert Task.objects.filter(project=proj_a, title="ok").exists()


@pytest.mark.django_db
class TestCreateTaskLinkRelated:
    """``link_related`` auto-links the new task to an origin (from comment / selection)."""

    def test_post_links_new_task_as_related(self, client, setup):
        ws, project, user = setup
        origin = TaskFactory(project=project, title="Origin")
        client.force_login(user)
        resp = client.post(
            reverse("web:create_task"),
            data={"project": project.slug_prefix, "title": "Spun off", "link_related": origin.slug},
            HTTP_HX_CURRENT_URL="http://localhost:8001/tasks/?view=kanban",
        )
        assert resp.status_code == 204
        new = Task.objects.get(project=project, title="Spun off")
        # related is symmetric — both sides see the link.
        assert origin in new.related.all()
        assert new in origin.related.all()
        # Fires the extra trigger so the origin's links panel refetches live —
        # on the immediate ``HX-Trigger``, ordered before ``acta:task-created``
        # (which detaches the form) so it still bubbles to ``window``.
        trigger_raw = resp.headers.get("HX-Trigger", "")
        trigger = json.loads(trigger_raw)
        assert "acta:link-changed" in trigger
        keys = list(trigger.keys())
        assert keys.index("acta:link-changed") < keys.index("acta:task-created")

    def test_unlinked_create_omits_link_trigger(self, client, setup):
        ws, project, user = setup
        client.force_login(user)
        resp = client.post(
            reverse("web:create_task"),
            data={"project": project.slug_prefix, "title": "Plain"},
            HTTP_HX_CURRENT_URL="http://localhost:8001/tasks/?view=kanban",
        )
        trigger = json.loads(resp.headers.get("HX-Trigger", "{}"))
        assert "acta:task-created" in trigger
        assert "acta:link-changed" not in trigger

    def test_links_fragment_shows_related(self, client, setup):
        ws, project, user = setup
        origin = TaskFactory(project=project, title="Origin")
        related = TaskFactory(project=project, title="Related one")
        origin.related.add(related)
        client.force_login(user)
        url = reverse("web:task_links_fragment", args=[project.slug_prefix, origin.number])
        resp = client.get(url)
        assert resp.status_code == 200
        assert related.slug in resp.content.decode()

    def test_post_ignores_unresolvable_link(self, client, setup):
        ws, project, user = setup
        client.force_login(user)
        resp = client.post(
            reverse("web:create_task"),
            data={"project": project.slug_prefix, "title": "No link", "link_related": "NOPE-999"},
        )
        assert resp.status_code in (200, 204)
        new = Task.objects.get(project=project, title="No link")
        assert new.related.count() == 0  # bad slug → task created, no link

    def test_post_ignores_foreign_link_target(self, client, setup):
        ws, project, user = setup
        foreign = TaskFactory()  # task in a workspace the user isn't in
        client.force_login(user)
        resp = client.post(
            reverse("web:create_task"),
            data={"project": project.slug_prefix, "title": "No cross link", "link_related": foreign.slug},
        )
        assert resp.status_code in (200, 204)
        new = Task.objects.get(project=project, title="No cross link")
        assert new.related.count() == 0

    def test_get_shows_link_caption_for_visible_origin(self, client, setup):
        ws, project, user = setup
        origin = TaskFactory(project=project, title="Origin task")
        client.force_login(user)
        resp = client.get(reverse("web:create_task"), {"link_related": origin.slug})
        body = resp.content.decode()
        assert f'name="link_related" value="{origin.slug}"' in body
        # Caption pairs slug + title (never a bare slug).
        assert origin.slug in body
        assert "Origin task" in body


@pytest.mark.django_db
class TestCreateFromSelectionMarkers:
    """Phase 2 wiring: rendered comment bodies + the description editor
    carry the affordances the create-from-selection JS hooks onto."""

    def test_comment_body_marked_selectable(self, client, setup):
        from apps.comments.models import Comment

        ws, project, user = setup
        task = TaskFactory(project=project)
        Comment.objects.create(task=task, author=user, body="Some discussion text")
        client.force_login(user)
        url = reverse("web:task_comments_fragment", args=[project.slug_prefix, task.number])
        body = client.get(url).content.decode()
        assert "data-create-from-selection" in body

    def test_description_editor_has_create_task_button(self, client, setup):
        ws, project, user = setup
        task = TaskFactory(project=project, description="hello")
        client.force_login(user)
        url = reverse("web:task_description_fragment", args=[project.slug_prefix, task.number])
        body = client.get(url).content.decode()
        assert "Create task from selection" in body


@pytest.mark.django_db
class TestCreateTaskSize:
    """The modal estimates a task at creation instead of forcing a
    second trip through the detail page."""

    def test_size_prefill_selects_the_option(self, client, setup):
        ws, project, user = setup
        client.force_login(user)
        body = client.get(reverse("web:create_task"), {"size": "8"}).content.decode()
        assert picked(field_of(body, "size")) == ["8"]

    def test_off_scale_size_prefill_falls_back_to_unestimated(self, client, setup):
        # 4 is not in the Fibonacci set the field accepts.
        ws, project, user = setup
        client.force_login(user)
        body = client.get(reverse("web:create_task"), {"size": "4"}).content.decode()
        # "No size" is the empty option, so the row reads "Add".
        size = field_of(body, "size")
        assert picked(size) == [""]
        assert next(o for o in size["options"] if o["v"] == "")["empty"] is True

    def test_size_saved_on_create(self, client, setup):
        ws, project, user = setup
        client.force_login(user)
        resp = client.post(
            reverse("web:create_task"),
            data={"project": project.slug_prefix, "title": "Estimated", "size": "5"},
        )
        assert resp.status_code == 204
        assert Task.objects.get(title="Estimated").size == 5

    def test_blank_size_leaves_the_task_unestimated(self, client, setup):
        ws, project, user = setup
        client.force_login(user)
        client.post(
            reverse("web:create_task"),
            data={"project": project.slug_prefix, "title": "No estimate", "size": ""},
        )
        assert Task.objects.get(title="No estimate").size is None

    @pytest.mark.parametrize("bad", ["4", "0", "-1", "abc"])
    def test_off_scale_size_is_rejected_and_creates_nothing(self, client, setup, bad):
        ws, project, user = setup
        client.force_login(user)
        resp = client.post(
            reverse("web:create_task"),
            data={"project": project.slug_prefix, "title": "Bad size", "size": bad},
        )
        assert resp.status_code == 400
        assert not Task.objects.filter(title="Bad size").exists()


@pytest.mark.django_db
class TestCreateTaskAttachments:
    """Files picked in the modal ride the create POST, so the task
    exists by the time they are stored (no draft ownership)."""

    def test_modal_offers_a_file_picker(self, client, setup):
        ws, project, user = setup
        client.force_login(user)
        body = client.get(reverse("web:create_task")).content.decode()
        assert 'name="file" multiple' in body
        # Multipart encoding is what actually carries them.
        assert 'hx-encoding="multipart/form-data"' in body

    def test_files_are_stored_against_the_new_task(self, client, setup):
        ws, project, user = setup
        client.force_login(user)
        resp = client.post(
            reverse("web:create_task"),
            data={
                "project": project.slug_prefix,
                "title": "With files",
                "file": [png_upload("shot.png"), text_upload("notes.txt")],
            },
        )
        assert resp.status_code == 204
        task = Task.objects.get(title="With files")
        stored = task.attachments.all()
        assert stored.count() == 2
        assert {a.original_name for a in stored} == {"shot.png", "notes.txt"}
        # Panel attachments, not inline editor images.
        assert {a.kind for a in stored} == {Attachment.KIND_FILE}
        assert {a.uploader_id for a in stored} == {user.id}
        assert {a.workspace_id for a in stored} == {ws.id}

    def test_each_file_logs_an_event_after_the_task_was_created(self, client, setup):
        ws, project, user = setup
        client.force_login(user)
        client.post(
            reverse("web:create_task"),
            data={"project": project.slug_prefix, "title": "Logged", "file": [text_upload("notes.txt")]},
        )
        task = Task.objects.get(title="Logged")
        events = list(ActivityLog.objects.filter(project=project).order_by("id"))
        kinds = [e.event_type for e in events]
        assert kinds == ["task.created", "attachment.created"], "timeline must read in the order things happened"
        attached = events[-1]
        assert attached.actor_id == user.id
        # ``_task_activity`` finds these through ``payload__task_id``.
        assert attached.payload["task_id"] == task.id
        assert attached.payload["filename"] == "notes.txt"

    def test_a_rejected_file_rolls_the_whole_create_back(self, client, setup):
        ws, project, user = setup
        client.force_login(user)
        resp = client.post(
            reverse("web:create_task"),
            data={
                "project": project.slug_prefix,
                "title": "Rolled back",
                "file": [text_upload("notes.txt"), SimpleUploadedFile("payload.exe", b"MZ")],
            },
        )
        assert resp.status_code == 400
        # Neither the task nor the file that validated before it survive —
        # a task silently missing an attachment is the worse outcome.
        assert not Task.objects.filter(title="Rolled back").exists()
        assert not Attachment.objects.filter(original_name="notes.txt").exists()

    def test_creating_without_files_stores_nothing(self, client, setup):
        ws, project, user = setup
        client.force_login(user)
        client.post(reverse("web:create_task"), data={"project": project.slug_prefix, "title": "Bare"})
        assert Task.objects.get(title="Bare").attachments.count() == 0


@pytest.fixture
def cadence_setup(db):
    """Workspace with cycles switched on, plus a project and a member."""
    ws = WorkspaceFactory()
    # Anchored far enough back that ``ensure_cycles`` has an active window
    # around today whatever day the suite runs on.
    ws.cycle_settings = {"enabled": True, "length_weeks": 2, "start_date": "2026-05-04"}
    ws.save(update_fields=["cycle_settings"])
    return ws, ProjectFactory(workspace=ws), ws.owner


@pytest.mark.django_db
class TestCreateTaskCycle:
    """The modal commits a task to a cycle, subject to the cadence policy:
    the backlog statuses carry none, committed work joins the active one."""

    def test_no_picker_when_the_workspace_runs_no_cadence(self, client, setup):
        ws, project, user = setup
        client.force_login(user)
        body = client.get(reverse("web:create_task")).content.decode()
        # No cadence, no axis: the rail carries no cycle row at all rather
        # than one that could never be filled.
        assert field_of(body, "cycle") is None

    def test_picker_offered_when_cadence_is_on(self, client, cadence_setup):
        ws, project, user = cadence_setup
        client.force_login(user)
        body = client.get(reverse("web:create_task"), {"project": project.slug_prefix}).content.decode()
        cycle = field_of(body, "cycle")
        assert cycle is not None
        assert "Backlog (no cycle)" in [o["n"] for o in cycle["options"]]
        # The active cycle is the default the row opens on.
        active = current_cycle(ws)
        assert active is not None
        assert picked(cycle) == [str(active.id)]

    def test_options_name_the_cycle_and_its_span(self, client, cadence_setup):
        # A native <option> is plain text, so the dates are the only thing
        # telling two "Cycle N" entries apart.
        ws, project, user = cadence_setup
        client.force_login(user)
        body = client.get(reverse("web:create_task"), {"project": project.slug_prefix}).content.decode()
        active = current_cycle(ws)
        row = next(o for o in field_of(body, "cycle")["options"] if o["v"] == str(active.id))
        assert row["n"] == active.display_name
        assert f'{active.start_date.strftime("%b")} {active.start_date.day}' in row["sub"]
        assert f'{active.end_date.strftime("%b")} {active.end_date.day}' in row["sub"]

    def test_committed_task_joins_the_active_cycle_without_being_asked(self, client, cadence_setup):
        # BOARD-9: creating straight into to-do used to leave the task
        # cycle-less until someone touched its status again.
        ws, project, user = cadence_setup
        client.force_login(user)
        client.post(
            reverse("web:create_task"),
            data={"project": project.slug_prefix, "title": "Committed", "status": Task.STATUS_TODO},
        )
        assert Task.objects.get(title="Committed").cycle_id == current_cycle(ws).id

    def test_explicit_pick_wins_over_the_active_cycle(self, client, cadence_setup):
        ws, project, user = cadence_setup
        client.force_login(user)
        ensure_cycles(ws)
        later = ws.cycles.exclude(id=current_cycle(ws).id).order_by("number").last()
        assert later is not None, "cadence should materialise an upcoming cycle too"
        client.post(
            reverse("web:create_task"),
            data={
                "project": project.slug_prefix,
                "title": "Picked",
                "status": Task.STATUS_TODO,
                "cycle": str(later.id),
            },
        )
        assert Task.objects.get(title="Picked").cycle_id == later.id

    @pytest.mark.parametrize("status", [Task.STATUS_PLANNED, Task.STATUS_READY])
    def test_backlog_status_never_carries_a_cycle(self, client, cadence_setup, status):
        # The form hides the picker for these, but a hand-rolled POST must
        # not be able to smuggle one past the policy either.
        ws, project, user = cadence_setup
        client.force_login(user)
        ensure_cycles(ws)
        client.post(
            reverse("web:create_task"),
            data={
                "project": project.slug_prefix,
                "title": f"Backlog {status}",
                "status": status,
                "cycle": str(current_cycle(ws).id),
            },
        )
        assert Task.objects.get(title=f"Backlog {status}").cycle_id is None

    def test_backlog_task_stays_cycle_less_when_cadence_is_off(self, client, setup):
        ws, project, user = setup
        client.force_login(user)
        client.post(
            reverse("web:create_task"),
            data={"project": project.slug_prefix, "title": "No cadence", "status": Task.STATUS_TODO},
        )
        assert Task.objects.get(title="No cadence").cycle_id is None

    def test_cycle_from_another_workspace_is_rejected(self, client, cadence_setup):
        ws, project, user = cadence_setup
        other = WorkspaceFactory()
        other.cycle_settings = {"enabled": True, "length_weeks": 2, "start_date": "2026-05-04"}
        other.save(update_fields=["cycle_settings"])
        foreign = ensure_cycles(other) or current_cycle(other)
        client.force_login(user)
        resp = client.post(
            reverse("web:create_task"),
            data={
                "project": project.slug_prefix,
                "title": "Foreign cycle",
                "status": Task.STATUS_TODO,
                "cycle": str(foreign.id),
            },
        )
        assert resp.status_code == 400
        assert not Task.objects.filter(title="Foreign cycle").exists()

    def test_garbage_cycle_is_rejected(self, client, cadence_setup):
        ws, project, user = cadence_setup
        client.force_login(user)
        resp = client.post(
            reverse("web:create_task"),
            data={"project": project.slug_prefix, "title": "Bad cycle", "status": Task.STATUS_TODO, "cycle": "abc"},
        )
        assert resp.status_code == 400
        assert not Task.objects.filter(title="Bad cycle").exists()


@pytest.mark.django_db
class TestCreateTaskRail:
    """The property rail the two-column dialog renders from.

    The rail is a projection over the same form the stacked version had,
    so what matters is that every axis still travels, that an unset field
    is visibly unset, and that the hidden inputs the POST parses are the
    ones the payload names.
    """

    def test_every_axis_the_stacked_form_had_still_travels(self, client, setup):
        _, _, user = setup
        client.force_login(user)
        data = rail_of(client.get(reverse("web:create_task")).content.decode())
        keys = [f["key"] for f in data["fields"]]
        assert keys == [
            "status",
            "priority",
            "size",
            "assignee",
            "labels",
            "due",
            "repeat",
            "parent",
            "epic",
            "links",
            "meeting",
        ]

    def test_each_row_names_the_input_the_post_handler_parses(self, client, setup):
        _, _, user = setup
        client.force_login(user)
        data = rail_of(client.get(reverse("web:create_task")).content.decode())
        assert {f["key"]: f.get("input") for f in data["fields"]} == {
            "status": "status",
            "priority": "priority",
            "size": "size",
            "assignee": "assignee",
            "labels": "labels",
            "due": "due_date",
            "repeat": "repeat",
            "parent": "parent",
            "epic": "epic",
            "meeting": "meeting",
            # Links name no single input: each picked task writes one under
            # the name of its own kind.
            "links": None,
        }

    def test_an_unset_field_is_marked_so_the_row_can_say_add(self, client, setup):
        _, _, user = setup
        client.force_login(user)
        data = rail_of(client.get(reverse("web:create_task")).content.decode())
        # "No priority" and "No size" are values the form submits but not
        # values a person picked, so the row has to read them as empty.
        for key, value in (("priority", "0"), ("size", "")):
            field = next(f for f in data["fields"] if f["key"] == key)
            assert next(o for o in field["options"] if o["v"] == value)["empty"] is True
        # Status has no empty state — a task is always in one.
        status = next(f for f in data["fields"] if f["key"] == "status")
        assert not any(o.get("empty") for o in status["options"])
        assert status["clear"] is False

    def test_a_task_is_never_born_cancelled(self, client, setup):
        _, _, user = setup
        client.force_login(user)
        data = rail_of(client.get(reverse("web:create_task")).content.decode())
        status = next(f for f in data["fields"] if f["key"] == "status")
        assert "cancelled" not in [o["v"] for o in status["options"]]

    def test_the_combobox_groups_projects_by_workspace(self, client, setup):
        ws, project, user = setup
        client.force_login(user)
        data = rail_of(client.get(reverse("web:create_task")).content.decode())
        assert [g["n"] for g in data["projects"]] == [ws.name]
        row = data["projects"][0]["items"][0]
        assert row["slug"] == project.slug_prefix
        assert row["n"] == project.name

    def test_members_carry_what_the_avatar_needs(self, client, setup):
        _, _, user = setup
        client.force_login(user)
        data = rail_of(client.get(reverse("web:create_task")).content.decode())
        assignee = next(f for f in data["fields"] if f["key"] == "assignee")
        row = next(o for o in assignee["options"] if o["v"] == str(user.id))
        # Drawn by Alpine from JSON, so the photo-or-initial choice is
        # made here rather than by the avatar partial.
        assert row["ini"] == (user.display_name or user.username)[:1].upper()
        assert row["bg"] == user.avatar_color

    def test_labels_carry_their_group_so_the_list_can_head_it(self, client, setup):
        ws, project, user = setup
        from apps.labels.models import LabelGroup

        group = LabelGroup.objects.create(workspace=ws, name="Surface")
        label = LabelFactory(workspace=ws, name="backend", group=group)
        client.force_login(user)
        data = rail_of(client.get(reverse("web:create_task")).content.decode())
        labels = next(f for f in data["fields"] if f["key"] == "labels")
        row = next(o for o in labels["options"] if o["v"] == str(label.id))
        assert row["g"] == "Surface"
        assert labels["multi"] is True

    def test_the_guard_panel_ships_no_rail(self, client):
        ws = WorkspaceFactory()
        client.force_login(ws.owner)
        body = client.get(reverse("web:create_task")).content.decode()
        assert 'id="create-task-data"' not in body


@pytest.mark.django_db
class TestCreateTaskRelations:
    """Parent and links picked in the dialog, and what they may be.

    Every rule here is one the task page already enforces — the dialog is
    just the first place a task can carry them, so the POST has to check
    the same things rather than trust the picker.
    """

    def post(self, client, project, **extra):
        """POST the minimal create form plus ``extra``."""
        payload = {"project": project.slug_prefix, "title": "Child", "status": "to-do", "priority": "0"}
        payload.update(extra)
        return client.post(reverse("web:create_task"), payload)

    def test_parent_is_attached(self, client, setup):
        _, project, user = setup
        parent = TaskFactory(project=project)
        client.force_login(user)
        assert self.post(client, project, parent=parent.slug).status_code == 204
        assert Task.objects.get(title="Child").parent_id == parent.pk

    def test_parent_from_another_project_is_rejected(self, client, setup):
        ws, project, user = setup
        other = ProjectFactory(workspace=ws, slug_prefix="OTH")
        parent = TaskFactory(project=other)
        client.force_login(user)
        # ``Task.clean`` requires a subtask and its parent to share a
        # project, so the picker never offers this and the POST refuses it.
        assert self.post(client, project, parent=parent.slug).status_code == 400
        assert not Task.objects.filter(title="Child").exists()

    def test_a_subtask_cannot_become_a_parent(self, client, setup):
        _, project, user = setup
        grandparent = TaskFactory(project=project)
        parent = TaskFactory(project=project, parent=grandparent)
        client.force_login(user)
        # Depth is capped at one level.
        assert self.post(client, project, parent=parent.slug).status_code == 400

    @pytest.mark.parametrize("kind", ["blocked_by", "blocks", "related"])
    def test_each_link_kind_is_written(self, client, setup, kind):
        _, project, user = setup
        target = TaskFactory(project=project)
        client.force_login(user)
        assert self.post(client, project, **{kind: target.slug}).status_code == 204
        task = Task.objects.get(title="Child")
        assert [t.slug for t in getattr(task, kind).all()] == [target.slug]

    def test_several_kinds_at_once(self, client, setup):
        _, project, user = setup
        blocker, sibling = TaskFactory(project=project), TaskFactory(project=project)
        client.force_login(user)
        resp = self.post(client, project, blocked_by=blocker.slug, related=sibling.slug)
        assert resp.status_code == 204
        task = Task.objects.get(title="Child")
        assert [t.slug for t in task.blocked_by.all()] == [blocker.slug]
        assert [t.slug for t in task.related.all()] == [sibling.slug]

    def test_the_same_task_cannot_be_linked_twice(self, client, setup):
        _, project, user = setup
        target = TaskFactory(project=project)
        client.force_login(user)
        # Two kinds on one task is a contradiction to read off the graph.
        resp = self.post(client, project, blocked_by=target.slug, blocks=target.slug)
        assert resp.status_code == 400
        assert not Task.objects.filter(title="Child").exists()

    def test_a_link_outside_the_workspace_is_rejected(self, client, setup):
        _, project, user = setup
        foreign_ws = WorkspaceFactory()
        foreign = TaskFactory(project=ProjectFactory(workspace=foreign_ws, slug_prefix="FGN"))
        client.force_login(user)
        assert self.post(client, project, related=foreign.slug).status_code == 400

    def test_links_across_projects_in_one_workspace_are_fine(self, client, setup):
        ws, project, user = setup
        other = TaskFactory(project=ProjectFactory(workspace=ws, slug_prefix="SIB"))
        client.force_login(user)
        # Unlike a parent, a link is a workspace-level relationship.
        assert self.post(client, project, related=other.slug).status_code == 204


@pytest.mark.django_db
class TestCreateTaskContext:
    """The meeting a task came out of, and whether it repeats."""

    def meeting_in(self, workspace, user, title="Weekly sync"):
        """A logged meeting in ``workspace``."""
        from apps.meetings.models import Meeting

        return Meeting.objects.create(
            workspace=workspace,
            title=title,
            happened_at=timezone.now(),
            duration_minutes=30,
            created_by=user,
        )

    def test_the_task_joins_the_meeting(self, client, setup):
        ws, project, user = setup
        meeting = self.meeting_in(ws, user)
        client.force_login(user)
        resp = client.post(
            reverse("web:create_task"),
            {"project": project.slug_prefix, "title": "From the call", "meeting": str(meeting.id)},
        )
        assert resp.status_code == 204
        assert list(meeting.tasks.values_list("title", flat=True)) == ["From the call"]

    def test_a_meeting_from_another_workspace_is_rejected(self, client, setup):
        _, project, user = setup
        foreign = self.meeting_in(WorkspaceFactory(), user)
        client.force_login(user)
        resp = client.post(
            reverse("web:create_task"),
            {"project": project.slug_prefix, "title": "From the call", "meeting": str(foreign.id)},
        )
        assert resp.status_code == 400

    def test_repeat_creates_a_rule_and_adopts_the_task(self, client, setup):
        from apps.recurring.models import RecurringTask

        _, project, user = setup
        client.force_login(user)
        # A Friday safely in the future: a deadline already past is moved
        # to the next occurrence, which is not what this test is about.
        today = datetime.date.today()
        friday = today + datetime.timedelta(days=(4 - today.weekday()) % 7 + 7)
        resp = client.post(
            reverse("web:create_task"),
            {
                "project": project.slug_prefix,
                "title": "Weekly report",
                "due_date": friday.isoformat(),
                "repeat": "weekly",
            },
        )
        assert resp.status_code == 204
        task = Task.objects.get(title="Weekly report")
        rule = RecurringTask.objects.get(title="Weekly report")
        # The task IS occurrence one — the series does not spawn a copy of
        # the thing that started it.
        assert task.recurrence_id == rule.pk
        assert task.occurrence_date == friday
        assert rule.occurrences_created == 1
        assert rule.next_occurrence_date == friday + datetime.timedelta(days=7)
        # Anchored on the deadline: a Friday task repeats on Fridays.
        assert rule.weekdays == [4]

    def test_no_repeat_creates_no_rule(self, client, setup):
        from apps.recurring.models import RecurringTask

        _, project, user = setup
        client.force_login(user)
        client.post(reverse("web:create_task"), {"project": project.slug_prefix, "title": "One-off"})
        assert not RecurringTask.objects.exists()
        assert Task.objects.get(title="One-off").recurrence_id is None

    def test_a_made_up_cadence_is_rejected(self, client, setup):
        _, project, user = setup
        client.force_login(user)
        resp = client.post(
            reverse("web:create_task"),
            {"project": project.slug_prefix, "title": "Nope", "repeat": "hourly"},
        )
        assert resp.status_code == 400


@pytest.mark.django_db
class TestCreateTaskSearch:
    """The typeahead behind the parent and link pickers.

    ``task_link_search`` cannot serve the dialog — it is keyed on a task
    that does not exist yet — so scope comes from the picked project.
    """

    def search(self, client, project, **params):
        """Call the endpoint and return its parsed results."""
        params.setdefault("project", project.slug_prefix)
        return client.get(reverse("web:create_task_search"), params).json()["results"]

    def test_a_link_may_come_from_any_project_in_the_workspace(self, client, setup):
        ws, project, user = setup
        TaskFactory(project=ProjectFactory(workspace=ws, slug_prefix="SIB"), title="Sibling work")
        client.force_login(user)
        rows = self.search(client, project, kind="links", q="Sibling")
        assert [r["n"] for r in rows] == ["Sibling work"]

    def test_a_parent_may_only_come_from_the_same_project(self, client, setup):
        ws, project, user = setup
        TaskFactory(project=ProjectFactory(workspace=ws, slug_prefix="SIB"), title="Sibling work")
        client.force_login(user)
        assert self.search(client, project, kind="parent", q="Sibling") == []

    def test_a_subtask_is_not_offered_as_a_parent(self, client, setup):
        _, project, user = setup
        top = TaskFactory(project=project, title="Umbrella")
        TaskFactory(project=project, parent=top, title="Umbrella detail")
        client.force_login(user)
        rows = self.search(client, project, kind="parent", q="Umbrella")
        # Depth is capped at one, so only the top-level task qualifies.
        assert [r["n"] for r in rows] == ["Umbrella"]

    def test_a_foreign_workspace_task_is_never_offered(self, client, setup):
        _, project, user = setup
        TaskFactory(project=ProjectFactory(workspace=WorkspaceFactory(), slug_prefix="FGN"), title="Sibling work")
        client.force_login(user)
        assert self.search(client, project, kind="links", q="Sibling") == []

    def test_an_unknown_project_answers_empty(self, client, setup):
        _, _, user = setup
        client.force_login(user)
        resp = client.get(reverse("web:create_task_search"), {"project": "NOPE", "q": "x"})
        assert resp.json() == {"results": [], "suggested": False}
