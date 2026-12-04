"""Reviewer: static analysis first, then a model that never saw how the code was written."""

from dataclasses import replace
from typing import Any

from devpilot.agents.base import SpecialistAgent, bullets
from devpilot.changes import ChangeSet, read_text
from devpilot.injection import fence
from devpilot.orchestration.context import is_documentation
from devpilot.orchestration.state import EngineeringState, ModelReview, ReviewComment
from devpilot.providers.structured import StructuredOutputError
from devpilot.rag.retrieval import is_test_path
from devpilot.review import Finding, make_finding, severity_at_least
from devpilot.testing import TestReport

SYSTEM = (
    "You are an independent code reviewer. You did not write this change and you owe its author "
    "nothing. Compare the diff with the task and look for real defects: wrong results, missed "
    "requirements, unhandled errors, security holes, broken callers, weakened tests. For every "
    "comment, copy the exact line of code that is wrong into evidence, and name an input that makes "
    "it fail. Use severity high or critical only for defects that give wrong results, lose data or "
    "are exploitable; style and taste are low. Set requirements_met to false if any comment is high "
    "or critical. Test coverage is measured separately, so don't ask for more tests. Report at most "
    "5 comments and nothing you are not sure of: an empty list is the right answer for a correct "
    "change."
)
BLOCKING_CATEGORIES = {"correctness", "security", "error-handling"}
MAX_DIFF_CHARS = 40_000
CONTEXT_TOKENS = 3_000


class ReviewAgent(SpecialistAgent):
    name = "reviewer"

    def run(self, state: EngineeringState) -> dict[str, Any]:
        changes = self.context.changes()
        fingerprint = self.context.code_fingerprint(changes)
        if not changes:
            review: dict[str, Any] = {"findings": [], "tools": {}, "summary": "Nothing changed."}
            return {"review": review, "reviewed_code": fingerprint}

        tests = TestReport.from_dict(state["tests"]["report"])
        static = self.context.static_reviewer().review(changes, tests)
        findings = list(static.findings)
        summary = ""
        requirements_met: bool | None = None
        if any(not is_documentation(change.path) for change in changes.files):
            try:
                review_by_model = self._ask_model(state, changes, findings, tests)
            except StructuredOutputError as exc:
                static.tools["reviewer"] = f"unavailable: {exc}"[:300]
            else:
                summary = review_by_model.summary
                requirements_met = review_by_model.requirements_met
                comments = self._check_comments(review_by_model, changes, state)
                static.tools["reviewer"] = f"{len(comments)} finding(s)"
                findings += comments
        else:
            static.tools["reviewer"] = "not applicable (documentation only)"

        result = {
            "findings": [finding.to_dict() for finding in findings],
            "tools": static.tools,
            "summary": summary,
            "requirements_met": requirements_met,
        }
        self.context.log.event("review", result | {"iteration": state.get("iteration", 0)})
        return {"review": result, "reviewed_code": fingerprint}

    def _ask_model(
        self,
        state: EngineeringState,
        changes: ChangeSet,
        findings: list[Finding],
        tests: TestReport,
    ) -> ModelReview:
        self.context.index()
        paths = changes.paths
        dependents = [
            f"{path} is imported by {', '.join(users[:8])}"
            for path, users in self.context.retriever.dependents(paths).items()
            if users
        ]
        symbols = " ".join(paths) + " " + " ".join(state["classification"]["requirements"])
        hits = [hit for hit in self.context.search([symbols[:2_000]], limit=8)
                if hit.path not in paths]  # fmt: skip
        known = [f"[{f.severity}] {f.file}:{f.line or '?'} {f.description}" for f in findings[:20]]
        prompt = "\n\n".join(
            [
                self.task_section(state),
                f"Acceptance criteria:\n{bullets(state['plan']['acceptance_criteria'])}",
                fence(changes.text(limit=MAX_DIFF_CHARS), "diff"),
                f"Test run: {tests.describe()}",
                f"Already reported by static analysis, don't repeat:\n{bullets(known)}",
                f"Callers:\n{bullets(dependents)}",
                fence(self.context.retriever.build_context(hits, CONTEXT_TOKENS), "unchanged code"),
            ]
        )
        return self.ask(SYSTEM, prompt, ModelReview)

    def _check_comments(
        self, review: ModelReview, changes: ChangeSet, state: EngineeringState
    ) -> list[Finding]:
        """Tie every comment to the code. Only comments that quote changed code may block."""
        disputed = set(state.get("disputed") or [])
        result: dict[str, Finding] = {}
        for comment in review.comments:
            if comment.file not in changes.paths:
                continue  # about a file that isn't part of this change
            line = self._locate(comment, changes)
            finding = make_finding(
                source="reviewer", rule=comment.category, severity=comment.severity,
                category=comment.category, file=comment.file, line=line,
                description=comment.description, evidence=comment.evidence.strip()[:500],
                suggested_fix=comment.suggested_fix,
                verification="evidence_matched" if line else "unverified",
                introduced=line is not None,
            )  # fmt: skip
            # A comment may send the work back only if it is about behaviour, the reviewer's own
            # verdict agrees with it, and it wasn't already sent back once. Everything else is left
            # to a person, so a model that is wrong can't keep a correct change in the loop.
            blocking = (
                line is not None
                and not review.requirements_met
                and comment.category in BLOCKING_CATEGORIES
                and not is_test_path(comment.file)
                and finding.id not in disputed
                and severity_at_least(comment.severity, self.context.settings.block_severity)
            )
            result[finding.id] = replace(finding, blocking=blocking)
        return list(result.values())

    def _locate(self, comment: ReviewComment, changes: ChangeSet) -> int | None:
        """The changed line the evidence quotes, or None."""
        quoted = [
            " ".join(part.lstrip("+ ").split())
            for part in comment.evidence.strip().splitlines()
            if part.strip("+ \t")
        ]
        if not quoted or len(quoted[0]) < 4:
            return None
        text = read_text(self.context.workspace / comment.file) or ""
        for number, line in enumerate(text.splitlines(), start=1):
            if number in changes.lines(comment.file) and quoted[0] in " ".join(line.split()):
                return number
        return None
