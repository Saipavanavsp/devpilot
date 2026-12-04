"""Structured logging with trace and task ids. Credentials are removed from every record."""

import json
import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from devpilot.secretscan import redact, redact_value

trace_id: ContextVar[str | None] = ContextVar("trace_id", default=None)
task_id: ContextVar[str | None] = ContextVar("task_id", default=None)

STANDARD = set(vars(logging.makeLogRecord({}))) | {"message", "asctime", "taskName"}


@contextmanager
def task_scope(task: str, trace: str) -> Iterator[None]:
    tokens = task_id.set(task), trace_id.set(trace)
    try:
        yield
    finally:
        task_id.reset(tokens[0])
        trace_id.reset(tokens[1])


def _fields(record: logging.LogRecord) -> dict[str, Any]:
    extra = {key: value for key, value in vars(record).items() if key not in STANDARD}
    extra.pop("color_message", None)  # added by uvicorn, repeats the message
    return redact_value(extra)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "message": redact(record.getMessage()),
            "trace_id": trace_id.get(),
            "task_id": task_id.get(),
            **_fields(record),
        }
        if record.exc_info:
            entry["exception"] = redact(self.formatException(record.exc_info))
        return json.dumps({k: v for k, v in entry.items() if v is not None}, default=str)


class TextFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        fields = " ".join(f"{key}={value}" for key, value in _fields(record).items())
        task = task_id.get()
        text = f"{record.levelname:<7} {record.name}: {record.getMessage()} {fields}".rstrip()
        if task:
            text += f" [task {task}]"
        if record.exc_info:
            text += "\n" + self.formatException(record.exc_info)
        return redact(text)


def configure_logging(json_output: bool = False, level: int = logging.INFO) -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter() if json_output else TextFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    for name in ("httpx", "httpcore", "google_genai", "docker", "urllib3", "alembic"):
        logging.getLogger(name).setLevel(logging.WARNING)
