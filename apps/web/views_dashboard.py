"""Workspace dashboard page."""

from functools import cached_property

from django.contrib.auth.mixins import LoginRequiredMixin
from django.views.generic import TemplateView

from apps.web.dashboard import DEFAULT_RANGE, build_dashboard_context
from apps.web.nav import resolve_active_workspace


class DashboardView(LoginRequiredMixin, TemplateView):
    """Workspace dashboard at ``/``.

    Routes the authenticated user to either:

    * The full dashboard (charts + project cards + activity feed)
      placeholder if they belong to at least one workspace.
    * A "no workspaces yet, ask an admin" page if they have none —
      matches the onboarding flow in
      docs/decisions/0010-permissions.md.
    """

    @cached_property
    def active_workspace(self):
        """Memoise the active-workspace resolution across the view's lifecycle.

        ``get_context_data`` and ``get_template_names`` both need to know
        whether the user has any accessible workspace; resolving twice
        per request burned an unnecessary DB round-trip and also dropped
        the redundant ``WorkspaceMember.exists()`` probe — a ``None``
        return already means "no membership / no active workspace".
        """
        return resolve_active_workspace(self.request)

    def get_template_names(self):
        """Return the dashboard, its inner partial, or the no-workspaces page.

        A range-chip click sends ``?partial=1`` (an explicit HTMX swap of
        ``#dash-inner``); we return just the body fragment so switching the
        window repaints the dashboard, not the whole page. A boosted nav to
        ``/`` has no ``partial`` flag and still gets the full page.
        """
        if self.active_workspace is None:
            return ["web/no_workspaces.html"]
        if self.request.GET.get("partial") and self.request.headers.get("HX-Request"):
            return ["web/_dashboard_inner.html"]
        return ["web/dashboard.html"]

    def get_context_data(self, **kwargs):
        """Attach the workspace dashboard aggregates for the active workspace.

        Skipped when the user has no workspace (the no-workspaces template
        is rendered instead and ignores this context).
        """
        ctx = super().get_context_data(**kwargs)
        workspace = self.active_workspace
        if workspace is not None:
            ctx.update(
                build_dashboard_context(
                    workspace,
                    self.request.user,
                    range_key=self.request.GET.get("range", DEFAULT_RANGE),
                ),
            )
        return ctx
