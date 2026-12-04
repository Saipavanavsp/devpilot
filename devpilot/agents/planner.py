"""Planner: turns the task and the research into subtasks and acceptance criteria."""

from pathlib import Path
from typing import Any

from devpilot.agents.base import SpecialistAgent, bullets
from devpilot.orchestration.state import EngineeringState, Plan

SYSTEM = (
    "You are the planning agent of a software team. Break the task into 1 to 6 small steps for the "
    "coding agent. Each step names the files it changes and the ids of the steps it depends on. "
    "Keep the plan as small as the task allows: no refactoring and no extras the task doesn't ask "
    "for. Acceptance criteria describe observable behaviour with concrete inputs and expected "
    "results taken from the task, so that someone who hasn't seen the code can test them."
)
MAX_STEPS = 12


class PlanningAgent(SpecialistAgent):
    name = "planner"

    def run(self, state: EngineeringState) -> dict[str, Any]:
        research = state["research"]
        points = [
            f"{p['file']} {p['symbol']}: {p['reason']}".strip()
            for p in research["modification_points"]
        ]
        parts = [
            self.task_section(state),
            f"<requirements>\n{bullets(state['classification']['requirements'])}\n</requirements>",
            f"<research>\n{research['summary']}\n\nLikely places to change:\n{bullets(points)}\n\n"
            f"Conventions:\n{bullets(research['conventions'])}\n</research>",
            state.get("context", ""),
        ]
        baseline = state.get("baseline_tests")
        if baseline and baseline["failed"]:
            failing = [failure["test"] for failure in baseline["failures"]]
            parts.append(f"Tests that already fail before any change:\n{bullets(failing)}")
        if state.get("plan_problems"):
            parts.append(
                "Your previous plan was rejected. Fix these problems:\n"
                + bullets(state["plan_problems"])
            )
        plan = self.ask(SYSTEM, "\n\n".join(part for part in parts if part), Plan)
        self.context.log.set_plan(plan.titles())
        return {"plan": plan.model_dump(), "plan_attempts": state.get("plan_attempts", 0) + 1}


def validate_plan(plan: Plan, workspace: Path) -> list[str]:
    """Structural problems that would mislead the coding agent. An empty list means it is valid."""
    problems = []
    ids = [step.id for step in plan.steps]
    if len(plan.steps) > MAX_STEPS:
        problems.append(f"The plan has {len(plan.steps)} steps; use at most {MAX_STEPS}.")
    if len(set(ids)) != len(ids):
        problems.append("Step ids are not unique.")
    if not [criterion for criterion in plan.acceptance_criteria if criterion.strip()]:
        problems.append("There are no acceptance criteria.")
    for step in plan.steps:
        unknown = [dependency for dependency in step.depends_on if dependency not in ids]
        if unknown:
            problems.append(f"Step {step.id} depends on unknown steps {unknown}.")
        for name in step.files:
            relative = name.removeprefix("/workspace/")
            target = (workspace / relative).resolve()
            if not target.is_relative_to(workspace) or ".git" in Path(relative).parts:
                problems.append(f"Step {step.id} names {name}, which is outside the repository.")
    if not problems and _has_cycle({step.id: step.depends_on for step in plan.steps}):
        problems.append("The steps depend on each other in a circle.")
    return problems


def _has_cycle(dependencies: dict[int, list[int]]) -> bool:
    done: set[int] = set()
    while len(done) < len(dependencies):
        ready = [s for s, needs in dependencies.items() if s not in done and set(needs) <= done]
        if not ready:
            return True
        done.update(ready)
    return False


def in_dependency_order(plan: Plan) -> list[str]:
    """Step descriptions, each after the steps it depends on."""
    remaining = {step.id: step for step in plan.steps}
    ordered: list[str] = []
    done: set[int] = set()
    while remaining:
        step = next((s for s in remaining.values() if set(s.depends_on) <= done), None)
        step = step or next(iter(remaining.values()))
        del remaining[step.id]
        done.add(step.id)
        files = f" [{', '.join(step.files)}]" if step.files else ""
        ordered.append(f"{step.title}: {step.description}{files}")
    return ordered
