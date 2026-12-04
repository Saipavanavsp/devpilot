"""The last check before a change may be approved. No model is involved."""

import shutil
import tempfile
from pathlib import Path
from typing import Any

from devpilot.changes import workspace_files
from devpilot.orchestration.context import RunContext, is_documentation
from devpilot.orchestration.state import EngineeringState
from devpilot.rag.retrieval import is_test_path
from devpilot.testing import TestReport, run_suite


def verify(context: RunContext, state: EngineeringState) -> dict[str, Any]:
    """Run everything once more on the final files and say what the result rests on."""
    changes = context.changes()
    changed = {change.path: change.changed_lines for change in changes.files}
    report = run_suite(
        context.sandbox, "final", timeout=context.settings.command_timeout, changed_lines=changed
    )
    context.log.event(
        "tests", {key: value for key, value in report.to_dict().items() if key != "passed_tests"}
    )
    only_docs = all(is_documentation(path) for path in changed)
    tests_ok = report.success or (report.has_no_tests and only_docs)
    same_code = context.code_fingerprint(changes) == state["reviewed_code"]
    findings = state["review"]["findings"]
    result: dict[str, Any] = {
        "report": report.to_dict(),
        "tests_passed": report.success if not report.has_no_tests else None,
        "independent_tests": bool((state.get("baseline_tests") or {}).get("passed_tests")),
        "original_tests": None,
        "open_findings": [f["id"] for f in findings if f["introduced"]],
        "attention": [],
        "verified": False,
        "reason": "",
    }
    if not tests_ok:
        result["reason"] = f"The final test run did not pass: {report.describe()}"
        return result
    if not same_code:
        result["reason"] = "Code changed after it was reviewed."
        return result

    original = check_original_tests(context)
    if original is not None:
        result["original_tests"] = original.to_dict()
        if not original.success:
            result["attention"].append(
                "Existing tests were edited, and their original version fails: "
                + ", ".join(failure.test for failure in original.failures[:5])
            )
    if not result["independent_tests"] and not only_docs:
        result["attention"].append(
            "The project had no passing tests, so only tests written during this task cover it."
        )
    serious = [f for f in findings if f["introduced"] and f["severity"] in {"high", "critical"}]
    if serious:
        result["attention"].append(f"{len(serious)} serious review comment(s) are still open.")
    result["verified"] = True
    result["reason"] = report.describe()
    return result


def check_original_tests(context: RunContext) -> TestReport | None:
    """Run the test files as they were before the task against the new code.

    Returns None if no existing test file was touched. It uses a copy of the workspace in a second
    container, so nothing an agent left behind in the first one can influence the result.
    """
    touched = [
        change.path
        for change in context.changes().files
        if change.status != "added" and is_test_path(change.path)
    ]
    if not touched:
        return None
    parent = context.baseline.directory.parent
    copy = Path(tempfile.mkdtemp(prefix="original-tests-", dir=parent))
    try:
        for relative, source in workspace_files(context.workspace, context.skip).items():
            if not is_test_path(relative):
                _copy(source, copy / relative)
        for relative, source in context.baseline.files().items():
            if is_test_path(relative):
                _copy(source, copy / relative)
        with context.open_sandbox(copy) as sandbox:
            report = run_suite(
                sandbox, "original_tests", timeout=context.settings.command_timeout, coverage=False
            )
    finally:
        shutil.rmtree(copy, ignore_errors=True)
    context.log.event(
        "tests", {key: value for key, value in report.to_dict().items() if key != "passed_tests"}
    )
    return report


def _copy(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
