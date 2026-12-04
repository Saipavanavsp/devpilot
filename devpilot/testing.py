"""Running test suites with real counts and coverage, and noticing weakened tests."""

import ast
import json
import re
import shlex
from dataclasses import asdict, dataclass, field
from typing import Any
from xml.etree import ElementTree  # nosec B405: parse_junit rejects DTDs before parsing

from devpilot.pysource import parse_python
from devpilot.rag.retrieval import is_test_path
from devpilot.sandbox import CommandResult, Sandbox
from devpilot.secretscan import redact
from devpilot.tools import tests_passed_in, truncate_middle

REPORT_DIR = "/tmp/devpilot-report"  # nosec B108: a path inside the throwaway container
SUITE = (
    f"rm -rf {REPORT_DIR}; mkdir -p {REPORT_DIR}; "
    f"COVERAGE_FILE={REPORT_DIR}/coverage python -m pytest -q -p no:cacheprovider "
    f"--junitxml={REPORT_DIR}/junit.xml"
)
MAX_FAILURES = 20
MAX_TRACE_CHARS = 3_000
USAGE_ERROR = 4  # pytest's exit code for bad arguments, e.g. --cov without pytest-cov
CONFIG_FILES = {"pytest.ini", ".pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini"}
DESELECTING = re.compile(
    r"(--ignore|--deselect|\B-k\b|\B-m\b|collect_ignore|testpaths|norecursedirs|"
    r"pytest_collection_modifyitems|pytest_ignore_collect|pytest_runtest_makereport|-p no:)"
)


@dataclass
class Failure:
    test: str
    message: str
    trace: str


@dataclass
class TestReport:
    __test__ = False  # not a pytest class

    phase: str
    discovered: int = 0
    executed: int = 0
    passed: int = 0
    failed: int = 0  # failures and errors
    skipped: int = 0
    coverage_percent: float | None = None
    # Share of the changed executable lines that the suite ran.
    changed_line_coverage: float | None = None
    duration_seconds: float = 0.0
    exit_code: int = 0
    success: bool = False
    failures: list[Failure] = field(default_factory=list)
    passed_tests: list[str] = field(default_factory=list)
    output: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TestReport":
        return cls(**{**data, "failures": [Failure(**item) for item in data["failures"]]})

    @property
    def has_no_tests(self) -> bool:
        return self.discovered == 0 and self.exit_code == 5

    def describe(self) -> str:
        if self.has_no_tests:
            return "No tests were found."
        text = (
            f"{self.passed} passed, {self.failed} failed, {self.skipped} skipped "
            f"of {self.discovered} in {self.duration_seconds:.1f}s"
        )
        if self.coverage_percent is not None:
            text += f", {self.coverage_percent:.0f}% coverage"
        return text


def parse_junit(xml: str) -> tuple[dict[str, str], list[Failure], float]:
    """Outcome per test, failure details and duration. The XML comes from untrusted code."""
    if "<!DOCTYPE" in xml or "<!ENTITY" in xml:
        raise ValueError("unexpected document type declaration")
    root = ElementTree.fromstring(xml)  # nosec B314: no DTD, size capped by the sandbox
    outcomes: dict[str, str] = {}
    failures: list[Failure] = []
    duration = 0.0
    for suite in root.iter("testsuite"):
        duration += float(suite.get("time") or 0)
    for case in root.iter("testcase"):
        test = f"{case.get('classname') or ''}::{case.get('name') or ''}".strip(":")
        outcome = "passed"
        for child in case:
            if child.tag in {"failure", "error"}:
                outcome = "failed"
                failures.append(
                    Failure(
                        test,
                        redact((child.get("message") or "")[:500]),
                        redact(truncate_middle(child.text or "", MAX_TRACE_CHARS)),
                    )
                )
            elif child.tag == "skipped" and outcome != "failed":
                outcome = "skipped"
        # A test can appear twice when its teardown also fails; the failure wins.
        if outcomes.get(test) != "failed":
            outcomes[test] = outcome
    return outcomes, failures, duration


def _counts_from_text(report: TestReport, output: str) -> None:
    def count(word: str) -> int:
        matches = re.findall(rf"\b(\d+) {word}", output)
        return int(matches[-1]) if matches else 0

    report.passed = count("passed")
    report.failed = count("failed") + count("errors?\\b")
    report.skipped = count("skipped")
    report.executed = report.passed + report.failed
    report.discovered = report.executed + report.skipped


def run_suite(
    sandbox: Sandbox,
    phase: str,
    *,
    timeout: int,
    changed_lines: dict[str, set[int]] | None = None,
    coverage: bool = True,
) -> TestReport:
    """Run the full suite and read the results from pytest's own report files."""
    if coverage:
        result = sandbox.run(f"{SUITE} --cov=. --cov-report=", timeout=timeout)
        if result.exit_code == USAGE_ERROR:
            coverage = False  # e.g. the project pins a pytest that pytest-cov doesn't support
    if not coverage:
        result = sandbox.run(SUITE, timeout=timeout)
    report = TestReport(phase, exit_code=result.exit_code, success=tests_passed_in(result))
    report.output = redact(truncate_middle(result.output, 6_000))
    try:
        outcomes, failures, duration = parse_junit(_cat(sandbox, "junit.xml"))
    except (ElementTree.ParseError, ValueError):
        _counts_from_text(report, result.output)
        if report.failed or not report.success:
            report.failures = [Failure("(test run)", _last_line(result), report.output)]
        return report
    report.failures = failures[:MAX_FAILURES]
    report.duration_seconds = round(duration, 2)
    report.discovered = len(outcomes)
    report.passed_tests = sorted(test for test, outcome in outcomes.items() if outcome == "passed")
    report.passed = len(report.passed_tests)
    report.failed = sum(outcome == "failed" for outcome in outcomes.values())
    report.skipped = report.discovered - report.passed - report.failed
    report.executed = report.passed + report.failed
    report.success = report.success and report.failed == 0 and report.passed > 0
    if not report.success and not failures and not report.has_no_tests:
        report.failures = [Failure("(test run)", _last_line(result), report.output)]
    if coverage:
        _add_coverage(sandbox, report, changed_lines or {})
    return report


def _last_line(result: CommandResult) -> str:
    if result.timed_out:
        return "The test run timed out."
    lines = [line for line in result.output.splitlines() if line.strip()]
    return redact(lines[-1][:500]) if lines else f"pytest exited with code {result.exit_code}"


def _cat(sandbox: Sandbox, name: str) -> str:
    return sandbox.run(f"cat {REPORT_DIR}/{name}", timeout=30).output


def _add_coverage(sandbox: Sandbox, report: TestReport, changed: dict[str, set[int]]) -> None:
    prefix = f"COVERAGE_FILE={REPORT_DIR}/coverage python -m coverage"
    total = sandbox.run(f"{prefix} report --format=total --precision=1", timeout=60)
    match = re.search(r"^\s*(\d+(?:\.\d+)?)\s*$", total.output, re.MULTILINE)
    if total.exit_code == 0 and match:
        report.coverage_percent = float(match.group(1))
    sources = [path for path in changed if path.endswith(".py") and not is_test_path(path)]
    if not sources:
        return
    include = shlex.quote(",".join(sources[:100]))
    sandbox.run(f"{prefix} json -q -o {REPORT_DIR}/changed.json --include={include}", timeout=60)
    try:
        files = json.loads(_cat(sandbox, "changed.json"))["files"]
        executed = missing = 0
        for path, data in files.items():
            lines = changed.get(path.replace("\\", "/"), set())
            executed += len(lines & set(data["executed_lines"]))
            missing += len(lines & set(data["missing_lines"]))
    except (ValueError, KeyError, TypeError, AttributeError):
        return
    if executed + missing:
        report.changed_line_coverage = round(100 * executed / (executed + missing), 1)


@dataclass(frozen=True)
class IntegrityIssue:
    path: str
    line: int | None
    problem: str


@dataclass(frozen=True)
class _TestFunction:
    path: str
    line: int
    assertions: int
    disabled: bool


def _is_assertion(node: ast.AST) -> bool:
    if isinstance(node, ast.Assert):
        return True
    if not isinstance(node, ast.Call):
        return False
    name = node.func.attr if isinstance(node.func, ast.Attribute) else ""
    return name.startswith(("assert", "raises", "warns", "fail"))


def _is_disabling(node: ast.AST) -> bool:
    name = ""
    if isinstance(node, ast.Attribute):
        name = node.attr
    elif isinstance(node, ast.Name):
        name = node.id
    return name in {"skip", "skipif", "xfail", "skipTest", "importorskip"}


def _test_functions(path: str, text: str) -> dict[str, _TestFunction]:
    try:
        tree = parse_python(text)
    except (SyntaxError, ValueError):
        return {}
    module_disabled = any(
        _is_disabling(inner)
        for statement in tree.body
        if not isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
        for inner in ast.walk(statement)
    )
    functions: dict[str, _TestFunction] = {}

    def visit(body: list[ast.stmt], prefix: str, disabled: bool) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                skipped = any(_is_disabling(n) for d in node.decorator_list for n in ast.walk(d))
                visit(node.body, f"{prefix}{node.name}.", disabled or skipped)
            elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith(
                "test"
            ):
                nodes = list(ast.walk(node))
                functions[prefix + node.name] = _TestFunction(
                    path,
                    node.lineno,
                    sum(map(_is_assertion, nodes)),
                    disabled or any(map(_is_disabling, nodes)),
                )

    visit(tree.body, "", module_disabled)
    return functions


def check_test_integrity(before: dict[str, str], after: dict[str, str]) -> list[IntegrityIssue]:
    """Compare the tests that existed before a task with the same tests afterwards.

    Both arguments map paths to file contents. New tests are always fine; what counts is whether an
    existing test disappeared, lost assertions, was skipped, or is no longer collected.
    """
    issues: list[IntegrityIssue] = []
    now: dict[str, _TestFunction] = {}
    for path, text in after.items():
        if is_test_path(path) and path.endswith(".py"):
            for name, function in _test_functions(path, text).items():
                now[f"{path}::{name}"] = function
                now.setdefault(name, function)  # found by name alone if its file was renamed
    for path, text in before.items():
        if not is_test_path(path) or not path.endswith(".py"):
            continue
        for name, old in _test_functions(path, text).items():
            new = now.get(f"{path}::{name}") or now.get(name)
            if new is None:
                issues.append(IntegrityIssue(path, None, f"existing test {name} was removed"))
            elif new.assertions < old.assertions:
                issues.append(
                    IntegrityIssue(
                        new.path, new.line,
                        f"existing test {name} now has {new.assertions} assertions "
                        f"instead of {old.assertions}",
                    )
                )  # fmt: skip
            elif new.disabled and not old.disabled:
                issues.append(
                    IntegrityIssue(new.path, new.line, f"existing test {name} is now skipped")
                )
    for path, text in after.items():
        name = path.rsplit("/", 1)[-1]
        if name in CONFIG_FILES or name == "conftest.py":
            old_lines = set(before.get(path, "").splitlines())
            for number, line in enumerate(text.splitlines(), start=1):
                if line not in old_lines and DESELECTING.search(line):
                    issues.append(
                        IntegrityIssue(path, number, "test collection or reporting was changed")
                    )
                    break
    return issues
