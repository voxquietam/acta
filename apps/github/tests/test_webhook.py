"""The GitHub webhook: commits and pull requests that name a task key.

See docs/decisions/0045-agent-sessions.md and :mod:`apps.github.services`.
"""

import hashlib
import hmac
import json

from django.test import Client

import pytest

from apps.activity.models import ActivityLog
from apps.github.models import CodeLink
from apps.github.services import closing_keys, mentioned_keys
from apps.projects.tests.factories import ProjectFactory
from apps.tasks.tests.factories import TaskFactory
from apps.workspaces.tests.factories import WorkspaceFactory

SECRET = "s3cret"


@pytest.fixture
def task(db, settings):
    """A to-do task ACTA-<n> and a configured webhook secret."""
    settings.ACTA_GITHUB_WEBHOOK_SECRET = SECRET
    project = ProjectFactory(workspace=WorkspaceFactory(slug="team"), slug_prefix="ACTA")
    return TaskFactory(project=project, status="to-do")


def deliver(event, payload, secret=SECRET, query=""):
    """Post a signed delivery and return the response."""
    body = json.dumps(payload).encode()
    signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return Client().post(
        f"/integrations/github/webhook/{query}",
        data=body,
        content_type="application/json",
        HTTP_X_GITHUB_EVENT=event,
        HTTP_X_HUB_SIGNATURE_256=signature,
    )


def push(branch, *messages, sha_prefix="a"):
    """Build a push payload with one commit per message."""
    return {
        "ref": f"refs/heads/{branch}",
        "repository": {"full_name": "acme/app", "default_branch": "main"},
        "commits": [
            {
                "id": f"{sha_prefix}{index:039d}",
                "message": message,
                "url": f"https://github.com/acme/app/commit/{sha_prefix}{index:039d}",
                "author": {"username": "vox", "name": "Vox"},
            }
            for index, message in enumerate(messages)
        ],
    }


class TestParsing:
    def test_keys_are_found_in_messages_and_branches(self):
        assert mentioned_keys("feat(x): thing for acta-12", "feature/ACTA-7-login") == ["ACTA-12", "ACTA-7"]
        assert mentioned_keys("utf-8 and sha-256 are not keys? they are") == ["UTF-8", "SHA-256"]

    def test_closing_keywords(self):
        assert closing_keys("fix(login): redirect\n\nFixes ACTA-12, ACTA-13 and WEB-2") == {
            "ACTA-12",
            "ACTA-13",
            "WEB-2",
        }
        assert closing_keys("refs ACTA-12") == set()


class TestDelivery:
    def test_without_a_secret_the_endpoint_does_not_exist(self, task, settings):
        settings.ACTA_GITHUB_WEBHOOK_SECRET = ""
        assert deliver("push", push("dev", f"x {task.slug}")).status_code == 404

    def test_a_bad_signature_is_refused(self, task):
        assert deliver("push", push("dev", f"x {task.slug}"), secret="wrong").status_code == 401

    def test_a_feature_branch_commit_links_and_starts_the_task(self, task):
        response = deliver("push", push(f"feature/{task.slug.lower()}-login", "wip: login form"))
        assert response.status_code == 200
        task.refresh_from_db()
        assert task.status == "in-progress"
        link = task.code_links.get()
        assert (link.kind, link.state, link.branch) == ("commit", "pushed", f"feature/{task.slug.lower()}-login")
        row = ActivityLog.objects.get(event_type="task.code_linked")
        assert (row.via, row.client, row.actor) == ("github", "acme/app", None)
        status_row = ActivityLog.objects.get(event_type="task.status_changed")
        assert status_row.via == "github"

    def test_a_closing_commit_on_dev_finishes_the_task_and_the_rebased_copy_updates_the_link(self, task):
        message = f"fix(login): redirect after sign-in\n\nFixes {task.slug}"
        deliver("push", push("feature/login", message, sha_prefix="a"))
        task.refresh_from_db()
        assert task.status == "in-progress"
        deliver("push", push("dev", message, sha_prefix="b"))
        task.refresh_from_db()
        assert task.status == "done"
        link = task.code_links.get()
        assert link.state == "landed"
        assert link.ref.startswith("b")

    def test_a_mention_on_dev_without_a_keyword_does_not_close(self, task):
        deliver("push", push("dev", f"refactor: tidy up around {task.slug}"))
        task.refresh_from_db()
        assert task.status == "in-progress"

    def test_status_never_moves_backwards(self, task):
        task.status = "done"
        task.save()
        deliver("push", push("feature/x", f"follow-up for {task.slug}"))
        task.refresh_from_db()
        assert task.status == "done"

    def test_an_ambiguous_prefix_is_skipped_unless_the_workspace_is_given(self, task):
        other = ProjectFactory(workspace=WorkspaceFactory(slug="other"), slug_prefix="ACTA")
        twin = TaskFactory(project=other, status="to-do")
        assert twin.number == task.number
        deliver("push", push("feature/x", f"wip {task.slug}"))
        assert not CodeLink.objects.exists()
        deliver("push", push("feature/x", f"wip {task.slug}"), query="?workspace=team")
        assert CodeLink.objects.get().task == task


class TestPullRequests:
    def pr(self, task, action, *, draft=False, merged=False, state="open"):
        """Build a pull_request payload naming ``task`` in its title."""
        return {
            "action": action,
            "repository": {"full_name": "acme/web"},
            "pull_request": {
                "number": 5,
                "title": f"{task.slug}: new header",
                "body": "",
                "html_url": "https://github.com/acme/web/pull/5",
                "draft": draft,
                "merged": merged,
                "state": state,
                "head": {"ref": "header"},
                "user": {"login": "kate"},
            },
        }

    def test_open_review_merge(self, task):
        deliver("pull_request", self.pr(task, "opened", draft=True))
        task.refresh_from_db()
        assert task.status == "in-progress"
        deliver("pull_request", self.pr(task, "ready_for_review"))
        task.refresh_from_db()
        assert task.status == "in-review"
        deliver("pull_request", self.pr(task, "closed", merged=True, state="closed"))
        task.refresh_from_db()
        assert task.status == "done"
        link = task.code_links.get()
        assert (link.kind, link.ref, link.state, link.author) == ("pr", "5", "merged", "kate")

    def test_unhandled_events_are_acknowledged(self, task):
        assert deliver("ping", {"zen": "hi"}).status_code == 202
