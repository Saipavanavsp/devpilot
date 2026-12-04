"""Understanding a failed GitHub Actions run, and turning it into a task."""

import re
from dataclasses import asdict, dataclass
from typing import Any

from devpilot.github_client import FailedJobInfo, GitHubClient, GitHubError, WorkflowRunInfo
from devpilot.secretscan import redact

# Branches DevPilot creates for CI fixes. A failure there is not fixed again automatically.
CI_BRANCH_PREFIX = "devpilot/ci-"
TIMESTAMP = re.compile(r"^﻿?\d{4}-\d\d-\d\dT[\d:.]+Z ", re.MULTILINE)
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
GROUP = "##[group]Run "
ERROR_LINE = re.compile(
    r"^(?:##\[error\].+|E {3}.+|FAILED .+|ERROR .+|\w*(?:Error|Exception): .+|"
    r".+?:\d+(?::\d+)?: (?:[A-Z]+\d+|error\b).+|npm ERR! .+|>> Issue: .+|error(?:\[\w+\])?: .+)$",
    re.MULTILINE,
)
FILE_REFERENCE = re.compile(
    r"(?<![\w/.-])((?:[\w.-]+/)*[\w-]+\.(?:py|ts|tsx|js|toml|ya?ml|txt)):(\d+)"
)
MAX_EXCERPT = 6_000
MAX_ERRORS = 20

CATEGORIES: list[tuple[str, re.Pattern[str]]] = [
    (
        "dependency",
        re.compile(r"No matching distribution|ModuleNotFoundError|ERESOLVE|known vulnerab"),
    ),
    ("test", re.compile(r"^FAILED |\d+ failed|AssertionError|Tests? failed", re.MULTILINE)),
    (
        "lint",
        re.compile(
            r"\bruff\b|\beslint\b|would be reformatted|\bflake8\b|\bmypy\b|\bbandit\b",
            re.IGNORECASE,
        ),
    ),
    ("timeout", re.compile(r"exceeded the maximum execution time|timed out", re.IGNORECASE)),
    ("permission", re.compile(r"Resource not accessible|Permission denied|\b403\b")),
    ("build", re.compile(r"build failed|compilation|SyntaxError|error TS\d+", re.IGNORECASE)),
]


@dataclass(frozen=True)
class FailedJob:
    job: str
    step: str
    command: str
    category: str
    errors: list[str]
    files: list[str]
    excerpt: str


@dataclass(frozen=True)
class CIFailure:
    run: WorkflowRunInfo
    jobs: list[FailedJob]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def analyse_log(info: FailedJobInfo) -> FailedJob:
    """Cut the failing step out of a job log and collect its error lines."""
    text = redact(ANSI.sub("", TIMESTAMP.sub("", info.log.replace("\r\n", "\n"))))
    # The last error marker in a job usually belongs to clean-up, so the first one is used.
    error_at = text.find("##[error]")
    end = text.find("\n", error_at) if error_at >= 0 else len(text)
    end = end if end >= 0 else len(text)
    start = text.rfind(GROUP, 0, end)
    section = text[start if start >= 0 else 0 : end]
    command = section[len(GROUP) :].split("\n", 1)[0].strip() if start >= 0 else ""
    errors = list(dict.fromkeys(m.group(0).strip()[:400] for m in ERROR_LINE.finditer(section)))
    files = list(dict.fromkeys(match.group(1) for match in FILE_REFERENCE.finditer(section)))
    category = next((name for name, pattern in CATEGORIES if pattern.search(section)), "other")
    return FailedJob(
        job=info.name,
        step=info.step or command,
        command=command,
        category=category,
        errors=errors[:MAX_ERRORS],
        files=[path for path in files if not path.startswith(("home/", "opt/", "usr/"))][:20],
        excerpt=section[-MAX_EXCERPT:],
    )


def analyse_run(github: GitHubClient, repo_name: str, run_id: int) -> CIFailure:
    run = github.workflow_run(repo_name, run_id)
    if run.conclusion != "failure":
        raise GitHubError(f"Run {run_id} did not fail (it is {run.conclusion or run.status}).")
    jobs = [analyse_log(job) for job in github.failed_jobs(repo_name, run_id)]
    if not jobs:
        raise GitHubError(f"Run {run_id} has no failed job with a log.")
    return CIFailure(run, jobs)


def latest_failure(
    github: GitHubClient, repo_name: str, branch: str | None = None
) -> WorkflowRunInfo | None:
    """The newest failed run that no later successful run of the same workflow has made obsolete."""
    finished: set[tuple[str, str]] = set()
    for run in github.workflow_runs(repo_name, branch=branch):
        key = (run.name, run.head_branch)
        if run.status != "completed" or key in finished:
            continue
        finished.add(key)
        if run.conclusion == "failure":
            return run
    return None


def fix_refusal(run: WorkflowRunInfo) -> str | None:
    """Why DevPilot won't prepare a fix for this run, or None."""
    if run.from_fork:
        return "The run belongs to a fork, whose branch DevPilot can't and shouldn't push to."
    if run.head_branch.startswith(CI_BRANCH_PREFIX):
        return "The branch is already a DevPilot CI fix. A person should look at it now."
    return None


def failure_to_task(failure: CIFailure) -> str:
    parts = [
        f"The GitHub Actions workflow {failure.run.name!r} failed on branch "
        f"{failure.run.head_branch!r} at commit {failure.run.head_sha[:12]}. Find the cause in this "
        "repository and fix it. Fix the code or configuration that is wrong; don't disable the "
        "failing check."
    ]
    for job in failure.jobs[:3]:
        errors = "\n".join(job.errors) or "(no error lines recognised)"
        parts.append(
            f"Job {job.job!r}, step {job.step!r} ({job.category} failure), command: {job.command}\n"
            f"Errors:\n{errors}\n\nEnd of the step's log:\n{job.excerpt}"
        )
    return "\n\n".join(parts)
