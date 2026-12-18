from django.urls import path

from .views_activity import MyActivityView
from .views_agents import agent_session_detail, agent_session_revert, agents_overview, task_agent_work_fragment
from .views_ai import (
    ai_search,
    create_suggestions_fragment,
    milestone_ai_fragment,
    set_workspace_ai,
    task_discussion_fragment,
    task_tldr_fragment,
)
from .views_ai_insights import (
    dashboard_drift,
    dashboard_links,
    dashboard_themes,
    inbox_decisions,
    inbox_questions,
    inbox_urgent,
    my_work_before_start,
    split_task,
    task_prep_fragment,
)
from .views_attachments import (
    delete_attachment,
    serve_attachment,
    upload_project_inline_image,
    upload_task_attachment,
    upload_task_inline_image,
)
from .views_calendar import (
    calendar_feed_add,
    calendar_feed_delete,
    calendar_feed_sync,
    calendar_feed_update,
    calendar_sync_modal,
    calls_export_rotate,
    calls_ics_feed,
)
from .views_comments import (
    comment_edit_form,
    comment_fragment,
    comment_reply_form,
    delete_comment,
    edit_comment,
    post_comment,
    post_update_comment,
    toggle_reaction_view,
)
from .views_cycles import cycles_overview
from .views_dashboard import DashboardView
from .views_epics import epic_panel, epics_overview
from .views_exports import (
    export_all_tasks_json,
    export_my_work_json,
    export_project_overview_json,
    export_project_tasks_json,
)
from .views_inbox import (
    InboxView,
    archive_notification,
    bulk_notifications,
    inbox_update_preview,
    open_notification,
    read_all_notifications,
    set_notification_read,
)
from .views_insights import insights
from .views_labels import (
    create_label,
    create_label_group,
    delete_label,
    delete_label_group,
    reorder_labels,
    update_label,
    update_label_group,
)
from .views_meetings import (
    call_detail,
    calls_list,
    meeting_comment_reply_form,
    meeting_delete,
    meeting_editor,
    meeting_task_search,
    post_meeting_comment,
    task_meetings_fragment,
)
from .views_milestones import (
    epic_set_milestone,
    milestone_attach,
    milestone_close,
    milestone_delete,
    milestone_detail,
    milestone_editor,
    milestone_fill_panel,
    milestone_reopen,
    milestones_overview,
)
from .views_palette import palette_search
from .views_projects import (
    ProjectDetailView,
    ProjectListView,
    create_project,
    delete_project,
    delete_project_update,
    edit_project_update,
    post_announcement,
    post_project_update,
    set_project_archived,
    set_project_description,
    set_project_icon,
    set_project_lead,
    set_project_name,
    set_project_notify_scope,
    toggle_project_favourite,
    toggle_project_member,
    update_card_fragment,
    update_edit_form,
)
from .views_pwa import pwa_manifest, service_worker
from .views_recurring import recurring_delete, recurring_editor, recurring_list, recurring_run_now, recurring_toggle
from .views_task_create import create_task, create_task_search
from .views_task_detail import (
    TaskDetailView,
    task_activity_fragment,
    task_comments_fragment,
    task_description_fragment,
    task_meta_compact_fragment,
    task_meta_fragment,
    task_row_fragment,
    task_timeline_fragment,
    task_title_fragment,
    task_topbar_title_fragment,
)
from .views_task_edits import (
    archive_task,
    bulk_context_menu,
    cancel_task,
    delete_task,
    set_task_assignee,
    set_task_cycle,
    set_task_description,
    set_task_due_date,
    set_task_end_date,
    set_task_epic,
    set_task_milestone,
    set_task_priority,
    set_task_project,
    set_task_size,
    set_task_start_date,
    set_task_status,
    set_task_title,
    task_context_menu,
    toggle_task_favourite,
    toggle_task_label,
    turn_into_epic,
    turn_into_task,
)
from .views_task_links import (
    add_task_link,
    graph_add_link,
    mention_search,
    remove_task_link,
    similar_tasks_hint,
    task_link_search,
    task_links_fragment,
)
from .views_task_lists import AllTasksView, MyWorkView, filter_facets, my_work_facets
from .views_workspaces import (
    WorkspaceSettingsView,
    add_workspace_member,
    create_workspace,
    create_workspace_invite,
    delete_workspace,
    export_workspace_members_csv,
    remove_workspace_member,
    resend_workspace_invite,
    revoke_workspace_invite,
    set_workspace_cycles,
    set_workspace_general,
    set_workspace_member_defaults,
    set_workspace_member_role,
    set_workspace_required_fields,
    set_workspace_wip,
    switch_workspace,
    transfer_workspace_ownership,
)

app_name = "web"

urlpatterns = [
    path("", DashboardView.as_view(), name="dashboard"),
    # PWA: manifest + service worker. The worker lives at the site root so its
    # scope covers the whole origin; both are public (linked from the login
    # page too). See ADR 0029.
    path("manifest.webmanifest", pwa_manifest, name="pwa_manifest"),
    path("sw.js", service_worker, name="service_worker"),
    path("my-work/", MyWorkView.as_view(), name="my_work"),
    path("my-work/export.json", export_my_work_json, name="export_my_work_json"),
    path("my-work/facets", my_work_facets, name="my_work_facets"),
    # Links made by dragging a row onto a card on the relationship graph.
    # Not under a task path: the board speaks ids and wants JSON back.
    path("graph/link/", graph_add_link, name="graph_add_link"),
    # "Does this already exist?" under the create dialog's title field.
    # Workspace-wide and read-only; see apps/tasks/similarity.py.
    path("tasks/similar/", similar_tasks_hint, name="similar_tasks_hint"),
    path("recurring/", recurring_list, name="recurring_list"),
    path("recurring/new/", recurring_editor, name="recurring_new"),
    path("recurring/<int:pk>/edit/", recurring_editor, name="recurring_edit"),
    path("recurring/<int:pk>/toggle/", recurring_toggle, name="recurring_toggle"),
    path("recurring/<int:pk>/run/", recurring_run_now, name="recurring_run_now"),
    path("recurring/<int:pk>/delete/", recurring_delete, name="recurring_delete"),
    path("calls/", calls_list, name="calls_list"),
    path("calls/new/", meeting_editor, name="create_call"),
    path("calls/task-search/", meeting_task_search, name="meeting_task_search"),
    path("calls/<int:pk>/edit/", meeting_editor, name="edit_call"),
    path("calls/<int:pk>/delete/", meeting_delete, name="delete_call"),
    path("calls/<int:pk>/comments/", post_meeting_comment, name="post_meeting_comment"),
    path(
        "calls/<int:pk>/comments/<int:comment_id>/reply/",
        meeting_comment_reply_form,
        name="meeting_comment_reply_form",
    ),
    path("calls/<int:pk>/", call_detail, name="call_detail"),
    path("calls/calendar/", calendar_sync_modal, name="calendar_sync_modal"),
    path("calls/calendar/feeds/", calendar_feed_add, name="calendar_feed_add"),
    path("calls/calendar/feeds/<int:pk>/", calendar_feed_update, name="calendar_feed_update"),
    path("calls/calendar/feeds/<int:pk>/sync/", calendar_feed_sync, name="calendar_feed_sync"),
    path("calls/calendar/feeds/<int:pk>/delete/", calendar_feed_delete, name="calendar_feed_delete"),
    path("calls/calendar/export/", calls_export_rotate, name="calls_export_rotate"),
    path("calls/feed/<str:token>.ics", calls_ics_feed, name="calls_ics_feed"),
    path("my-activity/", MyActivityView.as_view(), name="my_activity"),
    path("agents/", agents_overview, name="agents_overview"),
    path("agents/<int:pk>/", agent_session_detail, name="agent_session_detail"),
    path("agents/<int:pk>/revert/", agent_session_revert, name="agent_session_revert"),
    path("inbox/", InboxView.as_view(), name="inbox"),
    path("inbox/bulk/", bulk_notifications, name="notifications_bulk"),
    path("inbox/read-all/", read_all_notifications, name="notifications_read_all"),
    path("inbox/updates/<int:pk>/", inbox_update_preview, name="inbox_update_preview"),
    path("inbox/<int:pk>/open/", open_notification, name="notification_open"),
    path("inbox/<int:pk>/read/", set_notification_read, name="notification_read"),
    path("inbox/<int:pk>/archive/", archive_notification, name="notification_archive"),
    path("palette/search/", palette_search, name="palette_search"),
    path("tasks/", AllTasksView.as_view(), name="all_tasks"),
    path("tasks/facets", filter_facets, name="filter_facets"),
    path("tasks/export.json", export_all_tasks_json, name="export_all_tasks_json"),
    path("cycles/", cycles_overview, name="cycles_overview"),
    path("epics/", epics_overview, name="epics_overview"),
    path("insights/", insights, name="insights"),
    path("milestones/", milestones_overview, name="milestones_overview"),
    path("milestones/new/", milestone_editor, name="milestone_new"),
    path("milestones/<int:pk>/", milestone_detail, name="milestone_detail"),
    path("milestones/<int:pk>/edit/", milestone_editor, name="milestone_edit"),
    path("milestones/<int:pk>/add/", milestone_fill_panel, name="milestone_fill_panel"),
    path("milestones/<int:pk>/attach/", milestone_attach, name="milestone_attach"),
    path("milestones/<int:pk>/close/", milestone_close, name="milestone_close"),
    path("milestones/<int:pk>/reopen/", milestone_reopen, name="milestone_reopen"),
    path("milestones/<int:pk>/delete/", milestone_delete, name="milestone_delete"),
    path("milestones/<int:pk>/ai/", milestone_ai_fragment, name="milestone_ai_fragment"),
    path("ai/search/", ai_search, name="ai_search"),
    path("ai/dashboard/links/", dashboard_links, name="ai_dashboard_links"),
    path("ai/dashboard/themes/", dashboard_themes, name="ai_dashboard_themes"),
    path("ai/dashboard/drift/", dashboard_drift, name="ai_dashboard_drift"),
    path("ai/my-work/before-start/", my_work_before_start, name="ai_before_start"),
    path("ai/inbox/urgent/", inbox_urgent, name="ai_inbox_urgent"),
    path("ai/inbox/questions/", inbox_questions, name="ai_inbox_questions"),
    path("ai/inbox/decisions/", inbox_decisions, name="ai_inbox_decisions"),
    path("ai/create-suggestions/", create_suggestions_fragment, name="ai_create_suggestions"),
    path("tasks/new/", create_task, name="create_task"),
    path("tasks/new/search/", create_task_search, name="create_task_search"),
    path("tasks/bulk-menu/", bulk_context_menu, name="bulk_context_menu"),
    path("tasks/<int:task_id>/row/", task_row_fragment, name="task_row_fragment"),
    path("workspaces/new/", create_workspace, name="create_workspace"),
    path(
        "workspaces/<slug:slug>/settings/",
        WorkspaceSettingsView.as_view(),
        name="workspace_settings",
    ),
    path(
        "workspaces/<slug:slug>/members/",
        add_workspace_member,
        name="add_workspace_member",
    ),
    path(
        "workspaces/<slug:slug>/invites/",
        create_workspace_invite,
        name="create_workspace_invite",
    ),
    path(
        "workspaces/<slug:slug>/invites/<int:invite_id>/revoke/",
        revoke_workspace_invite,
        name="revoke_workspace_invite",
    ),
    path(
        "workspaces/<slug:slug>/invites/<int:invite_id>/resend/",
        resend_workspace_invite,
        name="resend_workspace_invite",
    ),
    path(
        "workspaces/<slug:slug>/members/<int:user_id>/role/",
        set_workspace_member_role,
        name="set_workspace_member_role",
    ),
    path(
        "workspaces/<slug:slug>/members/<int:user_id>/remove/",
        remove_workspace_member,
        name="remove_workspace_member",
    ),
    path(
        "workspaces/<slug:slug>/general/",
        set_workspace_general,
        name="set_workspace_general",
    ),
    path(
        "workspaces/<slug:slug>/ai/",
        set_workspace_ai,
        name="set_workspace_ai",
    ),
    path(
        "workspaces/<slug:slug>/wip/",
        set_workspace_wip,
        name="set_workspace_wip",
    ),
    path(
        "workspaces/<slug:slug>/required-fields/",
        set_workspace_required_fields,
        name="set_workspace_required_fields",
    ),
    path(
        "workspaces/<slug:slug>/member-defaults/",
        set_workspace_member_defaults,
        name="set_workspace_member_defaults",
    ),
    path(
        "workspaces/<slug:slug>/members/export-csv/",
        export_workspace_members_csv,
        name="export_workspace_members_csv",
    ),
    path(
        "workspaces/<slug:slug>/cycles/",
        set_workspace_cycles,
        name="set_workspace_cycles",
    ),
    path(
        "workspaces/<slug:slug>/label-groups/",
        create_label_group,
        name="create_label_group",
    ),
    path(
        "workspaces/<slug:slug>/label-groups/<int:group_id>/",
        update_label_group,
        name="update_label_group",
    ),
    path(
        "workspaces/<slug:slug>/label-groups/<int:group_id>/delete/",
        delete_label_group,
        name="delete_label_group",
    ),
    path(
        "workspaces/<slug:slug>/labels/",
        create_label,
        name="create_label",
    ),
    path(
        "workspaces/<slug:slug>/labels/reorder/",
        reorder_labels,
        name="reorder_labels",
    ),
    path(
        "workspaces/<slug:slug>/labels/<int:label_id>/",
        update_label,
        name="update_label",
    ),
    path(
        "workspaces/<slug:slug>/labels/<int:label_id>/delete/",
        delete_label,
        name="delete_label",
    ),
    path(
        "workspaces/<slug:slug>/transfer-ownership/",
        transfer_workspace_ownership,
        name="transfer_workspace_ownership",
    ),
    path(
        "workspaces/<slug:slug>/delete/",
        delete_workspace,
        name="delete_workspace",
    ),
    path("projects/", ProjectListView.as_view(), name="project_list"),
    path("projects/new/", create_project, name="create_project"),
    path(
        "projects/<str:slug_prefix>/archive/",
        set_project_archived,
        name="set_project_archived",
    ),
    path(
        "projects/<str:slug_prefix>/notify-scope/",
        set_project_notify_scope,
        name="set_project_notify_scope",
    ),
    path(
        "projects/<str:slug_prefix>/delete/",
        delete_project,
        name="delete_project",
    ),
    path("projects/<str:slug_prefix>/", ProjectDetailView.as_view(), name="project_detail"),
    path(
        "projects/<str:slug_prefix>/export-tasks.json",
        export_project_tasks_json,
        name="export_project_tasks_json",
    ),
    path(
        "projects/<str:slug_prefix>/export-overview.json",
        export_project_overview_json,
        name="export_project_overview_json",
    ),
    path(
        "projects/<str:slug_prefix>/mention-search/",
        mention_search,
        name="mention_search",
    ),
    path(
        "projects/<str:slug_prefix>/lead/",
        set_project_lead,
        name="set_project_lead",
    ),
    path(
        "projects/<str:slug_prefix>/insights/",
        insights,
        name="project_insights",
    ),
    path(
        "projects/<str:slug_prefix>/updates/post/",
        post_project_update,
        name="post_project_update",
    ),
    path(
        "announcements/post/",
        post_announcement,
        name="post_announcement",
    ),
    path(
        "updates/<int:pk>/comment/",
        post_update_comment,
        name="post_update_comment",
    ),
    path(
        "updates/<int:pk>/edit-form/",
        update_edit_form,
        name="update_edit_form",
    ),
    path(
        "updates/<int:pk>/card/",
        update_card_fragment,
        name="update_card_fragment",
    ),
    path(
        "updates/<int:pk>/edit/",
        edit_project_update,
        name="edit_project_update",
    ),
    path(
        "updates/<int:pk>/delete/",
        delete_project_update,
        name="delete_project_update",
    ),
    path(
        "reactions/<str:target_type>/<int:target_id>/toggle/",
        toggle_reaction_view,
        name="toggle_reaction",
    ),
    path(
        "projects/<str:slug_prefix>/description/",
        set_project_description,
        name="set_project_description",
    ),
    path(
        "projects/<str:slug_prefix>/icon/",
        set_project_icon,
        name="set_project_icon",
    ),
    path(
        "projects/<str:slug_prefix>/name/",
        set_project_name,
        name="set_project_name",
    ),
    path(
        "projects/<str:slug_prefix>/favourite/",
        toggle_project_favourite,
        name="toggle_project_favourite",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/favourite/",
        toggle_task_favourite,
        name="toggle_task_favourite",
    ),
    path(
        "workspace/switch/<int:workspace_id>/",
        switch_workspace,
        name="switch_workspace",
    ),
    path(
        "projects/<str:slug_prefix>/members/toggle/",
        toggle_project_member,
        name="toggle_project_member",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/",
        TaskDetailView.as_view(),
        name="task_detail",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/status/",
        set_task_status,
        name="set_task_status",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/priority/",
        set_task_priority,
        name="set_task_priority",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/size/",
        set_task_size,
        name="set_task_size",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/project/",
        set_task_project,
        name="set_task_project",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/cycle/",
        set_task_cycle,
        name="set_task_cycle",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/milestone/",
        set_task_milestone,
        name="set_task_milestone",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/epic-milestone/",
        epic_set_milestone,
        name="epic_set_milestone",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/epic/",
        set_task_epic,
        name="set_task_epic",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/epic-panel/",
        epic_panel,
        name="epic_panel",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/turn-into-epic/",
        turn_into_epic,
        name="turn_into_epic",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/turn-into-task/",
        turn_into_task,
        name="turn_into_task",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/cancel/",
        cancel_task,
        name="cancel_task",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/delete/",
        delete_task,
        name="delete_task",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/context-menu/",
        task_context_menu,
        name="task_context_menu",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/assignee/",
        set_task_assignee,
        name="set_task_assignee",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/due-date/",
        set_task_due_date,
        name="set_task_due_date",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/start-date/",
        set_task_start_date,
        name="set_task_start_date",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/end-date/",
        set_task_end_date,
        name="set_task_end_date",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/title/",
        set_task_title,
        name="set_task_title",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/description/",
        set_task_description,
        name="set_task_description",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/labels/toggle/",
        toggle_task_label,
        name="toggle_task_label",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/links/search/",
        task_link_search,
        name="task_link_search",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/links/",
        task_links_fragment,
        name="task_links_fragment",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/meetings/",
        task_meetings_fragment,
        name="task_meetings_fragment",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/ai/tldr/",
        task_tldr_fragment,
        name="task_ai_tldr",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/ai/discussion/",
        task_discussion_fragment,
        name="task_ai_discussion",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/ai/prep/",
        task_prep_fragment,
        name="task_ai_prep",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/ai/split/",
        split_task,
        name="ai_split_task",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/agent-work/",
        task_agent_work_fragment,
        name="task_agent_work_fragment",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/links/add/",
        add_task_link,
        name="add_task_link",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/links/remove/",
        remove_task_link,
        name="remove_task_link",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/attachments/upload/",
        upload_task_attachment,
        name="upload_task_attachment",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/inline-image/",
        upload_task_inline_image,
        name="upload_task_inline_image",
    ),
    path(
        "projects/<str:slug_prefix>/inline-image/",
        upload_project_inline_image,
        name="upload_project_inline_image",
    ),
    path(
        "attachments/<int:pk>/delete/",
        delete_attachment,
        name="delete_attachment",
    ),
    path(
        "attachments/<int:pk>/",
        serve_attachment,
        name="serve_attachment",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/comments/",
        post_comment,
        name="post_comment",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/comments/<int:comment_id>/reply-form/",
        comment_reply_form,
        name="comment_reply_form",
    ),
    path(
        "comments/<int:comment_id>/fragment/",
        comment_fragment,
        name="comment_fragment",
    ),
    path(
        "comments/<int:comment_id>/edit-form/",
        comment_edit_form,
        name="comment_edit_form",
    ),
    path(
        "comments/<int:comment_id>/edit/",
        edit_comment,
        name="edit_comment",
    ),
    path(
        "comments/<int:comment_id>/delete/",
        delete_comment,
        name="delete_comment",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/archive/",
        archive_task,
        name="archive_task",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/activity/",
        task_activity_fragment,
        name="task_activity_fragment",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/meta/",
        task_meta_fragment,
        name="task_meta_fragment",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/meta-compact/",
        task_meta_compact_fragment,
        name="task_meta_compact_fragment",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/timeline/",
        task_timeline_fragment,
        name="task_timeline_fragment",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/title-fragment/",
        task_title_fragment,
        name="task_title_fragment",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/topbar-title/",
        task_topbar_title_fragment,
        name="task_topbar_title_fragment",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/description-fragment/",
        task_description_fragment,
        name="task_description_fragment",
    ),
    path(
        "projects/<str:slug_prefix>/<int:number>/comments-fragment/",
        task_comments_fragment,
        name="task_comments_fragment",
    ),
]
