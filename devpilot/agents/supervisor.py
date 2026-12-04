"""Supervisor: understands the task, and decides from evidence what happens next."""

from typing import Any

from devpilot.agents.base import SpecialistAgent
from devpilot.injection import suspicious_instructions
from devpilot.orchestration.state import Classification, EngineeringState
from devpilot.providers.structured import StructuredOutputError

SYSTEM = (
    "You are the supervisor of a team of software engineering agents. Read the task and the list "
    "of files, and describe the task so the others can work on it. Requirements must come from the "
    "task; don't invent features. Include edge cases the task states or clearly implies."
)


class SupervisorAgent(SpecialistAgent):
    name = "supervisor"

    def run(self, state: EngineeringState) -> dict[str, Any]:
        files = self.context.tools().list_files().content
        prompt = f"{self.task_section(state)}\n\n<files>\n{files}\n</files>"
        try:
            result = self.ask(SYSTEM, prompt, Classification)
        except StructuredOutputError:
            # A usable default: the full workflow, searching with the task's own words.
            result = Classification(
                kind="other",
                complexity="moderate",
                requirements=[state["task"][:500]],
                search_queries=[],
                needs_documentation=False,
            )
        result.search_queries = [q for q in result.search_queries if q.strip()][:4]
        warnings = suspicious_instructions(state["task"]) if self.context.untrusted_task else []
        if warnings:
            self.context.log.event("security", {"warning": "suspicious task text", "why": warnings})
        return {
            "classification": result.model_dump() | {"security_warnings": warnings},
            "iteration": 0,
            "plan_attempts": 0,
        }

    def decide(self, state: EngineeringState) -> tuple[str, str]:
        """After testing and review: accept the work, repair it, or stop. Evidence only, no model."""
        problems = self.problems(state)
        if not problems:
            return "accept", "tests pass and no blocking finding is open"
        iteration = state.get("iteration", 0)
        limit = self.context.settings.max_repair_iterations
        if iteration >= limit:
            if self._only_opinions(state):
                return "accept", "tests pass; open review comments are left to the approver"
            return "stop", f"still failing after {iteration} repair(s): {problems[0]}"
        if iteration > 0 and not state.get("coder", {}).get("changed", True):
            return "stop", f"the last repair changed nothing: {problems[0]}"
        return "repair", problems[0] + (f" (+{len(problems) - 1} more)" if problems[1:] else "")

    @staticmethod
    def problems(state: EngineeringState) -> list[str]:
        found = []
        tests = state.get("tests") or {}
        if tests and not tests["report"]["success"] and not tests.get("acceptable_without_tests"):
            report = tests["report"]
            found.append(
                f"{report['failed']} test(s) failed" if report["failed"] else "tests did not pass"
            )
        for finding in (state.get("review") or {}).get("findings", []):
            if finding["blocking"]:
                found.append(f"{finding['severity']} finding in {finding['file']}: "
                             f"{finding['description'][:120]}")  # fmt: skip
        return found

    @staticmethod
    def _only_opinions(state: EngineeringState) -> bool:
        """True if all that is left are comments of the model, with nothing measured behind them."""
        tests = state.get("tests") or {}
        if not tests or not (tests["report"]["success"] or tests.get("acceptable_without_tests")):
            return False
        findings = (state.get("review") or {}).get("findings", [])
        return all(f["source"] == "reviewer" for f in findings if f["blocking"])
