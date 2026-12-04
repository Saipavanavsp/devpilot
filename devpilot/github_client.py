import base64
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from github import Auth, Github
from github.GithubException import GithubException

REPO_NAME_PATTERN = re.compile(r"^[A-Za-z0-9-]+/(?!\.{1,2}$)[A-Za-z0-9._-]+$")
GIT_TIMEOUT_SECONDS = 600
# The agent edits the working tree, so git on the host must never run code configured in the
# repository: no hooks, no fsmonitor command.
SAFE_GIT_CONFIG = ["-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false"]


MAX_LOG_BYTES = 3_000_000


class GitHubError(Exception):
    pass


@dataclass(frozen=True)
class IssueInfo:
    number: int
    title: str
    body: str
    url: str


def validate_repo_name(name: str) -> str:
    if not REPO_NAME_PATTERN.fullmatch(name):
        raise GitHubError(f"Expected a repository in the form owner/name, got {name!r}")
    return name


def _auth_env(token: str | None) -> dict[str, str]:
    """Pass the token to git as an HTTP header through environment config.

    This keeps it out of the process arguments and out of the clone's .git/config.
    """
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env.update(
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
            GIT_CONFIG_VALUE_0=f"AUTHORIZATION: basic {basic}",
        )
    return env


class GitRepo:
    """A local clone driven through the git command line."""

    def __init__(self, path: Path, token: str | None = None) -> None:
        self.path = path
        self._token = token

    @classmethod
    def clone(cls, url: str, dest: Path, token: str | None = None) -> "GitRepo":
        dest.parent.mkdir(parents=True, exist_ok=True)
        repo = cls(dest, token)
        repo._git("clone", "--quiet", url, str(dest), cwd=dest.parent)
        return repo

    def _git(self, *args: str, cwd: Path | None = None) -> str:
        try:
            completed = subprocess.run(
                ["git", *SAFE_GIT_CONFIG, *args],
                cwd=cwd or self.path,
                env=_auth_env(self._token),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=GIT_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as exc:
            raise GitHubError(f"git {args[0]} took longer than {GIT_TIMEOUT_SECONDS}s") from exc
        if completed.returncode != 0:
            raise GitHubError(f"git {args[0]} failed: {completed.stderr.strip()}")
        return completed.stdout

    def current_branch(self) -> str:
        return self._git("rev-parse", "--abbrev-ref", "HEAD").strip()

    def head_sha(self) -> str:
        return self._git("rev-parse", "HEAD").strip()

    def checkout(self, ref: str) -> None:
        """Check out an existing branch or commit. The ref can't be mistaken for an option."""
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._/-]*", ref):
            raise GitHubError(f"Invalid branch or commit name: {ref!r}")
        self._git("checkout", "--quiet", ref, "--")

    def branch_exists(self, name: str) -> bool:
        return bool(self._git("branch", "--list", name).strip())

    def create_branch(self, name: str) -> None:
        self._git("checkout", "--quiet", "-b", name)

    def exclude(self, patterns: list[str]) -> None:
        """Ignore local artifacts (test caches) without touching the project's .gitignore."""
        exclude_file = self.path / ".git" / "info" / "exclude"
        exclude_file.parent.mkdir(parents=True, exist_ok=True)
        with exclude_file.open("a", encoding="utf-8") as handle:
            handle.write("\n" + "\n".join(patterns) + "\n")

    def has_changes(self) -> bool:
        return bool(self._git("status", "--porcelain").strip())

    def commit_all(self, message: str, author_name: str, author_email: str) -> None:
        self._git("add", "--all")
        self._git(
            "-c", f"user.name={author_name}", "-c", f"user.email={author_email}",
            "commit", "--quiet", "-m", message,
        )  # fmt: skip

    def last_commit_stat(self) -> str:
        return self._git("show", "--stat", "--format=", "HEAD").strip()

    def push(self, branch: str) -> None:
        self._git("push", "--quiet", "--set-upstream", "origin", branch)


@dataclass(frozen=True)
class WorkflowRunInfo:
    id: int
    name: str
    status: str
    conclusion: str | None
    head_branch: str
    head_sha: str
    url: str
    from_fork: bool
    created_at: str


@dataclass(frozen=True)
class FailedJobInfo:
    name: str
    step: str
    log: str


def _run_info(run: Any, repo_name: str) -> WorkflowRunInfo:
    head_repo = run.head_repository.full_name if run.head_repository else ""
    return WorkflowRunInfo(
        id=run.id,
        name=run.name or "",
        status=run.status,
        conclusion=run.conclusion,
        head_branch=run.head_branch or "",
        head_sha=run.head_sha,
        url=run.html_url,
        from_fork=head_repo.lower() != repo_name.lower(),
        created_at=run.created_at.isoformat(),
    )


def _download(url: str) -> str:
    """Fetch a job log. The signed URL needs no credentials, so none are sent to its host."""
    if not url.startswith("https://"):
        raise GitHubError("GitHub returned an unexpected log address")
    collected = bytearray()
    with httpx.stream("GET", url, timeout=60, follow_redirects=False) as response:
        response.raise_for_status()
        for chunk in response.iter_bytes():
            collected += chunk
            if len(collected) > 2 * MAX_LOG_BYTES:
                del collected[:MAX_LOG_BYTES]  # failures are near the end
    return collected.decode("utf-8", errors="replace")


class GitHubClient:
    """Without a token it can read public repositories, but not publish anything."""

    def __init__(self, token: str | None, github: Github | None = None) -> None:
        self.token = token
        self._github = github or Github(auth=Auth.Token(token) if token else None)

    def default_branch(self, repo_name: str) -> str:
        try:
            return self._github.get_repo(validate_repo_name(repo_name)).default_branch
        except GithubException as exc:
            raise GitHubError(f"Could not read {repo_name}: {exc}") from exc

    def workflow_runs(
        self, repo_name: str, *, branch: str | None = None, limit: int = 20
    ) -> list[WorkflowRunInfo]:
        try:
            repo = self._github.get_repo(validate_repo_name(repo_name))
            filters: dict[str, Any] = {"branch": branch} if branch else {}
            runs: Any = repo.get_workflow_runs(**filters)
            return [_run_info(run, repo_name) for run in runs[:limit]]
        except GithubException as exc:
            raise GitHubError(f"Could not list workflow runs of {repo_name}: {exc}") from exc

    def workflow_run(self, repo_name: str, run_id: int) -> WorkflowRunInfo:
        try:
            run = self._github.get_repo(validate_repo_name(repo_name)).get_workflow_run(run_id)
            return _run_info(run, repo_name)
        except GithubException as exc:
            raise GitHubError(f"Could not load run {run_id} of {repo_name}: {exc}") from exc

    def failed_jobs(self, repo_name: str, run_id: int) -> list[FailedJobInfo]:
        """The failed jobs of a workflow run with the step that failed and the job's log."""
        try:
            run = self._github.get_repo(validate_repo_name(repo_name)).get_workflow_run(run_id)
            failed = []
            for job in run.jobs():
                if job.conclusion != "failure":
                    continue
                step = next((s.name for s in job.steps if s.conclusion == "failure"), "")
                failed.append(FailedJobInfo(job.name, step, _download(job.logs_url())))
            return failed
        except (GithubException, httpx.HTTPError) as exc:
            raise GitHubError(f"Could not read the logs of run {run_id}: {exc}") from exc

    def get_issue(self, repo_name: str, number: int) -> IssueInfo:
        try:
            issue = self._github.get_repo(validate_repo_name(repo_name)).get_issue(number)
        except GithubException as exc:
            raise GitHubError(f"Could not load issue #{number} from {repo_name}: {exc}") from exc
        return IssueInfo(
            number=issue.number, title=issue.title, body=issue.body or "", url=issue.html_url
        )

    def clone(self, repo_name: str, dest: Path) -> GitRepo:
        url = f"https://github.com/{validate_repo_name(repo_name)}.git"
        return GitRepo.clone(url, dest, self.token)

    def commit_identity(self) -> tuple[str, str]:
        """Commit as DevPilot, using the token owner's noreply address."""
        user = self._github.get_user()
        return "DevPilot", f"{user.id}+{user.login}@users.noreply.github.com"

    def create_pull_request(
        self, repo_name: str, *, head: str, base: str, title: str, body: str
    ) -> str:
        try:
            repo = self._github.get_repo(validate_repo_name(repo_name))
            pull = repo.create_pull(title=title, body=body, head=head, base=base)
        except GithubException as exc:
            raise GitHubError(f"Could not open a pull request on {repo_name}: {exc}") from exc
        return pull.html_url

    def find_pull_request(self, repo_name: str, head: str) -> str | None:
        """The open pull request of a branch, so a retried publication doesn't open a second one."""
        try:
            repo = self._github.get_repo(validate_repo_name(repo_name))
            owner = repo_name.split("/")[0]
            pulls: list[Any] = list(repo.get_pulls(state="open", head=f"{owner}:{head}")[:1])
        except GithubException as exc:
            raise GitHubError(f"Could not look for pull requests: {exc}") from exc
        return pulls[0].html_url if pulls else None
