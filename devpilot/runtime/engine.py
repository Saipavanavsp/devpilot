"""Runs one task from start to finish, or continues it from its last checkpoint."""

import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.types import Command, Interrupt
from sqlalchemy import select, update

from devpilot.changes import Baseline
from devpilot.config import ConfigError, Settings
from devpilot.db import Database
from devpilot.db.models import Approval, Repository, Task, utcnow
from devpilot.github_client import GitHubClient
from devpilot.memory import MemoryStore, NewMemory
from devpilot.observability import task_scope
from devpilot.orchestration.context import RunContext
from devpilot.orchestration.graph import Workflow, WorkflowPausedError
from devpilot.orchestration.state import Decision
from devpilot.providers import Provider, make_managed_provider
from devpilot.providers.managed import Budget, CallRecord
from devpilot.rag.embeddings import make_embedder
from devpilot.rag.index import RepositoryIndexer
from devpilot.rag.retrieval import Retriever
from devpilot.runlog import Listener, RunLog
from devpilot.runtime.credentials import CredentialVault
from devpilot.runtime.recorder import TaskRecorder
from devpilot.runtime.workspaces import GitHubFactory, WorkspaceManager
from devpilot.sandbox import (
    ANALYSIS_TOOLS,
    SEMGREP_TOOL,
    CommandResult,
    DockerSandbox,
    ResourceUsage,
)
from devpilot.secretscan import redact
from devpilot.usage import Usage

logger = logging.getLogger(__name__)

HEARTBEAT_SECONDS = 10.0
CANCEL_CHECK_SECONDS = 1.0
STALE_AFTER = timedelta(seconds=90)
MAX_ATTEMPTS = 3
FINAL_STATUSES = {
    "finished", "unverified", "rejected", "cancelled", "budget_exceeded", "refused", "failed",
}  # fmt: skip

SandboxOpener = Callable[[Path, Settings], Any]


def open_docker_sandbox(workspace: Path, settings: Settings) -> DockerSandbox:
    tools = [*ANALYSIS_TOOLS, SEMGREP_TOOL] if settings.sandbox_semgrep else ANALYSIS_TOOLS
    return DockerSandbox(
        workspace,
        base_image=settings.sandbox_image,
        network=settings.sandbox_network,
        timeout=settings.command_timeout,
        memory_limit=settings.sandbox_memory,
        cpus=settings.sandbox_cpus,
        pids_limit=settings.sandbox_pids,
        install_dependencies=settings.sandbox_install_deps,
        tools=tools,
    )


class LazySandbox:
    """Starts the container on first use: publishing an approved change doesn't need one."""

    def __init__(self, opener: Callable[[], Any]) -> None:
        self._opener = opener
        self._manager: Any = None
        self._sandbox: Any = None

    def run(self, command: str, timeout: int | None = None) -> CommandResult:
        if self._sandbox is None:
            self._manager = self._opener()
            self._sandbox = self._manager.__enter__()
        return self._sandbox.run(command, timeout)

    @property
    def setup_report(self) -> str | None:
        return getattr(self._sandbox, "setup_report", None)

    def usage(self) -> ResourceUsage | None:
        measure = getattr(self._sandbox, "resource_usage", None)
        return measure() if measure else None

    def close(self) -> None:
        if self._manager is not None:
            self._manager.__exit__(None, None, None)
            self._manager = self._sandbox = None


class Checkpoints:
    """Stores LangGraph checkpoints next to the application data."""

    def __init__(self, database: Database, runs_dir: Path) -> None:
        self.database = database
        self.sqlite_path = runs_dir / "checkpoints.db"
        self._ready = False

    @contextmanager
    def open(self) -> Iterator[BaseCheckpointSaver]:
        if self.database.is_postgres:
            from langgraph.checkpoint.postgres import PostgresSaver

            url = self.database.url.replace("postgresql+psycopg://", "postgresql://", 1)
            with PostgresSaver.from_conn_string(url) as saver:
                if not self._ready:
                    saver.setup()
                    self._ready = True
                yield saver
            return
        from langgraph.checkpoint.sqlite import SqliteSaver

        self.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.sqlite_path, check_same_thread=False, timeout=30)
        try:
            yield SqliteSaver(connection)
        finally:
            connection.close()


class TaskEngine:
    def __init__(
        self,
        settings: Settings,
        database: Database,
        *,
        github_factory: GitHubFactory = GitHubClient,
        sandbox_opener: SandboxOpener = open_docker_sandbox,
        provider: Provider | None = None,
    ) -> None:
        self.settings = settings
        self.database = database
        self.vault = CredentialVault(database, settings)
        self.checkpoints = Checkpoints(database, settings.runs_dir)
        self.github_factory = github_factory
        self.sandbox_opener = sandbox_opener
        self.provider = provider
        # Set when the process shuts down: tasks stop after the current step and stay resumable.
        self.shutdown = threading.Event()

    # Claiming and recovery

    def claim(self, task_id: str, worker_id: str) -> bool:
        """Mark a queued task as running, unless another one works on the same repository."""
        with self.database.session() as session:
            task = session.get(Task, task_id)
            if task is None or task.status != "queued":
                return False
            if task.repository_id:
                session.execute(
                    select(Repository.id)
                    .where(Repository.id == task.repository_id)
                    .with_for_update()
                )
            busy = (
                select(Task.id)
                .where(Task.repository_id == task.repository_id, Task.status == "running")
                .correlate(None)
                .exists()
            )
            now = utcnow()
            result: Any = session.execute(
                update(Task)
                .where(Task.id == task_id, Task.status == "queued", ~busy)
                .values(
                    status="running", worker_id=worker_id, heartbeat_at=now, error=None,
                    started_at=task.started_at or now, attempts=Task.attempts + 1,
                )
                .execution_options(synchronize_session=False)
            )  # fmt: skip
            return result.rowcount == 1

    def recover_interrupted(self) -> list[str]:
        """Queue tasks whose worker died. Their checkpoints let them continue where they were."""
        recovered = []
        with self.database.session() as session:
            stale = session.scalars(
                select(Task)
                .where(Task.status == "running", Task.heartbeat_at < utcnow() - STALE_AFTER)
                .with_for_update(skip_locked=True)
            )
            for task in stale:
                if task.attempts >= MAX_ATTEMPTS:
                    task.status = "failed"
                    task.finished_at = utcnow()
                    task.error = f"The worker died {task.attempts} times while running this task."
                else:
                    task.status = "queued"
                    recovered.append(task.id)
                task.worker_id = None
        return recovered

    # Running

    def run(
        self, task_id: str, listeners: Iterable[Listener] = (), worker_id: str = "local"
    ) -> str:
        """Run a claimed task until it ends or waits for approval. Returns its status."""
        with self.database.session() as session:
            task = session.get_one(Task, task_id)
        with task_scope(task.id, task.trace_id):
            logger.info("task started", extra={"attempt": task.attempts, "worker": worker_id})
            try:
                with self.database.session() as session:
                    repository = session.get(Repository, task.repository_id or "")
                if repository is None:
                    raise ConfigError("The task's repository was removed.")
                with self._heartbeat(task_id) as cancelled:
                    if task.kind == "index":
                        return self._run_index(task, repository, cancelled)
                    status = self._run(task, repository, list(listeners), cancelled)
            except WorkflowPausedError:
                self._set(task_id, status="queued", worker_id=None, attempts=task.attempts - 1)
                logger.info("task paused for shutdown")
                return "queued"
            except Exception as exc:
                message = redact(f"{type(exc).__name__}: {exc}")[:4_000]
                self._set(
                    task_id, status="failed", error=message, finished_at=utcnow(), worker_id=None
                )
                self._record_failure(task_id, message, list(listeners))
                logger.exception("task failed")
                return "failed"
            logger.info("task stopped", extra={"status": status})
            return status

    def _set(self, task_id: str, **values: Any) -> None:
        with self.database.session() as session:
            session.execute(update(Task).where(Task.id == task_id).values(**values))

    def _record_failure(self, task_id: str, message: str, listeners: list[Listener]) -> None:
        with suppress(OSError, ValueError):
            recorder = TaskRecorder(self.database, task_id)
            log = RunLog.resume(self.settings.runs_dir, task_id, [recorder, *listeners])
            log.finish("failed", summary=message)

    @contextmanager
    def _heartbeat(self, task_id: str) -> Iterator[threading.Event]:
        """Show that the worker is alive, and notice when a user cancels the task."""
        done, cancelled = threading.Event(), threading.Event()

        def beat() -> None:
            while not done.wait(HEARTBEAT_SECONDS):
                try:
                    with self.database.session() as session:
                        session.execute(
                            update(Task).where(Task.id == task_id).values(heartbeat_at=utcnow())
                        )
                        if session.scalar(select(Task.cancel_requested).where(Task.id == task_id)):
                            cancelled.set()
                except Exception:
                    logger.warning("heartbeat failed", exc_info=True)

        thread = threading.Thread(target=beat, name=f"heartbeat-{task_id}", daemon=True)
        thread.start()
        try:
            yield cancelled
        finally:
            done.set()
            thread.join(timeout=5)

    def _stop_reason(self, task_id: str, cancelled: threading.Event) -> Callable[[], str | None]:
        checked = 0.0

        def reason() -> str | None:
            nonlocal checked
            if cancelled.is_set():
                return "cancel"
            if self.shutdown.is_set():
                return "shutdown"
            if time.monotonic() - checked < CANCEL_CHECK_SECONDS:
                return None
            checked = time.monotonic()
            with self.database.session() as session:
                if session.scalar(select(Task.cancel_requested).where(Task.id == task_id)):
                    cancelled.set()
                    return "cancel"
            return None

        return reason

    def _run_index(self, task: Task, repository: Repository, cancelled: threading.Event) -> str:
        """Index a repository without working on it."""
        settings = self.vault.settings_for(task.org_id)
        indexer = RepositoryIndexer(self.database, make_embedder(settings))
        reason = self._stop_reason(task.id, cancelled)
        manager = WorkspaceManager(settings, self.github_factory)
        with manager.checkout_for_index(repository) as (path, commit, branch):
            report = indexer.index(
                repository.id, path, commit=commit, should_stop=lambda: reason() is not None
            )
        with self.database.session() as session:
            session.get_one(Repository, repository.id).default_branch = branch
        self._set(
            task.id, status="finished", report=report.to_dict(), finished_at=utcnow(),
            worker_id=None, summary=f"Indexed {report.files} files.",
        )  # fmt: skip
        return "finished"

    def _run(
        self,
        task: Task,
        repository: Repository,
        listeners: list[Listener],
        cancelled: threading.Event,
    ) -> str:
        settings = self.vault.settings_for(task.org_id)
        if task.options.get("max_cost_usd"):
            cost = min(float(task.options["max_cost_usd"]), settings.max_cost_usd)
            settings = replace(settings, max_cost_usd=cost)
        recorder = TaskRecorder(self.database, task.id)
        log_path = self.settings.runs_dir / f"{task.id}.json"
        if log_path.exists():
            log = RunLog.resume(self.settings.runs_dir, task.id, [recorder, *listeners])
        else:
            log = RunLog(
                self.settings.runs_dir, task=task.description, model=settings.model,
                run_id=task.id, listeners=[recorder, *listeners],
            )  # fmt: skip

        prepared = WorkspaceManager(settings, self.github_factory).prepare(task, repository)
        self._set(
            task.id, workspace=str(prepared.path), branch=prepared.branch, title=prepared.title[:300],
            base_branch=prepared.base_branch, provider=settings.provider, model=settings.model,
            options=task.options
            | {"text": redact(prepared.task_text), "untrusted": prepared.untrusted},
        )  # fmt: skip
        log.update(workspace=str(prepared.path), branch=prepared.branch, trace_id=task.trace_id)

        budget = Budget.from_settings(settings)
        spent = Usage(task.input_tokens, task.output_tokens, task.cache_tokens)
        budget.add(spent, task.cost_usd)  # an earlier attempt counts towards the same limit

        def on_call(record: CallRecord) -> None:
            log.event("model_call", record.to_dict())

        embedder = make_embedder(settings)
        sandbox = LazySandbox(lambda: self.sandbox_opener(prepared.path, settings))
        skip = frozenset({self.settings.runs_dir.resolve(), self.settings.workspace_dir.resolve()})
        context = RunContext(
            task_id=task.id,
            settings=settings,
            workspace=prepared.path.resolve(),
            sandbox=sandbox,
            open_sandbox=lambda path: self.sandbox_opener(path, settings),
            provider=make_managed_provider(settings, budget, on_call, self.provider),
            baseline=Baseline(
                self.settings.runs_dir.resolve() / "baselines" / task.id, prepared.path, skip
            ),
            retriever=Retriever(self.database, embedder, repository.id),
            indexer=RepositoryIndexer(self.database, embedder),
            memory=MemoryStore(self.database, embedder, repository.id),
            log=log,
            publisher=prepared.publisher,
            stop_reason=self._stop_reason(task.id, cancelled),
            untrusted_task=prepared.untrusted,
            skip=skip,
        )
        context.baseline.create()
        try:
            with self.checkpoints.open() as checkpointer:
                return self._invoke(task, prepared.task_text, context, checkpointer)
        finally:
            with suppress(Exception):
                usage = sandbox.usage()
                if usage is not None:
                    log.event(
                        "sandbox_usage",
                        {"peak_memory_bytes": usage.peak_memory_bytes,
                         "cpu_seconds": usage.cpu_seconds},
                    )  # fmt: skip
            sandbox.close()

    def _invoke(
        self, task: Task, text: str, context: RunContext, checkpointer: BaseCheckpointSaver
    ) -> str:
        workflow = Workflow(context)
        graph = workflow.compile(checkpointer)
        config: Any = {
            "configurable": {"thread_id": task.id},
            "recursion_limit": workflow.recursion_limit(),
        }
        snapshot = graph.get_state(config)
        payload: Any
        if snapshot.interrupts:
            decision = self._decision(task.id, snapshot.interrupts[0].id)
            if decision is None:
                return self._wait_for_approval(task, context, snapshot.interrupts[0])
            payload = Command(resume=decision.model_dump())
        elif snapshot.next:
            payload = None  # continue after the last finished node
        else:
            payload = {"task": text}
        graph.invoke(payload, config)

        snapshot = graph.get_state(config)
        if snapshot.interrupts:
            return self._wait_for_approval(task, context, snapshot.interrupts[0])
        status = self._finish(task, context, snapshot.values)
        checkpointer.delete_thread(task.id)
        context.baseline.remove()
        return status

    def _decision(self, task_id: str, interrupt_id: str) -> Decision | None:
        """The decision made for exactly this question.

        Approving a plan must never count as approving the publication that follows it, even if a
        worker dies between the two, so decisions are matched by the id of the interrupt.
        """
        with self.database.session() as session:
            approval = next(
                (
                    row
                    for row in session.scalars(select(Approval).where(Approval.task_id == task_id))
                    if row.payload.get("interrupt_id") == interrupt_id
                ),
                None,
            )
            if approval is None or approval.status not in {"approved", "rejected"}:
                return None
            return Decision(
                approved=approval.status == "approved",
                comment=approval.comment or "",
                decided_by=approval.decided_by,
            )

    def _wait_for_approval(self, task: Task, context: RunContext, question: Interrupt) -> str:
        request = {**question.value, "interrupt_id": question.id}
        with self.database.session() as session:
            pending = session.scalar(
                select(Approval).where(Approval.task_id == task.id, Approval.status == "pending")
            )
            if pending is None:
                session.add(Approval(task_id=task.id, kind=request["kind"], payload=request))
            row = session.get_one(Task, task.id)
            row.status = "awaiting_approval"
            row.attempts = 0
            row.plan = request.get("plan") or row.plan
            row.worker_id = None
            row.diff = context.changes().text()
        context.log.event("approval_requested", {"kind": request["kind"]})
        context.log.finish("awaiting_approval")
        return "awaiting_approval"

    def _finish(self, task: Task, context: RunContext, state: dict[str, Any]) -> str:
        ended = state["outcome"]
        status, reason = ended["status"], ended["reason"]
        changes = context.changes()
        verification = state.get("verification") or {}
        publication = state.get("publication") or {}
        summary = (state.get("coder") or {}).get("summary") or reason
        tests_passed = verification.get("tests_passed")
        if not verification and state.get("tests"):
            tests_passed = state["tests"]["report"]["success"]
        report = {
            "outcome": ended,
            "classification": state.get("classification"),
            "research": state.get("research"),
            "coder": state.get("coder"),
            "generated_tests": state.get("generated_tests") or [],
            "documentation": state.get("documentation"),
            "verification": {k: v for k, v in verification.items() if k != "report"},
            "review_summary": (state.get("review") or {}).get("summary"),
            "review_tools": (state.get("review") or {}).get("tools"),
            "repairs": state.get("repairs") or [],
            "transitions": state.get("transitions") or [],
            "decision": state.get("decision"),
            "changes": changes.stat(),
        }
        if status == "finished":
            report["memories"] = self._remember(task, context, state, publication)
        self._set(
            task.id, status=status, summary=redact(summary), report=report, diff=changes.text(),
            plan=state.get("plan") or {}, tests_passed=tests_passed,
            error=None if status == "finished" else redact(reason), finished_at=utcnow(),
            pr_url=publication.get("pr_url"), commit_sha=publication.get("commit"), worker_id=None,
        )  # fmt: skip
        context.log.finish(
            status, summary=summary, tests_passed=tests_passed, reason=reason,
            cost_usd=round(context.provider.budget.cost_usd, 4),
            usage=context.provider.budget.usage.to_dict(), pr_url=publication.get("pr_url"),
        )  # fmt: skip
        return status

    def _remember(
        self,
        task: Task,
        context: RunContext,
        state: dict[str, Any],
        publication: dict[str, Any],
    ) -> list[str]:
        """Keep what a verified task taught. A failure here must not fail the task."""
        try:
            context.index()
            files = state["coder"]["files"]
            evidence = {
                "task_id": task.id,
                "pr_url": publication.get("pr_url"),
                "files": files,
                "chunks": context.memory.chunk_evidence(files),
            }
            title = task.title.splitlines()[0]
            memories = [
                NewMemory(
                    "solved_issue", title,
                    f"{state['coder']['summary']}\nChanged: {', '.join(files)}", evidence,
                )
            ] if files else []  # fmt: skip
            for repair in state.get("repairs") or []:
                if repair["failures"]:
                    memories.append(
                        NewMemory(
                            "test_failure", repair["failures"][0][:200],
                            f"Cause: {repair['root_cause']}\nFix: {repair['instructions']}", evidence,
                        )
                    )  # fmt: skip
            for convention in (state.get("research") or {}).get("conventions", [])[:5]:
                memories.append(
                    NewMemory("convention", convention[:200], convention, {"task_id": task.id})
                )
            environment = state.get("environment") or ""
            if "failed" in environment or "timed out" in environment:
                memories.append(
                    NewMemory(
                        "build_problem", "Installing the dependencies fails in the sandbox",
                        environment, {"task_id": task.id},
                    )
                )  # fmt: skip
            return context.memory.remember(memories)
        except Exception:
            logger.warning("could not store memories", exc_info=True)
            return []
