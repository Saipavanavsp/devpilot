"""Publishing verified work as a pull request, after approval."""

import re
from typing import Any

from devpilot.changes import ChangeSet, read_text
from devpilot.github_client import GitHubClient, GitHubError, GitRepo
from devpilot.secretscan import redact, scan

MENTION = re.compile(r"(?<![\w`/])@(?=[A-Za-z0-9])")
CLOSING = re.compile(
    r"\b(close[sd]?|fix(?:e[sd])?|resolve[sd]?)(:?\s+)(?=#|\S+/\S+#)", re.IGNORECASE
)


def neutral(text: str) -> str:
    """Model-written text must not notify people or close other issues."""
    return CLOSING.sub(r"\1\2issue ", MENTION.sub("@​", redact(text)))


def build_body(state: dict[str, Any], changes: ChangeSet, issue: int | None, task_id: str) -> str:
    verification = state["verification"]
    report = verification["report"]
    review = state["review"]
    plan = "\n".join(
        f"{number}. {step['title']}" for number, step in enumerate(state["plan"]["steps"], start=1)
    )
    coverage = report["coverage_percent"]
    tests = [
        f"- Full suite in the DevPilot sandbox: **{report['passed']} passed**, "
        f"{report['failed']} failed, {report['skipped']} skipped"
        + (f", {coverage:.0f}% coverage" if coverage is not None else "")
    ]
    if state.get("generated_tests"):
        files = ", ".join(f"`{path}`" for path in state["generated_tests"])
        tests.append(f"- Tests written by the testing agent: {files}")
    if state.get("iteration"):
        tests.append(f"- Repair rounds before everything passed: {state['iteration']}")
    open_findings = [f for f in review["findings"] if f["introduced"]]
    findings = "\n".join(
        f"- **{f['severity']}** `{f['file']}"
        + (f":{f['line']}" if f["line"] else "")
        + f"` {f['description'][:300]} _({f['source']}, {f['verification'].replace('_', ' ')})_"
        for f in open_findings[:20]
    )
    sections = [
        f"## Summary\n\n{neutral(state['coder']['summary'])}",
        f"## Plan\n\n{neutral(plan)}",
        f"## Changes\n\n```\n{changes.stat()}\n```",
        "## Tests\n\n" + "\n".join(tests),
        "## Review\n\n" + (neutral(findings) or "No open findings in the changed lines."),
    ]
    if verification["attention"]:
        notes = "\n".join(f"- {note}" for note in verification["attention"])
        sections.append(f"## Please check\n\n{neutral(notes)}")
    if issue:
        sections.append(f"Closes #{issue}")
    sections.append(f"---\nOpened by DevPilot after approval (task `{task_id}`).")
    return "\n\n".join(sections)


class GitHubPublisher:
    """Commits the workspace to its own branch, pushes it and opens a pull request.

    It can't push to the base branch and has no way to merge.
    """

    def __init__(
        self,
        github: GitHubClient,
        repo: GitRepo,
        repo_name: str,
        *,
        branch: str,
        base: str,
        title: str,
        task_id: str,
        issue: int | None = None,
    ) -> None:
        if branch == base or not branch.startswith("devpilot/"):
            raise GitHubError(f"Refusing to publish to {branch!r}.")
        self.github = github
        self.repo = repo
        self.repo_name = repo_name
        self.branch = branch
        self.base = base
        self.title = neutral(title)
        self.task_id = task_id
        self.issue = issue

    def describe(self) -> dict[str, Any]:
        return {
            "type": "pull_request",
            "repository": self.repo_name,
            "branch": self.branch,
            "base": self.base,
            "title": self.title,
        }

    def _refuse_credentials(self, changes: ChangeSet) -> None:
        """The reviewer blocks credentials too; this is the last chance before they are public."""
        for change in changes.files:
            text = read_text(self.repo.path / change.path) or ""
            for match in scan(text):
                if match.kind != "Hardcoded credential" and match.line in change.changed_lines:
                    raise GitHubError(
                        f"{change.path}:{match.line} contains a credential ({match.kind}), "
                        "so nothing was published."
                    )

    def publish(self, report: dict[str, Any], changes: ChangeSet) -> dict[str, Any]:
        self._refuse_credentials(changes)
        # Every step can be repeated safely, in case a worker died half-way through.
        if self.repo.has_changes():
            name, email = self.github.commit_identity()
            summary = neutral(report["coder"]["summary"])
            self.repo.commit_all(f"{self.title}\n\n{summary}", name, email)
        commit = self.repo.head_sha()
        self.repo.push(self.branch)
        url = self.github.find_pull_request(self.repo_name, self.branch)
        url = url or self.github.create_pull_request(
            self.repo_name,
            head=self.branch,
            base=self.base,
            title=self.title,
            body=build_body(report, changes, self.issue, self.task_id),
        )
        return {"pr_url": url, "commit": commit, "branch": self.branch, "base": self.base}
