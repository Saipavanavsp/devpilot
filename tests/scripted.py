"""A scripted model and sandbox for testing the whole multi-agent workflow without a network."""

import json
from collections.abc import Callable
from typing import Any

from devpilot.providers.base import ModelTurn, ToolCall, ToolOutput
from devpilot.sandbox import CommandResult
from devpilot.usage import Usage

CLASSIFICATION = {
    "kind": "bugfix",
    "complexity": "moderate",
    "requirements": ["add returns the sum"],
    "search_queries": ["add numbers"],
    "needs_documentation": False,
}
RESEARCH = {
    "summary": "add subtracts.",
    "modification_points": [
        {"file": "calc.py", "symbol": "add", "reason": "it subtracts"},
        {"file": "../outside.py", "symbol": "", "reason": "made up"},
    ],
    "conventions": ["Functions have no docstrings."],
}
PLAN = {
    "steps": [
        {
            "id": 1,
            "title": "Fix add",
            "description": "Use +",
            "files": ["calc.py"],
            "depends_on": [],
        }
    ],
    "acceptance_criteria": ["add(2, 3) returns 5"],
    "risks": [],
    "estimated_complexity": "simple",
}
REVIEW = {
    "summary": "Correct.",
    "requirements_met": True,
    "missing_requirements": [],
    "comments": [],
}
DIAGNOSIS = {
    "root_cause": "add multiplies instead of adding",
    "fault": "code",
    "files": ["calc.py"],
    "instructions": "Use + in add.",
}

Turn = list[tuple[str, dict[str, Any]]]


class ScriptedConversation:
    def __init__(self, turns: list[Turn], on_send: Callable[[], None]) -> None:
        self.turns = turns
        self.on_send = on_send
        self.outputs: list[ToolOutput] = []

    def send(self) -> ModelTurn:
        self.on_send()
        calls = self.turns.pop(0) if self.turns else []
        return ModelTurn(
            text="",
            tool_calls=[ToolCall(f"c{n}", name, args) for n, (name, args) in enumerate(calls)],
            stop="tool_use" if calls else "end_turn",
            usage=Usage(input_tokens=100, output_tokens=10),
        )

    def add_tool_results(self, outputs: list[ToolOutput]) -> None:
        self.outputs += outputs

    def add_user_message(self, text: str) -> None:
        pass


class ScriptedProvider:
    """Answers structured requests by schema, and runs the tool turns queued for each agent.

    Every JSON answer and every list of turns is used in order; the last JSON answer repeats.
    """

    def __init__(self, **answers: list[Any]) -> None:
        self.json = {
            "requirements": answers.get("classification", [CLASSIFICATION]),
            "modification_points": answers.get("research", [RESEARCH]),
            "steps": answers.get("plan", [PLAN]),
            "comments": answers.get("review", [REVIEW]),
            "root_cause": answers.get("diagnosis", [DIAGNOSIS]),
        }
        self.turns: dict[str, list[list[Turn]]] = {
            name: list(answers.get(name, [])) for name in ("coder", "tester", "documenter")
        }
        self.prompts: list[str] = []
        self.messages: list[tuple[str, str]] = []
        self.conversations: list[ScriptedConversation] = []
        self.on_send: Callable[[], None] = lambda: None

    def complete_json(self, system: str, prompt: str, schema: dict[str, Any]) -> tuple[str, Usage]:
        self.prompts.append(prompt)
        key = next(key for key in self.json if key in schema["properties"])
        answers = self.json[key]
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, Exception):
            raise answer
        text = answer if isinstance(answer, str) else json.dumps(answer)
        return text, Usage(input_tokens=1000, output_tokens=100)

    def start(self, system: str, tools: list[dict[str, Any]], message: str) -> ScriptedConversation:
        agent = next(
            name
            for name, phrase in (
                ("tester", "testing agent of"),
                ("documenter", "documentation agent of"),
                ("coder", "coding agent of"),
            )
            if phrase in system
        )
        self.messages.append((agent, message))
        turns = self.turns[agent].pop(0) if self.turns[agent] else [[("finish", {"summary": "-"})]]
        conversation = ScriptedConversation(list(turns), self.on_send)
        self.conversations.append(conversation)
        return conversation


class WorkspaceSandbox:
    """Judges the workspace like a test run would, with a function instead of pytest."""

    def __init__(self, workspace, check) -> None:
        self.workspace = workspace
        self.check = check
        self.commands: list[str] = []
        self.entered = 0
        self.setup_report = None
        self._junit = ""

    def __enter__(self) -> "WorkspaceSandbox":
        self.entered += 1
        return self

    def __exit__(self, *_: object) -> None:
        self.entered -= 1

    def run(self, command: str, timeout: int | None = None) -> CommandResult:
        self.commands.append(command)
        if "-m pytest" in command:
            results: dict[str, str | None] = self.check(self.workspace)
            cases = "".join(
                f'<testcase classname="tests.t" name="{name}">'
                + (f'<failure message="{error}">{error}</failure>' if error else "")
                + "</testcase>"
                for name, error in results.items()
            )
            self._junit = f'<testsuites><testsuite time="0.1">{cases}</testsuite></testsuites>'
            failed = sum(error is not None for error in results.values())
            if not results:
                return CommandResult(5, "no tests ran in 0.01s")
            return CommandResult(
                int(failed > 0), f"{failed} failed, {len(results) - failed} passed in 0.1s"
            )
        if command.startswith("rm "):
            (self.workspace / command.removeprefix("rm ")).unlink()
            return CommandResult(0, "")
        if "junit.xml" in command:
            return CommandResult(0, self._junit)
        if "ruff" in command:
            return CommandResult(0, "[]")
        if "bandit" in command:
            return CommandResult(0, '{"results": []}')
        return CommandResult(1, "")
