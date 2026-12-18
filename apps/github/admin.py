from django.contrib import admin

from unfold.admin import ModelAdmin

from .models import CodeLink


@admin.register(CodeLink)
class CodeLinkAdmin(ModelAdmin):
    list_display = [
        "task",
        "kind",
        "repo",
        "ref",
        "state",
        "branch",
        "updated_at",
    ]
    list_filter = [
        "kind",
        "state",
    ]
    search_fields = [
        "repo",
        "ref",
        "title",
    ]
    raw_id_fields = [
        "task",
    ]
