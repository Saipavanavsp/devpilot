"""Services and permission checks used by the API routes."""

import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any

import redis
from fastapi import Depends, Path, Query, Request
from sqlalchemy import Select, func, select

from devpilot.config import Settings
from devpilot.db import Database
from devpilot.db.models import Repository, Task, User
from devpilot.github_client import GitHubClient
from devpilot.runtime.credentials import CredentialVault
from devpilot.runtime.engine import TaskEngine
from devpilot.runtime.tasks import TaskService
from devpilot.runtime.worker import Notifier, Worker, make_notifier
from devpilot.runtime.workspaces import GitHubFactory
from devpilot.web.accounts import Accounts, role_allows
from devpilot.web.ratelimit import RateLimiter

REQUESTS_PER_MINUTE = 600


class ApiError(Exception):
    def __init__(
        self, status: int, code: str, message: str, headers: dict[str, str] | None = None
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.headers = headers


class Services:
    """Everything behind the API, created on first use so importing the app touches no database."""

    def __init__(
        self,
        settings: Settings,
        *,
        github_factory: GitHubFactory = GitHubClient,
        engine_options: dict[str, Any] | None = None,
    ) -> None:
        self.settings = settings
        self.github_factory = github_factory
        self.database = Database(settings.resolved_database_url)
        self.database.migrate()
        self.accounts = Accounts(self.database, settings)
        self.vault = CredentialVault(self.database, settings)
        self.tasks = TaskService(self.database, settings)
        self.notifier: Notifier = make_notifier(settings)
        self.limiter = RateLimiter(
            redis.Redis.from_url(settings.redis_url, socket_timeout=2, socket_connect_timeout=2)
            if settings.redis_url
            else None
        )
        self.engine = TaskEngine(
            settings, self.database, github_factory=github_factory, **(engine_options or {})
        )
        self.worker: Worker | None = None

    def start_worker(self) -> None:
        self.worker = Worker(self.engine, self.tasks, self.notifier, self.settings.web_max_jobs)
        self.worker.start()

    def close(self) -> None:
        if self.worker is not None:
            self.worker.stop()
        self.database.dispose()


class LazyServices:
    def __init__(self, create: Callable[[], Services]) -> None:
        self._create = create
        self._lock = threading.Lock()
        self.value: Services | None = None

    def get(self) -> Services:
        with self._lock:
            if self.value is None:
                self.value = self._create()
            return self.value


def get_services(request: Request) -> Services:
    return request.app.state.services.get()


ServicesDep = Annotated[Services, Depends(get_services)]


def bearer_token(request: Request) -> str | None:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" and token.strip() else None


def current_user(request: Request, services: ServicesDep) -> User:
    token = bearer_token(request)
    user = services.accounts.authenticate(token) if token else None
    if user is None:
        raise ApiError(
            401, "unauthenticated", "Sign in to continue.", {"WWW-Authenticate": "Bearer"}
        )
    limit(services, f"user:{user.id}", REQUESTS_PER_MINUTE, 60)
    return user


UserDep = Annotated[User, Depends(current_user)]


def limit(services: Services, key: str, count: int, seconds: int) -> None:
    wait = services.limiter.hit(key, count, seconds)
    if wait is not None:
        raise ApiError(
            429, "rate_limited", "Too many requests. Try again later.", {"Retry-After": str(wait)}
        )


@dataclass(frozen=True)
class Member:
    """The signed-in user in the organisation of the request."""

    user: User
    org_id: str
    role: str


def member_with(role: str) -> Callable[..., Member]:
    def check(
        services: ServicesDep, user: UserDep, org_id: Annotated[str, Path(max_length=32)]
    ) -> Member:
        actual = services.accounts.role(user.id, org_id)
        if actual is None:
            # The same answer as for an id that doesn't exist.
            raise ApiError(404, "not_found", "Unknown organisation.")
        if not role_allows(actual, role):
            raise ApiError(403, "forbidden", f"This needs the {role} role.")
        return Member(user, org_id, actual)

    return check


Viewer = Annotated[Member, Depends(member_with("viewer"))]
Developer = Annotated[Member, Depends(member_with("developer"))]
Admin = Annotated[Member, Depends(member_with("admin"))]


def org_repository(services: Services, member: Member, repository_id: str) -> Repository:
    with services.database.session() as session:
        repository = session.get(Repository, repository_id)
    if repository is None or repository.org_id != member.org_id:
        raise ApiError(404, "not_found", "Unknown repository.")
    return repository


def org_task(services: Services, member: Member, task_id: str) -> Task:
    with services.database.session() as session:
        task = session.get(Task, task_id)
    if task is None or task.org_id != member.org_id or task.kind != "engineering":
        raise ApiError(404, "not_found", "Unknown task.")
    return task


@dataclass(frozen=True)
class Page:
    limit: int
    offset: int


def page(
    limit: Annotated[int, Query(ge=1, le=100)] = 20, offset: Annotated[int, Query(ge=0)] = 0
) -> Page:
    return Page(limit, offset)


PageDep = Annotated[Page, Depends(page)]


def paginate(services: Services, statement: Select[Any], page: Page) -> tuple[list[Any], int]:
    with services.database.session() as session:
        total = session.scalar(
            select(func.count()).select_from(statement.order_by(None).subquery())
        )
        rows = list(session.scalars(statement.limit(page.limit).offset(page.offset)))
    return rows, total or 0
