"""Preparing the files a task works on."""

import os
import shutil
import stat
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from devpilot.changes import workspace_files
from devpilot.ci import CI_BRANCH_PREFIX, analyse_run, failure_to_task, fix_refusal
from devpilot.config import Settings
from devpilot.db.models import Repository, Task
from devpilot.github_client import GitHubClient, GitHubError, GitRepo
from devpilot.orchestration.context import Publisher
from devpilot.pipeline import LOCAL_ARTIFACTS, _slug, issue_to_task, pr_title
from devpilot.runtime.publishing import GitHubPublisher

GitHubFactory = Callable[[str | None], GitHubClient]


@dataclass
class PreparedWorkspace:
    path: Path
    task_text: str
    title: str
    untrusted: bool = False
    commit: str | None = None
    branch: str | None = None
    base_branch: str | None = None
    publisher: Publisher | None = None


def local_repository_path(settings: Settings, name: str) -> Path:
    """A local repository offered by the server, which must be inside DEVPILOT_LOCAL_REPOS_DIR."""
    if settings.local_repos_dir is None:
        raise GitHubError("Local repositories are disabled (DEVPILOT_LOCAL_REPOS_DIR is not set).")
    root = settings.local_repos_dir.resolve()
    path = (root / name).resolve()
    if path == root or not path.is_relative_to(root) or not path.is_dir():
        raise GitHubError(f"There is no local repository named {name!r}.")
    return path


def copy_repository(source: Path, target: Path) -> None:
    """Copy regular files only: no .git, links, caches or credential files."""
    target.mkdir(parents=True, exist_ok=True)
    for relative, file in workspace_files(source).items():
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(file, destination)


def remove_tree(path: Path) -> None:
    """Delete a folder, including git's read-only objects, which Windows refuses to delete."""

    def make_writable(function: Callable[[str], object], name: str, _error: BaseException) -> None:
        with suppress(OSError):
            os.chmod(name, stat.S_IWRITE)
            function(name)

    if path.exists():
        shutil.rmtree(path, onexc=make_writable)


class WorkspaceManager:
    def __init__(self, settings: Settings, github_factory: GitHubFactory = GitHubClient) -> None:
        self.settings = settings
        self.github_factory = github_factory

    @contextmanager
    def checkout_for_index(
        self, repository: Repository
    ) -> Iterator[tuple[Path, str | None, str | None]]:
        """The current files of a repository, with the commit and branch if it has them."""
        if repository.kind == "local":
            yield local_repository_path(self.settings, repository.full_name), None, None
            return
        if repository.kind != "github":
            yield Path(repository.full_name), None, None
            return
        root = self.settings.workspace_dir.resolve()
        root.mkdir(parents=True, exist_ok=True)
        path = Path(tempfile.mkdtemp(prefix="index-", dir=root))
        try:
            github = self.github_factory(self.settings.github_token)
            repo = github.clone(repository.full_name, path / "repo")
            yield repo.path, repo.head_sha(), repo.current_branch()
        finally:
            remove_tree(path)

    def prepare(self, task: Task, repository: Repository) -> PreparedWorkspace:
        """Create the workspace, or find it again when a task is resumed."""
        if repository.kind == "github":
            return self._github(task, repository)
        if task.options.get("in_place"):
            path = Path(repository.full_name)  # the command line works in the user's own folder
            path.mkdir(parents=True, exist_ok=True)
            return PreparedWorkspace(path, task.description, task.title)
        path = self.settings.workspace_dir.resolve() / task.id
        if not path.exists():
            if repository.kind == "local":
                copy_repository(local_repository_path(self.settings, repository.full_name), path)
            else:
                path.mkdir(parents=True)
        return PreparedWorkspace(path, task.description, task.title)

    def _github(self, task: Task, repository: Repository) -> PreparedWorkspace:
        name = repository.full_name
        github = self.github_factory(self.settings.github_token)
        path = self.settings.workspace_dir.resolve() / task.id
        resuming = task.branch is not None and (path / ".git").exists()
        repo = GitRepo(path, self.settings.github_token)
        text, title, untrusted = task.description, task.title, False
        if resuming:
            text, title = str(task.options["text"]), task.title
            untrusted = bool(task.options.get("untrusted"))
            branch, base = str(task.branch), str(task.base_branch)
        else:
            ref: str | None = task.options.get("base_branch")
            prefix = _slug(task.title)
            if task.options.get("ci_run_id"):
                failure = analyse_run(github, name, int(task.options["ci_run_id"]))
                if refusal := fix_refusal(failure.run):
                    raise GitHubError(refusal)
                text, untrusted = failure_to_task(failure), True
                title = f"Fix CI: {failure.jobs[0].job} / {failure.jobs[0].step}"[:200]
                ref = failure.run.head_branch
                prefix = f"ci-{failure.run.id}"
            elif task.issue_number is not None:
                issue = github.get_issue(name, task.issue_number)
                text, untrusted = issue_to_task(issue), True
                title, prefix = pr_title(text, issue), f"issue-{issue.number}"
            remove_tree(path)
            repo = github.clone(name, path)
            repo.exclude(LOCAL_ARTIFACTS)
            if ref:
                repo.checkout(ref)
            base = repo.current_branch()
            branch = f"devpilot/{prefix}-{task.id[-6:]}"
            if task.options.get("ci_run_id") and not branch.startswith(CI_BRANCH_PREFIX):
                raise GitHubError("Unexpected branch name for a CI fix.")
            repo.create_branch(branch)
        publisher = None
        if task.options.get("open_pr", True) and self.settings.github_token:
            publisher = GitHubPublisher(
                github, repo, name, branch=branch, base=base, title=title, task_id=task.id,
                issue=task.issue_number,
            )  # fmt: skip
        return PreparedWorkspace(
            path, text, title, untrusted, repo.head_sha(), branch, base, publisher
        )
