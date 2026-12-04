"""Request and response bodies of /api/v1. Responses list their fields, so nothing leaks by default."""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from devpilot.web.accounts import MIN_PASSWORD

Role = Literal["viewer", "developer", "admin", "owner"]
EMAIL = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Response(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class Paged[Item](BaseModel):
    items: list[Item]
    total: int
    limit: int
    offset: int


class RegisterRequest(Request):
    email: str = Field(max_length=254, pattern=EMAIL)
    name: str = Field(min_length=1, max_length=120)
    password: str = Field(min_length=MIN_PASSWORD, max_length=200)
    setup_token: str | None = Field(default=None, max_length=500)


class LoginRequest(Request):
    email: str = Field(max_length=254)
    password: str = Field(max_length=200)


class PasswordRequest(Request):
    current_password: str = Field(max_length=200)
    new_password: str = Field(min_length=MIN_PASSWORD, max_length=200)


class UserResponse(Response):
    id: str
    email: str
    name: str


class LoginResponse(BaseModel):
    token: str
    expires_at: datetime
    user: UserResponse


class OrgResponse(Response):
    id: str
    name: str
    role: Role
    created_at: datetime


class MeResponse(BaseModel):
    user: UserResponse
    organisations: list[OrgResponse]


class OrgRequest(Request):
    name: str = Field(min_length=1, max_length=120)


class MemberRequest(Request):
    email: str = Field(max_length=254, pattern=EMAIL)
    name: str = Field(default="", max_length=120)
    role: Role = "developer"
    password: str | None = Field(default=None, min_length=MIN_PASSWORD, max_length=200)


class RoleRequest(Request):
    role: Role


class MemberResponse(BaseModel):
    user: UserResponse
    role: Role
    joined_at: datetime


class AuditResponse(Response):
    id: str
    user_id: str | None
    action: str
    target: str
    detail: dict[str, Any]
    created_at: datetime


class RepositoryRequest(Request):
    kind: Literal["github", "local"] = "github"
    full_name: str = Field(min_length=1, max_length=300)


class RepositoryResponse(Response):
    id: str
    kind: str
    full_name: str
    default_branch: str | None
    index_status: str
    index_version: int
    index_error: str | None
    indexed_commit: str | None
    last_indexed_at: datetime | None
    embedding_model: str | None
    file_count: int
    chunk_count: int
    languages: dict[str, Any]
    created_at: datetime


class SearchRequest(Request):
    query: str = Field(min_length=1, max_length=1_000)
    mode: Literal["hybrid", "semantic", "keyword"] = "hybrid"
    limit: int = Field(default=8, ge=1, le=50)
    path_prefix: str | None = Field(default=None, max_length=500)
    language: str | None = Field(default=None, max_length=40)


class SearchHitResponse(Response):
    path: str
    symbol: str | None
    kind: str
    language: str
    start_line: int
    end_line: int
    citation: str
    content: str
    score: float
    matched_by: list[str]


class MemoryResponse(Response):
    id: str
    kind: str
    title: str
    content: str
    status: str
    evidence: dict[str, Any]
    created_at: datetime
    updated_at: datetime


class TaskRequest(Request):
    """A task needs a description, an issue or a failed CI run."""

    description: str = Field(default="", max_length=20_000)
    repository_id: str | None = Field(default=None, max_length=32)
    issue_number: int | None = Field(default=None, ge=1)
    ci_run_id: int | None = Field(default=None, ge=1)
    base_branch: str | None = Field(
        default=None, max_length=200, pattern=r"^[A-Za-z0-9_][A-Za-z0-9._/-]*$"
    )
    open_pr: bool = True
    max_cost_usd: float | None = Field(default=None, gt=0, le=1_000)

    @model_validator(mode="after")
    def has_content(self) -> "TaskRequest":
        if self.issue_number and self.ci_run_id:
            raise ValueError("choose either issue_number or ci_run_id")
        if (self.issue_number or self.ci_run_id) and not self.repository_id:
            raise ValueError("an issue or CI run needs repository_id")
        if not (self.description or self.issue_number or self.ci_run_id):
            raise ValueError("description is required")
        return self


class TaskSummary(Response):
    id: str
    title: str
    repository_id: str | None
    repository: str | None = None
    status: str
    stage: str | None
    provider: str
    model: str
    issue_number: int | None
    branch: str | None
    pr_url: str | None
    tests_passed: bool | None
    iterations: int
    input_tokens: int
    output_tokens: int
    cache_tokens: int
    cost_usd: float
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class AgentRunResponse(Response):
    agent: str
    iteration: int
    status: str
    detail: str | None
    started_at: datetime
    finished_at: datetime | None
    duration_ms: int | None


class ApprovalResponse(Response):
    id: str
    kind: str
    status: str
    payload: dict[str, Any]
    comment: str | None
    requested_at: datetime
    decided_at: datetime | None
    decided_by: str | None


class TaskDetail(TaskSummary):
    trace_id: str
    description: str
    base_branch: str | None
    commit_sha: str | None
    plan: dict[str, Any]
    report: dict[str, Any]
    summary: str | None
    error: str | None
    agents: list[AgentRunResponse]
    approvals: list[ApprovalResponse]


class EventResponse(Response):
    seq: int
    type: str
    agent: str | None
    payload: dict[str, Any]
    created_at: datetime


class DecisionRequest(Request):
    approved: bool
    comment: str = Field(default="", max_length=2_000)


class FindingResponse(Response):
    finding_id: str
    iteration: int
    source: str
    rule: str
    severity: str
    category: str
    file: str
    line: int | None
    description: str
    evidence: str
    suggested_fix: str
    verification: str
    introduced: bool
    blocking: bool
    resolved: bool


class OrgFindingResponse(FindingResponse):
    task_id: str
    task_title: str


class TestReportResponse(Response):
    __test__ = False

    phase: str
    iteration: int
    discovered: int
    executed: int
    passed: int
    failed: int
    skipped: int
    coverage_percent: float | None
    duration_seconds: float
    success: bool
    failures: list[Any]
    created_at: datetime


class ModelCallResponse(Response):
    agent: str
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    cache_tokens: int
    cost_usd: float
    latency_ms: int
    retries: int
    error: str | None
    created_at: datetime


class CredentialRequest(Request):
    value: str = Field(min_length=8, max_length=500)

    @field_validator("value")
    @classmethod
    def printable(cls, value: str) -> str:
        if not value.isascii() or not value.isprintable() or " " in value:
            raise ValueError("a key contains only printable characters without spaces")
        return value
