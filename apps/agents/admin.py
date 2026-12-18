from django.contrib import admin

from unfold.admin import ModelAdmin, TabularInline

from .models import AgentDecision, AgentProposal, AgentSession, AgentSessionEntry


class AgentSessionEntryInline(TabularInline):
    model = AgentSessionEntry
    extra = 0
    fields = [
        "created_at",
        "kind",
        "text",
        "url",
        "ok",
    ]
    readonly_fields = [
        "created_at",
    ]


@admin.register(AgentSession)
class AgentSessionAdmin(ModelAdmin):
    list_display = [
        "started_at",
        "user",
        "client",
        "title",
        "task",
        "status",
        "implicit",
        "reverted_at",
    ]
    list_filter = [
        "status",
        "implicit",
        "workspace",
    ]
    search_fields = [
        "title",
        "client",
        "summary",
    ]
    raw_id_fields = [
        "user",
        "workspace",
        "task",
        "token",
        "reverted_by",
    ]
    inlines = [
        AgentSessionEntryInline,
    ]


@admin.register(AgentDecision)
class AgentDecisionAdmin(ModelAdmin):
    list_display = [
        "created_at",
        "asked_by",
        "addressed_to",
        "status",
        "question",
    ]
    list_filter = [
        "status",
        "workspace",
    ]
    search_fields = [
        "question",
        "answer",
    ]
    raw_id_fields = [
        "workspace",
        "session",
        "task",
        "asked_by",
        "addressed_to",
        "answered_by",
    ]


@admin.register(AgentProposal)
class AgentProposalAdmin(ModelAdmin):
    list_display = [
        "created_at",
        "proposed_by",
        "addressed_to",
        "status",
        "title",
    ]
    list_filter = [
        "status",
        "workspace",
    ]
    search_fields = [
        "title",
        "summary",
    ]
    raw_id_fields = [
        "workspace",
        "session",
        "task",
        "proposed_by",
        "addressed_to",
        "decided_by",
    ]
