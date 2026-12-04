"""Background execution: a notification channel and a worker with a concurrency limit.

The database holds the queue. Redis only tells workers on other machines that something is waiting,
so a lost message delays a task by one polling interval and can't lose it.
"""

import logging
import os
import signal
import socket
import threading
import time
from contextlib import suppress
from typing import Protocol

import redis

from devpilot.config import Settings
from devpilot.runtime.engine import TaskEngine
from devpilot.runtime.tasks import TaskService
from devpilot.sandbox import SandboxError, remove_stale_containers

logger = logging.getLogger(__name__)

QUEUE_KEY = "devpilot:tasks"
MAX_QUEUE_LENGTH = 1_000
POLL_SECONDS = 2.0
REDIS_POLL_SECONDS = 15.0
RECOVERY_SECONDS = 30.0
SHUTDOWN_SECONDS = 60.0


class Notifier(Protocol):
    def notify(self, task_id: str) -> None: ...

    def wait(self, seconds: float) -> None: ...


class LocalNotifier:
    """For a worker in the same process."""

    def __init__(self) -> None:
        self._event = threading.Event()

    def notify(self, task_id: str) -> None:
        self._event.set()

    def wait(self, seconds: float) -> None:
        self._event.wait(min(seconds, POLL_SECONDS))
        self._event.clear()


class RedisNotifier:
    def __init__(self, client: redis.Redis) -> None:
        self.client = client

    def notify(self, task_id: str) -> None:
        try:
            with self.client.pipeline() as pipeline:
                pipeline.lpush(QUEUE_KEY, task_id)
                pipeline.ltrim(QUEUE_KEY, 0, MAX_QUEUE_LENGTH - 1)
                pipeline.execute()
        except redis.RedisError as exc:
            logger.warning("redis is unreachable; workers will poll", extra={"error": str(exc)})

    def wait(self, seconds: float) -> None:
        try:
            self.client.brpop([QUEUE_KEY], timeout=seconds)
        except redis.RedisError:
            time.sleep(POLL_SECONDS)


def make_notifier(settings: Settings) -> Notifier:
    if settings.redis_url:
        client = redis.Redis.from_url(
            settings.redis_url, socket_timeout=REDIS_POLL_SECONDS + 10, socket_connect_timeout=5
        )
        return RedisNotifier(client)
    return LocalNotifier()


class Worker:
    """Runs queued tasks on threads, at most `concurrency` at a time."""

    def __init__(
        self, engine: TaskEngine, tasks: TaskService, notifier: Notifier, concurrency: int = 1
    ) -> None:
        self.engine = engine
        self.tasks = tasks
        self.notifier = notifier
        self.concurrency = max(1, concurrency)
        self.id = f"{socket.gethostname()}:{os.getpid()}"
        self._stopping = threading.Event()
        self._threads: dict[str, threading.Thread] = {}
        self._loop: threading.Thread | None = None
        self._recovered_at = float("-inf")

    @property
    def running(self) -> list[str]:
        return [task_id for task_id, thread in self._threads.items() if thread.is_alive()]

    def step(self) -> int:
        """Start as many queued tasks as there is room for. Returns how many were started."""
        if time.monotonic() - self._recovered_at > RECOVERY_SECONDS:
            self._recovered_at = time.monotonic()
            for task_id in self.engine.recover_interrupted():
                logger.warning("recovered an interrupted task", extra={"task": task_id})
        self._threads = {t: thread for t, thread in self._threads.items() if thread.is_alive()}
        started = 0
        for task_id in self.tasks.next_queued():
            if len(self._threads) >= self.concurrency or self._stopping.is_set():
                break
            if self.engine.claim(task_id, self.id):
                thread = threading.Thread(
                    target=self._run, args=(task_id,), name=f"task-{task_id}", daemon=True
                )
                self._threads[task_id] = thread
                thread.start()
                started += 1
        return started

    def _run(self, task_id: str) -> None:
        try:
            self.engine.run(task_id, worker_id=self.id)
        except Exception:
            logger.exception("a task crashed outside of its own error handling")
        finally:
            self.notifier.notify(task_id)  # its repository is free again

    def run_forever(self) -> None:
        logger.info("worker started", extra={"worker": self.id, "concurrency": self.concurrency})
        with suppress(SandboxError):
            remove_stale_containers()
        while not self._stopping.is_set():
            try:
                self.step()
            except Exception:
                # Usually the database being away for a moment; the loop must survive that.
                logger.exception("worker step failed")
                self._stopping.wait(POLL_SECONDS)
            else:
                self.notifier.wait(REDIS_POLL_SECONDS)
        self._drain()

    def _drain(self) -> None:
        """Let running tasks reach a safe point. They go back to the queue and resume later."""
        self.engine.shutdown.set()
        deadline = time.monotonic() + SHUTDOWN_SECONDS
        for thread in list(self._threads.values()):
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        logger.info("worker stopped", extra={"unfinished": len(self.running)})

    def start(self) -> None:
        """Run inside another process, such as the web server of a single-user installation."""
        self._loop = threading.Thread(target=self.run_forever, name="worker", daemon=True)
        self._loop.start()

    def stop(self) -> None:
        self._stopping.set()
        self.notifier.notify("")
        if self._loop is not None:
            self._loop.join(timeout=SHUTDOWN_SECONDS + 5)

    def install_signal_handlers(self) -> None:
        def handle(_signal: int, _frame: object) -> None:
            self._stopping.set()

        signal.signal(signal.SIGINT, handle)
        signal.signal(signal.SIGTERM, handle)
