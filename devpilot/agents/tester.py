"""Tester: writes tests from the requirements, runs the suite and reports what really happened."""

from typing import Any

from devpilot.agents.base import SpecialistAgent, bullets
from devpilot.orchestration.context import is_documentation
from devpilot.orchestration.state import EngineeringState
from devpilot.rag.retrieval import is_test_path
from devpilot.testing import TestReport, run_suite

SYSTEM = """You are the testing agent of a software team. Someone else implemented the task. You \
check the result independently by writing tests from the task and its acceptance criteria.

How to work:
- The repository is at /workspace. Read the existing tests first and follow their style and layout.
- Read the changed code only to learn names and signatures. Take expected values from the task, \
never from what the code happens to return.
- Create one new test file with a few focused tests: normal behaviour, the edge cases the task \
mentions, and invalid input if the task says how to handle it. Don't repeat existing tests, and don't \
test behaviour the task doesn't define.
- You can only create new test files. You cannot change the implementation or existing tests.
- {network_note}
- Run your tests with run_tests. If one fails because your test is wrong, fix the test. If it fails \
because the implementation is wrong, keep the test: finding that is your job.
- Call finish with a summary of what you covered and what fails."""

MAX_TESTER_STEPS = 12


class TestingAgent(SpecialistAgent):
    __test__ = False  # not a pytest class
    name = "tester"

    def baseline(self) -> dict[str, Any]:
        """Run the suite before anything changes, to tell regressions from old failures."""
        report = self._suite("baseline")
        return {
            "baseline_tests": report.to_dict(),
            "environment": self.context.environment,
        }

    def run(self, state: EngineeringState) -> dict[str, Any]:
        report = self._suite("after_change")
        generated = list(state.get("generated_tests") or [])
        note = ""
        # Tests are written once, for a version that already passes the tests it knows about.
        if report.success and not generated and self._should_generate(state):
            note = self._generate(state)
            generated = self._new_test_files()
            if generated:
                report = self._suite("with_generated_tests")
        return {
            "tests": self._assess(state, report) | {"generation": note},
            "generated_tests": generated,
        }

    def _suite(self, phase: str) -> TestReport:
        changed = {change.path: change.changed_lines for change in self.context.changes().files}
        report = run_suite(
            self.context.sandbox,
            phase,
            timeout=self.context.settings.command_timeout,
            changed_lines=changed,
        )
        self.context.log.event(
            "tests",
            {key: value for key, value in report.to_dict().items() if key != "passed_tests"},
        )
        return report

    def _assess(self, state: EngineeringState, report: TestReport) -> dict[str, Any]:
        before = state.get("baseline_tests") or {}
        failing = {failure.test for failure in report.failures}
        changes = self.context.changes()
        only_docs = all(is_documentation(change.path) for change in changes.files)
        return {
            "report": report.to_dict(),
            "regressions": sorted(set(before.get("passed_tests", [])) & failing),
            # A change to documentation can't be tested, so a project without tests is acceptable.
            "acceptable_without_tests": report.has_no_tests and only_docs,
            "independent": bool(before.get("passed_tests")),
        }

    def _should_generate(self, state: EngineeringState) -> bool:
        if not self.context.settings.generate_tests:
            return False
        changes = self.context.changes()
        return any(
            path.endswith(".py") and not is_test_path(path) for path in changes.paths
        ) and state["classification"]["kind"] not in {"documentation", "tests"}

    def _new_test_files(self) -> list[str]:
        return [
            change.path
            for change in self.context.changes().files
            if change.status == "added" and is_test_path(change.path)
        ]

    def _write_policy(self, path: str, content: str) -> str | None:
        if not is_test_path(path) or not path.endswith(".py"):
            return "the testing agent only writes new test files, named test_<topic>.py"
        if path.rsplit("/", 1)[-1] == "conftest.py":
            return "conftest.py changes how all tests run"
        if path in self._protected:
            return "this file already exists; write your tests to a new file, test_<topic>.py"
        return None

    def _generate(self, state: EngineeringState) -> str:
        changes = self.context.changes()
        # Files that exist now belong to the project or to the coder.
        self._protected = set(self.context.baseline.files()) | set(changes.paths)
        sources = [path for path in changes.paths if not is_test_path(path)]
        message = (
            f"{self.task_section(state)}\n\n"
            f"Acceptance criteria:\n{bullets(state['plan']['acceptance_criteria'])}\n\n"
            f"Changed files:\n{bullets(sources)}"
        )
        result = self.run_tool_loop(
            SYSTEM,
            message,
            ["Read the existing tests and the changed code", "Write a new test file",
             "Run the tests", "Finish"],
            max_steps=min(MAX_TESTER_STEPS, self.context.settings.max_steps),
            require_verified=False,
            allow_shell=False,
            write_policy=self._write_policy,
        )  # fmt: skip
        return result.summary if result.status == "finished" else f"({result.status})"
