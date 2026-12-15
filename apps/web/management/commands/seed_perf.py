"""Seed a synthetic workspace for the performance bench (S0).

The data shape mirrors the December 2026 performance audit: one workspace,
five projects of 600 tasks each, eight members, twelve labels, plus
comments, activity log rows and inbox notifications so every key page has
realistic content. Everything is generated from a fixed random seed, so two
runs on two machines produce the same rows and the bench numbers stay
comparable.

The command is idempotent: a complete seed is detected and left alone. A
partial or differently-sized seed is dropped and rebuilt, but only when the
workspace is owned by a ``perf-*`` user, so a real workspace that happens to
share the slug is never touched.
"""

import datetime
import random

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.activity.models import ActivityLog
from apps.comments.models import Comment
from apps.labels.models import Label
from apps.notifications.models import Notification
from apps.projects.models import Project
from apps.tasks.models import Task
from apps.workspaces.models import Workspace, WorkspaceMember

PERF_USER_PREFIX = "perf-"
PERF_PASSWORD = "perf"
RANDOM_SEED = 20261215

STATUS_WEIGHTS = [
    (Task.STATUS_PLANNED, 10),
    (Task.STATUS_READY, 5),
    (Task.STATUS_TODO, 25),
    (Task.STATUS_IN_PROGRESS, 20),
    (Task.STATUS_IN_REVIEW, 10),
    (Task.STATUS_DONE, 25),
    (Task.STATUS_CANCELLED, 5),
]

PROJECT_SPECS = [
    ("Platform", "PLT", "server", "blue"),
    ("Mobile app", "MOB", "smartphone", "violet"),
    ("Marketing site", "WEB", "globe", "emerald"),
    ("Data pipeline", "DAT", "database", "amber"),
    ("Operations", "OPS", "wrench", "rose"),
]

LABEL_SPECS = [
    ("bug", "#e11d48"),
    ("feature", "#2563eb"),
    ("chore", "#71717a"),
    ("frontend", "#7c3aed"),
    ("backend", "#0891b2"),
    ("infra", "#ea580c"),
    ("design", "#db2777"),
    ("docs", "#65a30d"),
    ("security", "#dc2626"),
    ("performance", "#ca8a04"),
    ("customer", "#0d9488"),
    ("tech-debt", "#9333ea"),
]

TITLE_VERBS = [
    "Fix",
    "Add",
    "Refactor",
    "Investigate",
    "Document",
    "Migrate",
    "Speed up",
    "Remove",
    "Review",
    "Polish",
]

TITLE_OBJECTS = [
    "login redirect on expired session",
    "export of the weekly report",
    "kanban drag-and-drop between columns",
    "search ranking for short queries",
    "notification digest timing",
    "billing page layout on narrow screens",
    "retry policy for webhook delivery",
    "dark theme contrast in the sidebar",
    "CSV import of legacy tasks",
    "permission check on archived projects",
    "date picker keyboard navigation",
    "API rate limit headers",
    "onboarding checklist copy",
    "background job for stale drafts",
    "attachment preview for PDFs",
]

COMMENT_BODIES = [
    "Looked into this, the root cause is in the serializer.",
    "Can we split this into two smaller tasks?",
    "Pushed a draft, would appreciate a quick review.",
    "Blocked on the design decision, pinging the team.",
    "Verified on staging, works as expected.",
    "Moving this to the next cycle, scope grew.",
]


class Command(BaseCommand):
    """Create or refresh the synthetic bench workspace."""

    help = "Seed a deterministic synthetic workspace for the performance bench (S0)"

    def add_arguments(self, parser):
        """Register the command-line options.

        Args:
            parser: The ``argparse`` parser Django hands to every command.
        """
        parser.add_argument(
            "--workspace",
            default="perf",
            help="Slug of the bench workspace (default: perf)",
        )
        parser.add_argument(
            "--projects",
            type=int,
            default=5,
            help="Number of projects (default: 5, at most 5)",
        )
        parser.add_argument(
            "--tasks-per-project",
            type=int,
            default=600,
            help="Tasks in each project (default: 600)",
        )
        parser.add_argument(
            "--members",
            type=int,
            default=8,
            help="Workspace members, perf-1 is the owner (default: 8)",
        )
        parser.add_argument(
            "--reset",
            action="store_true",
            help="Drop and rebuild the bench workspace even if it is complete",
        )

    def handle(self, *args, **options):
        """Seed the workspace unless an identical seed is already present.

        Args:
            *args: Unused positional arguments.
            **options: Parsed command-line options.

        Raises:
            CommandError: On production settings, on invalid sizes, or when
                the slug belongs to a workspace that the seed did not create.
        """
        if (settings.SETTINGS_MODULE or "").endswith(".prod"):
            raise CommandError("seed_perf refuses to run with production settings")
        n_projects = options["projects"]
        per_project = options["tasks_per_project"]
        n_members = options["members"]
        if not 1 <= n_projects <= len(PROJECT_SPECS):
            raise CommandError(f"--projects must be between 1 and {len(PROJECT_SPECS)}")
        if per_project < 10 or n_members < 1:
            raise CommandError("--tasks-per-project must be at least 10 and --members at least 1")

        slug = options["workspace"]
        expected = n_projects * per_project
        existing = Workspace.objects.filter(slug=slug).select_related("owner").first()
        if existing is not None:
            if not existing.owner.username.startswith(PERF_USER_PREFIX):
                raise CommandError(f"Workspace '{slug}' exists and was not created by seed_perf; refusing to touch it")
            have = Task.objects.filter(project__workspace=existing).count()
            if have == expected and not options["reset"]:
                self.stdout.write(f"Workspace '{slug}' already seeded with {have} tasks, nothing to do")
                return
            self.stdout.write(f"Dropping workspace '{slug}' ({have} tasks) to rebuild it")
            existing.delete()

        with transaction.atomic():
            counts = self._seed(slug, n_projects, per_project, n_members)
        summary = ", ".join(f"{v} {k}" for k, v in counts.items())
        self.stdout.write(self.style.SUCCESS(f"Seeded workspace '{slug}': {summary}"))
        self.stdout.write(f"Log in as {PERF_USER_PREFIX}1 / {PERF_PASSWORD}")

    def _seed(self, slug, n_projects, per_project, n_members):
        """Create every row of the bench workspace.

        Args:
            slug: Workspace slug.
            n_projects: Number of projects to create.
            per_project: Tasks per project.
            n_members: Workspace members to create or reuse.

        Returns:
            A mapping of row kind to the number of rows created.
        """
        rng = random.Random(RANDOM_SEED)
        now = timezone.now()
        users = self._users(n_members)
        owner = users[0]
        workspace = Workspace.objects.create(
            name="Perf bench",
            slug=slug,
            owner=owner,
        )
        WorkspaceMember.objects.bulk_create(
            [
                WorkspaceMember(
                    user=user,
                    workspace=workspace,
                    role=self._role_for(i),
                )
                for i, user in enumerate(users)
            ],
        )
        get_user_model().objects.filter(pk__in=[u.pk for u in users]).update(active_workspace=workspace)

        labels = Label.objects.bulk_create(
            [
                Label(
                    workspace=workspace,
                    name=name,
                    color=color,
                    position=i,
                )
                for i, (name, color) in enumerate(LABEL_SPECS)
            ],
        )

        projects = Project.objects.bulk_create(
            [
                Project(
                    workspace=workspace,
                    name=name,
                    slug_prefix=prefix,
                    icon=icon,
                    icon_color=color,
                    lead=users[i % len(users)],
                    next_task_number=per_project + 1,
                )
                for i, (name, prefix, icon, color) in enumerate(PROJECT_SPECS[:n_projects])
            ],
        )
        ProjectMembers = Project.members.through
        ProjectMembers.objects.bulk_create(
            [ProjectMembers(project_id=p.pk, user_id=u.pk) for p in projects for u in users],
        )

        tasks = Task.objects.bulk_create(
            [task for project in projects for task in self._tasks(rng, project, per_project, users, now)],
            batch_size=1000,
        )
        self._backdate(rng, tasks, now)
        self._link_epics_and_parents(rng, tasks)

        TaskLabels = Task.labels.through
        task_labels = []
        for task in tasks:
            for label in rng.sample(labels, rng.choice([0, 1, 1, 2, 2, 3])):
                task_labels.append(TaskLabels(task_id=task.pk, label_id=label.pk))
        TaskLabels.objects.bulk_create(
            task_labels,
            batch_size=2000,
        )

        comments = []
        for task in tasks:
            for _ in range(rng.choice([0, 0, 1, 2, 3])):
                comments.append(
                    Comment(
                        task=task,
                        author=rng.choice(users),
                        body=rng.choice(COMMENT_BODIES),
                    ),
                )
        Comment.objects.bulk_create(
            comments,
            batch_size=2000,
        )

        activity = ActivityLog.objects.bulk_create(
            list(self._activity(rng, workspace, tasks, users)),
            batch_size=2000,
        )
        notifications = Notification.objects.bulk_create(
            list(self._notifications(rng, workspace, tasks, users)),
            batch_size=1000,
        )
        return {
            "members": len(users),
            "projects": len(projects),
            "labels": len(labels),
            "tasks": len(tasks),
            "task-labels": len(task_labels),
            "comments": len(comments),
            "activity rows": len(activity),
            "notifications": len(notifications),
        }

    def _users(self, n_members):
        """Return ``perf-1`` … ``perf-N``, creating any that are missing.

        Args:
            n_members: How many bench users to return.

        Returns:
            The users in order, ``perf-1`` first.
        """
        User = get_user_model()
        users = []
        for i in range(1, n_members + 1):
            username = f"{PERF_USER_PREFIX}{i}"
            user, created = User.objects.get_or_create(
                username=username,
                defaults={
                    "email": f"{username}@bench.invalid",
                    "first_name": "Perf",
                    "last_name": f"User {i}",
                },
            )
            if created:
                user.set_password(PERF_PASSWORD)
                user.save(
                    update_fields=[
                        "password",
                    ],
                )
            users.append(user)
        return users

    @staticmethod
    def _role_for(index):
        """Return the workspace role for the member at ``index``.

        Args:
            index: Zero-based position of the member.

        Returns:
            ``owner`` for the first member, ``admin`` for the second, ``member`` otherwise.
        """
        if index == 0:
            return WorkspaceMember.OWNER
        if index == 1:
            return WorkspaceMember.ADMIN
        return WorkspaceMember.MEMBER

    @staticmethod
    def _tasks(rng, project, per_project, users, now):
        """Yield unsaved tasks for one project.

        The first five tasks of each project are epics; the rest are plain
        tasks with a weighted status mix, so roughly 80% are visible in the
        default All Tasks view (planned, ready and cancelled are hidden).

        Args:
            rng: Seeded random generator.
            project: The saved project the tasks belong to.
            per_project: Number of tasks to yield.
            users: Candidate assignees and reporters.
            now: Reference time for dates.

        Yields:
            Unsaved :class:`Task` instances with numbers already assigned.
        """
        statuses = [s for s, _ in STATUS_WEIGHTS]
        weights = [w for _, w in STATUS_WEIGHTS]
        today = now.date()
        for number in range(1, per_project + 1):
            is_epic = number <= 5
            status = rng.choices(statuses, weights)[0]
            done = status == Task.STATUS_DONE
            completed_at = now - datetime.timedelta(days=rng.randint(0, 60)) if done else None
            yield Task(
                project=project,
                number=number,
                kind=Task.KIND_EPIC if is_epic else Task.KIND_TASK,
                title=f"{rng.choice(TITLE_VERBS)} {rng.choice(TITLE_OBJECTS)}",
                description="Synthetic task generated by seed_perf.",
                status=Task.STATUS_IN_PROGRESS if is_epic else status,
                priority=rng.choice([0, 1, 2, 2, 3, 3, 3, 4, 4]),
                size=rng.choice([None, None, 1, 2, 3, 5, 8, 13]),
                due_date=today + datetime.timedelta(days=rng.randint(-20, 60)) if rng.random() < 0.4 else None,
                assignee=rng.choice(users) if rng.random() < 0.85 else None,
                reporter=rng.choice(users),
                completed_at=completed_at,
                end_date=completed_at.date() if completed_at else None,
                archived_at=completed_at if done and rng.random() < 0.05 else None,
            )

    @staticmethod
    def _backdate(rng, tasks, now):
        """Spread ``created_at`` / ``updated_at`` over the last 180 days.

        ``bulk_create`` stamps every row with the same instant, which makes
        any "recently updated" ordering degenerate.

        Args:
            rng: Seeded random generator.
            tasks: Saved tasks to backdate.
            now: Reference time.
        """
        for task in tasks:
            task.created_at = now - datetime.timedelta(days=rng.randint(30, 180), minutes=rng.randint(0, 1440))
            task.updated_at = now - datetime.timedelta(days=rng.randint(0, 29), minutes=rng.randint(0, 1440))
        Task.objects.bulk_update(
            tasks,
            [
                "created_at",
                "updated_at",
            ],
            batch_size=1000,
        )

    @staticmethod
    def _link_epics_and_parents(rng, tasks):
        """Attach about 30% of tasks to an epic and 5% under a parent task.

        Args:
            rng: Seeded random generator.
            tasks: Saved tasks of every project.
        """
        by_project = {}
        for task in tasks:
            by_project.setdefault(task.project_id, []).append(task)
        changed = []
        for project_tasks in by_project.values():
            epics = [t for t in project_tasks if t.kind == Task.KIND_EPIC]
            plain = [t for t in project_tasks if t.kind == Task.KIND_TASK]
            parents = plain[:20]
            for task in plain[20:]:
                roll = rng.random()
                if roll < 0.30:
                    task.epic = rng.choice(epics)
                    changed.append(task)
                elif roll < 0.35:
                    task.parent = rng.choice(parents)
                    changed.append(task)
        Task.objects.bulk_update(
            changed,
            [
                "epic",
                "parent",
            ],
            batch_size=1000,
        )

    @staticmethod
    def _activity(rng, workspace, tasks, users):
        """Yield a ``task.created`` row per task plus some status changes.

        Args:
            rng: Seeded random generator.
            workspace: The bench workspace.
            tasks: Saved tasks.
            users: Candidate actors.

        Yields:
            Unsaved :class:`ActivityLog` rows.
        """
        for task in tasks:
            common = {
                "workspace": workspace,
                "project_id": task.project_id,
                "target_type": ActivityLog.TARGET_TASK,
                "target_id": task.pk,
            }
            yield ActivityLog(
                actor=task.reporter,
                event_type="task.created",
                payload={
                    "title": task.title,
                    "status": Task.STATUS_PLANNED,
                },
                **common,
            )
            if task.status != Task.STATUS_PLANNED:
                yield ActivityLog(
                    actor=rng.choice(users),
                    event_type="task.status_changed",
                    payload={
                        "from": Task.STATUS_PLANNED,
                        "to": task.status,
                    },
                    **common,
                )

    @staticmethod
    def _notifications(rng, workspace, tasks, users):
        """Yield 200 inbox notifications for the owner, a third of them read.

        Args:
            rng: Seeded random generator.
            workspace: The bench workspace.
            tasks: Saved tasks to point notifications at.
            users: Bench users; the first is the recipient.

        Yields:
            Unsaved :class:`Notification` rows.
        """
        kinds = [
            Notification.Kind.ASSIGNED,
            Notification.Kind.COMMENT,
            Notification.Kind.STATUS_CHANGE,
            Notification.Kind.MENTION,
        ]
        recipient = users[0]
        actors = users[1:] or users
        for task in rng.sample(tasks, min(200, len(tasks))):
            yield Notification(
                recipient=recipient,
                actor=rng.choice(actors),
                workspace=workspace,
                kind=rng.choice(kinds),
                task=task,
                preview=task.title,
                is_read=rng.random() < 0.33,
            )
