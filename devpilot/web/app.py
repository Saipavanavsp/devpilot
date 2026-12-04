import asyncio
import json
import secrets
import threading
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.base import RequestResponseEndpoint
from starlette.middleware.trustedhost import TrustedHostMiddleware

from devpilot import __version__
from devpilot.config import ConfigError, Settings
from devpilot.github_client import GitHubError
from devpilot.pipeline import RunOutcome, run_on_github, run_task
from devpilot.runlog import Event, Listener
from devpilot.runtime.tasks import TaskError
from devpilot.secretscan import redact
from devpilot.web.accounts import AccountError
from devpilot.web.api.deps import ApiError, LazyServices, Services
from devpilot.web.api.routes import router

STATIC_DIR = Path(__file__).parent / "static"
APP_DIR = STATIC_DIR / "app"  # built from frontend/ with `npm run build`
APP_INDEX = APP_DIR / "index.html"
MAX_BODY_BYTES = 1_000_000
BASE_CSP = "default-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'; "
CSP = BASE_CSP + "img-src 'self' data:; style-src 'self' 'unsafe-inline'; object-src 'none'"
CLASSIC_CSP = BASE_CSP + "script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'"
DOCS_CSP = (
    BASE_CSP + "script-src 'unsafe-inline' https://cdn.jsdelivr.net; img-src 'self' data: https:; "
    "style-src 'unsafe-inline' https://cdn.jsdelivr.net"
)
POLL_SECONDS = 0.25
LOCAL_HOSTS = ("localhost", "127.0.0.1")
LOOPBACK_BIND = {"localhost", "127.0.0.1", "::1"}
# Not bound to here; recognised so that a token can be demanded.
WILDCARD_BIND = {"0.0.0.0", "::", ""}  # nosec B104
MIN_TOKEN_LENGTH = 16
MAX_KEPT_JOBS = 100


class RunRequest(BaseModel):
    task: str = Field(min_length=1, max_length=20_000)
    repo: str | None = None
    open_pr: bool = True


Runner = Callable[[RunRequest, str, Listener], RunOutcome]


@dataclass
class Job:
    id: str
    request: RunRequest
    events: list[Event] = field(default_factory=list)
    status: str = "running"

    def summary(self) -> dict[str, Any]:
        return {"id": self.id, "task": self.request.task, "repo": self.request.repo,
                "status": self.status}  # fmt: skip


def default_runner(settings: Settings) -> Runner:
    def run(request: RunRequest, job_id: str, listener: Listener) -> RunOutcome:
        if request.repo:
            return run_on_github(
                request.repo,
                settings,
                task=request.task,
                open_pr=request.open_pr,
                listeners=[listener],
            )
        workspace = settings.workspace_dir / f"web-{job_id}"
        return run_task(request.task, workspace, settings, listeners=[listener])

    return run


class JobManager:
    """Runs jobs on background threads, with a cap on concurrent jobs and on starts per hour."""

    def __init__(self, runner: Runner, max_running: int = 2, max_per_hour: int = 20) -> None:
        self.runner = runner
        self.max_running = max_running
        self.max_per_hour = max_per_hour
        self.jobs: dict[str, Job] = {}
        self._started: deque[float] = deque()
        self._lock = threading.Lock()

    def running(self) -> int:
        return sum(job.status == "running" for job in self.jobs.values())

    def start(self, request: RunRequest) -> Job:
        with self._lock:
            now = time.monotonic()
            while self._started and now - self._started[0] > 3600:
                self._started.popleft()
            if self.running() >= self.max_running:
                raise HTTPException(429, f"At most {self.max_running} runs can run at once.")
            if len(self._started) >= self.max_per_hour:
                raise HTTPException(429, f"At most {self.max_per_hour} runs can start per hour.")
            self._started.append(now)
            self._prune()
            job = Job(id=uuid.uuid4().hex[:12], request=request)
            self.jobs[job.id] = job
        threading.Thread(target=self._run, args=(job,), daemon=True).start()
        return job

    def _prune(self) -> None:
        """Forget the oldest finished jobs so memory doesn't grow without bound."""
        finished = [job_id for job_id, job in self.jobs.items() if job.status != "running"]
        for job_id in finished[: max(0, len(self.jobs) - MAX_KEPT_JOBS + 1)]:
            del self.jobs[job_id]

    def _run(self, job: Job) -> None:
        try:
            outcome = self.runner(job.request, job.id, job.events.append)
        except Exception as exc:
            # Any failure must reach the browser, otherwise the page waits forever.
            job.status = "error"
            job.events.append(
                {"type": "error", "data": {"message": f"{type(exc).__name__}: {exc}"}}
            )
            return
        job.status = outcome.status
        job.events.append({"type": "done", "data": outcome.to_dict()})


async def stream_events(job: Job) -> AsyncIterator[str]:
    sent = 0
    while True:
        while sent < len(job.events):
            event = job.events[sent]
            sent += 1
            yield f"data: {json.dumps(event, default=str)}\n\n"
            if event["type"] in {"done", "error"}:
                return
        await asyncio.sleep(POLL_SECONDS)


def token_checker(token: str | None) -> Callable[[Request], None]:
    def check(request: Request) -> None:
        if token is None:
            return
        scheme, _, supplied = request.headers.get("authorization", "").partition(" ")
        # Compare bytes: compare_digest rejects non-ASCII str, which would surface as a 500.
        valid = secrets.compare_digest(supplied.encode(), token.encode())
        if scheme.lower() != "bearer" or not valid:
            raise HTTPException(401, "Missing or invalid token.", {"WWW-Authenticate": "Bearer"})

    return check


def add_security_headers(app: FastAPI) -> None:
    @app.middleware("http")
    async def headers(request: Request, call_next: RequestResponseEndpoint) -> Response:
        if "transfer-encoding" in request.headers:
            return JSONResponse({"detail": "Send a Content-Length header."}, 411)
        length = request.headers.get("content-length", "0")
        if not length.isdigit() or int(length) > MAX_BODY_BYTES:
            return JSONResponse({"detail": "The request is too large."}, 413)
        response = await call_next(request)
        path = request.url.path
        policy = CSP
        if path == "/classic" or (path == "/" and not APP_INDEX.is_file()):
            policy = CLASSIC_CSP  # a single file with inline code
        elif path == "/api/docs":
            policy = DOCS_CSP
        response.headers["Content-Security-Policy"] = policy
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        if path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response


def add_api(app: FastAPI, services: LazyServices) -> None:
    """The versioned API, with one error format for everything that can go wrong in it."""
    app.state.services = services
    app.include_router(router)

    def error(
        status: int, code: str, message: str, details: Any = None, headers: Any = None
    ) -> JSONResponse:
        body = {"error": {"code": code, "message": redact(message), "details": details}}
        return JSONResponse(body, status, headers)

    @app.exception_handler(ApiError)
    def api_error(request: Request, exc: ApiError) -> JSONResponse:
        return error(exc.status, exc.code, exc.message, headers=exc.headers)

    @app.exception_handler(AccountError)
    def account_error(request: Request, exc: AccountError) -> JSONResponse:
        return error(exc.status, exc.code, str(exc))

    @app.exception_handler(TaskError)
    def task_error(request: Request, exc: TaskError) -> JSONResponse:
        return error(409, "conflict", str(exc))

    @app.exception_handler(ConfigError)
    def config_error(request: Request, exc: ConfigError) -> JSONResponse:
        return error(409, "not_configured", str(exc))

    @app.exception_handler(GitHubError)
    def github_error(request: Request, exc: GitHubError) -> JSONResponse:
        return error(502, "github_error", str(exc))

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> Response:
        if not request.url.path.startswith("/api/v1/"):
            return await request_validation_exception_handler(request, exc)
        # The rejected input is left out: it can be a password.
        details = [
            {"field": ".".join(map(str, item["loc"][1:])), "message": item["msg"]}
            for item in exc.errors()
        ]
        return error(422, "validation_error", "The request is not valid.", details)


def add_frontend(app: FastAPI) -> None:
    """Serve the built dashboard if it exists, and the single-file page of 1.x otherwise."""

    @app.get("/classic", include_in_schema=False)
    def classic() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(APP_INDEX if APP_INDEX.is_file() else STATIC_DIR / "index.html")

    if (APP_DIR / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=APP_DIR / "assets"), name="assets")


def create_app(
    settings: Settings,
    runner: Runner | None = None,
    *,
    allowed_hosts: Sequence[str] | None = None,
    services: Callable[[], Services] | None = None,
    run_worker: bool = False,
) -> FastAPI:
    lazy = LazyServices(services or (lambda: Services(settings)))

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if run_worker:
            (await run_in_threadpool(lazy.get)).start_worker()
        yield
        if lazy.value is not None:
            await run_in_threadpool(lazy.value.close)

    app = FastAPI(
        title="DevPilot",
        version=__version__,
        lifespan=lifespan,
        docs_url="/api/docs",
        redoc_url=None,
        openapi_url="/api/v1/openapi.json",
    )
    add_security_headers(app)
    # Rejects requests whose Host header isn't ours, which blocks DNS-rebinding attacks from
    # web pages trying to reach the local server.
    hosts = list(allowed_hosts or [*LOCAL_HOSTS, *settings.web_allowed_hosts])
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)
    add_api(app, lazy)
    add_frontend(app)
    if settings.legacy_api:
        add_legacy_api(app, settings, runner)
    return app


def add_legacy_api(app: FastAPI, settings: Settings, runner: Runner | None) -> None:
    """The unversioned API of DevPilot 1.x, which runs the single agent."""
    manager = JobManager(
        runner or default_runner(settings), settings.web_max_jobs, settings.web_runs_per_hour
    )
    allowed_repos = {repo.lower() for repo in settings.web_allowed_repos}
    authorized = [Depends(token_checker(settings.web_token))]

    @app.get("/api/config", dependencies=authorized)
    def config() -> dict[str, Any]:
        return {
            "provider": settings.provider,
            "model": settings.model,
            "max_steps": settings.max_steps,
            "max_cost_usd": settings.max_cost_usd,
            "github_enabled": settings.github_token is not None,
        }

    @app.post("/api/runs", status_code=201, dependencies=authorized)
    def start_run(request: RunRequest) -> dict[str, Any]:
        if request.repo and allowed_repos and request.repo.lower() not in allowed_repos:
            raise HTTPException(403, "This repository is not in DEVPILOT_WEB_ALLOWED_REPOS.")
        return manager.start(request).summary()

    @app.get("/api/runs", dependencies=authorized)
    def list_runs() -> list[dict[str, Any]]:
        return [job.summary() for job in reversed(manager.jobs.values())]

    @app.get("/api/runs/{job_id}/events", dependencies=authorized)
    def events(job_id: str) -> StreamingResponse:
        job = manager.jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Unknown run")
        return StreamingResponse(stream_events(job), media_type="text/event-stream")


def server_hosts(settings: Settings, host: str) -> list[str]:
    """Check that the bind address is safe and return the Host headers to accept."""
    if host in LOOPBACK_BIND:
        return [*LOCAL_HOSTS, *settings.web_allowed_hosts]
    if not settings.web_token:
        raise ConfigError(
            f"Refusing to listen on {host} without authentication. Set DEVPILOT_WEB_TOKEN "
            "(and preferably DEVPILOT_WEB_ALLOWED_REPOS), or use the default 127.0.0.1."
        )
    if len(settings.web_token) < MIN_TOKEN_LENGTH:
        raise ConfigError(f"DEVPILOT_WEB_TOKEN must be at least {MIN_TOKEN_LENGTH} characters.")
    if host in WILDCARD_BIND:
        # The server's public names aren't known here; the token still guards every API call.
        return [*LOCAL_HOSTS, *settings.web_allowed_hosts] if settings.web_allowed_hosts else ["*"]
    return [*LOCAL_HOSTS, host, *settings.web_allowed_hosts]


def serve(
    settings: Settings, host: str = "127.0.0.1", port: int = 8000, *, run_worker: bool = True
) -> None:
    import uvicorn

    hosts = server_hosts(settings, host)
    app = create_app(settings, allowed_hosts=hosts, run_worker=run_worker)
    uvicorn.run(app, host=host, port=port, log_config=None, timeout_graceful_shutdown=10)
