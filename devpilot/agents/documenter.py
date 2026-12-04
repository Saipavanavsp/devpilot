"""Documenter: updates the project's documentation for a change that users will notice."""

from typing import Any

from devpilot.agents.base import SpecialistAgent
from devpilot.injection import fence
from devpilot.orchestration.context import is_documentation
from devpilot.orchestration.state import EngineeringState

SYSTEM = """You are the documentation agent of a software team. A change has been implemented, tested \
and reviewed. Update the project's documentation at /workspace to match it.

- Read the existing documentation first and keep its structure, tone and level of detail.
- Document only what the diff really does: usage, options, defaults and errors, with a short example \
if similar features have one. Never describe plans or invent features.
- If nothing needs to change, change nothing and say so.
- You can only write documentation files (.md, .rst, .txt). {network_note}
- Call finish with a one-sentence summary."""

MAX_DOCUMENTER_STEPS = 10


def documentation_only(path: str, content: str) -> str | None:
    return None if is_documentation(path) else "the documentation agent only writes documentation"


class DocumentationAgent(SpecialistAgent):
    name = "documenter"

    def run(self, state: EngineeringState) -> dict[str, Any]:
        before = self.context.code_fingerprint()
        message = (
            f"{self.task_section(state)}\n\n"
            f"{fence(self.context.changes().text(limit=20_000), 'diff')}"
        )
        result = self.run_tool_loop(
            SYSTEM,
            message,
            ["Read the documentation that covers this area", "Update it", "Finish"],
            max_steps=min(MAX_DOCUMENTER_STEPS, self.context.settings.max_steps),
            require_verified=False,
            allow_shell=False,
            write_policy=documentation_only,
        )
        files = [c.path for c in self.context.changes().files if is_documentation(c.path)]
        return {
            "documentation": {
                "status": result.status,
                "summary": result.summary,
                "files": files,
                "code_unchanged": before == self.context.code_fingerprint(),
            }
        }
