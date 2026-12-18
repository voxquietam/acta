from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("workspaces", "0011_workspace_ready_enabled"),
    ]

    operations = [
        migrations.AddField(
            model_name="workspace",
            name="ai_enabled",
            field=models.BooleanField(
                default=True,
                help_text=(
                    "When true (default), the workspace shows the server-side AI extras — TL;DR, discussion "
                    "summaries, create suggestions, search in plain words — provided the server has a chat "
                    "model configured. Turning it off hides them; similar-task suggestions from embeddings stay"
                ),
            ),
        ),
    ]
