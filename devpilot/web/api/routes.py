"""The versioned API. Every organisation route checks the caller's role in that organisation."""

import asyncio
import json
import time
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Annotated, Any, cast

from fastapi import APIRouter, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import PlainTextResponse, StreamingResponse
from sqlalchemy import case, func, select

from devpilot.ci import analyse_run, fix_refusal
from devpilot.config import DEFAULT_MODELS, EMBEDDING_PROVIDERS, MODEL_PRICES, PROVIDERS
from devpilot.db.models import (
    AgentRun,
    Approval,
    AuditLog,
    Membership,
    Memory,
    ModelCall,
    Organisation,
    Repository,
    ReviewFinding,
    Task,
    TaskEvent,
    TestReportRow,
    User,
    utcnow,
)
from devpilot.github_client import GitHubClient, validate_repo_name
from devpilot.memory import MemoryStore
from devpilot.rag.embeddings import HashEmbedder, make_embedder
from devpilot.rag.retrieval import Retriever, SearchFilter
from devpilot.runtime.credentials import CAPPED, CREDENTIAL_FIELDS, OrgSettings
from devpilot.runtime.engine import FINAL_STATUSES
from devpilot.runtime.tasks import NewTask, find_or_add_repository
from devpilot.runtime.workspaces import local_repository_path
from devpilot.web.accounts import audit
from devpilot.web.api import schemas
from devpilot.web.api.deps import (
    Admin,
    ApiError,
    Developer,
    Member,
    PageDep,
    Services,
    ServicesDep,
    UserDep,
    Viewer,
    bearer_token,
    limit,
    org_repository,
    org_task,
    paginate,
)

router = APIRouter(prefix="/api/v1")
ORG = "/orgs/{org_id}"
EVENT_POLL_SECONDS = 0.5
KEEPALIVE_SECONDS = 15.0
# Streams end after this long and the client reconnects, so a revoked session can't keep watching.
MAX_STREAM_SECONDS = 600.0
DAILY_DAYS = 14


# Health


@router.get("/health", tags=["health"])
def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/ready", tags=["health"])
def ready(services: ServicesDep) -> dict[str, str]:
    """Whether the database answers."""
    try:
        services.database.ping()
    except Exception as exc:
        raise ApiError(503, "not_ready", "The database is unreachable.") from exc
    return {"status": "ready"}


# Authentication


def _client(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@router.get("/auth/setup", tags=["auth"])
def setup_state(services: ServicesDep) -> dict[str, bool]:
    return {
        "needs_setup": services.accounts.needs_setup(),
        "setup_token_required": bool(services.settings.web_token),
        "registration_open": services.settings.allow_registration,
    }


@router.post("/auth/register", status_code=201, tags=["auth"])
def register(
    body: schemas.RegisterRequest, request: Request, services: ServicesDep
) -> schemas.UserResponse:
    limit(services, f"register:{_client(request)}", 10, 3600)
    user = services.accounts.register(body.email, body.name, body.password, body.setup_token)
    return schemas.UserResponse.model_validate(user)


@router.post("/auth/login", tags=["auth"])
def login(
    body: schemas.LoginRequest, request: Request, services: ServicesDep
) -> schemas.LoginResponse:
    limit(services, f"login-ip:{_client(request)}", 30, 300)
    limit(services, f"login:{body.email.lower()}", 10, 300)
    result = services.accounts.login(body.email, body.password)
    return schemas.LoginResponse(
        token=result.token,
        expires_at=result.session.expires_at,
        user=schemas.UserResponse.model_validate(result.user),
    )


@router.post("/auth/logout", status_code=204, tags=["auth"])
def logout(request: Request, services: ServicesDep, user: UserDep) -> None:
    services.accounts.logout(bearer_token(request) or "")


@router.post("/auth/password", status_code=204, tags=["auth"])
def change_password(body: schemas.PasswordRequest, services: ServicesDep, user: UserDep) -> None:
    limit(services, f"password:{user.id}", 5, 300)
    services.accounts.change_password(user.id, body.current_password, body.new_password)


@router.get("/auth/me", tags=["auth"])
def me(services: ServicesDep, user: UserDep) -> schemas.MeResponse:
    with services.database.session() as session:
        rows = session.execute(
            select(Organisation, Membership.role)
            .join(Membership, Membership.org_id == Organisation.id)
            .where(Membership.user_id == user.id)
            .order_by(Organisation.created_at)
        ).all()
    return schemas.MeResponse(
        user=schemas.UserResponse.model_validate(user),
        organisations=[
            schemas.OrgResponse(
                id=org.id, name=org.name, role=cast(schemas.Role, role), created_at=org.created_at
            )
            for org, role in rows
        ],
    )


# Organisations and members


@router.post("/orgs", status_code=201, tags=["organisations"])
def create_org(
    body: schemas.OrgRequest, services: ServicesDep, user: UserDep
) -> schemas.OrgResponse:
    limit(services, f"orgs:{user.id}", 10, 3600)
    with services.database.session() as session:
        organisation = Organisation(name=body.name)
        session.add(organisation)
        session.flush()
        session.add(Membership(org_id=organisation.id, user_id=user.id, role="owner"))
        audit(session, organisation.id, user.id, "organisation.created", body.name)
    return schemas.OrgResponse(
        id=organisation.id, name=body.name, role="owner", created_at=organisation.created_at
    )


@router.get(f"{ORG}/members", tags=["organisations"])
def list_members(services: ServicesDep, member: Viewer) -> list[schemas.MemberResponse]:
    with services.database.session() as session:
        rows = session.execute(
            select(User, Membership)
            .join(Membership, Membership.user_id == User.id)
            .where(Membership.org_id == member.org_id)
            .order_by(Membership.created_at)
        ).all()
    return [
        schemas.MemberResponse(
            user=schemas.UserResponse.model_validate(user),
            role=cast(schemas.Role, membership.role),
            joined_at=membership.created_at,
        )
        for user, membership in rows
    ]


@router.post(f"{ORG}/members", status_code=201, tags=["organisations"])
def add_member(body: schemas.MemberRequest, services: ServicesDep, member: Admin) -> dict[str, str]:
    membership = services.accounts.add_member(
        member.org_id, member.user, member.role, body.email, body.name, body.role, body.password
    )
    return {"user_id": membership.user_id, "role": membership.role}


@router.put(f"{ORG}/members/{{user_id}}", status_code=204, tags=["organisations"])
def change_role(
    user_id: str, body: schemas.RoleRequest, services: ServicesDep, member: Admin
) -> None:
    services.accounts.set_role(member.org_id, member.user, member.role, user_id, body.role)


@router.delete(f"{ORG}/members/{{user_id}}", status_code=204, tags=["organisations"])
def remove_member(user_id: str, services: ServicesDep, member: Admin) -> None:
    services.accounts.set_role(member.org_id, member.user, member.role, user_id, None)


@router.get(f"{ORG}/audit", tags=["organisations"])
def list_audit(
    services: ServicesDep, member: Admin, page: PageDep
) -> schemas.Paged[schemas.AuditResponse]:
    rows, total = paginate(
        services,
        select(AuditLog)
        .where(AuditLog.org_id == member.org_id)
        .order_by(AuditLog.created_at.desc(), AuditLog.id),
        page,
    )
    return _paged(schemas.AuditResponse, rows, total, page)


def _paged(model: Any, rows: list[Any], total: int, page: PageDep) -> Any:
    return schemas.Paged[model](
        items=[model.model_validate(row) for row in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


# Repositories


@router.get(f"{ORG}/repositories", tags=["repositories"])
def list_repositories(
    services: ServicesDep, member: Viewer, page: PageDep
) -> schemas.Paged[schemas.RepositoryResponse]:
    rows, total = paginate(
        services,
        select(Repository)
        .where(Repository.org_id == member.org_id, Repository.kind != "scratch")
        .order_by(Repository.created_at.desc(), Repository.id),
        page,
    )
    return _paged(schemas.RepositoryResponse, rows, total, page)


def _github(services: Services, member: Member) -> GitHubClient:
    return services.github_factory(services.vault.settings_for(member.org_id).github_token)


@router.post(f"{ORG}/repositories", status_code=201, tags=["repositories"])
def add_repository(
    body: schemas.RepositoryRequest, services: ServicesDep, member: Developer
) -> schemas.RepositoryResponse:
    branch = None
    if body.kind == "github":
        allowed = {name.lower() for name in services.settings.web_allowed_repos}
        validate_repo_name(body.full_name)
        if allowed and body.full_name.lower() not in allowed:
            raise ApiError(
                403, "repository_not_allowed", "The server doesn't allow this repository."
            )
        branch = _github(services, member).default_branch(body.full_name)
    else:
        with services.database.session() as session:
            if not session.get_one(Organisation, member.org_id).is_default:
                raise ApiError(403, "forbidden", "Only the default organisation has local files.")
        local_repository_path(services.settings, body.full_name)
    with services.database.session() as session:
        repository = find_or_add_repository(session, member.org_id, body.kind, body.full_name)
        repository.default_branch = branch or repository.default_branch
        audit(session, member.org_id, member.user.id, "repository.added", body.full_name)
    return schemas.RepositoryResponse.model_validate(repository)


@router.get(f"{ORG}/repositories/{{repository_id}}", tags=["repositories"])
def get_repository(
    repository_id: str, services: ServicesDep, member: Viewer
) -> schemas.RepositoryResponse:
    return schemas.RepositoryResponse.model_validate(
        org_repository(services, member, repository_id)
    )


@router.delete(f"{ORG}/repositories/{{repository_id}}", status_code=204, tags=["repositories"])
def delete_repository(repository_id: str, services: ServicesDep, member: Admin) -> None:
    """Remove the repository, its index and its memories. Past tasks stay in the history."""
    repository = org_repository(services, member, repository_id)
    with services.database.session() as session:
        active = session.scalar(
            select(func.count())
            .select_from(Task)
            .where(Task.repository_id == repository.id, Task.status.not_in(FINAL_STATUSES))
        )
        if active:
            raise ApiError(409, "repository_busy", "Tasks are still active on this repository.")
        session.delete(session.get_one(Repository, repository.id))
        audit(session, member.org_id, member.user.id, "repository.deleted", repository.full_name)


@router.post(f"{ORG}/repositories/{{repository_id}}/index", status_code=202, tags=["repositories"])
def index_repository(
    repository_id: str, services: ServicesDep, member: Developer
) -> schemas.RepositoryResponse:
    """Queue an index job. Only files that changed since the last one are processed."""
    repository = org_repository(services, member, repository_id)
    with services.database.session() as session:
        pending = session.scalar(
            select(Task.id).where(
                Task.repository_id == repository.id,
                Task.kind == "index",
                Task.status.in_(["queued", "running"]),
            )
        )
    if pending is None:
        _limit_tasks(services, member)
        task = services.tasks.submit(
            NewTask(
                member.org_id, repository.id, f"Index {repository.full_name}", member.user.id,
                kind="index",
            )
        )  # fmt: skip
        with services.database.session() as session:
            repository = session.get_one(Repository, repository.id)
            repository.index_status = "queued"
        services.notifier.notify(task.id)
    return schemas.RepositoryResponse.model_validate(repository)


@router.post(f"{ORG}/repositories/{{repository_id}}/search", tags=["repositories"])
def search_repository(
    repository_id: str, body: schemas.SearchRequest, services: ServicesDep, member: Viewer
) -> list[schemas.SearchHitResponse]:
    repository = org_repository(services, member, repository_id)
    embedder = make_embedder(services.vault.settings_for(member.org_id))
    hits = Retriever(services.database, embedder, repository.id).search(
        body.query,
        limit=body.limit,
        mode=body.mode,
        where=SearchFilter(path_prefix=body.path_prefix, language=body.language),
    )
    return [schemas.SearchHitResponse.model_validate(hit.to_dict()) for hit in hits]


@router.get(f"{ORG}/repositories/{{repository_id}}/memories", tags=["memory"])
def list_memories(
    repository_id: str,
    services: ServicesDep,
    member: Viewer,
    page: PageDep,
    kind: Annotated[str | None, Query(max_length=30)] = None,
) -> schemas.Paged[schemas.MemoryResponse]:
    repository = org_repository(services, member, repository_id)
    statement = select(Memory).where(Memory.repository_id == repository.id)
    if kind:
        statement = statement.where(Memory.kind == kind)
    rows, total = paginate(services, statement.order_by(Memory.updated_at.desc(), Memory.id), page)
    return _paged(schemas.MemoryResponse, rows, total, page)


@router.delete(
    f"{ORG}/repositories/{{repository_id}}/memories/{{memory_id}}", status_code=204, tags=["memory"]
)
def delete_memory(
    repository_id: str, memory_id: str, services: ServicesDep, member: Developer
) -> None:
    repository = org_repository(services, member, repository_id)
    store = MemoryStore(services.database, HashEmbedder(), repository.id)
    if not store.delete(memory_id):
        raise ApiError(404, "not_found", "Unknown memory.")


# GitHub Actions


def _github_repository(services: Services, member: Member, repository_id: str) -> Repository:
    repository = org_repository(services, member, repository_id)
    if repository.kind != "github":
        raise ApiError(409, "not_a_github_repository", "Only GitHub repositories have CI runs.")
    return repository


@router.get(f"{ORG}/repositories/{{repository_id}}/ci-runs", tags=["github"])
def list_ci_runs(
    repository_id: str,
    services: ServicesDep,
    member: Viewer,
    branch: Annotated[str | None, Query(max_length=200)] = None,
) -> list[dict[str, Any]]:
    repository = _github_repository(services, member, repository_id)
    runs = _github(services, member).workflow_runs(repository.full_name, branch=branch)
    return [vars(run) for run in runs]


@router.get(f"{ORG}/repositories/{{repository_id}}/ci-runs/{{run_id}}/analysis", tags=["github"])
def analyse_ci_run(
    repository_id: str, run_id: int, services: ServicesDep, member: Viewer
) -> dict[str, Any]:
    """The failed jobs, steps and error lines. Submit a task with ci_run_id to prepare a fix."""
    repository = _github_repository(services, member, repository_id)
    limit(services, f"ci:{member.org_id}", 60, 3600)
    failure = analyse_run(_github(services, member), repository.full_name, run_id)
    return failure.to_dict() | {"fix_refusal": fix_refusal(failure.run)}


# Tasks


def _limit_tasks(services: Services, member: Member) -> None:
    limit(services, f"tasks:{member.org_id}", services.settings.web_runs_per_hour, 3600)


def _summaries(services: Services, tasks: list[Task]) -> list[schemas.TaskSummary]:
    ids = {task.repository_id for task in tasks if task.repository_id}
    with services.database.session() as session:
        names = {
            repository.id: repository.full_name if repository.kind != "scratch" else None
            for repository in session.scalars(select(Repository).where(Repository.id.in_(ids)))
        }
    return [
        schemas.TaskSummary.model_validate(task).model_copy(
            update={"repository": names.get(task.repository_id or "")}
        )
        for task in tasks
    ]


@router.post(f"{ORG}/tasks", status_code=201, tags=["tasks"])
def create_task(
    body: schemas.TaskRequest, services: ServicesDep, member: Developer
) -> schemas.TaskSummary:
    if body.repository_id:
        repository = org_repository(services, member, body.repository_id)
        if (body.issue_number or body.ci_run_id) and repository.kind != "github":
            raise ApiError(409, "not_a_github_repository", "Issues and CI runs need GitHub.")
        if repository.kind == "folder":
            raise ApiError(
                409, "command_line_only", "This folder belongs to the command line. Use it there."
            )
    _limit_tasks(services, member)
    description = body.description or (
        f"Resolve GitHub issue #{body.issue_number}"
        if body.issue_number
        else f"Fix CI run {body.ci_run_id}"
    )
    options = body.model_dump(
        include={"ci_run_id", "base_branch", "open_pr", "max_cost_usd"}, exclude_none=True
    )
    task = services.tasks.submit(
        NewTask(
            member.org_id, body.repository_id, description, member.user.id, body.issue_number,
            options=options,
        )
    )  # fmt: skip
    with services.database.session() as session:
        audit(session, member.org_id, member.user.id, "task.submitted", task.id)
    services.notifier.notify(task.id)
    return _summaries(services, [task])[0]


@router.get(f"{ORG}/tasks", tags=["tasks"])
def list_tasks(
    services: ServicesDep,
    member: Viewer,
    page: PageDep,
    status: Annotated[str | None, Query(max_length=30)] = None,
    repository_id: Annotated[str | None, Query(max_length=32)] = None,
    query: Annotated[str | None, Query(max_length=200)] = None,
) -> schemas.Paged[schemas.TaskSummary]:
    statement = select(Task).where(Task.org_id == member.org_id, Task.kind == "engineering")
    if status == "active":
        statement = statement.where(Task.status.not_in(FINAL_STATUSES))
    elif status:
        statement = statement.where(Task.status == status)
    if repository_id:
        statement = statement.where(Task.repository_id == repository_id)
    if query:
        statement = statement.where(Task.description.icontains(query, autoescape=True))
    rows, total = paginate(services, statement.order_by(Task.created_at.desc(), Task.id), page)
    return schemas.Paged[schemas.TaskSummary](
        items=_summaries(services, rows), total=total, limit=page.limit, offset=page.offset
    )


def _of_task(services: Services, model: Any, task_id: str, *order: Any) -> list[Any]:
    with services.database.session() as session:
        return list(session.scalars(select(model).where(model.task_id == task_id).order_by(*order)))


@router.get(f"{ORG}/tasks/{{task_id}}", tags=["tasks"])
def get_task(task_id: str, services: ServicesDep, member: Viewer) -> schemas.TaskDetail:
    task = org_task(services, member, task_id)
    summary = _summaries(services, [task])[0]
    return schemas.TaskDetail(
        **summary.model_dump(),
        trace_id=task.trace_id,
        description=task.description,
        base_branch=task.base_branch,
        commit_sha=task.commit_sha,
        plan=task.plan,
        report=task.report,
        summary=task.summary,
        error=task.error,
        agents=[
            schemas.AgentRunResponse.model_validate(row)
            for row in _of_task(services, AgentRun, task.id, AgentRun.started_at)
        ],
        approvals=[
            schemas.ApprovalResponse.model_validate(row)
            for row in _of_task(services, Approval, task.id, Approval.requested_at)
        ],
    )


@router.get(f"{ORG}/tasks/{{task_id}}/diff", tags=["tasks"], response_class=PlainTextResponse)
def get_diff(task_id: str, services: ServicesDep, member: Viewer) -> str:
    return org_task(services, member, task_id).diff or ""


@router.get(f"{ORG}/tasks/{{task_id}}/review", tags=["tasks"])
def get_review(
    task_id: str, services: ServicesDep, member: Viewer
) -> list[schemas.FindingResponse]:
    task = org_task(services, member, task_id)
    rows = _of_task(services, ReviewFinding, task.id, ReviewFinding.file, ReviewFinding.line)
    return [schemas.FindingResponse.model_validate(row) for row in rows]


@router.get(f"{ORG}/tasks/{{task_id}}/tests", tags=["tasks"])
def get_tests(
    task_id: str, services: ServicesDep, member: Viewer
) -> list[schemas.TestReportResponse]:
    task = org_task(services, member, task_id)
    rows = _of_task(services, TestReportRow, task.id, TestReportRow.created_at)
    return [schemas.TestReportResponse.model_validate(row) for row in rows]


@router.get(f"{ORG}/tasks/{{task_id}}/model-calls", tags=["tasks"])
def get_model_calls(
    task_id: str, services: ServicesDep, member: Viewer
) -> list[schemas.ModelCallResponse]:
    task = org_task(services, member, task_id)
    rows = _of_task(services, ModelCall, task.id, ModelCall.created_at)
    return [schemas.ModelCallResponse.model_validate(row) for row in rows]


def _events_after(services: Services, task_id: str, after: int, count: int) -> list[TaskEvent]:
    with services.database.session() as session:
        return list(
            session.scalars(
                select(TaskEvent)
                .where(TaskEvent.task_id == task_id, TaskEvent.seq > after)
                .order_by(TaskEvent.seq)
                .limit(count)
            )
        )


@router.get(f"{ORG}/tasks/{{task_id}}/events", tags=["tasks"])
def list_events(
    task_id: str,
    services: ServicesDep,
    member: Viewer,
    after: Annotated[int, Query(ge=0)] = 0,
    count: Annotated[int, Query(ge=1, le=1_000)] = 500,
) -> list[schemas.EventResponse]:
    """The trace of a task in order. Pass the last seq as `after` to get the next part."""
    task = org_task(services, member, task_id)
    rows = _events_after(services, task.id, after, count)
    return [schemas.EventResponse.model_validate(row) for row in rows]


@router.get(
    f"{ORG}/tasks/{{task_id}}/events/stream", tags=["tasks"], response_class=StreamingResponse
)
def stream_task(
    task_id: str,
    request: Request,
    services: ServicesDep,
    member: Viewer,
    after: Annotated[int, Query(ge=0)] = 0,
) -> StreamingResponse:
    """The trace as Server-Sent Events, until the task ends."""
    task = org_task(services, member, task_id)
    return StreamingResponse(
        _stream(request, services, task.id, after),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


def _status(services: Services, task_id: str) -> str | None:
    with services.database.session() as session:
        return session.scalar(select(Task.status).where(Task.id == task_id))


async def _stream(
    request: Request, services: Services, task_id: str, after: int
) -> AsyncIterator[str]:
    started = last_sent = time.monotonic()
    status: str | None = None
    while time.monotonic() - started < MAX_STREAM_SECONDS:
        if await request.is_disconnected():
            return
        # The status is read first, so every event from before the end is sent before "end".
        current = await run_in_threadpool(_status, services, task_id)
        events = await run_in_threadpool(_events_after, services, task_id, after, 200)
        for event in events:
            after = event.seq
            data = schemas.EventResponse.model_validate(event).model_dump_json()
            yield f"id: {after}\nevent: trace\ndata: {data}\n\n"
        if current != status:
            status = current
            yield f"event: status\ndata: {json.dumps({'status': status})}\n\n"
            last_sent = time.monotonic()
        if (status is None or status in FINAL_STATUSES) and not events:
            yield "event: end\ndata: {}\n\n"
            return
        if events:
            last_sent = time.monotonic()
        elif time.monotonic() - last_sent > KEEPALIVE_SECONDS:
            last_sent = time.monotonic()
            yield ": keep-alive\n\n"
        await asyncio.sleep(EVENT_POLL_SECONDS)


@router.post(f"{ORG}/tasks/{{task_id}}/decision", tags=["tasks"])
def decide(
    task_id: str, body: schemas.DecisionRequest, services: ServicesDep, member: Admin
) -> schemas.ApprovalResponse:
    """Approve or reject the plan or publication a task is waiting for. Needs the admin role."""
    task = org_task(services, member, task_id)
    approval = services.tasks.decide(
        task.id, approved=body.approved, comment=body.comment, user_id=member.user.id
    )
    with services.database.session() as session:
        audit(
            session, member.org_id, member.user.id, f"task.{approval.status}", task.id,
            {"kind": approval.kind},
        )  # fmt: skip
    services.notifier.notify(task.id)
    return schemas.ApprovalResponse.model_validate(approval)


@router.post(f"{ORG}/tasks/{{task_id}}/cancel", tags=["tasks"])
def cancel_task(task_id: str, services: ServicesDep, member: Developer) -> schemas.TaskSummary:
    task = services.tasks.cancel(org_task(services, member, task_id).id)
    with services.database.session() as session:
        audit(session, member.org_id, member.user.id, "task.cancelled", task.id)
    return _summaries(services, [task])[0]


@router.post(f"{ORG}/tasks/{{task_id}}/retry", tags=["tasks"])
def retry_task(task_id: str, services: ServicesDep, member: Developer) -> schemas.TaskSummary:
    """Continue a failed task from its last checkpoint."""
    _limit_tasks(services, member)
    task = services.tasks.retry(org_task(services, member, task_id).id)
    services.notifier.notify(task.id)
    return _summaries(services, [task])[0]


# Overviews


@router.get(f"{ORG}/findings", tags=["reviews"])
def list_findings(
    services: ServicesDep,
    member: Viewer,
    page: PageDep,
    severity: Annotated[str | None, Query(pattern="^(low|medium|high|critical)$")] = None,
    include_resolved: bool = False,
) -> schemas.Paged[schemas.OrgFindingResponse]:
    statement = (
        select(ReviewFinding)
        .join(Task, Task.id == ReviewFinding.task_id)
        .where(Task.org_id == member.org_id, ReviewFinding.introduced)
    )
    if severity:
        statement = statement.where(ReviewFinding.severity == severity)
    if not include_resolved:
        statement = statement.where(~ReviewFinding.resolved)
    rank = case({"critical": 0, "high": 1, "medium": 2}, value=ReviewFinding.severity, else_=3)
    rows, total = paginate(
        services,
        statement.order_by(rank, ReviewFinding.created_at.desc(), ReviewFinding.id),
        page,
    )
    with services.database.session() as session:
        titles = {
            task_id: title
            for task_id, title in session.execute(
                select(Task.id, Task.title).where(Task.id.in_({row.task_id for row in rows}))
            )
        }
    return schemas.Paged[schemas.OrgFindingResponse](
        items=[
            schemas.OrgFindingResponse(
                **schemas.FindingResponse.model_validate(row).model_dump(),
                task_id=row.task_id,
                task_title=titles.get(row.task_id, ""),
            )
            for row in rows
        ],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get(f"{ORG}/pull-requests", tags=["github"])
def list_pull_requests(
    services: ServicesDep, member: Viewer, page: PageDep
) -> schemas.Paged[schemas.TaskDetail]:
    """Tasks that opened a pull request or are waiting for approval to open one."""
    rows, total = paginate(
        services,
        select(Task)
        .where(
            Task.org_id == member.org_id,
            Task.kind == "engineering",
            Task.branch.is_not(None),
            Task.pr_url.is_not(None) | (Task.status == "awaiting_approval"),
        )
        .order_by(Task.created_at.desc(), Task.id),
        page,
    )
    return schemas.Paged[schemas.TaskDetail](
        items=[get_task(task.id, services, member) for task in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get(f"{ORG}/stats", tags=["statistics"])
def statistics(services: ServicesDep, member: Viewer) -> dict[str, Any]:
    """Totals for the dashboard. The success rate covers tasks that ended by themselves."""
    mine = (Task.org_id == member.org_id, Task.kind == "engineering")
    since = utcnow() - timedelta(days=DAILY_DAYS)
    with services.database.session() as session:
        statuses = dict(
            session.execute(
                select(Task.status, func.count()).where(*mine).group_by(Task.status)
            ).all()
        )  # fmt: skip
        tokens_in, tokens_out, tokens_cached, cost = session.execute(
            select(
                func.coalesce(func.sum(Task.input_tokens), 0),
                func.coalesce(func.sum(Task.output_tokens), 0),
                func.coalesce(func.sum(Task.cache_tokens), 0),
                func.coalesce(func.sum(Task.cost_usd), 0.0),
            ).where(*mine)
        ).one()
        agents = session.execute(
            select(
                ModelCall.agent,
                func.count(),
                func.sum(ModelCall.input_tokens + ModelCall.output_tokens + ModelCall.cache_tokens),
                func.sum(ModelCall.cost_usd),
                func.avg(ModelCall.latency_ms),
                func.sum(case((ModelCall.error.is_not(None), 1), else_=0)),
            )
            .join(Task, Task.id == ModelCall.task_id)
            .where(*mine)
            .group_by(ModelCall.agent)
        ).all()
        recent = list(
            session.execute(
                select(Task.created_at, Task.status, Task.cost_usd).where(
                    *mine, Task.created_at >= since
                )
            )
        )
        running_agents = session.scalar(
            select(func.count())
            .select_from(AgentRun)
            .join(Task, Task.id == AgentRun.task_id)
            .where(*mine, Task.status == "running", AgentRun.status == "running")
        )
    daily: dict[str, dict[str, Any]] = {
        (since + timedelta(days=day)).date().isoformat(): {
            "finished": 0,
            "other": 0,
            "cost_usd": 0.0,
        }
        for day in range(1, DAILY_DAYS + 1)
    }
    for created_at, status, task_cost in recent:
        entry = daily.get(created_at.date().isoformat())
        if entry is not None:
            entry["finished" if status == "finished" else "other"] += 1
            entry["cost_usd"] += task_cost
    finished = statuses.get("finished", 0)
    ended_badly = ("failed", "unverified", "budget_exceeded", "refused")
    failed = sum(statuses.get(name, 0) for name in ended_badly)
    return {
        "total": sum(statuses.values()),
        "finished": finished,
        "failed": failed,
        "active": sum(n for status, n in statuses.items() if status not in FINAL_STATUSES),
        "awaiting_approval": statuses.get("awaiting_approval", 0),
        "running_agents": running_agents or 0,
        "success_rate": finished / (finished + failed) if finished + failed else None,
        "by_status": statuses,
        "input_tokens": int(tokens_in),
        "output_tokens": int(tokens_out),
        "cache_tokens": int(tokens_cached),
        "cost_usd": float(cost),
        "agents": [
            {
                "agent": agent, "calls": calls, "tokens": int(tokens or 0),
                "cost_usd": float(agent_cost or 0), "average_latency_ms": int(latency or 0),
                "errors": int(errors or 0),
            }
            for agent, calls, tokens, agent_cost, latency, errors in agents
        ],
        "daily": [{"date": date, **values} for date, values in daily.items()],
    }  # fmt: skip


# Settings


@router.get(f"{ORG}/settings", tags=["settings"])
def get_settings(services: ServicesDep, member: Viewer) -> dict[str, Any]:
    """The organisation's choices, what is in effect, and which keys exist (never their values)."""
    with services.database.session() as session:
        organisation = session.get_one(Organisation, member.org_id)
    effective = services.vault.settings_for(member.org_id)
    server = services.settings
    names = OrgSettings.model_fields
    return {
        "overrides": OrgSettings.model_validate(organisation.settings).model_dump(
            exclude_none=True
        ),
        "effective": {name: getattr(effective, name) for name in names},
        "limits": {name: getattr(server, name) for name in CAPPED},
        "credentials": services.vault.status(member.org_id),
        "credential_storage": services.vault.enabled,
        "providers": sorted(PROVIDERS),
        "default_models": DEFAULT_MODELS,
        "known_models": sorted(MODEL_PRICES),
        "embedding_providers": sorted(EMBEDDING_PROVIDERS),
        "sandbox": {
            "image": server.sandbox_image,
            "network": server.sandbox_network,
            "memory": server.sandbox_memory,
            "cpus": server.sandbox_cpus,
            "processes": server.sandbox_pids,
        },
        "block_severity": server.block_severity,
    }


@router.put(f"{ORG}/settings", tags=["settings"])
def put_settings(body: OrgSettings, services: ServicesDep, member: Admin) -> dict[str, Any]:
    with services.database.session() as session:
        organisation = session.get_one(Organisation, member.org_id)
        organisation.settings = body.model_dump(exclude_none=True)
        audit(session, member.org_id, member.user.id, "settings.changed", "", organisation.settings)
    return get_settings(services, member)


@router.put(f"{ORG}/credentials/{{name}}", status_code=204, tags=["settings"])
def put_credential(
    name: str, body: schemas.CredentialRequest, services: ServicesDep, member: Admin
) -> Response:
    if name not in CREDENTIAL_FIELDS:
        raise ApiError(404, "not_found", "Unknown credential.")
    services.vault.store(member.org_id, name, body.value)
    with services.database.session() as session:
        audit(session, member.org_id, member.user.id, "credential.stored", name)
    return Response(status_code=204)


@router.delete(f"{ORG}/credentials/{{name}}", status_code=204, tags=["settings"])
def delete_credential(name: str, services: ServicesDep, member: Admin) -> Response:
    if not services.vault.delete(member.org_id, name):
        raise ApiError(404, "not_found", "This key isn't stored.")
    with services.database.session() as session:
        audit(session, member.org_id, member.user.id, "credential.deleted", name)
    return Response(status_code=204)
