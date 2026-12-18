---
name: task-flow
description: Wrap code-changing work in the Acta task loop. Find or create the task, read it before editing, keep a work log people can review and undo, ask a person instead of guessing, prove the change with tests and close the task from the commit. Use for any request to implement, fix, refactor, migrate or debug code in a repository whose work is tracked in Acta.
---

# Acta task flow

A loop around every piece of real work: find the task, read it, log the work, prove it, close it.
Announce each stage in one short line. Reply in the user's language.

`acta_*` below means the tools of the Acta MCP server this plugin connects. If several Acta servers
are connected, pick the one whose workspaces hold this repository's projects (`acta_context` lists
them) and never mix two servers in one task.

## 1. Scope gate

Run the loop only when the request will change the repository: a feature, a bug fix, a refactor, a
migration, config or infra. Skip it, and do not mention Acta, for explaining code, read-only
questions, throwaway snippets, reviewing a diff or plain conversation. When in doubt: would a
colleague open a ticket for it?

## Waiting for you

`acta_context` may return things that wait on the user. Show them early, briefly:

- `questions_for_you`: other agents' questions. Show who asks, the task and the options, and record
  the answer with `acta_session` `action: "answer"`, `decision`, `answer` (or `action: "withdraw"`).
- `proposals_for_you`: batches of task changes other agents suggested. `acta_proposal`
  `action: "get"` shows the diff; apply what the user approves (`action: "apply"`, `items` for a
  part) or `action: "reject"`.
- `milestone_warnings`: milestones whose forecast passes their date. Mention them; the `milestone`
  prompt gives the full briefing.

## 2. Find the task before creating one

Duplicates are the main failure mode. Search first, always.

1. A task key in the message (`ACTA-128`) or one the session hook found → `acta_get`
   with `ref` set to it, and stop searching.
2. Otherwise `acta_search` with `similar_to` set to a one-line description of the request. It checks
   by meaning and by words. Then one `acta_search` with `q` on the main noun (module, model,
   endpoint), in the other language too if the request mixes languages.
3. One plausible match → use it and say `Working under ACTA-128: <title>`. Several → ask the user
   which. None → create.

## 3. Create the task

`acta_context` gives the live workspaces and projects with a one-line description of each; never
guess a prefix from memory. Create silently when exactly one project fits; ask the user when two
fit, when the workspace is unclear or when the work spans projects.

`acta_task_save` without `slug`: `project`, a short imperative `title` in the user's language, a
`description` with the request and the affected module, `done_criteria` (checkable statements),
`assignee: "me"` unless the user named someone, and `link` to related tasks found in step 2. Report it in one line:
`Created ACTA-131: <title>`.

## 4. Read before editing

1. `acta_get` on the task. It returns the description, comments, links, subtasks and recent
   activity: the real requirements are often in the comments. It also lists earlier agent sessions
   and linked commits, so you can see what was already tried. Its `spec` holds the plan, the done
   criteria, the project's definition of done and `readiness` (what is missing before you start);
   a subtask's `epic_context` holds the epic's goal, decisions and finished siblings. Follow them.
2. The repository's own docs: README, `docs/`, ADRs, module notes, CLAUDE.md.
3. The code around the change, its tests, and `git log` on the files you will touch.

Summarise in at most five bullets and raise anything in the task that contradicts the code before
you implement, not during.

## 5. Open the work log

`acta_session` `action: "start"`, `task`, a `title` for this piece of work and a `plan` of 3 to 7
steps (the task's own plan when it has one). People watch the log on the task and on the Agents page, and can undo everything a session
changed with one button, so one session per piece of work.

While working:

- Tick the task's plan with `acta_task_save` `plan` as steps complete.
- `action: "log"` with `kind` `step`, `test` (with `ok`), `commit` or `pr` (with `url`), `error` or
  `note`. Send the whole `plan` again, steps as `{text, done}`, when a step completes.
- When a decision belongs to a person (product behaviour, data loss, a choice between designs),
  ask instead of guessing. The user in this chat: just ask here. Someone else, or the user while
  you run unattended: `action: "ask"` with `question`, `options`, `to` (username) and `task`. Their
  own AI client shows it the next time it opens Acta. Go on with work that does not depend on the
  answer, or end the turn; `action: "check"` shows the answers later.

## 6. Do the work

Follow the conventions already in the module. Keep the change to the task; anything else you
notice becomes a new task (step 3), not scope creep.

## 7. Tests are the exit gate

1. Find the tests for what changed and run them with the repository's own runner.
2. No tests cover it → write them, then run them.
3. Failures → fix and re-run. After three failed rounds stop and report what fails.
4. Tests cannot run here (no database, no services) → say so plainly with the reason. Never imply
   tests passed when they did not run.
5. Log each run: `acta_session` `action: "log"`, `kind: "test"`, `ok`.

## 8. Close the loop

- Keep git free of the tracker: no task keys or Acta links in commit messages, branch names or
  code. The link lives in Acta: after each commit, `acta_session` `action: "log"`,
  `kind: "commit"`, the hash as `text` (and its GitHub URL as `url` once pushed).
- Check every done criterion first; tick the ones met with `acta_task_save` `done_criteria` and
  say which are not.
- `acta_session` `action: "finish"`, `status: "done"` (or `failed`), and a `summary`: what changed,
  which files, the test result, and what a reviewer should check.
- Change the task's status, archive or delete only when the user asks.
- Several changes to other tasks (re-planning, splitting, triage) go as one `acta_proposal`
  `action: "create"` for the user to approve, not as direct writes.

## Anti-patterns

- Creating a task without `acta_search similar_to` first.
- Inventing a project prefix instead of reading `acta_context`.
- Editing code before step 4.
- Guessing a decision that belongs to a person instead of `acta_session ask`.
- Reporting success on untested code.
- Running the ceremony for "what does this function do".
