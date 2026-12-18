"""Formatted AI answers: a safe Markdown subset with known task keys linked."""

import pytest

from apps.ai import render
from apps.ai.tests.test_ai import ON, answer
from apps.projects.tests.factories import ProjectFactory
from apps.tasks.tests.factories import TaskFactory
from apps.workspaces.tests.factories import WorkspaceFactory


class TestRender:
    def test_bullets_bold_and_code(self):
        html = render.render("- **Status:** waits on `get_year()`\n- **Next:** fix it")
        assert "<ul>" in html and "<strong>Status:</strong>" in html
        assert "<code>get_year()</code>" in html

    def test_lines_keep_their_breaks(self):
        assert "<br" in render.render("**Status:** one\n**Next:** two")

    def test_markup_and_links_are_stripped(self):
        html = render.render("<script>alert(1)</script> [click](http://evil.test) ![x](http://x.test/a.png)")
        assert "<script" not in html and "<a" not in html and "<img" not in html
        assert "click" in html

    def test_keys_are_linked_only_where_allowed_and_not_inside_code(self):
        html = render.render(
            "See EDBO-12 and HRW-3, not `run(EDBO-12)`.",
            link={"EDBO-12": "/w/x/EDBO/12/"}.get,
        )
        assert html.count('href="/w/x/EDBO/12/"') == 1
        assert "HRW-3" in html and 'href="/w/x/HRW' not in html
        assert "<code>run(EDBO-12)</code>" in html

    def test_a_key_alone_in_backticks_is_a_link_when_known(self):
        html = render.render("Unblock `EDBO-12` and `HRW-3`.", link={"EDBO-12": "/w/x/EDBO/12/"}.get)
        assert '<a class="acta-task-mention" href="/w/x/EDBO/12/">EDBO-12</a>' in html
        assert "<code>HRW-3</code>" in html

    def test_inline_keeps_only_inline_tags(self):
        html = render.render("- a **b** `c`\n\nnext", inline=True)
        assert "<ul>" not in html and "<p>" not in html and "<li>" not in html
        assert "<strong>b</strong>" in html and "<code>c</code>" in html


@pytest.mark.django_db
class TestTemplate:
    @ON
    def test_tldr_links_a_visible_task_and_leaves_a_foreign_one(self, client):
        workspace = WorkspaceFactory()
        project = ProjectFactory(workspace=workspace, slug_prefix="AIX")
        task = TaskFactory(project=project, description="Background. " * 40)
        blocker = TaskFactory(project=project)
        foreign = TaskFactory(project=ProjectFactory(workspace=WorkspaceFactory(), slug_prefix="FOR"))
        client.force_login(workspace.owner)
        text = f"- **Status:** waits on {blocker.slug} and {foreign.slug}\n- **Next:** fix `x`"
        with answer(text):
            body = client.get(f"/projects/AIX/{task.number}/ai/tldr/").content.decode()
        assert "<strong>Status:</strong>" in body and "<code>x</code>" in body
        assert f">{blocker.slug}</a>" in body
        assert f">{foreign.slug}</a>" not in body and foreign.slug in body


class TestLooseLayout:
    def test_mixed_lines_become_one_list(self):
        html = render.render("Decided: ship.\n• Open: who reviews?")
        assert html.count("<li>") == 2

    def test_a_list_after_a_paragraph_is_still_a_list(self):
        html = render.render("Two things help.\n\nIntro line\n- one\n- two")
        assert "<p>Intro line</p>" in html and html.count("<li>") == 2
