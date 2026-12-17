from django.contrib import admin

from .models import CalendarFeed, Meeting


@admin.register(Meeting)
class MeetingAdmin(admin.ModelAdmin):
    list_display = [
        "title",
        "happened_at",
        "human_duration",
        "project",
        "created_by",
    ]
    list_filter = [
        "workspace",
        "source",
        "happened_at",
    ]
    search_fields = [
        "title",
        "notes",
        "project__name",
        "project__slug_prefix",
    ]
    autocomplete_fields = [
        "workspace",
        "project",
        "created_by",
        "calendar_feed",
    ]
    filter_horizontal = [
        "participants",
        "tasks",
    ]
    readonly_fields = [
        "created_at",
        "updated_at",
    ]
    date_hierarchy = "happened_at"
    fieldsets = [
        (
            "Meeting",
            {
                "fields": [
                    "workspace",
                    "project",
                    "title",
                    "happened_at",
                    "duration_minutes",
                    "participants",
                    "notes",
                    "created_by",
                ],
            },
        ),
        (
            "Links",
            {
                "fields": [
                    "tasks",
                ],
            },
        ),
        (
            "Calendar import",
            {
                "fields": [
                    "source",
                    "external_uid",
                    "external_url",
                    "calendar_feed",
                ],
            },
        ),
        (
            "Timestamps",
            {
                "fields": [
                    "created_at",
                    "updated_at",
                ],
            },
        ),
    ]


@admin.register(CalendarFeed)
class CalendarFeedAdmin(admin.ModelAdmin):
    list_display = [
        "display_name",
        "user",
        "workspace",
        "mode",
        "is_active",
        "last_synced_at",
        "last_error",
    ]
    list_filter = [
        "workspace",
        "mode",
        "is_active",
    ]
    search_fields = [
        "name",
        "user__email",
    ]
    autocomplete_fields = [
        "user",
        "workspace",
    ]
    readonly_fields = [
        "last_synced_at",
        "last_error",
        "created_at",
    ]
