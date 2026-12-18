"""Workspace settings, members, invites, creation and switching."""

import datetime

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db import transaction
from django.http import HttpResponse, HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext
from django.views.decorators.http import require_POST
from django.views.generic import TemplateView

from apps.ai import switch as ai_switch
from apps.cycles.models import Cycle
from apps.cycles.services import current_cycle, ensure_cycles
from apps.tasks.models import Task
from apps.web.url_scoping import section_path
from apps.web.views_common import (
    _get_user_workspace_or_404,
    _is_htmx_partial,
    _user_is_workspace_admin,
    _user_is_workspace_owner,
    _workspace_member_or_none,
)
from apps.web.views_labels import _labels_section_context
from apps.workspaces.models import Workspace, WorkspaceMember, reserved_workspace_slugs
from apps.workspaces.services import retire_ready_status

User = get_user_model()


@require_POST
@login_required
@require_POST
@login_required
def switch_workspace(request, workspace_id):
    """Set the user's active workspace and reload into it.

    Acta scopes All Tasks / Projects / My Work / Inbox / My Activity to a
    single active workspace; the sidebar switcher POSTs here to change it.
    Membership is enforced (a user can only switch into a workspace they
    belong to). On success we persist ``User.active_workspace`` and send
    the browser to that workspace's project list — via ``HX-Redirect`` so
    a boosted form POST does a full reload (sidebar, favourites and the
    unread badge all re-render for the new scope).

    Args:
        request: POST request.
        workspace_id: PK of the workspace to switch into.
    """
    workspace = get_object_or_404(
        Workspace.objects.filter(memberships__user=request.user),
        pk=workspace_id,
    )
    request.user.active_workspace = workspace
    request.user.save(update_fields=["active_workspace"])
    # Straight to the new workspace's canonical page — landing on the
    # legacy path would only bounce through a 301 to the same place.
    target = section_path("project_list", workspace)
    if request.headers.get("HX-Request") == "true":
        resp = HttpResponse(status=204)
        resp["HX-Redirect"] = target
        return resp
    return redirect(target)


@require_POST
@login_required
def transfer_workspace_ownership(request, slug):
    """Hand workspace ownership to another member — owner only (ADR 0010).

    Reads ``new_owner_id`` (a current member). In one transaction the target
    membership becomes ``OWNER``, the previous owner is demoted to ``ADMIN``
    (keeps full access), and the ``Workspace.owner`` FK is repointed — the
    two representations of ownership stay in sync. Exactly one owner remains.
    """
    workspace = _get_user_workspace_or_404(request.user, slug)
    if not _user_is_workspace_owner(request.user, workspace):
        return HttpResponseForbidden("owner only")
    try:
        new_owner_id = int(request.POST.get("new_owner_id") or "")
    except ValueError:
        return HttpResponseBadRequest("invalid member")
    if new_owner_id == request.user.id:
        return HttpResponseBadRequest("already the owner")
    new_membership = (
        WorkspaceMember.objects.filter(workspace=workspace, user_id=new_owner_id).select_related("user").first()
    )
    if new_membership is None:
        return HttpResponseBadRequest("not a workspace member")
    with transaction.atomic():
        old_membership = WorkspaceMember.objects.filter(workspace=workspace, user=request.user).first()
        new_membership.role = WorkspaceMember.OWNER
        new_membership.save(update_fields=["role"])
        if old_membership is not None:
            old_membership.role = WorkspaceMember.ADMIN
            old_membership.save(update_fields=["role"])
        workspace.owner = new_membership.user
        workspace.save(update_fields=["owner"])
    messages.success(
        request,
        _("Ownership transferred to %(name)s — you are now an admin.") % {"name": new_membership.user.display_name},
    )
    return redirect("web:workspace_settings", slug=workspace.slug)


@require_POST
@login_required
def delete_workspace(request, slug):
    """Permanently delete a workspace and everything in it — owner only.

    Irreversible. Requires ``confirm_slug`` to equal the workspace ``slug``
    (typed-confirmation guard). Cascades to every project, task, comment,
    membership, invite and cycle via their FKs; members' ``active_workspace``
    is ``SET_NULL``, so no user is harmed. Redirects to the dashboard, where
    the active workspace re-resolves to a remaining one (or the empty state).
    """
    workspace = _get_user_workspace_or_404(request.user, slug)
    if not _user_is_workspace_owner(request.user, workspace):
        return HttpResponseForbidden("owner only")
    if (request.POST.get("confirm_slug") or "").strip() != workspace.slug:
        return HttpResponseBadRequest("slug confirmation does not match")
    name = workspace.name
    workspace.delete()
    messages.success(request, _("Workspace “%(name)s” deleted.") % {"name": name})
    return redirect("web:dashboard")


def _settings_panel_response(request, template, context, *, toast=None):
    """Render a settings-card partial, with an optional HX-Trigger toast.

    Lets the WIP / cadence save endpoints swap just their card in place
    (no full-page reload) and ride a success toast on the response, the
    same way the invite panel does.
    """
    response = HttpResponse(render_to_string(template, context, request=request))
    if toast is not None:
        import json

        # ``default=str`` coerces any lazy ``gettext_lazy`` proxy in the
        # toast payload — those aren't JSON-serializable on their own.
        response["HX-Trigger"] = json.dumps({"acta:toast": toast}, default=str)
    return response


@require_POST
@login_required
def set_workspace_general(request, slug):
    """Save the General settings panel — name + basic workspace policy.

    Admin-gated. Updates the display ``name``, the auto-archive horizon
    (``auto_archive_done_after_days``; blank or 0 disables it), and the
    member-announcement toggle. ``slug`` / ``owner`` are not editable here
    (slug is a URL key; owner changes go through a transfer flow).
    """
    workspace = _get_user_workspace_or_404(request.user, slug)
    if not _user_is_workspace_admin(request.user, workspace):
        return HttpResponseForbidden("admin only")
    name = (request.POST.get("name") or "").strip()
    if not name:
        return HttpResponseBadRequest("name is required")
    raw_archive = (request.POST.get("auto_archive_done_after_days") or "").strip()
    if raw_archive:
        try:
            archive_days = int(raw_archive)
        except ValueError:
            return HttpResponseBadRequest("invalid auto-archive value")
        if archive_days < 0:
            return HttpResponseBadRequest("invalid auto-archive value")
        archive_days = archive_days or None
    else:
        archive_days = None
    workspace.name = name[:120]
    workspace.auto_archive_done_after_days = archive_days
    workspace.allow_member_announcements = bool(request.POST.get("allow_member_announcements"))
    workspace.epics_enabled = bool(request.POST.get("epics_enabled"))
    keep_ready = bool(request.POST.get("ready_enabled"))
    retiring_ready = workspace.ready_enabled and not keep_ready
    workspace.ready_enabled = keep_ready
    workspace.save(
        update_fields=[
            "name",
            "auto_archive_done_after_days",
            "allow_member_announcements",
            "epics_enabled",
            "ready_enabled",
        ],
    )
    moved = retire_ready_status(workspace, actor=request.user) if retiring_ready else 0
    if request.headers.get("HX-Request"):
        return _settings_panel_response(
            request,
            "web/workspaces/_settings_general.html",
            _render_workspace_general(workspace, viewer_is_admin=True),
            toast={
                "message": (
                    str(
                        ngettext(
                            "General settings saved. %(count)d task moved to Planned.",
                            "General settings saved. %(count)d tasks moved to Planned.",
                            moved,
                        )
                        % {"count": moved},
                    )
                    if moved
                    else str(_("General settings saved."))
                ),
                "level": "success",
            },
        )
    return redirect("web:workspace_settings", slug=workspace.slug)


@require_POST
@login_required
def set_workspace_wip(request, slug):
    """Save the workspace-wide WIP policy from the settings panel.

    Admin-gated. Reads ``mode`` (``off`` / ``personal`` / ``column``)
    and a ``limit_<status>`` field per kanban status; stores them in
    ``Workspace.wip_limits`` as ``{"mode": …, "limits": {status: n}}``
    (only positive limits kept). Redirects back to the settings page.
    """
    workspace = _get_user_workspace_or_404(request.user, slug)
    if not _user_is_workspace_admin(request.user, workspace):
        return HttpResponseForbidden("admin only")
    mode = request.POST.get("mode", Workspace.WIP_OFF)
    if mode not in {Workspace.WIP_OFF, Workspace.WIP_PERSONAL, Workspace.WIP_COLUMN}:
        return HttpResponseBadRequest("invalid mode")
    limits = {}
    for status in Task.KANBAN_STATUS_VALUES:
        raw = (request.POST.get(f"limit_{status}") or "").strip()
        if not raw:
            continue
        try:
            n = int(raw)
        except ValueError:
            return HttpResponseBadRequest("invalid limit")
        if n > 0:
            limits[status] = n
    workspace.wip_limits = {"mode": mode, "limits": limits}
    workspace.save(update_fields=["wip_limits"])
    if request.headers.get("HX-Request"):
        return _settings_panel_response(
            request,
            "web/workspaces/_settings_wip.html",
            _render_workspace_wip(workspace, viewer_is_admin=True),
            toast={"message": str(_("WIP limits saved.")), "level": "success"},
        )
    return redirect("web:workspace_settings", slug=workspace.slug)


@login_required
def export_workspace_members_csv(request, slug):
    """Stream the workspace member roster as CSV.

    Admin-only. One row per member with display name, username, email,
    role and joined-at ISO timestamp. The CSV is streamed in one chunk —
    workspaces are tiny (Acta caps at a few hundred members in practice),
    so chunked iteration buys us nothing.
    """
    import csv
    import io

    workspace = _get_user_workspace_or_404(request.user, slug)
    if not _user_is_workspace_admin(request.user, workspace):
        return HttpResponseForbidden("admin only")
    rows = (
        WorkspaceMember.objects.filter(workspace=workspace)
        .select_related("user")
        .order_by("user__first_name", "user__last_name", "user__username")
    )
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["display_name", "username", "email", "role", "joined_at"])
    for membership in rows:
        user = membership.user
        writer.writerow(
            [
                user.display_name,
                user.username,
                user.email or "",
                membership.role,
                membership.joined_at.isoformat() if membership.joined_at else "",
            ],
        )
    response = HttpResponse(buf.getvalue(), content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{workspace.slug}-members.csv"'
    return response


@require_POST
@login_required
def set_workspace_member_defaults(request, slug):
    """Save the member-defaults policy from the settings panel.

    Admin-gated. Reads ``default_role`` (one of the role choices) and
    ``auto_add_to_all_projects`` (checkbox). Unknown role values fall
    through to "member" so a malformed POST never escalates a fresh
    invitee to admin. Stored on ``Workspace.member_defaults``.
    """
    workspace = _get_user_workspace_or_404(request.user, slug)
    if not _user_is_workspace_admin(request.user, workspace):
        return HttpResponseForbidden("admin only")
    role = request.POST.get("default_role") or WorkspaceMember.MEMBER
    if role not in {WorkspaceMember.ADMIN, WorkspaceMember.MEMBER}:
        role = WorkspaceMember.MEMBER
    auto_add = request.POST.get("auto_add_to_all_projects") == "on"
    workspace.member_defaults = {"default_role": role, "auto_add_to_all_projects": auto_add}
    workspace.save(update_fields=["member_defaults"])
    if request.headers.get("HX-Request"):
        return _settings_panel_response(
            request,
            "web/workspaces/_settings_member_defaults.html",
            _render_workspace_member_defaults(workspace, viewer_is_admin=True),
            toast={"message": str(_("Member defaults saved.")), "level": "success"},
        )
    return redirect("web:workspace_settings", slug=workspace.slug)


@require_POST
@login_required
def set_workspace_required_fields(request, slug):
    """Save the required-on-transition policy from the settings panel.

    Admin-gated. Reads ``required_<transition>_<field>`` checkboxes (e.g.
    ``required_leave_todo_assignee=on``) and packs them into
    ``Workspace.required_fields`` as the nested dict the
    :meth:`Workspace.required_fields_config` helper expects. The set of
    valid keys is the workspace's :attr:`REQUIRED_TRANSITIONS` map — any
    other POST field is ignored, so a stray client checkbox can't write
    arbitrary keys into the JSON column.
    """
    workspace = _get_user_workspace_or_404(request.user, slug)
    if not _user_is_workspace_admin(request.user, workspace):
        return HttpResponseForbidden("admin only")
    config = {}
    for transition, fields in Workspace.REQUIRED_TRANSITIONS.items():
        section = {}
        for field in fields:
            if request.POST.get(f"required_{transition}_{field}") == "on":
                section[field] = True
        if section:
            config[transition] = section
    workspace.required_fields = config
    workspace.save(update_fields=["required_fields"])
    if request.headers.get("HX-Request"):
        return _settings_panel_response(
            request,
            "web/workspaces/_settings_required.html",
            _render_workspace_required(workspace, viewer_is_admin=True),
            toast={"message": str(_("Required-on-transition saved.")), "level": "success"},
        )
    return redirect("web:workspace_settings", slug=workspace.slug)


@require_POST
@login_required
def set_workspace_cycles(request, slug):
    """Save the workspace cadence config from the settings panel.

    Admin-gated. Reads ``enabled`` (checkbox), ``length_weeks`` and
    ``start_date`` (ISO anchor of cycle 1) and stores them in
    ``Workspace.cycle_settings``. Enabling without a start date defaults
    the anchor to today. When the resulting config is enabled the current
    + next cycle are materialized right away so they're ready to assign
    to. Redirects back to the settings page.
    """
    workspace = _get_user_workspace_or_404(request.user, slug)
    if not _user_is_workspace_admin(request.user, workspace):
        return HttpResponseForbidden("admin only")
    was_enabled = workspace.cycle_config()["enabled"]
    enabled = bool(request.POST.get("enabled"))
    try:
        length = int((request.POST.get("length_weeks") or "").strip() or Workspace.CYCLE_DEFAULT_LENGTH_WEEKS)
    except ValueError:
        return HttpResponseBadRequest("invalid length")
    length = max(1, min(length, Workspace.CYCLE_MAX_LENGTH_WEEKS))
    start_date = None
    start_raw = (request.POST.get("start_date") or "").strip()
    if start_raw:
        try:
            start_date = datetime.date.fromisoformat(start_raw).isoformat()
        except ValueError:
            return HttpResponseBadRequest("invalid start date")
    if enabled and not start_date:
        start_date = timezone.localdate().isoformat()
    workspace.cycle_settings = {
        "enabled": enabled,
        "length_weeks": length,
        "start_date": start_date,
        "auto_rollover": bool(request.POST.get("auto_rollover")),
    }
    workspace.save(update_fields=["cycle_settings"])
    now_enabled = workspace.cycle_config()["enabled"]
    if now_enabled:
        ensure_cycles(workspace)
    if request.headers.get("HX-Request"):
        # Enable-state transition flips ``nav_cycles_enabled`` in the sidebar
        # context processor — the in-place card swap can't update that (it
        # lives outside the card). Force a full refresh so the sidebar's
        # Cycles link appears/disappears immediately; the toast rides on
        # Django messages across the reload.
        if was_enabled != now_enabled:
            messages.success(request, str(_("Cycles saved.")))
            response = HttpResponse(status=204)
            response["HX-Refresh"] = "true"
            return response
        return _settings_panel_response(
            request,
            "web/workspaces/_settings_cycles.html",
            _render_workspace_cycles(workspace, viewer_is_admin=True),
            toast={"message": str(_("Cycles saved.")), "level": "success"},
        )
    return redirect("web:workspace_settings", slug=workspace.slug)


def _render_workspace_invites(workspace, *, viewer):
    """Build context for the invites panel — pending only, freshest first.

    Consumed invites stay in the DB for the audit trail but don't
    show up here; expired ones still surface so the admin sees them
    sitting in the list and either deletes them or mints a fresh one.
    """
    from django.utils import timezone

    invites = list(
        workspace.invites.filter(accepted_at__isnull=True).select_related("created_by").order_by("-created_at", "-id")
    )
    viewer_membership = _workspace_member_or_none(viewer, workspace)
    viewer_is_admin = viewer_membership is not None and viewer_membership.role in (
        WorkspaceMember.OWNER,
        WorkspaceMember.ADMIN,
    )
    return {
        "workspace": workspace,
        "pending_invites": invites,
        "invite_role_choices": [
            (WorkspaceMember.ADMIN, WorkspaceMember.ROLE_CHOICES[1][1]),
            (WorkspaceMember.MEMBER, WorkspaceMember.ROLE_CHOICES[2][1]),
        ],
        "now": timezone.now(),
        "viewer_is_admin": viewer_is_admin,
    }


def _invites_partial_response(request, workspace, *, toast=None):
    """Render just the invites panel — used after every mutation.

    Optional ``toast`` (``{"message": ..., "level": "success"|"error"}``)
    rides on a ``HX-Trigger: {"acta:toast": ...}`` response header so
    the client-side ``acta:toast`` listener can surface a confirmation
    or error message without us having to embed it in the partial.
    """
    response = HttpResponse(
        render_to_string(
            "web/workspaces/_settings_invites.html",
            _render_workspace_invites(workspace, viewer=request.user),
            request=request,
        ),
    )
    if toast is not None:
        import json

        response["HX-Trigger"] = json.dumps({"acta:toast": toast})
    return response


@require_POST
@login_required
def create_workspace_invite(request, slug):
    """Mint a workspace invite + send the email.

    Admin-only. Form fields: ``email`` (required) and ``role``
    (admin|member). Owner is never grantable through invite (the
    workspace already has one). Re-rendering the invites partial on
    success so HTMX swaps it in place.
    """
    from apps.workspaces.models import WorkspaceInvite
    from apps.workspaces.services import send_invite_email

    workspace = _get_user_workspace_or_404(request.user, slug)
    if not _user_is_workspace_admin(request.user, workspace):
        return HttpResponseBadRequest(_("Admin or owner only"))
    email = (request.POST.get("email") or "").strip()
    if not email or "@" not in email:
        return HttpResponseBadRequest(_("Email is required"))
    # Default role pulled from workspace policy when the invite form didn't
    # ship one (e.g. quick-invite path); explicit POST role always wins.
    posted_role = request.POST.get("role")
    if posted_role:
        role = posted_role
    else:
        role = workspace.member_defaults_config()["default_role"] or WorkspaceMember.MEMBER
    if role not in {WorkspaceMember.ADMIN, WorkspaceMember.MEMBER}:
        return HttpResponseBadRequest(_("Invalid role"))
    invite = WorkspaceInvite.generate(
        workspace=workspace,
        email=email,
        role=role,
        created_by=request.user,
    )
    sent = send_invite_email(invite, request=request)
    if sent:
        toast = {"message": _("Invite sent to %(email)s.") % {"email": email}, "level": "success"}
    else:
        toast = {
            "message": _("Invite created but email failed — copy the link from the list."),
            "level": "warning",
        }
    return _invites_partial_response(request, workspace, toast=toast)


@require_POST
@login_required
def revoke_workspace_invite(request, slug, invite_id):
    """Revoke (delete) a pending invite.

    Admin-only. A revoked invite stops working immediately — the
    landing view's ``WorkspaceInvite.DoesNotExist`` branch covers the
    case. Consumed invites can't reach this endpoint (the partial
    only renders ``accepted_at__isnull=True`` rows).
    """
    from apps.workspaces.models import WorkspaceInvite

    workspace = _get_user_workspace_or_404(request.user, slug)
    if not _user_is_workspace_admin(request.user, workspace):
        return HttpResponseBadRequest(_("Admin or owner only"))
    invite = WorkspaceInvite.objects.filter(workspace=workspace, pk=invite_id).first()
    if invite is None:
        return HttpResponseBadRequest(_("Invite not found"))
    revoked_email = invite.email
    invite.delete()
    return _invites_partial_response(
        request,
        workspace,
        toast={"message": _("Invite to %(email)s revoked.") % {"email": revoked_email}, "level": "success"},
    )


@require_POST
@login_required
def resend_workspace_invite(request, slug, invite_id):
    """Re-send the invite email without rotating the token.

    Useful when the recipient's mailbox bounced or they lost the
    original. Admin-only. The same partial swap as create/revoke
    keeps the panel in sync.
    """
    from apps.workspaces.models import WorkspaceInvite
    from apps.workspaces.services import send_invite_email

    workspace = _get_user_workspace_or_404(request.user, slug)
    if not _user_is_workspace_admin(request.user, workspace):
        return HttpResponseBadRequest(_("Admin or owner only"))
    invite = WorkspaceInvite.objects.filter(workspace=workspace, pk=invite_id, accepted_at__isnull=True).first()
    if invite is None:
        return HttpResponseBadRequest(_("Invite not found or already accepted"))
    sent = send_invite_email(invite, request=request)
    if sent:
        toast = {"message": _("Invite re-sent to %(email)s.") % {"email": invite.email}, "level": "success"}
    else:
        toast = {"message": _("Resend failed — try again later."), "level": "error"}
    return _invites_partial_response(request, workspace, toast=toast)


def _render_workspace_members(workspace, *, viewer):
    """Build the context payload shared by full-page + HTMX fragment.

    ``viewer_membership`` lets the template gate admin-only buttons
    without making the template query the DB again.
    """
    memberships = list(
        workspace.memberships.select_related("user").order_by(
            "-role",
            "user__first_name",
            "user__last_name",
            "user__username",
        )
    )
    viewer_membership = _workspace_member_or_none(viewer, workspace)
    return {
        "workspace": workspace,
        "memberships": memberships,
        "role_choices": WorkspaceMember.ROLE_CHOICES,
        # The Members panel brings people in by email invite (not by
        # picking from every user on the instance — that leaked the whole
        # roster across workspaces), so it needs the invite role choices.
        "invite_role_choices": [
            (WorkspaceMember.ADMIN, WorkspaceMember.ROLE_CHOICES[1][1]),
            (WorkspaceMember.MEMBER, WorkspaceMember.ROLE_CHOICES[2][1]),
        ],
        "viewer_membership": viewer_membership,
        "viewer_is_admin": (
            viewer_membership is not None and viewer_membership.role in (WorkspaceMember.OWNER, WorkspaceMember.ADMIN)
        ),
    }


def _render_workspace_general(workspace, *, viewer_is_admin):
    """Build the General-panel context — workspace identity + basic policy.

    Fields read straight off the workspace; ``viewer_is_admin`` is passed
    in (not re-derived) so the full page doesn't repeat the membership
    lookup the members panel already did.

    ``ready_count`` is the price of the Ready toggle, shown before it is
    paid: a switch that silently restates two hundred tasks is a switch
    nobody should flip without being told.
    """
    return {
        "workspace": workspace,
        "viewer_is_admin": viewer_is_admin,
        "ready_count": (
            Task.objects.filter(project__workspace=workspace, status=Task.STATUS_READY).count()
            if workspace.ready_enabled
            else 0
        ),
    }


def _render_workspace_wip(workspace, *, viewer_is_admin):
    """Build the WIP-policy panel context — mode + per-status limit rows.

    Shared by the full settings page and the HTMX save endpoint so the
    card re-renders identically whether it's first paint or an in-place
    swap. ``wip_status_rows`` is a ``(key, label, current)`` tuple per
    kanban status; ``current`` is the saved limit or ``""`` when unset.
    ``viewer_is_admin`` is passed in (not re-derived) so the page doesn't
    repeat the membership lookup the members panel already did.
    """
    wip_mode, wip_limits = workspace.wip_config()
    return {
        "workspace": workspace,
        "viewer_is_admin": viewer_is_admin,
        "wip_mode": wip_mode,
        "wip_mode_choices": Workspace.WIP_MODE_CHOICES,
        "wip_status_rows": [(s, Task.STATUS_LABELS[s], wip_limits.get(s, "")) for s in Task.KANBAN_STATUS_VALUES],
    }


def _render_workspace_member_defaults(workspace, *, viewer_is_admin):
    """Build the member-defaults panel context.

    Returns the normalised config dict the template reads to pre-select
    the radio + checkbox. Shared by the full settings page and the HTMX
    save endpoint.
    """
    cfg = workspace.member_defaults_config()
    return {
        "workspace": workspace,
        "viewer_is_admin": viewer_is_admin,
        "member_default_role": cfg["default_role"] or WorkspaceMember.MEMBER,
        "member_default_auto_add": cfg["auto_add_to_all_projects"],
        "member_role_choices": [
            (WorkspaceMember.MEMBER, _("Member")),
            (WorkspaceMember.ADMIN, _("Admin")),
        ],
    }


def _render_workspace_required(workspace, *, viewer_is_admin):
    """Build the required-on-transition panel context.

    Returns the normalised config dict the template iterates over to render
    one toggle per (transition, field) cell. Shared by the full settings
    page and the HTMX save endpoint so the card swaps in place identically.
    """
    return {
        "workspace": workspace,
        "viewer_is_admin": viewer_is_admin,
        "required_config": workspace.required_fields_config(),
    }


def _render_workspace_cycles(workspace, *, viewer_is_admin):
    """Build the cadence panel context — config + live current/upcoming preview.

    Shared by the full settings page and the HTMX save endpoint. When the
    cadence is enabled the rolling windows are materialized (``ensure_cycles``
    is idempotent) so the preview reflects the just-saved schedule.
    ``viewer_is_admin`` is passed in to avoid a redundant membership query.
    """
    cycle_cfg = workspace.cycle_config()
    ctx = {
        "workspace": workspace,
        "viewer_is_admin": viewer_is_admin,
        "cycle_enabled": cycle_cfg["enabled"],
        "cycle_length_weeks": cycle_cfg["length_weeks"],
        "cycle_start_date": cycle_cfg["start_date"],
        "cycle_auto_rollover": cycle_cfg["auto_rollover"],
        "cycle_length_choices": [
            1,
            2,
            3,
            4,
        ],
    }
    if cycle_cfg["enabled"]:
        today = timezone.localdate()
        ensure_cycles(workspace, today)
        ctx["cycle_today"] = today
        ctx["cycle_current"] = current_cycle(workspace, today)
        ctx["cycle_upcoming"] = workspace.cycles.filter(status=Cycle.PLANNING).order_by("start_date").first()
    return ctx


class WorkspaceSettingsView(LoginRequiredMixin, TemplateView):
    """Workspace settings — member list with admin-only mutation controls.

    Any workspace member can open the page and see the roster. Add /
    remove / role-change actions are submitted to dedicated POST views
    and gated to owners and admins there. The page is intentionally
    minimal for v0.1.0 — one tab, one panel; future fields (auto-
    archive policy, label management entry, etc.) layer on as panels.
    """

    template_name = "web/workspaces/settings.html"

    def get_context_data(self, **kwargs):
        """Return workspace + member roster + pending invites."""
        ctx = super().get_context_data(**kwargs)
        workspace = _get_user_workspace_or_404(self.request.user, self.kwargs["slug"])
        ctx.update(_render_workspace_members(workspace, viewer=self.request.user))
        # Invites panel sits next to members on the same page — share
        # the same workspace + viewer lookup so the two panels stay
        # consistent (admin-gated mutations on both).
        invites_ctx = _render_workspace_invites(workspace, viewer=self.request.user)
        # ``viewer_is_admin`` is computed by both helpers — last one
        # wins on merge, but the value is the same. Keep the explicit
        # update so the template gets every key it expects.
        ctx.update(invites_ctx)
        # WIP-limit + cadence panels — same context builders the HTMX save
        # endpoints use so the cards swap in place identically. Reuse the
        # ``viewer_is_admin`` the members panel already computed rather than
        # re-running the membership lookup twice more.
        viewer_is_admin = ctx["viewer_is_admin"]
        # The General card was the one panel the page built by hand, so
        # anything its builder adds — the count of work a toggle would
        # restate — reached the HTMX swap and not the cold load.
        ctx.update(_render_workspace_general(workspace, viewer_is_admin=viewer_is_admin))
        ctx.update(_render_workspace_wip(workspace, viewer_is_admin=viewer_is_admin))
        ctx.update(_render_workspace_required(workspace, viewer_is_admin=viewer_is_admin))
        ctx.update(_render_workspace_member_defaults(workspace, viewer_is_admin=viewer_is_admin))
        ctx.update(_render_workspace_cycles(workspace, viewer_is_admin=viewer_is_admin))
        ctx["ai_status"] = ai_switch.status(workspace)
        # Labels card — open to every member (no admin gate per the
        # 2026-05-28 UX decision); same context builder the CRUD endpoints
        # use so the partial swaps in identically.
        ctx.update(_labels_section_context(workspace))
        # Danger tab — owner-only actions (transfer ownership, delete). The
        # project count powers the delete warning; transfer candidates are
        # filtered from ``memberships`` in the template (no extra query).
        ctx["viewer_is_workspace_owner"] = workspace.owner_id == self.request.user.id
        ctx["workspace_project_count"] = workspace.projects.count()
        return ctx


def _members_partial_response(request, workspace):
    """Render just the members panel — used after every mutation."""
    return HttpResponse(
        render_to_string(
            "web/workspaces/_settings_members.html",
            _render_workspace_members(workspace, viewer=request.user),
            request=request,
        ),
    )


@require_POST
@login_required
def add_workspace_member(request, slug):
    """Add an existing user to the workspace.

    Form fields: ``user_id`` (int), ``role`` (one of the role choices,
    defaults to ``member``). The acting user must be admin or owner.
    Returns the re-rendered members partial so HTMX can swap it
    in-place.
    """
    workspace = _get_user_workspace_or_404(request.user, slug)
    if not _user_is_workspace_admin(request.user, workspace):
        return HttpResponseBadRequest(_("Admin or owner only"))
    try:
        user_id = int(request.POST.get("user_id") or "")
    except (TypeError, ValueError):
        return HttpResponseBadRequest(_("Invalid user_id"))
    role = request.POST.get("role") or WorkspaceMember.MEMBER
    if role not in {choice for choice, _label in WorkspaceMember.ROLE_CHOICES}:
        return HttpResponseBadRequest(_("Invalid role"))
    if role == WorkspaceMember.OWNER:
        # Ownership is reassigned through a dedicated transfer flow
        # (not yet built). The Add form must not be able to mint a
        # second owner — the constraint is one owner per workspace.
        return HttpResponseBadRequest(_("Cannot add another owner"))
    user = User.objects.filter(pk=user_id).first()
    if user is None:
        return HttpResponseBadRequest(_("User not found"))
    if WorkspaceMember.objects.filter(workspace=workspace, user=user).exists():
        return HttpResponseBadRequest(_("User already a member"))
    WorkspaceMember.objects.create(workspace=workspace, user=user, role=role)
    return _members_partial_response(request, workspace)


@require_POST
@login_required
def set_workspace_member_role(request, slug, user_id):
    """Promote / demote a workspace member.

    ``role`` form field carries the new role. The owner cannot be
    demoted from this endpoint (use a transfer-ownership flow instead).
    """
    workspace = _get_user_workspace_or_404(request.user, slug)
    if not _user_is_workspace_admin(request.user, workspace):
        return HttpResponseBadRequest(_("Admin or owner only"))
    target = WorkspaceMember.objects.filter(workspace=workspace, user_id=user_id).first()
    if target is None:
        return HttpResponseBadRequest(_("Not a member"))
    if target.role == WorkspaceMember.OWNER:
        return HttpResponseBadRequest(_("Transfer ownership first"))
    role = request.POST.get("role") or ""
    if role not in {choice for choice, _label in WorkspaceMember.ROLE_CHOICES}:
        return HttpResponseBadRequest(_("Invalid role"))
    if role == WorkspaceMember.OWNER:
        return HttpResponseBadRequest(_("Ownership transfer not supported here"))
    if target.role == role:
        # No-op write; surface the panel without touching the DB.
        return _members_partial_response(request, workspace)
    target.role = role
    target.save(update_fields=["role"])
    return _members_partial_response(request, workspace)


@require_POST
@login_required
def remove_workspace_member(request, slug, user_id):
    """Remove a member from the workspace. Owner can never be removed."""
    workspace = _get_user_workspace_or_404(request.user, slug)
    if not _user_is_workspace_admin(request.user, workspace):
        return HttpResponseBadRequest(_("Admin or owner only"))
    target = WorkspaceMember.objects.filter(workspace=workspace, user_id=user_id).first()
    if target is None:
        return HttpResponseBadRequest(_("Not a member"))
    if target.role == WorkspaceMember.OWNER:
        return HttpResponseBadRequest(_("Cannot remove owner"))
    target.delete()
    return _members_partial_response(request, workspace)


# -----------------------------------------------------------------------------
# Workspace create modal
# -----------------------------------------------------------------------------


@login_required
def create_workspace(request):
    """Create-workspace modal: GET renders the form, POST creates the workspace.

    Any logged-in user can create a workspace and becomes its owner;
    a matching :class:`WorkspaceMember` row with ``role="owner"`` is
    seeded in the same transaction, mirroring what
    :class:`WorkspaceSerializer.create` does for the API.

    GET without an HX-Request header (i.e. a direct browser navigation
    to ``/workspaces/new/``) lands on the projects list instead of
    rendering the bare modal fragment — the page chrome only shows up
    when the fragment is swapped into ``#modal-root``.
    """
    if request.method == "POST":
        return _create_workspace_post(request)
    if not _is_htmx_partial(request):
        return redirect("/projects/")
    return HttpResponse(
        render_to_string(
            "web/_create_workspace_modal.html",
            {
                "pre_name": request.GET.get("name") or "",
                "pre_slug": request.GET.get("slug") or "",
            },
            request=request,
        ),
    )


def _create_workspace_post(request):
    """Validate + persist a new workspace and HX-Redirect to its settings page.

    Slug logic:
        * If the user provided a slug, validate it and use as-is
          (failures bubble up as ``400``).
        * Else auto-generate from ``name`` via Django's ``slugify``,
          appending ``-2``, ``-3`` until unique. Practical caveat:
          two simultaneous creates with the same slug race — the DB
          unique constraint catches it and we ``400`` with a clear
          message asking for a manual slug.
    """
    from django.utils.text import slugify

    name = (request.POST.get("name") or "").strip()
    if not name:
        return HttpResponseBadRequest(_("Name is required"))
    if len(name) > 120:
        return HttpResponseBadRequest(_("Name too long"))

    raw_slug = (request.POST.get("slug") or "").strip().lower()
    if raw_slug:
        slug = slugify(raw_slug)
        if not slug:
            return HttpResponseBadRequest(_("Invalid slug"))
        if slug in reserved_workspace_slugs():
            return HttpResponseBadRequest(_("This name is reserved. Pick another."))
        if Workspace.objects.filter(slug=slug).exists():
            return HttpResponseBadRequest(_("Slug already taken"))
    else:
        base = slugify(name) or "workspace"
        slug = base
        suffix = 2
        # A derived slug can land on a reserved word too ("API" -> "api"),
        # so the suffix loop treats that the same as a collision rather
        # than handing back an unreachable workspace (ADR 0031).
        while slug in reserved_workspace_slugs() or Workspace.objects.filter(slug=slug).exists():
            slug = f"{base}-{suffix}"
            suffix += 1
            if suffix > 100:  # pragma: no cover — runaway loop guard
                return HttpResponseBadRequest(_("Cannot generate unique slug"))

    with transaction.atomic():
        workspace = Workspace.objects.create(
            name=name,
            slug=slug,
            owner=request.user,
        )
        WorkspaceMember.objects.create(
            workspace=workspace,
            user=request.user,
            role=WorkspaceMember.OWNER,
        )
        # Make the just-created workspace the user's active one so the
        # sidebar lands on it after the reload.
        request.user.active_workspace = workspace
        request.user.save(update_fields=["active_workspace"])

    # Full browser navigation (HX-Redirect, not HX-Location with a partial
    # ``#app-content`` swap) — the sidebar lives outside that region, so a
    # partial swap left the new workspace missing from the switcher until a
    # manual reload.
    response = HttpResponse(status=204)
    response["HX-Redirect"] = f"/workspaces/{workspace.slug}/settings/"
    return response
