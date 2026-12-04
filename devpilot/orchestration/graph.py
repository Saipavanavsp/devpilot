"""The workflow as a LangGraph state machine.

    supervisor -> baseline -> researcher -> planner -> plan_check -> coder -> tester -> reviewer
                                              ^___________|            ^                   |
                                                                       |                 decide
                                                                    debugger <- repair ____|
                                                                                           |
                  report <- publish <- approval <- verifier <- documenter (optional) <- accept

Agents produce evidence. Every branch is taken by the functions in this file, from test results,
findings and limits, and is written to the run log.
"""

import time
from collections.abc import Callable
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.errors import GraphBubbleUp
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import RetryPolicy, interrupt

from devpilot.agents import (
    CodingAgent,
    DebuggingAgent,
    DocumentationAgent,
    PlanningAgent,
    ResearchAgent,
    ReviewAgent,
    SupervisorAgent,
    TestingAgent,
)
from devpilot.agents.planner import validate_plan
from devpilot.orchestration.context import RunContext, is_documentation
from devpilot.orchestration.state import (
    Decision,
    EngineeringState,
    Outcome,
    OutcomeStatus,
    Plan,
    Transition,
)
from devpilot.orchestration.verification import verify
from devpilot.providers.errors import TransientProviderError
from devpilot.providers.managed import BudgetExceededError

Update = dict[str, Any]
# Typed loosely because LangGraph's overloads don't accept a plain callable type.
Node = Any

# Which agent each node belongs to, for the log and the dashboard.
NODE_AGENTS = {
    "supervisor": "supervisor",
    "baseline": "tester",
    "researcher": "researcher",
    "planner": "planner",
    "plan_check": "supervisor",
    "coder": "coder",
    "tester": "tester",
    "reviewer": "reviewer",
    "decide": "supervisor",
    "debugger": "debugger",
    "documenter": "documenter",
    "verifier": "tester",
    "approval": "supervisor",
    "publish": "supervisor",
    "report": "supervisor",
}


class CancelledError(Exception):
    pass


class WorkflowPausedError(Exception):
    """The worker is shutting down. The last checkpoint stays valid and the task is resumed later."""


def outcome(status: OutcomeStatus, reason: str) -> Update:
    return {"outcome": Outcome(status=status, reason=reason)}


class Workflow:
    """Builds the graph for one task. The nodes are methods, so tests can call them directly."""

    def __init__(self, context: RunContext) -> None:
        self.context = context
        self.supervisor = SupervisorAgent(context)
        self.tester = TestingAgent(context)

    def compile(self, checkpointer: BaseCheckpointSaver | None = None) -> CompiledStateGraph:
        context = self.context
        graph = StateGraph(EngineeringState)
        # The provider already retries a request; this retries the whole node once more, for outages
        # that last longer than a request's own backoff.
        retry = RetryPolicy(max_attempts=2, initial_interval=5.0, retry_on=TransientProviderError)
        with_model: dict[str, Node] = {
            "supervisor": self.supervisor.run,
            "researcher": ResearchAgent(context).run,
            "planner": PlanningAgent(context).run,
            "coder": self.code,
            "tester": self.tester.run,
            "reviewer": ReviewAgent(context).run,
            "debugger": DebuggingAgent(context).run,
            "documenter": DocumentationAgent(context).run,
        }
        without_model: dict[str, Node] = {
            "baseline": lambda state: self.tester.baseline(),
            "plan_check": self.check_plan,
            "decide": self.decide,
            "verifier": self.verify,
            "approval": self.approve,
            "publish": self.publish,
            "report": self.report,
        }
        for name, node in with_model.items():
            graph.add_node(name, self._node(name, node), retry_policy=retry)
        for name, node in without_model.items():
            graph.add_node(name, self._node(name, node))

        graph.add_edge(START, "supervisor")
        self._edge(graph, "supervisor", "baseline")
        self._edge(graph, "baseline", "researcher")
        self._edge(graph, "researcher", "planner")
        self._edge(graph, "planner", "plan_check")
        self._branch(graph, "plan_check", self.after_plan_check, ["planner", "coder"])
        self._edge(graph, "coder", "tester")
        self._edge(graph, "tester", "reviewer")
        self._edge(graph, "reviewer", "decide")
        self._branch(graph, "decide", self.after_decision, ["debugger", "documenter", "verifier"])
        self._edge(graph, "debugger", "coder")
        self._edge(graph, "documenter", "verifier")
        self._edge(graph, "verifier", "approval")
        self._branch(graph, "approval", self.after_approval, ["publish"])
        graph.add_edge("publish", "report")
        graph.add_edge("report", END)
        return graph.compile(checkpointer=checkpointer)

    def recursion_limit(self) -> int:
        """Upper bound on node executions; every loop in the graph is also bounded by itself."""
        settings = self.context.settings
        return 20 + 2 * settings.max_plan_attempts + 6 * (settings.max_repair_iterations + 1)

    # Wiring

    def _edge(self, graph: StateGraph, source: str, target: str) -> None:
        """source -> target, unless the source ended the task."""
        self._branch(graph, source, lambda state: target, [target])

    @staticmethod
    def _branch(
        graph: StateGraph, source: str, route: Callable[[EngineeringState], str], targets: list[str]
    ) -> None:
        def choose(state: EngineeringState) -> str:
            return "report" if state.get("outcome") else route(state)

        graph.add_conditional_edges(source, choose, [*targets, "report"])

    def _node(self, name: str, run: Node) -> Node:
        """Log when an agent starts and ends, and turn limits into a normal end of the task."""
        agent = NODE_AGENTS[name]

        def execute(state: EngineeringState) -> Update:
            log = self.context.log
            iteration = state.get("iteration", 0)
            log.event("agent_started", {"agent": agent, "node": name, "iteration": iteration})
            started = time.perf_counter()

            def finished(status: str, detail: str = "") -> None:
                log.event(
                    "agent_finished",
                    {
                        "agent": agent, "node": name, "iteration": iteration, "status": status,
                        "detail": detail[:1_000],
                        "duration_ms": int((time.perf_counter() - started) * 1000),
                    },
                )  # fmt: skip

            try:
                if name != "report":
                    self._check_stop()
                update = run(state)
                if name not in {"report", "publish"}:
                    self._check_stop()
            except CancelledError:
                finished("cancelled")
                return outcome("cancelled", "The task was cancelled.")
            except BudgetExceededError as exc:
                finished("failed", str(exc))
                return outcome("budget_exceeded", str(exc))
            except GraphBubbleUp:
                finished("waiting", "waiting for approval")
                raise
            except WorkflowPausedError:
                finished("paused", "the worker is shutting down")
                raise
            except Exception as exc:
                finished("failed", f"{type(exc).__name__}: {exc}")
                raise
            ended = update.get("outcome")
            finished("completed", ended["reason"] if ended else "")
            return update

        return execute

    def _check_stop(self) -> None:
        reason = self.context.stop_reason()
        if reason == "shutdown":
            raise WorkflowPausedError
        if reason is not None:
            raise CancelledError

    def _transition(self, source: str, target: str, reason: str) -> Update:
        self.context.log.event("transition", {"source": source, "target": target, "reason": reason})
        return {"transitions": [Transition(source=source, target=target, reason=reason)]}

    # Nodes without a model of their own

    def check_plan(self, state: EngineeringState) -> Update:
        problems = validate_plan(Plan.model_validate(state["plan"]), self.context.workspace)
        if problems:
            if state["plan_attempts"] >= self.context.settings.max_plan_attempts:
                return outcome("failed", f"No valid plan: {problems[0]}")
            return {"plan_problems": problems} | self._transition(
                "plan_check", "planner", "; ".join(problems)
            )
        if self.context.settings.require_plan_approval:
            decision = Decision.model_validate(interrupt({"kind": "plan", "plan": state["plan"]}))
            if not decision.approved:
                # A comment asks for a different plan; a bare rejection ends the task.
                if decision.comment and (
                    state["plan_attempts"] < self.context.settings.max_plan_attempts
                ):
                    return {"plan_problems": [decision.comment]} | self._transition(
                        "plan_check", "planner", "changes requested"
                    )
                return outcome("rejected", decision.comment or "The plan was rejected.")
        return {"plan_problems": []} | self._transition("plan_check", "coder", "the plan is valid")

    def after_plan_check(self, state: EngineeringState) -> str:
        return "planner" if state.get("plan_problems") else "coder"

    def code(self, state: EngineeringState) -> Update:
        update = CodingAgent(self.context).run(state)
        status = update["coder"]["status"]
        if status == "refused":
            return update | outcome("refused", "The model declined to work on this task.")
        if status == "budget_exceeded":
            return update | outcome("budget_exceeded", update["coder"]["summary"])
        # Every other status, even "finished", is only a claim. The tester checks it.
        return update

    def decide(self, state: EngineeringState) -> Update:
        choice, reason = self.supervisor.decide(state)
        if choice == "stop":
            return self._transition("decide", "report", reason) | outcome("unverified", reason)
        if choice == "repair":
            return self._transition("decide", "debugger", reason)
        target = "documenter" if self._needs_documentation(state) else "verifier"
        return self._transition("decide", target, reason)

    def after_decision(self, state: EngineeringState) -> str:
        return state["transitions"][-1]["target"]

    def _needs_documentation(self, state: EngineeringState) -> bool:
        return (
            state["classification"]["needs_documentation"]
            and bool(self.context.changes())
            and any(is_documentation(path) for path in self.context.baseline.files())
        )

    def verify(self, state: EngineeringState) -> Update:
        result = verify(self.context, state)
        if not result["verified"]:
            return {"verification": result} | outcome("unverified", result["reason"])
        return {"verification": result}

    def approve(self, state: EngineeringState) -> Update:
        """Nothing leaves this machine without a decision by a person."""
        publisher = self.context.publisher
        if publisher is None:
            return outcome("finished", "The change is verified and in the workspace.")
        if not self.context.changes():
            return outcome("finished", "Verified; nothing had to be changed.")
        decision = Decision.model_validate(
            interrupt(
                {
                    "kind": "publish",
                    "action": publisher.describe(),
                    "verification": state["verification"],
                    "files": state["coder"]["files"],
                    "security_warnings": state["classification"].get("security_warnings", []),
                }
            )
        )
        if not decision.approved:
            return {"decision": decision.model_dump()} | outcome(
                "rejected", decision.comment or "Publishing was rejected."
            )
        return {"decision": decision.model_dump()} | self._transition(
            "approval", "publish", "approved"
        )

    def after_approval(self, state: EngineeringState) -> str:
        return "publish"

    def publish(self, state: EngineeringState) -> Update:
        # The approval covers the code that was verified, so anything else stops here.
        changes = self.context.changes()
        if self.context.code_fingerprint(changes) != state["reviewed_code"]:
            return outcome("unverified", "The workspace changed after it was verified.")
        publisher = self.context.publisher
        if publisher is None:
            return outcome("failed", "Publishing is not configured any more (no GitHub token).")
        publication = publisher.publish(dict(state), changes)
        self.context.log.event("published", publication)
        return {"publication": publication} | outcome("finished", "The change was published.")

    def report(self, state: EngineeringState) -> Update:
        ended = state.get("outcome") or Outcome(status="failed", reason="The workflow ended early.")
        return {"outcome": ended} | self._transition("workflow", ended["status"], ended["reason"])
