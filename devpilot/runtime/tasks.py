"""Submitting tasks and deciding about them. Shared by the command line and the API."""

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from devpilot.config import Settings
from devpilot.db import Database
from devpilot.db.models import Approval, Organisation, Repository, Task, utcnow
from devpilot.github_client import validate_repo_name
from devpilot.runtime.engine import FINAL_STATUSES
from devpilot.secretscan import redact

MAX_CI_FIXES_PER_RUN = 2


class TaskError(Exception):
    """The request is valid but not possible in the current state."""


@dataclass(frozen=True)
class NewTask:
    org_id: str
    repository_id: str | None
    description: str
    created_by: str | None = None
    issue_number: int | None = None
    kind: str = "engineering"
    options: dict[str, Any] = field(default_factory=dict)


def new_task_id() -> str:
    return f"{datetime.now(UTC):%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:8]}"


def default_organisation(session: Session) -> Organisation:
    """The organisation of the command line, which the first web user becomes owner of."""
    organisation = session.scalar(select(Organisation).where(Organisation.is_default))
    if organisation is None:
        organisation = Organisation(name="Default", is_default=True)
        session.add(organisation)
        session.flush()
    return organisation


def find_or_add_repository(session: Session, org_id: str, kind: str, name: str) -> Repository:
    if kind == "github":
        validate_repo_name(name)
    repository = session.scalar(
        select(Repository).where(
            Repository.org_id == org_id, Repository.kind == kind, Repository.full_name == name
        )
    )
    if repository is None:
        repository = Repository(org_id=org_id, kind=kind, full_name=name)
        session.add(repository)
        session.flush()
    return repository


class TaskService:
    def __init__(self, database: Database, settings: Settings) -> None:
        self.database = database
        self.settings = settings

    def submit(self, new: NewTask) -> Task:
        options = dict(new.options)
        with self.database.session() as session:
            task_id = new_task_id()
            repository_id = new.repository_id
            if repository_id is None:
                # A task without a repository gets an empty workspace and an index of its own.
                repository_id = find_or_add_repository(session, new.org_id, "scratch", task_id).id
            elif session.get_one(Repository, repository_id).org_id != new.org_id:
                raise TaskError("The repository belongs to another organisation.")
            if options.get("ci_run_id"):
                self._check_ci_limit(session, repository_id, int(options["ci_run_id"]))
            description = redact(new.description.strip())
            task = Task(
                id=task_id,
                org_id=new.org_id,
                repository_id=repository_id,
                created_by=new.created_by,
                kind=new.kind,
                title=(description.splitlines() or ["Task"])[0][:200],
                description=description,
                issue_number=new.issue_number,
                options=options,
                provider=self.settings.provider,
                model=self.settings.model,
            )
            session.add(task)
            session.flush()
            return task

    @staticmethod
    def _check_ci_limit(session: Session, repository_id: str, run_id: int) -> None:
        previous = session.scalars(
            select(Task.options).where(Task.repository_id == repository_id)
        ).all()
        if sum(options.get("ci_run_id") == run_id for options in previous) >= MAX_CI_FIXES_PER_RUN:
            raise TaskError(
                f"DevPilot already tried to fix run {run_id} {MAX_CI_FIXES_PER_RUN} times."
            )

    def decide(
        self, task_id: str, *, approved: bool, comment: str = "", user_id: str | None = None
    ) -> Approval:
        """Answer the open question of a waiting task and queue it again."""
        with self.database.session() as session:
            task = session.scalar(select(Task).where(Task.id == task_id).with_for_update())
            approval = session.scalar(
                select(Approval).where(Approval.task_id == task_id, Approval.status == "pending")
            )
            if task is None or approval is None or task.status != "awaiting_approval":
                raise TaskError("The task is not waiting for approval.")
            approval.status = "approved" if approved else "rejected"
            approval.comment = comment or None
            approval.decided_at = utcnow()
            approval.decided_by = user_id
            task.status = "queued"
            return approval

    def cancel(self, task_id: str) -> Task:
        """Stop a task: immediately if it isn't running, otherwise after its current step."""
        with self.database.session() as session:
            task = session.scalar(select(Task).where(Task.id == task_id).with_for_update())
            if task is None or task.status in FINAL_STATUSES:
                raise TaskError("The task has already ended.")
            task.cancel_requested = True
            if task.status != "running":
                task.status = "cancelled"
                task.finished_at = utcnow()
                for approval in session.scalars(
                    select(Approval).where(
                        Approval.task_id == task_id, Approval.status == "pending"
                    )
                ):
                    approval.status = "cancelled"
            return task

    def retry(self, task_id: str) -> Task:
        """Continue a task that failed on an error, such as an outage, from its last checkpoint."""
        with self.database.session() as session:
            task = session.scalar(select(Task).where(Task.id == task_id).with_for_update())
            if task is None or task.status != "failed":
                raise TaskError("Only failed tasks can be retried.")
            task.status = "queued"
            task.attempts = 0
            task.error = None
            task.finished_at = None
            return task

    def next_queued(self, limit: int = 20) -> list[str]:
        with self.database.session() as session:
            return list(
                session.scalars(
                    select(Task.id)
                    .where(Task.status == "queued")
                    .order_by(Task.created_at)
                    .limit(limit)
                )
            )

    def running_count(self, org_id: str) -> int:
        with self.database.session() as session:
            return session.scalar(
                select(func.count())
                .select_from(Task)
                .where(Task.org_id == org_id, Task.status.in_(["queued", "running"]))
            ) or 0  # fmt: skip


def local_repository(database: Database, path: Path) -> tuple[str, str]:
    """Register a folder used from the command line. Returns (org id, repository id)."""
    with database.session() as session:
        organisation = default_organisation(session)
        repository = find_or_add_repository(session, organisation.id, "folder", str(path.resolve()))
        return organisation.id, repository.id
