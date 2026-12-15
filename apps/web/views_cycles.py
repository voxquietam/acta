"""Cycles overview page."""

import json

from django.contrib.auth.decorators import login_required
from django.shortcuts import render
from django.utils import timezone

from apps.cycles.services import (
    compute_cycle_burndown,
    compute_velocity,
    current_cycle,
    cycle_summaries,
    cycle_summary,
    ensure_cycles,
)
from apps.web.nav import resolve_active_workspace


@login_required
def cycles_overview(request):
    """Workspace cycles dashboard — active-cycle burndown + velocity + list.

    Workspace-level (cycles span every project). Shows the active cycle's
    burndown (open tasks per day vs. the ideal line), a velocity bar over
    recent cycles, and the full cycle list with per-cycle progress. All
    charts are drawn client-side with Chart.js from JSON blobs, mirroring
    the project Insights page. Renders an empty state when cadence is off.
    """
    workspace = resolve_active_workspace(request)
    if workspace is None or not workspace.cycle_config()["enabled"]:
        return render(
            request,
            "web/cycles/overview.html",
            {"cycle_enabled": False, "workspace": workspace},
        )
    today = timezone.localdate()
    ensure_cycles(workspace, today)
    active = current_cycle(workspace, today)
    # Most recent cycles first, decorated with their progress summary.
    # Batch the summaries in one query (not one per cycle).
    cycles = list(workspace.cycles.order_by("-start_date")[:12])
    summaries = cycle_summaries(cycles, today)
    for cycle in cycles:
        cycle.summary = summaries[cycle.id]
    velocity = compute_velocity(workspace)
    ctx = {
        "cycle_enabled": True,
        "workspace": workspace,
        "active_cycle": active,
        "active_summary": cycle_summary(active, today) if active else None,
        "cycles": cycles,
        "velocity_labels_json": json.dumps([v["label"] for v in velocity]),
        "velocity_count_json": json.dumps([v["count"] for v in velocity]),
        "velocity_points_json": json.dumps([v["points"] for v in velocity]),
    }
    if active:
        burndown = compute_cycle_burndown(active, today)
        ctx["burndown_labels_json"] = json.dumps(burndown["labels"])
        ctx["burndown_ideal_json"] = json.dumps(burndown["ideal"])
        ctx["burndown_remaining_json"] = json.dumps(burndown["remaining"])
    return render(request, "web/cycles/overview.html", ctx)
