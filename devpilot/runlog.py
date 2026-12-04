import json
import os
import time
import uuid
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from devpilot.secretscan import redact, redact_value

Event = dict[str, Any]
Listener = Callable[[Event], None]

REPLACE_ATTEMPTS = 5
REPLACE_RETRY_SECONDS = 0.2


def new_run_id() -> str:
    return f"{datetime.now(UTC):%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class RunLog:
    """The JSON record of one run, rewritten after every change so a crash loses nothing.

    Listeners receive each change as an event; the web UI uses them for live updates.
    """

    def __init__(
        self,
        runs_dir: Path,
        *,
        task: str,
        model: str,
        run_id: str | None = None,
        listeners: Iterable[Listener] = (),
    ) -> None:
        self.run_id = run_id or new_run_id()
        self.path = runs_dir / f"{self.run_id}.json"
        self._listeners = list(listeners)
        self.data: dict[str, Any] = {
            "run_id": self.run_id,
            "task": redact(task),
            "model": model,
            "status": "running",
            "started_at": _now(),
            "finished_at": None,
            "plan": [],
            "steps": [],
            "usage": {},
            "cost_usd": 0.0,
            "summary": None,
        }
        runs_dir.mkdir(parents=True, exist_ok=True)
        self._save()
        self._emit("started", {"run_id": self.run_id, "task": self.data["task"], "model": model})

    @classmethod
    def resume(cls, runs_dir: Path, run_id: str, listeners: Iterable[Listener] = ()) -> "RunLog":
        """Continue the log of an interrupted run."""
        log = cls.__new__(cls)
        log.run_id = run_id
        log.path = runs_dir / f"{run_id}.json"
        log._listeners = list(listeners)
        log.data = json.loads(log.path.read_text(encoding="utf-8"))
        log.data.update(status="running", finished_at=None)
        log._save()
        return log

    def event(self, event_type: str, data: dict[str, Any]) -> None:
        """Record something that happened in the workflow, such as a transition."""
        data = {"timestamp": _now(), **redact_value(data)}
        self.data.setdefault("events", []).append({"type": event_type, "data": data})
        self._save()
        self._emit(event_type, data)

    def update(self, **fields: Any) -> None:
        fields = redact_value(fields)
        self.data.update(fields)
        self._save()
        self._emit("update", fields)

    def set_plan(self, plan: list[str]) -> None:
        plan = redact_value(plan)
        self.data["plan"] = plan
        self._save()
        self._emit("plan", {"plan": plan})

    def add_step(self, step: dict[str, Any]) -> None:
        step = {"timestamp": _now(), **redact_value(step)}
        self.data["steps"].append(step)
        self._save()
        self._emit("step", step)

    def finish(self, status: str, **fields: Any) -> None:
        self.data.update(redact_value(fields), status=status, finished_at=_now())
        self._save()
        self._emit("finished", {k: v for k, v in self.data.items() if k != "steps"})

    def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        event = {"type": event_type, "data": payload}
        for listener in self._listeners:
            listener(event)

    def _save(self) -> None:
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.data, indent=2, default=str), encoding="utf-8")
        for attempt in range(REPLACE_ATTEMPTS):
            try:
                os.replace(tmp, self.path)
                return
            except PermissionError:
                # On Windows the replace fails while another process (a sync client such as
                # OneDrive, an antivirus scanner) briefly holds the old file open.
                if attempt == REPLACE_ATTEMPTS - 1:
                    raise
                time.sleep(REPLACE_RETRY_SECONDS)
