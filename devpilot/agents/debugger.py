"""Debugger: finds out why verification failed and tells the coder what to change."""

import re
from typing import Any

from devpilot.agents.base import SpecialistAgent, bullets
from devpilot.changes import read_text
from devpilot.injection import fence
from devpilot.orchestration.state import Diagnosis, EngineeringState
from devpilot.providers.structured import StructuredOutputError

SYSTEM = (
    "You are the debugging agent of a software team. Verification of a change failed. Work out the "
    "root cause from the failures, the diff and the source, and write instructions for the coding "
    "agent. Fix causes, not symptoms: never suggest special-casing a test's input, catching and "
    "ignoring an error, or weakening a test that existed before the task. If a test written during "
    "this task contradicts the task, the fault is new_test and the instructions say how to correct "
    "it. If the task and a test disagree, the task wins."
)
TRACE_FILE = re.compile(r"(?:^|[\s\"'(])((?:[\w.-]+/)*[\w.-]+\.py)(?::(\d+)|\", line (\d+))")
MAX_SOURCE_CHARS = 12_000


class DebuggingAgent(SpecialistAgent):
    name = "debugger"

    def run(self, state: EngineeringState) -> dict[str, Any]:
        tests = state["tests"]
        failures = tests["report"]["failures"]
        blocking = [f for f in state["review"]["findings"] if f["blocking"]]
        trace = "\n\n".join(
            f"{failure['test']}\n{failure['message']}\n{failure['trace']}"
            for failure in failures[:5]
        )
        changes = self.context.changes()
        files = self._files_in_trace(trace) + [f["file"] for f in blocking] + changes.paths
        prompt = "\n\n".join(
            [
                self.task_section(state),
                f"Acceptance criteria:\n{bullets(state['plan']['acceptance_criteria'])}",
                fence(changes.text(limit=20_000), "diff"),
                f"Tests: {len(failures)} failure(s). "
                f"Passed before the change and fail now: {', '.join(tests['regressions']) or 'none'}."
                f" Tests written during this task: "
                f"{', '.join(state.get('generated_tests') or []) or 'none'}.",
                fence(trace or tests["report"]["output"], "test output"),
                "Blocking review findings:\n"
                + fence(
                    bullets(
                        [
                            f"{f['file']}:{f['line'] or '?'} [{f['rule']}] {f['description']} "
                            f"Suggested: {f['suggested_fix']}"
                            for f in blocking
                        ]
                    ),
                    "review",
                ),
                fence(self._sources(files), "current source"),
            ]
        )
        previous = [r["root_cause"] for r in state.get("repairs") or []]
        if previous:
            prompt += f"\n\nEarlier diagnoses that did not solve it:\n{bullets(previous)}"
        try:
            diagnosis = self.ask(SYSTEM, prompt, Diagnosis)
        except StructuredOutputError:
            diagnosis = Diagnosis(
                root_cause="No diagnosis is available; work from the failures themselves.",
                fault="code",
                files=list(dict.fromkeys(files))[:5],
                instructions="Read the failing tests and findings, then fix their cause.",
            )
        return {
            "diagnosis": diagnosis.model_dump(),
            "iteration": state.get("iteration", 0) + 1,
            "repairs": [
                diagnosis.model_dump()
                | {
                    "failures": [f"{f['test']}: {f['message']}"[:300] for f in failures[:5]],
                    "findings": [f["description"][:300] for f in blocking[:5]],
                }
            ],
            "disputed": [f["id"] for f in blocking if f["source"] == "reviewer"],
        }

    def _files_in_trace(self, trace: str) -> list[str]:
        """Files of the repository that appear in a stack trace."""
        found = []
        for match in TRACE_FILE.finditer(trace):
            path = match.group(1).removeprefix("workspace/")
            if path not in found and (self.context.workspace / path).is_file():
                found.append(path)
        return found

    def _sources(self, paths: list[str]) -> str:
        parts: list[str] = []
        remaining = MAX_SOURCE_CHARS
        for path in dict.fromkeys(paths):
            target = (self.context.workspace / path).resolve()
            if not target.is_relative_to(self.context.workspace):
                continue
            text = read_text(target)
            if text is None or remaining <= 0:
                continue
            excerpt = text[:remaining]
            remaining -= len(excerpt)
            parts.append(f"=== {path}\n{excerpt}")
        return "\n\n".join(parts)
