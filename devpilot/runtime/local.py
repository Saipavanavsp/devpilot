"""Running multi-agent tasks directly from the command line or the benchmark, without a server."""

from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from sqlalchemy import select

from devpilot.config import Settings
from devpilot.db import Database
from devpilot.db.models import Approval, Task
from devpilot.pipeline import RunOutcome
from devpilot.providers import Provider
from devpilot.runlog import Listener
from devpilot.runtime.engine import SandboxOpener, TaskEngine, open_docker_sandbox
from devpilot.runtime.tasks import (
    NewTask,
    TaskError,
    TaskService,
    default_organisation,
    find_or_add_repository,
    local_repository,
)

# Gets the pending approval and returns the decision, or None to leave the task waiting.
Approver = Callable[[Approval, Task], tuple[bool, str] | None]


def open_database(settings: Settings) -> Database:
    database = Database(settings.resolved_database_url)
    database.migrate()
    return database


class LocalRunner:
    def __init__(
        self,
        settings: Settings,
        *,
        database: Database | None = None,
        provider: Provider | None = None,
        sandbox_opener: SandboxOpener = open_docker_sandbox,
    ) -> None:
        self.settings = settings
        self.database = database or open_database(settings)
        self.tasks = TaskService(self.database, settings)
        self.engine = TaskEngine(
            settings, self.database, provider=provider, sandbox_opener=sandbox_opener
        )

    def run_folder(
        self, text: str, workspace: Path, listeners: Iterable[Listener] = ()
    ) -> RunOutcome:
        """Solve a task in a local folder. Nothing is published, so nothing needs approval."""
        org_id, repository_id = local_repository(self.database, workspace)
        task = self.tasks.submit(NewTask(org_id, repository_id, text, options={"in_place": True}))
        return self.drive(task.id, listeners)

    def run_github(
        self,
        repo_name: str,
        listeners: Iterable[Listener] = (),
        approver: Approver | None = None,
        *,
        text: str = "",
        issue_number: int | None = None,
        options: dict[str, Any] | None = None,
    ) -> RunOutcome:
        with self.database.session() as session:
            org = default_organisation(session)
            repository = find_or_add_repository(session, org.id, "github", repo_name)
            ids = org.id, repository.id
        description = text or f"Resolve GitHub issue #{issue_number}"
        task = self.tasks.submit(
            NewTask(*ids, description, issue_number=issue_number, options=options or {})
        )
        return self.drive(task.id, listeners, approver)

    def drive(
        self, task_id: str, listeners: Iterable[Listener] = (), approver: Approver | None = None
    ) -> RunOutcome:
        """Run a queued task, asking the approver whenever it stops at a gate."""
        listeners = list(listeners)
        while True:
            if not self.engine.claim(task_id, "command line"):
                raise TaskError(
                    "The task can't start: another task is running on this repository. If that "
                    "process was killed, try again in two minutes."
                )
            status = self.engine.run(task_id, listeners)
            if status != "awaiting_approval" or approver is None:
                return self.outcome(task_id)
            with self.database.session() as session:
                task = session.get_one(Task, task_id)
                approval = session.scalars(
                    select(Approval).where(
                        Approval.task_id == task_id, Approval.status == "pending"
                    )
                ).one()
            decision = approver(approval, task)
            if decision is None:
                return self.outcome(task_id)
            self.tasks.decide(task_id, approved=decision[0], comment=decision[1])

    def outcome(self, task_id: str) -> RunOutcome:
        with self.database.session() as session:
            task = session.get_one(Task, task_id)
        steps = (task.report.get("coder") or {}).get("steps", 0)
        return RunOutcome(
            run_id=task.id,
            status=task.status,
            summary=task.summary or task.error or "",
            plan=[step["title"] for step in task.plan.get("steps", [])],
            steps=steps,
            cost_usd=task.cost_usd,
            tests_passed=task.tests_passed,
            log_path=str(self.settings.runs_dir / f"{task.id}.json"),
            workspace=task.workspace or "",
            branch=task.branch,
            pr_url=task.pr_url,
            pr_skipped=task.error if task.branch and not task.pr_url else None,
        )
