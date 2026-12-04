"""The deterministic half of code review: tools that give the same answer every time.

Analysers parse code written by a model, so they run in the sandbox and ignore the repository's own
lint configuration and inline suppressions, which the agent could edit.
"""

import ast
import base64
import hashlib
import json
import re
import shlex
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, replace
from typing import Any

import httpx

from devpilot.changes import Baseline, ChangeSet, read_text, workspace_files
from devpilot.config import SEVERITIES
from devpilot.pysource import parse_python
from devpilot.rag.retrieval import is_test_path
from devpilot.sandbox import REQUIREMENT_FILES, Sandbox
from devpilot.secretscan import redact, scan
from devpilot.testing import TestReport, check_test_integrity

RUFF_RULES = "E9,F,B,PLE,PERF,BLE,ASYNC"
RUFF_SEVERITY = {
    "E9": "critical", "F821": "high", "F822": "high", "F823": "high", "PLE": "high",
    "invalid-syntax": "critical", "B006": "medium", "B": "medium", "F": "low", "BLE": "medium",
}  # fmt: skip
# Bandit rates these medium or lower, but in new code they are the injection bugs worth stopping.
BANDIT_SEVERITY = {
    "B608": "high", "B602": "high", "B605": "high", "B307": "high", "B102": "high", "B301": "high",
    "B506": "high", "B501": "high",
}  # fmt: skip
BANDIT_CATEGORY = {"B608": "sql-injection", "B105": "credentials", "B106": "credentials",
                   "B107": "credentials"}  # fmt: skip
MIN_CHANGED_COVERAGE = 60.0
OSV_URL = "https://api.osv.dev/v1/querybatch"
PINNED = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?\s*==\s*([A-Za-z0-9.!+_-]+)")
SEMGREP_RULES = """\
rules:
  - id: flask-debug-enabled
    pattern: $APP.run(..., debug=True, ...)
    message: Debug mode gives anyone who reaches an error page a Python console.
    languages: [python]
    severity: ERROR
  - id: jwt-signature-not-verified
    patterns:
      - pattern: 'jwt.decode(..., options={..., "verify_signature": False, ...}, ...)'
    message: The token's signature is not checked, so anyone can forge it.
    languages: [python]
    severity: ERROR
  - id: path-from-request
    pattern-either:
      - pattern: open(request.args[...], ...)
      - pattern: open(request.args.get(...), ...)
    message: A path taken from the request lets callers read any file.
    languages: [python]
    severity: ERROR
  - id: javascript-eval
    pattern: eval(...)
    message: eval runs arbitrary code.
    languages: [javascript, typescript]
    severity: ERROR
"""


# Findings of these tools count as introduced only when they are on a changed line.
LINE_TOOLS = {"ruff", "bandit", "semgrep", "secrets"}


@dataclass(frozen=True)
class Finding:
    id: str
    source: str
    rule: str
    severity: str
    category: str
    file: str
    line: int | None
    description: str
    evidence: str = ""
    suggested_fix: str = ""
    # confirmed: reported by a deterministic tool. evidence_matched: a model quoted code that really
    # is there. unverified: a model's claim that could not be tied to the code.
    verification: str = "confirmed"
    introduced: bool = True
    blocking: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def make_finding(**values: Any) -> Finding:
    """Ids depend on the problem, not the line, so a finding keeps its id while code moves."""
    key = "\0".join(
        str(values.get(name) or "") for name in ("source", "rule", "file", "evidence")
    ) + ("" if values.get("evidence") else values["description"])
    digest = hashlib.sha256(key.encode()).hexdigest()[:8]
    for name in ("description", "evidence", "suggested_fix"):
        values[name] = redact(str(values.get(name) or ""))[:2_000]
    return Finding(id=f"DP-{digest}", **values)


def severity_at_least(severity: str, threshold: str) -> bool:
    return SEVERITIES.index(severity) >= SEVERITIES.index(threshold)


@dataclass
class StaticReview:
    findings: list[Finding]
    # What each tool did, so a missing tool is visible instead of looking like a clean result.
    tools: dict[str, str]


OsvQuery = Callable[[list[dict[str, Any]]], list[dict[str, Any]]]


class StaticReviewer:
    def __init__(
        self,
        sandbox: Sandbox,
        baseline: Baseline,
        *,
        block_severity: str = "high",
        audit_dependencies: bool = False,
        timeout: int = 120,
        osv_query: OsvQuery | None = None,
    ) -> None:
        self.sandbox = sandbox
        self.baseline = baseline
        self.block_severity = block_severity
        self.audit_dependencies = audit_dependencies
        self.timeout = timeout
        self.osv_query = osv_query or query_osv

    def review(self, changes: ChangeSet, tests: TestReport | None = None) -> StaticReview:
        files = {
            path: text
            for path in changes.paths
            if (text := read_text(self.baseline.workspace / path)) is not None
        }
        python = sorted(path for path in files if path.endswith((".py", ".pyi")))
        tools: dict[str, str] = {}
        findings: list[Finding] = []

        def run(name: str, check: Callable[[], Iterable[Finding]], applies: bool = True) -> None:
            if not applies:
                tools[name] = "not applicable"
                return
            try:
                found = list(check())
            except ToolUnavailableError as exc:
                tools[name] = f"unavailable: {exc}"
                return
            tools[name] = f"{len(found)} finding(s)"
            findings.extend(found)

        run("syntax", lambda: check_syntax({path: files[path] for path in python}), bool(python))
        run("ruff", lambda: self._ruff(python, files), bool(python))
        run("bandit", lambda: self._bandit(python, files), bool(python))
        run("semgrep", lambda: self._semgrep(sorted(files), files), bool(files))
        run("secrets", lambda: check_secrets(files))
        run("test-integrity", self._integrity)
        run("coverage", lambda: check_coverage(changes, files, self.baseline, tests))
        run("pipeline-files", lambda: check_pipeline_files(changes))
        if self.audit_dependencies:
            run("osv", self._dependencies)
        else:
            tools["osv"] = "disabled (DEVPILOT_DEPENDENCY_AUDIT)"
        return StaticReview(self._classify(findings, changes), tools)

    def _classify(self, findings: list[Finding], changes: ChangeSet) -> list[Finding]:
        """Decide what the change introduced. Old problems are reported but never block."""
        result: dict[str, Finding] = {}
        for finding in findings:
            introduced = finding.introduced
            if finding.line is not None and finding.source in LINE_TOOLS:
                introduced = finding.line in changes.lines(finding.file)
            blocking = introduced and severity_at_least(finding.severity, self.block_severity)
            result.setdefault(
                finding.id, replace(finding, introduced=introduced, blocking=blocking)
            )
        return sorted(
            result.values(),
            key=lambda f: (-SEVERITIES.index(f.severity), not f.introduced, f.file, f.line or 0),
        )

    def _tool(self, command: str) -> Any:
        result = self.sandbox.run(command, timeout=self.timeout)
        if result.timed_out:
            raise ToolUnavailableError("timed out")
        start = min((i for i in map(result.output.find, "[{") if i >= 0), default=-1)
        if start < 0:
            raise ToolUnavailableError((result.output.strip() or "no output")[-200:])
        try:
            return json.JSONDecoder().raw_decode(result.output[start:])[0]
        except ValueError as exc:
            raise ToolUnavailableError((result.output.strip() or "no output")[-200:]) from exc

    def _ruff(self, paths: list[str], files: dict[str, str]) -> Iterable[Finding]:
        data = self._tool(
            "python -m ruff check --isolated --no-cache --ignore-noqa --exit-zero "
            f"--output-format json --select {RUFF_RULES} -- {_quote(paths)}"
        )
        for item in data:
            path = _relative(item["filename"])
            code = item.get("code") or "invalid-syntax"
            line = item["location"]["row"]
            severity = next(
                (
                    RUFF_SEVERITY[code[:n]]
                    for n in range(len(code), 0, -1)
                    if code[:n] in RUFF_SEVERITY
                ),
                "low",
            )
            yield make_finding(
                source="ruff", rule=code, severity=severity,
                category="performance" if code.startswith("PERF") else "correctness",
                file=path, line=line, description=item["message"],
                evidence=_line(files, path, line),
                suggested_fix=(item.get("fix") or {}).get("message") or "",
            )  # fmt: skip

    def _bandit(self, paths: list[str], files: dict[str, str]) -> Iterable[Finding]:
        sources = [path for path in paths if not is_test_path(path)]
        if not sources:
            return
        data = self._tool(
            f"python -m bandit -q -f json --exit-zero --ignore-nosec -- {_quote(sources)}"
        )
        for item in data["results"]:
            path, rule = _relative(item["filename"]), item["test_id"]
            yield make_finding(
                source="bandit", rule=rule,
                severity=BANDIT_SEVERITY.get(rule, item["issue_severity"].lower()),
                category=BANDIT_CATEGORY.get(rule, "security"), file=path,
                line=item["line_number"], description=item["issue_text"],
                evidence=_line(files, path, item["line_number"]),
                suggested_fix=f"See {item.get('more_info', '')}",
            )  # fmt: skip

    def _semgrep(self, paths: list[str], files: dict[str, str]) -> Iterable[Finding]:
        if self.sandbox.run("command -v semgrep", timeout=10).exit_code != 0:
            raise ToolUnavailableError("not installed (DEVPILOT_SANDBOX_SEMGREP=true adds it)")
        rules = base64.b64encode(SEMGREP_RULES.encode()).decode()
        data = self._tool(
            f"echo {rules} | base64 -d > /tmp/devpilot-semgrep.yml && "
            "semgrep scan --quiet --json --metrics=off --disable-version-check --disable-nosem "
            f"--no-git-ignore --config /tmp/devpilot-semgrep.yml -- {_quote(paths)}"
        )
        errors = [e["message"] for e in data.get("errors", []) if e.get("level") == "error"]
        if errors:
            # Semgrep still exits with an empty result list; that must not look like a clean scan.
            raise ToolUnavailableError("; ".join(errors)[:200])
        for item in data["results"]:
            path, line = _relative(item["path"]), item["start"]["line"]
            yield make_finding(
                source="semgrep", rule=item["check_id"].rsplit(".", 1)[-1], severity="high",
                category="security", file=path, line=line,
                description=item["extra"]["message"], evidence=_line(files, path, line),
            )  # fmt: skip

    def _integrity(self) -> Iterable[Finding]:
        def relevant(files: dict[str, Any]) -> dict[str, str]:
            return {
                path: text
                for path, file in files.items()
                if (is_test_path(path) or path.rsplit("/", 1)[-1] in _CONFIGS)
                and (text := read_text(file)) is not None
            }

        before = relevant(self.baseline.files())
        after = relevant(workspace_files(self.baseline.workspace, self.baseline.skip))
        for issue in check_test_integrity(before, after):
            yield make_finding(
                source="test-integrity", rule="weakened-test", severity="high", category="tests",
                file=issue.path, line=issue.line, description=issue.problem,
                suggested_fix="Restore the original test and fix the code instead.",
            )  # fmt: skip

    def _dependencies(self) -> Iterable[Finding]:
        """Ask osv.dev about exactly pinned requirements. Only names and versions are sent."""
        pins: list[tuple[str, int, str, str]] = []
        for name in REQUIREMENT_FILES:
            text = read_text(self.baseline.workspace / name) or ""
            for number, line in enumerate(text.splitlines(), start=1):
                if match := PINNED.match(line):
                    pins.append((name, number, match[1], match[2]))
        if not pins:
            return
        queries = [
            {"package": {"name": package, "ecosystem": "PyPI"}, "version": version}
            for _, _, package, version in pins
        ]
        try:
            results = self.osv_query(queries)
        except (httpx.HTTPError, ValueError) as exc:
            raise ToolUnavailableError(f"osv.dev: {exc}") from exc
        for (name, number, package, version), result in zip(pins, results, strict=False):
            ids = [item["id"] for item in result.get("vulns", [])]
            if ids:
                line = f"{package}=={version}"
                previously = line in (self.baseline.text(name) or "")
                yield make_finding(
                    source="osv", rule=ids[0], severity="high", category="dependency", file=name,
                    line=number, description=f"{line} has known vulnerabilities: "
                    f"{', '.join(ids[:8])}", evidence=line, introduced=not previously,
                    suggested_fix=f"Upgrade {package}; see https://osv.dev/vulnerability/{ids[0]}",
                )  # fmt: skip


class ToolUnavailableError(Exception):
    pass


_CONFIGS = {"pytest.ini", ".pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini", "conftest.py"}


def query_osv(queries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    response = httpx.post(OSV_URL, json={"queries": queries}, timeout=20)
    response.raise_for_status()
    return response.json()["results"]


def _quote(paths: Iterable[str]) -> str:
    return " ".join(shlex.quote(path) for path in paths)


def _relative(path: str) -> str:
    return path.replace("\\", "/").removeprefix("/workspace/").removeprefix("./")


def _line(files: dict[str, str], path: str, line: int) -> str:
    lines = files.get(path, "").splitlines()
    return lines[line - 1].strip() if 0 < line <= len(lines) else ""


def check_syntax(files: dict[str, str]) -> Iterable[Finding]:
    for path, text in files.items():
        try:
            parse_python(text)
        except (SyntaxError, ValueError) as exc:
            line = getattr(exc, "lineno", None)
            yield make_finding(
                source="syntax", rule="syntax-error", severity="critical", category="correctness",
                file=path, line=line, description=f"The file does not parse: {exc}",
            )  # fmt: skip


def check_secrets(files: dict[str, str]) -> Iterable[Finding]:
    for path, text in files.items():
        for match in scan(text):
            if is_test_path(path) and match.kind == "Hardcoded credential":
                continue
            yield make_finding(
                source="secrets", rule="hardcoded-credential", severity="critical",
                category="credentials", file=path, line=match.line,
                description=f"{match.kind} in source code.",
                suggested_fix="Read it from the environment, and revoke it if it is real.",
            )  # fmt: skip


def _public_definitions(text: str) -> set[str]:
    try:
        tree = parse_python(text)
    except (SyntaxError, ValueError):
        return set()
    return {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
        and not node.name.startswith("_")
    }


def check_coverage(
    changes: ChangeSet, files: dict[str, str], baseline: Baseline, tests: TestReport | None
) -> Iterable[Finding]:
    """New code that no test runs."""
    sources = [path for path in files if path.endswith(".py") and not is_test_path(path)]
    if not sources:
        return
    covered = tests.changed_line_coverage if tests else None
    if covered is not None:
        if covered < MIN_CHANGED_COVERAGE:
            yield make_finding(
                source="coverage", rule="untested-change", severity="medium", category="tests",
                file=sources[0], line=None,
                description=f"The test suite runs only {covered:.0f}% of the changed lines.",
                suggested_fix="Add tests for the changed behaviour.",
            )  # fmt: skip
        return
    if any(is_test_path(change.path) for change in changes.files):
        return
    for path in sources:
        added = _public_definitions(files[path]) - _public_definitions(baseline.text(path) or "")
        if added:
            yield make_finding(
                source="coverage", rule="missing-tests", severity="medium", category="tests",
                file=path, line=None,
                description=f"New code without tests: {', '.join(sorted(added)[:8])}.",
                suggested_fix="Add tests for the new behaviour.",
            )  # fmt: skip


def check_pipeline_files(changes: ChangeSet) -> Iterable[Finding]:
    """CI and build files run with the repository's own credentials, so a person should look."""
    for change in changes.files:
        name = change.path.rsplit("/", 1)[-1]
        if change.path.startswith((".github/", ".gitlab")) or name in {
            "Jenkinsfile", ".gitlab-ci.yml", "azure-pipelines.yml", ".pre-commit-config.yaml",
        }:  # fmt: skip
            yield make_finding(
                source="pipeline-files", rule="ci-configuration-changed", severity="medium",
                category="security", file=change.path, line=None,
                description="This file controls code that runs with repository credentials. "
                "Check the change by hand before approving it.",
            )  # fmt: skip
