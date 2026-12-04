import json
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from devpilot.config import Settings
from devpilot.providers import ModelTurn, Provider, ToolCall, ToolOutput
from devpilot.providers.managed import Budget
from devpilot.runlog import RunLog
from devpilot.sandbox import WORKDIR
from devpilot.tools import TOOL_SPECS, ToolExecutor, ToolResult
from devpilot.usage import Usage

SYSTEM_PROMPT = f"""You are DevPilot, an autonomous software engineer. The repository is mounted \
at {WORKDIR} and you change it only through your tools.

How to work:
- Explore the relevant code before changing it, and read a file before editing it.
- When several tool calls don't depend on each other (for example reading three files), make \
them all in the same response.
- Make focused changes that solve the task; don't refactor unrelated code.
- Commands run in an isolated Linux container with Python 3.12 and pytest. {{network_note}}
- Verify your work with run_tests. If tests fail, read the output, fix the cause and rerun them.
- Add or update tests for behaviour you change when the project has a test suite. Don't weaken \
or delete existing tests to make them pass.
- When the work is done, run the full suite with run_tests (no target), then call finish with a \
short summary of what changed and why. finish is rejected unless that full run passed after your \
last change. If you cannot make the tests pass, call finish again and explain why in the \
summary; the run is then reported as unverified and no pull request is opened."""

NETWORK_ON = "Network access is available for installing packages."
NETWORK_OFF = "There is no network access, so you cannot install packages."

NUDGE = (
    "You stopped without calling a tool. If the task is complete, run the full test suite with "
    "run_tests and call finish with a summary. Otherwise continue working."
)
NOT_VERIFIED = (
    "finish rejected: the full test suite has not passed since your last change. Run run_tests "
    "without a target, fix any failures, then call finish again. If the tests cannot pass, call "
    "finish once more and explain why; the run will be reported as unverified."
)
# Unverified finish calls allowed before the run ends as "unverified".
MAX_UNVERIFIED_FINISHES = 3
MALFORMED = "Your last tool call could not be parsed. Call the tool again with valid arguments."
CUT_OFF = (
    "Your response hit the output limit before you called a tool. Don't reason at length: "
    "call the next tool now."
)
TRUNCATED = (
    "Your response was cut off before this tool call was complete. "
    "Retry with smaller steps, e.g. write large files in parts."
)

REPEATED = (
    "\n[DevPilot: this exact call already failed before. Repeating it can't work. Use different "
    "arguments, or write the whole file with write_file.]"
)

LOGGED_TEXT_LIMIT = 1_000


@dataclass
class AgentResult:
    status: str
    summary: str
    steps: int
    usage: Usage
    cost_usd: float
    tests_passed: bool | None = None


def _clip(value: Any, limit: int = 300) -> Any:
    if isinstance(value, str) and len(value) > limit:
        return f"{value[:limit]}... [{len(value)} chars]"
    return value


class Agent:
    def __init__(
        self,
        provider: Provider,
        settings: Settings,
        tools: ToolExecutor,
        log: RunLog,
        usage: Usage | None = None,
        *,
        name: str = "agent",
        system_prompt: str | None = None,
        tool_specs: list[dict[str, Any]] | None = None,
        max_steps: int | None = None,
        budget: Budget | None = None,
        should_stop: Callable[[], bool] = lambda: False,
        require_verified: bool = True,
    ) -> None:
        self.provider = provider
        self.settings = settings
        self.tools = tools
        self.log = log
        self.usage = usage or Usage()
        self.name = name
        self.system_prompt = (system_prompt or SYSTEM_PROMPT).format(
            network_note=NETWORK_ON if settings.sandbox_network else NETWORK_OFF
        )
        self.tool_specs = TOOL_SPECS if tool_specs is None else tool_specs
        self.max_steps = max_steps or settings.max_steps
        # In a multi-agent task the managed provider records usage in a budget shared by all agents.
        self.budget = budget
        self.should_stop = should_stop
        # Off for agents whose job isn't to make the tests pass, such as the testing agent.
        self.require_verified = require_verified
        self._unverified_finishes = 0
        self._last_finish_summary = ""
        self._failed_calls: Counter[str] = Counter()

    @property
    def cost(self) -> float:
        if self.budget is not None:
            return self.budget.cost_usd
        return self.usage.cost(self.settings.price)

    def _over_budget(self) -> bool:
        if self.budget is not None:
            return self.budget.exceeded
        return (
            self.cost >= self.settings.max_cost_usd
            or self.usage.total_tokens >= self.settings.max_tokens
        )

    def run(self, task: str, plan: list[str]) -> AgentResult:
        plan_text = "\n".join(f"{i}. {step}" for i, step in enumerate(plan, start=1))
        conversation = self.provider.start(
            self.system_prompt,
            self.tool_specs,
            f"<task>\n{task}\n</task>\n\n<plan>\n{plan_text}\n</plan>",
        )
        nudged = False
        self._unverified_finishes = 0
        self._last_finish_summary = ""

        for step in range(1, self.max_steps + 1):
            if self.should_stop():
                return self._result("cancelled", "Stopped: the run was cancelled.", step - 1)
            if self._over_budget():
                return self._result("budget_exceeded", "Stopped: run budget exhausted.", step - 1)

            turn = conversation.send()
            self.usage.add(turn.usage)

            if turn.stop == "refusal":
                self._log_step(step, turn, [])
                return self._result("refused", "The model declined to continue.", step)

            if not turn.tool_calls:
                self._log_step(step, turn, [])
                if turn.stop == "malformed":
                    conversation.add_user_message(MALFORMED)
                    continue
                if turn.stop == "max_tokens":
                    # Cut off mid-reasoning, not a decision to stop; the step limit bounds this.
                    conversation.add_user_message(CUT_OFF)
                    continue
                if nudged:
                    # Only a verified finish call counts as success.
                    return self._result("stopped", turn.text or "Agent stopped.", step)
                nudged = True
                conversation.add_user_message(NUDGE)
                continue

            outputs = self._run_tools(turn)
            conversation.add_tool_results(outputs)
            self._log_step(step, turn, outputs)

            finished = next(
                (o for o in outputs if o.call.name == "finish" and not o.is_error), None
            )
            if finished is not None:
                return self._result("finished", finished.content, step)
            if self._unverified_finishes >= MAX_UNVERIFIED_FINISHES:
                summary = self._last_finish_summary or "Finished without passing tests."
                return self._result("unverified", summary, step)

        return self._result("max_steps", f"Stopped after {self.max_steps} steps.", self.max_steps)

    def _run_tools(self, turn: ModelTurn) -> list[ToolOutput]:
        outputs: list[ToolOutput] = []
        for call in turn.tool_calls:
            if turn.stop == "max_tokens" and call is turn.tool_calls[-1]:
                # The response hit the output limit, so the last tool input may be cut off.
                result = ToolResult(TRUNCATED, is_error=True)
            elif call.name == "finish":
                result = self._finish(call)
            else:
                result = self._execute(call)
            outputs.append(ToolOutput(call=call, content=result.content, is_error=result.is_error))
        return outputs

    def _execute(self, call: ToolCall) -> ToolResult:
        """Run a tool, and tell a model that repeats a failing call to try something else."""
        result = self.tools.execute(call.name, call.arguments)
        if not result.is_error:
            return result
        key = json.dumps([call.name, call.arguments], sort_keys=True, default=str)
        self._failed_calls[key] += 1
        if self._failed_calls[key] > 1:
            return ToolResult(result.content + REPEATED, is_error=True)
        return result

    def _finish(self, call: ToolCall) -> ToolResult:
        """Accept finish only after the full test suite passed on the current code."""
        result = self.tools.execute(call.name, call.arguments)
        if result.is_error or not self.require_verified or self.tools.tests_verified():
            return result
        self._unverified_finishes += 1
        self._last_finish_summary = result.content
        return ToolResult(NOT_VERIFIED, is_error=True)

    def _log_step(self, step: int, turn: ModelTurn, outputs: list[ToolOutput]) -> None:
        self.log.add_step(
            {
                "step": step,
                "agent": self.name,
                "thought": _clip(turn.text, LOGGED_TEXT_LIMIT),
                "tool_calls": [self._loggable_call(o.call, o) for o in outputs],
                "tokens": turn.usage.to_dict(),
                "cost_so_far_usd": round(self.cost, 4),
            }
        )

    @staticmethod
    def _loggable_call(call: ToolCall, output: ToolOutput) -> dict[str, Any]:
        return {
            "tool": call.name,
            "input": {key: _clip(value) for key, value in call.arguments.items()},
            "result": _clip(output.content, LOGGED_TEXT_LIMIT),
            "is_error": output.is_error,
        }

    def _result(self, status: str, summary: str, steps: int) -> AgentResult:
        return AgentResult(
            status=status,
            summary=summary,
            steps=steps,
            usage=self.usage,
            cost_usd=self.cost,
            tests_passed=self.tools.tests_passed,
        )
