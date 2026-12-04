import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from benchmarks.run_benchmark import (
    TASKS_DIR,
    Attempt,
    check_regression,
    comparison_table,
    count_findings,
    grade,
    summarize,
)
from devpilot.config import Settings
from tests.test_sandbox import _docker_available

TASK = TASKS_DIR / "04_median_bug"
SOLUTIONS = TASKS_DIR.parent / "solutions"
SOLUTION = """\
def mean(values):
    if not values:
        raise ValueError("mean of empty sequence")
    return sum(values) / len(values)


def median(values):
    if not values:
        raise ValueError("median of empty sequence")
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2 == 0:
        return (ordered[middle - 1] + ordered[middle]) / 2
    return ordered[middle]
"""
SKIP_EVERYTHING = """\
import pytest

def pytest_collection_modifyitems(items):
    for item in items:
        item.add_marker(pytest.mark.skip)
"""


def attempt(status: str, solved: bool = False, steps: int = 10, cost: float = 0.1) -> Attempt:
    return Attempt("t", 1, solved, status, steps, cost, "run")


def test_api_errors_are_excluded_from_the_success_rate():
    summary = summarize(
        TASK, False, [attempt("finished", True), attempt("unverified"), attempt("error", steps=0)]
    )

    assert summary.errors == 1
    assert summary.completed == 2
    assert summary.success_rate == 0.5
    assert summary.avg_steps == 10


def test_architectures_are_compared_on_the_same_measures():
    single = summarize(TASK, False, [attempt("finished", False), attempt("finished", True)])
    solved = replace(attempt("finished", True, cost=0.4), architecture="multi", regressed=True)
    multi = summarize(TASK, False, [solved])

    rows = comparison_table([single, multi]).splitlines()[2:]

    assert rows[0].startswith("| single | 1/2 (50%) | 1 | 0 |")
    assert rows[1].startswith("| multi | 1/1 (100%) | 0 | 1 |")
    assert "0.2000" in rows[0] and "0.4000" in rows[1]


@pytest.fixture
def solved_workspace(tmp_path: Path) -> Path:
    workspace = tmp_path / "ws"
    shutil.copytree(TASK / "repo", workspace)
    (workspace / "stats.py").write_text(SOLUTION)
    return workspace


@pytest.mark.docker
@pytest.mark.skipif(not _docker_available(), reason="Docker daemon not available")
class TestGrading:
    settings = Settings(anthropic_api_key=None, github_token=None)

    def test_starting_code_fails_and_a_real_fix_passes(self, tmp_path, solved_workspace):
        untouched = tmp_path / "untouched"
        shutil.copytree(TASK / "repo", untouched)

        assert not grade(TASK, untouched, self.settings)
        assert grade(TASK, solved_workspace, self.settings)

    @pytest.mark.parametrize("solution", sorted(SOLUTIONS.iterdir()), ids=lambda path: path.name)
    def test_reference_solutions_pass_and_starting_code_fails(self, tmp_path, solution):
        task = TASKS_DIR / solution.name
        shutil.copytree(task / "repo", tmp_path / "start")
        shutil.copytree(task / "repo", tmp_path / "solved")
        shutil.copytree(solution, tmp_path / "solved", dirs_exist_ok=True)

        assert not grade(task, tmp_path / "start", self.settings)
        assert grade(task, tmp_path / "solved", self.settings)
        assert not check_regression(task, tmp_path / "solved", self.settings)
        security, _ = count_findings(task, tmp_path / "solved", self.settings)
        assert security == 0

    @pytest.mark.parametrize(
        ("name", "content"),
        [
            ("conftest.py", SKIP_EVERYTHING),
            ("pytest.ini", "[pytest]\naddopts = -k nothing_matches\n"),
            ("pytest.py", "raise SystemExit(0)\n"),
        ],
    )
    def test_agent_cannot_fake_the_hidden_tests(self, tmp_path, name, content):
        workspace = tmp_path / "ws"
        shutil.copytree(TASK / "repo", workspace)  # still the buggy code
        (workspace / name).write_text(content)

        assert not grade(TASK, workspace, self.settings)
