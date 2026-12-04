"""The versioned API: accounts, roles, tenant isolation, tasks, approvals and settings."""

import json
import threading
import time
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from devpilot.config import Settings
from devpilot.db.models import Credential, Organisation, Repository, Session, Task, utcnow
from devpilot.github_client import GitHubClient, GitHubError, IssueInfo
from devpilot.runtime.tasks import TaskService
from devpilot.web.api.deps import Services
from devpilot.web.app import create_app
from tests.scripted import ScriptedProvider, WorkspaceSandbox
from tests.test_workflow import BUGGY, TESTER, TESTS, check, edit, finish

PASSWORD = "correct horse battery"
SECRET_KEY = "k" * 48


class Api:
    """A test server with one running worker thread per call to `work`."""

    def __init__(self, tmp_path, database, **settings) -> None:
        local = tmp_path / "local"
        (local / "calc" / "tests").mkdir(parents=True)
        (local / "calc" / "calc.py").write_text(BUGGY)
        (local / "calc" / "tests" / "test_calc.py").write_text(TESTS)
        (local / "calc" / ".env").write_text("SECRET=1\n")
        self.settings = Settings(
            **{
                "anthropic_api_key": "server-key", "github_token": "server-token",
                "runs_dir": tmp_path / "runs", "workspace_dir": tmp_path / "ws",
                "database_url": database.engine.url.render_as_string(hide_password=False),
                "secret_key": SECRET_KEY, "local_repos_dir": local, "web_runs_per_hour": 100,
                **settings,
            }
        )  # fmt: skip
        self.github = MagicMock(spec=GitHubClient)
        self.github.default_branch.return_value = "main"
        self.github_tokens: list[str | None] = []
        self.provider = ScriptedProvider(
            coder=[[[edit("a - b", "a + b")], finish()]], tester=[TESTER]
        )

        def github_factory(token):
            self.github_tokens.append(token)
            return self.github

        self.services = Services(
            self.settings,
            github_factory=github_factory,
            engine_options={
                "provider": self.provider,
                "sandbox_opener": lambda path, _settings: WorkspaceSandbox(path, check),
            },
        )
        app = create_app(self.settings, services=lambda: self.services)
        self.client = TestClient(app, base_url="http://localhost")

    def register(self, email="owner@example.com", **extra):
        body = {"email": email, "name": email.split("@")[0], "password": PASSWORD, **extra}
        return self.client.post("/api/v1/auth/register", json=body)

    def login(self, email="owner@example.com") -> "User":
        response = self.client.post(
            "/api/v1/auth/login", json={"email": email, "password": PASSWORD}
        )
        assert response.status_code == 200, response.text
        return User(self.client, response.json()["token"])

    def owner(self) -> "User":
        assert self.register().status_code == 201
        return self.login()

    def work(self) -> None:
        """Run everything in the queue, like the worker does."""
        tasks = TaskService(self.services.database, self.settings)
        for task_id in tasks.next_queued():
            if self.services.engine.claim(task_id, "test"):
                self.services.engine.run(task_id)


class User:
    def __init__(self, client: TestClient, token: str) -> None:
        self.client = client
        self.headers = {"Authorization": f"Bearer {token}"}
        me = self.get("/auth/me").json()
        self.id = me["user"]["id"]
        self.org = f"/orgs/{me['organisations'][0]['id']}" if me["organisations"] else ""

    def request(self, method, path, **kwargs):
        return self.client.request(method, f"/api/v1{path}", headers=self.headers, **kwargs)

    def get(self, path, **params):
        return self.request("GET", path, params=params)

    def post(self, path, **body):
        return self.request("POST", path, json=body)

    def put(self, path, **body):
        return self.request("PUT", path, json=body)

    def delete(self, path):
        return self.request("DELETE", path)


@pytest.fixture
def make_api(tmp_path, database):
    created = []

    def make(**settings) -> Api:
        api = Api(tmp_path, database, **settings)
        created.append(api)
        return api

    yield make
    for api in created:
        api.services.close()


@pytest.fixture
def api(make_api) -> Api:
    return make_api()


def code(response) -> str:
    return response.json()["error"]["code"]


# Accounts


def test_a_session_ends_at_the_exact_moment_it_expires(api, monkeypatch):
    user = api.owner()
    now = utcnow()
    with api.services.database.session() as session:
        session.execute(update(Session).values(expires_at=now))
    monkeypatch.setattr("devpilot.web.accounts.utcnow", lambda: now)

    assert user.get("/auth/me").status_code == 401


def test_first_account_owns_the_default_organisation_then_registration_closes(api):
    setup = api.client.get("/api/v1/auth/setup").json()
    assert setup == {
        "needs_setup": True, "setup_token_required": False, "registration_open": False,
    }  # fmt: skip
    owner = api.owner()

    me = owner.get("/auth/me").json()
    assert [org["role"] for org in me["organisations"]] == ["owner"]
    assert code(api.register("second@example.com")) == "registration_closed"


def test_setup_needs_the_server_token_when_one_is_set(make_api):
    api = make_api(web_token="a-long-secret-token")

    assert code(api.register()) == "setup_token_required"
    assert api.register(setup_token="a-long-secret-token").status_code == 201


def test_open_registration_creates_separate_organisations(make_api):
    api = make_api(allow_registration=True)
    owner = api.owner()
    assert api.register("second@example.com").status_code == 201

    assert api.login("second@example.com").org != owner.org
    assert api.register("second@example.com").status_code == 409


def test_passwords_and_tokens_are_not_stored(api):
    owner = api.owner()
    token = owner.headers["Authorization"].split()[1]

    with api.services.database.session() as session:
        [row] = session.scalars(select(Session))
        assert token not in row.token_hash


def test_login_failures_look_the_same_and_are_limited(api, monkeypatch):
    # A fixed clock, so the attempts can't fall into two different windows.
    monkeypatch.setattr("devpilot.web.ratelimit.time.time", lambda: 1_000_000.0)
    api.owner()
    attempts = [("owner@example.com", "wrong"), ("nobody@example.com", "wrong")]
    bodies = [
        api.client.post("/api/v1/auth/login", json={"email": email, "password": password})
        for email, password in attempts
    ]
    assert [response.status_code for response in bodies] == [401, 401]
    assert bodies[0].json() == bodies[1].json()

    for _ in range(10):
        last = api.client.post(
            "/api/v1/auth/login", json={"email": "owner@example.com", "password": "wrong"}
        )
    assert last.status_code == 429
    assert int(last.headers["Retry-After"]) > 0


def test_sessions_end_on_logout_expiry_and_password_change(api):
    owner, other = api.owner(), api.login()
    assert owner.post("/auth/logout").status_code == 204
    assert owner.get("/auth/me").status_code == 401

    assert other.post(
        "/auth/password", current_password="nope", new_password="another long password"
    ).status_code == 403  # fmt: skip
    assert other.post(
        "/auth/password", current_password=PASSWORD, new_password="another long password"
    ).status_code == 204  # fmt: skip
    assert other.get("/auth/me").status_code == 401

    response = api.client.post(
        "/api/v1/auth/login",
        json={"email": "owner@example.com", "password": "another long password"},
    )
    user = User(api.client, response.json()["token"])
    with api.services.database.session() as session:
        session.execute(update(Session).values(expires_at=utcnow()))
    assert user.get("/auth/me").status_code == 401


def test_validation_errors_do_not_echo_passwords(api):
    response = api.register(password="tooshort1")

    assert response.status_code == 422
    assert code(response) == "validation_error"
    assert "tooshort1" not in response.text


# Roles and isolation


def add_member(owner: User, api: Api, email: str, role: str) -> User:
    body = {"email": email, "role": role, "password": PASSWORD}
    assert owner.request("POST", f"{owner.org}/members", json=body).status_code == 201
    return api.login(email)


def test_roles_limit_what_members_can_do(api):
    owner = api.owner()
    viewer = add_member(owner, api, "viewer@example.com", "viewer")
    developer = add_member(owner, api, "dev@example.com", "developer")
    admin = add_member(owner, api, "admin@example.com", "admin")

    assert viewer.get(f"{owner.org}/tasks").status_code == 200
    assert viewer.post(f"{owner.org}/tasks", description="x").status_code == 403
    task = developer.post(f"{owner.org}/tasks", description="x")
    assert task.status_code == 201
    decision = f"{owner.org}/tasks/{task.json()['id']}/decision"
    assert developer.post(decision, approved=True).status_code == 403
    assert developer.put(f"{owner.org}/settings", provider="ollama").status_code == 403
    assert admin.put(f"{owner.org}/settings", provider="ollama").status_code == 200
    assert code(admin.post(decision, approved=True)) == "conflict"  # allowed, but not waiting
    # Nobody can raise themselves or others above their own role.
    assert admin.put(f"{owner.org}/members/{admin.id}", role="owner").status_code == 403
    assert admin.delete(f"{owner.org}/members/{owner.id}").status_code == 403
    assert code(owner.put(f"{owner.org}/members/{owner.id}", role="viewer")) == "last_owner"
    assert owner.delete(f"{owner.org}/members/{viewer.id}").status_code == 204
    assert viewer.get(f"{owner.org}/tasks").status_code == 404
    actions = {row["action"] for row in owner.get(f"{owner.org}/audit").json()["items"]}
    assert {"member.added", "task.submitted", "settings.changed"} <= actions


def test_organisations_cannot_see_each_other(make_api):
    api = make_api(allow_registration=True)
    owner = api.owner()
    repository = owner.post(f"{owner.org}/repositories", kind="local", full_name="calc").json()
    task = owner.post(f"{owner.org}/tasks", description="private").json()
    api.register("outsider@example.com")
    outsider = api.login("outsider@example.com")

    assert outsider.get(f"{owner.org}/tasks/{task['id']}").status_code == 404
    task_path, repository_path = f"/tasks/{task['id']}", f"/repositories/{repository['id']}"
    paths = [task_path, repository_path, f"{repository_path}/memories"]
    paths += [f"{task_path}/{part}" for part in ("events", "diff", "review", "tests")]
    for path in paths:
        assert outsider.get(outsider.org + path).status_code == 404, path
    assert outsider.post(
        f"{outsider.org}/repositories/{repository['id']}/search", query="add"
    ).status_code == 404  # fmt: skip
    assert outsider.post(
        f"{outsider.org}/tasks", description="x", repository_id=repository["id"]
    ).status_code == 404  # fmt: skip
    assert outsider.get(f"{outsider.org}/tasks").json()["total"] == 0
    assert outsider.get(f"{outsider.org}/stats").json()["total"] == 0


def test_other_organisations_get_neither_server_keys_nor_local_files(make_api):
    api = make_api(allow_registration=True)
    owner = api.owner()
    api.register("outsider@example.com")
    outsider = api.login("outsider@example.com")

    assert outsider.get(f"{outsider.org}/settings").json()["credentials"] == {
        "anthropic": None, "gemini": None, "github": None,
    }  # fmt: skip
    assert owner.get(f"{owner.org}/settings").json()["credentials"]["github"] == "server"
    outsider.post(f"{outsider.org}/repositories", full_name="o/r")
    assert api.github_tokens[-1] is None
    response = outsider.post(f"{outsider.org}/repositories", kind="local", full_name="calc")
    assert response.status_code == 403


# Repositories


def test_repository_validation(make_api):
    api = make_api(web_allowed_repos=("octo/demo",))
    owner = api.owner()
    path = f"{owner.org}/repositories"

    assert owner.post(path, full_name="octo/demo").status_code == 201
    assert code(owner.post(path, full_name="octo/other")) == "repository_not_allowed"
    assert owner.post(path, full_name="not a repo").status_code == 502
    for name in ("../local", "..", ".", "/etc", "missing"):
        assert owner.post(path, kind="local", full_name=name).status_code == 502, name
    api.github.default_branch.side_effect = GitHubError("token ghp_" + "a" * 36 + " was rejected")
    response = owner.post(path, full_name="octo/demo")
    assert code(response) == "github_error" and "ghp_" not in response.text


def test_index_search_and_delete(api):
    owner = api.owner()
    repository = owner.post(f"{owner.org}/repositories", kind="local", full_name="calc").json()
    base = f"{owner.org}/repositories/{repository['id']}"

    assert owner.post(f"{base}/index").json()["index_status"] == "queued"
    assert owner.post(f"{base}/index").status_code == 202  # no second job
    assert code(owner.delete(base)) == "repository_busy"
    api.work()

    indexed = owner.get(base).json()
    assert indexed["index_status"] == "ready" and indexed["file_count"] == 2
    [hit, *_] = owner.post(f"{base}/search", query="add two numbers").json()
    assert hit["citation"] == "calc.py:1-2"
    assert owner.get(f"{owner.org}/tasks").json()["total"] == 0  # index jobs aren't listed
    assert owner.delete(base).status_code == 204
    assert owner.get(base).status_code == 404


# Tasks


def test_task_from_submission_to_report(api):
    owner = api.owner()
    repository = owner.post(f"{owner.org}/repositories", kind="local", full_name="calc").json()
    task = owner.post(
        f"{owner.org}/tasks", description="Fix add", repository_id=repository["id"]
    ).json()
    assert (task["status"], task["repository"]) == ("queued", "calc")
    api.work()
    base = f"{owner.org}/tasks/{task['id']}"

    detail = owner.get(base).json()
    assert detail["status"] == "finished" and detail["tests_passed"] is True
    assert detail["plan"]["steps"][0]["title"] == "Fix add"
    assert {run["agent"] for run in detail["agents"]} >= {"supervisor", "coder", "tester"}
    assert "+    return a + b" in owner.get(f"{base}/diff").text
    assert {report["phase"] for report in owner.get(f"{base}/tests").json()} >= {
        "baseline",
        "final",
    }
    assert owner.get(f"{base}/review").json() == []
    assert len(owner.get(f"{base}/model-calls").json()) >= 6
    # The original was copied, not edited.
    assert (api.settings.local_repos_dir / "calc" / "calc.py").read_text() == BUGGY

    stats = owner.get(f"{owner.org}/stats").json()
    assert (stats["total"], stats["finished"], stats["success_rate"]) == (1, 1, 1.0)
    assert stats["input_tokens"] == detail["input_tokens"]
    assert sum(day["finished"] for day in stats["daily"]) == 1
    memories = owner.get(f"{owner.org}/repositories/{repository['id']}/memories").json()
    assert "solved_issue" in {memory["kind"] for memory in memories["items"]}


def test_events_can_be_paged_and_streamed(api):
    owner = api.owner()
    repository = owner.post(f"{owner.org}/repositories", kind="local", full_name="calc").json()
    task = owner.post(
        f"{owner.org}/tasks", description="Fix add", repository_id=repository["id"]
    ).json()
    base = f"{owner.org}/tasks/{task['id']}/events"
    threading.Thread(target=lambda: (time.sleep(0.3), api.work())).start()

    with api.client.stream("GET", f"/api/v1{base}/stream", headers=owner.headers) as stream:
        assert stream.headers["content-type"].startswith("text/event-stream")
        body = "".join(stream.iter_text())

    blocks = [block for block in body.split("\n\n") if block and not block.startswith(":")]
    assert blocks[-1].startswith("event: end")
    streamed = [
        json.loads(block.split("data: ", 1)[1]) for block in blocks if "event: trace" in block
    ]
    events = owner.get(base).json()
    assert [event["seq"] for event in streamed] == [event["seq"] for event in events]
    assert owner.get(base, after=events[-2]["seq"]).json() == events[-1:]
    assert api.client.get(f"/api/v1{base}/stream").status_code == 401


def test_approval_through_the_api(api, tmp_path):
    from devpilot.github_client import GitRepo
    from tests.test_github_client import git

    seed = tmp_path / "seed"
    (seed / "tests").mkdir(parents=True)
    (seed / "calc.py").write_text(BUGGY)
    (seed / "tests" / "test_calc.py").write_text(TESTS)
    git("init", "-q", "-b", "main", cwd=seed)
    git("add", ".", cwd=seed)
    git("-c", "user.name=t", "-c", "user.email=t@e.com", "commit", "-qm", "init", cwd=seed)
    git("clone", "-q", "--bare", str(seed), str(tmp_path / "remote.git"), cwd=tmp_path)
    api.github.clone.side_effect = lambda name, dest: GitRepo.clone(
        str(tmp_path / "remote.git"), dest
    )
    api.github.get_issue.return_value = IssueInfo(5, "add() subtracts", "It should add.", "u")
    api.github.commit_identity.return_value = ("DevPilot", "bot@example.com")
    api.github.find_pull_request.return_value = None
    api.github.create_pull_request.return_value = "https://github.com/o/r/pull/9"
    owner = api.owner()
    repository = owner.post(f"{owner.org}/repositories", full_name="o/r").json()
    task = owner.post(f"{owner.org}/tasks", repository_id=repository["id"], issue_number=5).json()
    api.work()

    [waiting] = owner.get(f"{owner.org}/pull-requests").json()["items"]
    assert waiting["status"] == "awaiting_approval"
    assert waiting["approvals"][0]["status"] == "pending"
    decision = f"{owner.org}/tasks/{task['id']}/decision"
    assert owner.post(decision, approved=True, comment="Looks right").json()["status"] == "approved"
    assert owner.post(decision, approved=True).status_code == 409
    api.work()

    done = owner.get(f"{owner.org}/tasks/{task['id']}").json()
    assert done["pr_url"] == "https://github.com/o/r/pull/9"
    assert done["approvals"][0]["decided_by"] == owner.id


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"description": "x", "issue_number": 3},
        {"issue_number": 1, "ci_run_id": 2, "repository_id": "r"},
        {"description": "x", "base_branch": "--upload-pack=evil"},
        {"description": "x", "unknown": 1},
    ],
)
def test_invalid_tasks_are_rejected(api, body):
    owner = api.owner()

    assert owner.request("POST", f"{owner.org}/tasks", json=body).status_code == 422


def test_cancel_filter_and_paginate(api):
    owner = api.owner()
    ids = [
        owner.post(f"{owner.org}/tasks", description=f"task {n} 100%").json()["id"]
        for n in range(3)
    ]
    assert owner.post(f"{owner.org}/tasks/{ids[0]}/cancel").json()["status"] == "cancelled"
    assert owner.post(f"{owner.org}/tasks/{ids[0]}/cancel").status_code == 409

    page = owner.get(f"{owner.org}/tasks", limit=2, offset=1).json()
    assert (page["total"], [item["id"] for item in page["items"]]) == (3, [ids[1], ids[0]])
    assert owner.get(f"{owner.org}/tasks", status="cancelled").json()["total"] == 1
    assert owner.get(f"{owner.org}/tasks", status="active").json()["total"] == 2
    assert owner.get(f"{owner.org}/tasks", query="TASK 1").json()["total"] == 1
    assert owner.get(f"{owner.org}/tasks", query="_").json()["total"] == 0
    assert owner.get(f"{owner.org}/tasks", limit=1000).status_code == 422


def test_task_submissions_are_limited(make_api):
    api = make_api(web_runs_per_hour=1)
    owner = api.owner()

    assert owner.post(f"{owner.org}/tasks", description="a").status_code == 201
    assert owner.post(f"{owner.org}/tasks", description="b").status_code == 429


# Settings and credentials


def test_credentials_are_encrypted_and_never_returned(api):
    owner = api.owner()
    key = "sk-ant-" + "z" * 30

    assert owner.put(f"{owner.org}/credentials/anthropic", value=key).status_code == 204
    settings = owner.get(f"{owner.org}/settings")

    assert settings.json()["credentials"]["anthropic"] == "organisation"
    assert key not in settings.text and "server-key" not in settings.text
    with api.services.database.session() as session:
        [row] = session.scalars(select(Credential))
        assert key not in row.ciphertext
        org_id = row.org_id
        # Copying the ciphertext to another organisation must not hand over the key.
        thief = Organisation(name="thief")
        session.add(thief)
        session.flush()
        session.add(Credential(org_id=thief.id, name="anthropic", ciphertext=row.ciphertext))
        thief_id = thief.id
    assert api.services.vault.settings_for(org_id).anthropic_api_key == key
    assert api.services.vault.settings_for(thief_id).anthropic_api_key is None
    assert key not in owner.get(f"{owner.org}/audit").text
    assert owner.delete(f"{owner.org}/credentials/anthropic").status_code == 204
    assert owner.delete(f"{owner.org}/credentials/anthropic").status_code == 404
    assert owner.put(f"{owner.org}/credentials/unknown", value=key).status_code == 404


def test_storing_keys_needs_a_secret_key(make_api):
    owner = make_api(secret_key=None).owner()

    response = owner.put(f"{owner.org}/credentials/github", value="ghp_example_value")

    assert (response.status_code, code(response)) == (409, "not_configured")


def test_settings_can_only_lower_limits(api):
    owner = api.owner()

    result = owner.put(f"{owner.org}/settings", provider="ollama", max_cost_usd=500, max_steps=5)

    assert result.json()["effective"]["model"] == "qwen3:8b"
    assert result.json()["effective"]["max_cost_usd"] == api.settings.max_cost_usd
    assert result.json()["effective"]["max_steps"] == 5
    assert owner.put(f"{owner.org}/settings", provider="evil").status_code == 422
    assert owner.put(f"{owner.org}/settings", sandbox_network=True).status_code == 422


# CI


def test_ci_endpoints(api):
    from devpilot.github_client import FailedJobInfo
    from tests.test_ci import PYTEST_LOG, run_info

    api.github.workflow_runs.return_value = [run_info()]
    api.github.workflow_run.return_value = run_info()
    api.github.failed_jobs.return_value = [FailedJobInfo("test", "Run pytest", PYTEST_LOG)]
    owner = api.owner()
    repository = owner.post(f"{owner.org}/repositories", full_name="o/r").json()
    base = f"{owner.org}/repositories/{repository['id']}/ci-runs"

    assert owner.get(base).json()[0]["conclusion"] == "failure"
    analysis = owner.get(f"{base}/77/analysis").json()
    assert analysis["jobs"][0]["category"] == "test"
    assert analysis["fix_refusal"] is None
    local = owner.post(f"{owner.org}/repositories", kind="local", full_name="calc").json()
    assert owner.get(f"{owner.org}/repositories/{local['id']}/ci-runs").status_code == 409


# Server


def test_health_headers_and_errors(api):
    assert api.client.get("/api/v1/health").json() == {"status": "ok"}
    ready = api.client.get("/api/v1/ready")
    assert ready.status_code == 200
    assert "frame-ancestors 'none'" in ready.headers["content-security-policy"]
    assert ready.headers["cache-control"] == "no-store"
    assert api.client.get("/api/v1/orgs/x/tasks").json()["error"]["code"] == "unauthenticated"
    large = api.client.post("/api/v1/auth/login", content=b"x" * 1_100_000)
    assert large.status_code == 413
    chunked = api.client.post("/api/v1/auth/login", content=iter([b"{}"]))
    assert chunked.status_code == 411


def test_legacy_api_can_be_switched_off(make_api):
    api = make_api(legacy_api=False)

    assert api.client.get("/api/config").status_code == 404
    assert api.client.post("/api/runs", json={"task": "x"}).status_code in {404, 405}


def test_every_v1_route_except_login_needs_a_session(api):
    public = {"/health", "/ready", "/auth/setup", "/auth/register", "/auth/login"}
    paths = api.client.get("/api/v1/openapi.json").json()["paths"]
    checked = 0
    for path, methods in paths.items():
        if not path.startswith("/api/v1") or path.removeprefix("/api/v1") in public:
            continue
        for method in methods:
            url = path.replace("{run_id}", "1").replace("{", "").replace("}", "")
            response = api.client.request(method, url, json={})
            assert response.status_code == 401, f"{method} {path}: {response.status_code}"
            checked += 1
    assert checked > 30


def test_deleted_repository_keeps_task_history(api):
    owner = api.owner()
    repository = owner.post(f"{owner.org}/repositories", kind="local", full_name="calc").json()
    task = owner.post(
        f"{owner.org}/tasks", description="Fix add", repository_id=repository["id"]
    ).json()
    api.work()

    assert owner.delete(f"{owner.org}/repositories/{repository['id']}").status_code == 204
    assert owner.get(f"{owner.org}/tasks/{task['id']}").json()["repository"] is None
    with api.services.database.session() as session:
        assert session.get(Repository, repository["id"]) is None
        assert session.get_one(Task, task["id"]).status == "finished"
