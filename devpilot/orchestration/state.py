"""The shared state of a task, and the typed results agents put into it.

Agents return Pydantic models. The state holds them as plain JSON data, so checkpoints written by one
version can be read without importing classes from a checkpoint file.
"""

import operator
from typing import Annotated, Any, Literal, TypedDict

from pydantic import BaseModel, Field, field_validator

Complexity = Literal["trivial", "simple", "moderate", "complex"]
TaskKind = Literal["bugfix", "feature", "refactor", "tests", "documentation", "ci_fix", "other"]
Severity = Literal["low", "medium", "high", "critical"]


class Classification(BaseModel):
    """Supervisor: what kind of task this is and what it asks for."""

    kind: TaskKind
    complexity: Complexity
    requirements: list[str] = Field(
        description="What must be true when the task is done, one fact each."
    )
    search_queries: list[str] = Field(
        description="2 to 4 short searches that would find the relevant code."
    )
    needs_documentation: bool = Field(
        description="True only if users of the project must learn about the change."
    )


class ModificationPoint(BaseModel):
    file: str
    symbol: str = Field(description="Function or class, or an empty string.")
    reason: str


class Research(BaseModel):
    """Researcher: where the change belongs, with evidence."""

    summary: str = Field(description="How the relevant code works now, in 2 to 5 sentences.")
    modification_points: list[ModificationPoint]
    conventions: list[str] = Field(description="Project conventions the change should follow.")


class PlanStep(BaseModel):
    id: int
    title: str
    description: str
    files: list[str]
    depends_on: list[int]


class Plan(BaseModel):
    """Planner: the subtasks and how to tell that they are done."""

    steps: list[PlanStep]
    acceptance_criteria: list[str] = Field(description="Checks on behaviour, each testable.")
    risks: list[str]
    estimated_complexity: Complexity

    @field_validator("steps")
    @classmethod
    def not_empty(cls, steps: list[PlanStep]) -> list[PlanStep]:
        if not steps:
            raise ValueError("the plan has no steps")
        return steps

    def titles(self) -> list[str]:
        return [f"{step.title}: {step.description}".strip(": ") for step in self.steps]


class ReviewComment(BaseModel):
    severity: Severity
    category: Literal[
        "correctness", "security", "error-handling", "performance", "maintainability", "tests"
    ]
    file: str
    evidence: str = Field(description="The exact line of code the problem is in, copied verbatim.")
    description: str = Field(description="What goes wrong, and for which input.")
    suggested_fix: str


class ModelReview(BaseModel):
    """Reviewer: the model's half of the review."""

    summary: str
    requirements_met: bool = Field(description="Whether the diff does everything the task asks.")
    missing_requirements: list[str]
    comments: list[ReviewComment]


class Diagnosis(BaseModel):
    """Debugger: why verification failed and what to change."""

    root_cause: str
    fault: Literal["code", "new_test", "environment"] = Field(
        description="Where the mistake is. new_test: a test written in this task is wrong."
    )
    files: list[str]
    instructions: str = Field(description="What to change, precisely enough to implement.")


class Decision(BaseModel):
    """A human decision at an approval gate."""

    approved: bool
    comment: str = ""
    decided_by: str | None = None


OutcomeStatus = Literal[
    "finished", "unverified", "rejected", "cancelled", "budget_exceeded", "refused", "failed"
]


class Outcome(TypedDict):
    status: OutcomeStatus
    reason: str


class Transition(TypedDict):
    source: str
    target: str
    reason: str


class EngineeringState(TypedDict, total=False):
    """Everything a task needs to continue after a restart, apart from the workspace files."""

    task: str
    classification: dict[str, Any]
    baseline_tests: dict[str, Any]
    environment: str | None
    research: dict[str, Any]
    context: str
    plan: dict[str, Any]
    plan_attempts: int
    plan_problems: list[str]
    iteration: int
    coder: dict[str, Any]
    diff_hash: str
    tests: dict[str, Any]
    generated_tests: list[str]
    review: dict[str, Any]
    reviewed_code: str
    diagnosis: dict[str, Any] | None
    repairs: Annotated[list[dict[str, Any]], operator.add]
    disputed: Annotated[list[str], operator.add]
    documentation: dict[str, Any]
    verification: dict[str, Any]
    decision: dict[str, Any]
    publication: dict[str, Any]
    outcome: Outcome | None
    transitions: Annotated[list[Transition], operator.add]
