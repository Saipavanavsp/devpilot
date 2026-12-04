from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from devpilot import cli
from devpilot.ci import analyse_log, analyse_run, failure_to_task, fix_refusal, latest_failure
from devpilot.github_client import (
    FailedJobInfo,
    GitHubClient,
    GitHubError,
    GitRepo,
    WorkflowRunInfo,
)

STAMP = "2026-12-04T06:00:00.1234567Z "
TOKEN = "ghp_" + "a" * 36


def log(*lines: str) -> str:
    return "\r\n".join(STAMP + line for line in lines)


PYTEST_LOG = log(
    "##[group]Run actions/checkout@v5", "##[endgroup]", "Syncing repository",
    "##[group]Run pytest -v", "pytest -v", "##[endgroup]", f"using {TOKEN}",
    "\x1b[31mE   assert -1 == 5\x1b[0m", "tests/test_calc.py:4: AssertionError",
    "FAILED tests/test_calc.py::test_add - assert -1 == 5", "1 failed, 3 passed in 0.1s",
    "##[error]Process completed with exit code 1.",
    "##[group]Run actions/upload@v5", "##[error]No files were found.",
)  # fmt: skip


def run_info(**changes) -> WorkflowRunInfo:
    run = WorkflowRunInfo(
        id=77, name="CI", status="completed", conclusion="failure", head_branch="main",
        head_sha="a" * 40, url="https://github.com/o/r/actions/runs/77", from_fork=False,
        created_at="2026-12-04T06:00:00+00:00",
    )  # fmt: skip
    return replace(run, **changes)


def test_failing_step_is_cut_out_of_the_log():
    job = analyse_log(FailedJobInfo("test", "Run pytest", PYTEST_LOG))

    assert job.command == "pytest -v"
    assert job.category == "test"
    assert job.errors == [
        "E   assert -1 == 5",
        "FAILED tests/test_calc.py::test_add - assert -1 == 5",
        "##[error]Process completed with exit code 1.",
    ]
    assert job.files == ["tests/test_calc.py"]
    assert "Syncing" not in job.excerpt and "upload" not in job.excerpt
    assert TOKEN not in job.excerpt and "\x1b" not in job.excerpt


@pytest.mark.parametrize(
    ("line", "category"),
    [
        ("ModuleNotFoundError: No module named 'x'", "dependency"),
        ("Would reformat: a.py (ruff format)", "lint"),
        ("The job exceeded the maximum execution time of 10m0s", "timeout"),
        ("Resource not accessible by integration", "permission"),
        ("something else", "other"),
    ],
)
def test_failure_categories(line, category):
    text = log("##[group]Run x", line, "##[error]Process completed with exit code 1.")

    assert analyse_log(FailedJobInfo("j", "", text)).category == category


def test_type_checker_errors_are_recognised():
    line = "src/app.py:12: error: Incompatible types in assignment  [assignment]"
    text = log("##[group]Run mypy", line, "##[error]Process completed with exit code 1.")

    job = analyse_log(FailedJobInfo("typing", "", text))

    assert (job.category, job.errors[0], job.files) == ("lint", line, ["src/app.py"])


def test_unusual_logs_do_not_crash():
    assert analyse_log(FailedJobInfo("j", "s", "")).errors == []
    assert analyse_log(FailedJobInfo("j", "s", "no markers at all")).excerpt == "no markers at all"


def test_analysis_becomes_a_task():
    github = MagicMock(spec=GitHubClient)
    github.workflow_run.return_value = run_info()
    github.failed_jobs.return_value = [FailedJobInfo("test", "Run pytest", PYTEST_LOG)]

    task = failure_to_task(analyse_run(github, "o/r", 77))

    assert "assert -1 == 5" in task and "don't disable the failing check" in task
    github.workflow_run.return_value = run_info(conclusion="success")
    with pytest.raises(GitHubError, match="did not fail"):
        analyse_run(github, "o/r", 77)


def test_failures_fixed_by_a_later_run_are_ignored():
    github = MagicMock(spec=GitHubClient)
    github.workflow_runs.return_value = [
        run_info(id=3, conclusion=None, status="in_progress"),
        run_info(id=2, conclusion="success"),
        run_info(id=1),
    ]
    assert latest_failure(github, "o/r") is None

    github.workflow_runs.return_value = [run_info(id=2), run_info(id=1, conclusion="success")]
    assert latest_failure(github, "o/r").id == 2


def test_forks_and_earlier_fixes_are_refused():
    assert fix_refusal(run_info()) is None
    assert "fork" in fix_refusal(run_info(from_fork=True))
    assert "already" in fix_refusal(run_info(head_branch="devpilot/ci-77-abc"))


def test_client_reads_failed_jobs_without_sending_credentials_to_the_log_host(monkeypatch):
    step = SimpleNamespace(name="Run pytest", conclusion="failure")
    failed = MagicMock(conclusion="failure", steps=[step])
    failed.name = "test"
    failed.logs_url.return_value = "https://logs.example/signed"
    github = MagicMock()
    github.get_repo.return_value.get_workflow_run.return_value.jobs.return_value = [
        MagicMock(conclusion="success"),
        failed,
    ]
    urls = []
    monkeypatch.setattr(
        "devpilot.github_client._download", lambda url: urls.append(url) or PYTEST_LOG
    )

    [job] = GitHubClient("t", github=github).failed_jobs("o/r", 77)

    assert (job.name, job.step) == ("test", "Run pytest")
    assert urls == ["https://logs.example/signed"]


def test_refs_cannot_be_options(tmp_path):
    with pytest.raises(GitHubError, match="Invalid"):
        GitRepo(tmp_path).checkout("--orphan")


def test_ci_command_explains_the_failure(monkeypatch, tmp_path, capsys):
    github = MagicMock(spec=GitHubClient)
    github.workflow_runs.return_value = [run_info()]
    github.workflow_run.return_value = run_info()
    github.failed_jobs.return_value = [FailedJobInfo("test", "Run pytest", PYTEST_LOG)]
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setattr("devpilot.github_client.GitHubClient", lambda token: github)

    assert cli.main(["--env-file", str(tmp_path / "none"), "ci", "o/r"]) == 0

    out = capsys.readouterr().out
    assert "Job test, step Run pytest (test)" in out and "assert -1 == 5" in out
