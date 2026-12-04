"""Writes the events of a run to the database, so a task can be reconstructed completely."""

import logging
from collections.abc import Callable
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from devpilot.db import Database
from devpilot.db.models import (
    AgentRun,
    ModelCall,
    ReviewFinding,
    Task,
    TaskEvent,
    TestReportRow,
    utcnow,
)
from devpilot.runlog import Event

logger = logging.getLogger(__name__)

TEST_FIELDS = (
    "phase", "discovered", "executed", "passed", "failed", "skipped", "coverage_percent",
    "duration_seconds", "success", "failures",
)  # fmt: skip
FINDING_FIELDS = (
    "source", "rule", "severity", "category", "file", "line", "description", "evidence",
    "suggested_fix", "verification", "introduced", "blocking",
)  # fmt: skip


class TaskRecorder:
    """A run-log listener. The log has already removed credentials from everything it sends."""

    def __init__(self, database: Database, task_id: str) -> None:
        self.database = database
        self.task_id = task_id
        self.iteration = 0
        with database.session() as session:
            self._seq = session.scalar(
                select(func.coalesce(func.max(TaskEvent.seq), 0)).where(
                    TaskEvent.task_id == task_id
                )
            ) or 0  # fmt: skip
        self._handlers: dict[str, Callable[[Session, dict[str, Any]], None]] = {
            "agent_started": self._agent_started,
            "agent_finished": self._agent_finished,
            "model_call": self._model_call,
            "tests": self._tests,
            "review": self._review,
        }

    def __call__(self, event: Event) -> None:
        kind, data = event["type"], event["data"]
        with self.database.session() as session:
            handler = self._handlers.get(kind)
            if handler is not None:
                handler(session, data)
            self._seq += 1
            session.add(
                TaskEvent(
                    task_id=self.task_id,
                    seq=self._seq,
                    type=kind,
                    agent=data.get("agent"),
                    payload=data,
                )
            )

    def _agent_started(self, session: Session, data: dict[str, Any]) -> None:
        self.iteration = data["iteration"]
        session.add(
            AgentRun(
                task_id=self.task_id,
                agent=data["agent"],
                iteration=data["iteration"],
                status="running",
                detail=data["node"],
            )
        )
        session.execute(
            update(Task)
            .where(Task.id == self.task_id)
            .values(stage=data["node"], iterations=data["iteration"], heartbeat_at=utcnow())
        )

    def _agent_finished(self, session: Session, data: dict[str, Any]) -> None:
        run = session.scalar(
            select(AgentRun)
            .where(
                AgentRun.task_id == self.task_id,
                AgentRun.agent == data["agent"],
                AgentRun.status == "running",
            )
            .order_by(AgentRun.started_at.desc())
            .limit(1)
        )
        if run is not None:
            run.status = data["status"]
            run.finished_at = utcnow()
            run.duration_ms = data["duration_ms"]
            if data["detail"]:
                run.detail = f"{data['node']}: {data['detail']}"

    def _model_call(self, session: Session, data: dict[str, Any]) -> None:
        usage = data["usage"]
        cache = usage["cache_read_tokens"] + usage["cache_write_tokens"]
        session.add(
            ModelCall(
                task_id=self.task_id, agent=data["agent"], provider=data["provider"],
                model=data["model"], input_tokens=usage["input_tokens"],
                output_tokens=usage["output_tokens"], cache_tokens=cache,
                cost_usd=data["cost_usd"], latency_ms=data["latency_ms"], retries=data["retries"],
                error=data["error"],
            )
        )  # fmt: skip
        session.execute(
            update(Task)
            .where(Task.id == self.task_id)
            .values(
                input_tokens=Task.input_tokens + usage["input_tokens"],
                output_tokens=Task.output_tokens + usage["output_tokens"],
                cache_tokens=Task.cache_tokens + cache,
                cost_usd=Task.cost_usd + data["cost_usd"],
            )
        )

    def _tests(self, session: Session, data: dict[str, Any]) -> None:
        values = {name: data[name] for name in TEST_FIELDS}
        session.add(TestReportRow(task_id=self.task_id, iteration=self.iteration, **values))

    def _review(self, session: Session, data: dict[str, Any]) -> None:
        """Keep one row per finding across iterations; what is no longer reported is resolved."""
        existing = {
            row.finding_id: row
            for row in session.scalars(
                select(ReviewFinding).where(ReviewFinding.task_id == self.task_id)
            )
        }
        reported = {finding["id"]: finding for finding in data["findings"]}
        for finding_id, row in existing.items():
            row.resolved = finding_id not in reported
        for finding_id, finding in reported.items():
            row = existing.get(finding_id)
            if row is None:
                row = ReviewFinding(task_id=self.task_id, finding_id=finding_id)
                session.add(row)
            row.iteration = data["iteration"]
            for name in FINDING_FIELDS:
                setattr(row, name, finding[name])
