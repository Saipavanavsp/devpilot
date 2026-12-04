"""Coder: implements the plan, or a repair, with the tool loop."""

import hashlib
from typing import Any

from devpilot.agent import SYSTEM_PROMPT
from devpilot.agents.base import SpecialistAgent, bullets
from devpilot.agents.planner import in_dependency_order
from devpilot.injection import fence
from devpilot.orchestration.state import EngineeringState, Plan
from devpilot.rag.retrieval import is_test_path
from devpilot.testing import check_test_integrity

SYSTEM = (
    SYSTEM_PROMPT
    + """
- You are the coding agent of a team. Others wrote the plan and will test and review your work \
independently, so solve the general problem instead of fitting the visible tests.
- Read each file before you edit it. The excerpts you are given may be incomplete. Use search_code \
to find other uses of what you change, and keep existing callers working.
- Follow the conventions of the surrounding code and don't touch unrelated code."""
)


class CodingAgent(SpecialistAgent):
    name = "coder"

    def run(self, state: EngineeringState) -> dict[str, Any]:
        plan = Plan.model_validate(state["plan"])
        diagnosis = state.get("diagnosis")
        iteration = state.get("iteration", 0)
        parts = [
            self.task_section(state),
            f"Acceptance criteria:\n{bullets(plan.acceptance_criteria)}",
        ]
        if state.get("environment"):
            parts.append(str(state["environment"]))
        if diagnosis:
            self.context.index()
            parts += self._repair_sections(state, diagnosis)
            steps = [diagnosis["instructions"], "Run the full test suite and finish."]
        else:
            dependents = state["research"].get("dependents") or {}
            if dependents:
                lines = [f"{path} is imported by {', '.join(u)}" for path, u in dependents.items()]
                parts.append(f"Callers to keep working:\n{bullets(lines)}")
            parts.append(state.get("context", ""))
            steps = [*in_dependency_order(plan), "Run the full test suite and finish."]

        result = self.run_tool_loop(
            SYSTEM,
            "\n\n".join(part for part in parts if part),
            steps,
            # A repair is a small change; a model that needs longer is usually going in circles.
            max_steps=self._step_limit(repair=bool(diagnosis)),
            require_verified=True,
            allow_shell=True,
            write_policy=self._keep_existing_tests,
        )
        changes = self.context.changes()
        diff_hash = hashlib.sha256(changes.text().encode()).hexdigest()
        return {
            "coder": {
                "status": result.status,
                "summary": result.summary,
                "steps": state.get("coder", {}).get("steps", 0) + result.steps,
                "files": [change.path for change in changes.files],
                "changed": diff_hash != state.get("diff_hash"),
                "iteration": iteration,
            },
            "diff_hash": diff_hash,
        }

    def _step_limit(self, *, repair: bool) -> int:
        steps = self.context.settings.max_steps
        return max(steps // 2, min(steps, 10)) if repair else steps

    def _keep_existing_tests(self, path: str, content: str) -> str | None:
        """Refuse a write that would drop or weaken a test that existed before the task.

        The reviewer checks this again, because files can also change through the shell.
        """
        original = self.context.baseline.text(path)
        if original is None or not is_test_path(path):
            return None
        issues = check_test_integrity({path: original}, {path: content})
        if not issues:
            return None
        return (
            f"{'; '.join(issue.problem for issue in issues[:5])}. Tests that existed before the "
            "task must stay. Add your tests to the end of the file with edit_file, or put them in "
            "a new test file."
        )

    def _repair_sections(self, state: EngineeringState, diagnosis: dict[str, Any]) -> list[str]:
        failures = [
            f"{failure['test']}: {failure['message']}\n{failure['trace'][-1_500:]}"
            for failure in state["tests"]["report"]["failures"][:3]
        ]
        findings = [
            f"[{f['severity']}] {f['file']}:{f['line'] or '?'} {f['description']}"
            for f in (state.get("review") or {}).get("findings", [])
            if f["blocking"]
        ]
        parts = [
            "The task is already implemented, but verification failed. Fix the cause; don't start "
            "over, and don't change tests that existed before this task.",
            f"Diagnosis: {diagnosis['root_cause']}",
            "Your changes so far:\n" + fence(self.context.changes().text(limit=12_000), "diff"),
        ]
        if failures:
            parts.append("Failing tests:\n" + fence("\n\n".join(failures), "test output"))
        if findings:
            parts.append(f"Review findings to resolve:\n{fence(bullets(findings), 'review')}")
        return parts
