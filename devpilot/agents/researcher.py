"""Researcher: finds the code that matters and says where the change belongs."""

from typing import Any

from devpilot.agents.base import SpecialistAgent, bullets
from devpilot.injection import fence
from devpilot.memory import describe_memories
from devpilot.orchestration.state import EngineeringState, ModificationPoint, Research
from devpilot.providers.structured import StructuredOutputError

SYSTEM = (
    "You are the research agent of a software team. You get a task and excerpts of the repository "
    "with file names and line numbers. Explain how the relevant code works now and which files and "
    "functions have to change. Name only files that appear in the excerpts or the file list. List "
    "conventions you can actually see in the excerpts, such as naming, error handling and test "
    "style."
)
MAX_FILES_LISTED = 150


class ResearchAgent(SpecialistAgent):
    name = "researcher"

    def run(self, state: EngineeringState) -> dict[str, Any]:
        context = self.context
        index = context.index()
        classification = state["classification"]
        hits = context.search([state["task"][:2_000], *classification["search_queries"]])
        excerpts = context.retriever.build_context(hits, context.settings.retrieval_token_budget)
        memories = context.memory.search(state["task"][:2_000], limit=4)

        if classification["complexity"] in {"trivial", "simple"}:
            # The excerpts say enough; a summary by a model would only add cost and mistakes.
            research = self._from_hits(hits)
        else:
            research = self._summarise(state, excerpts, hits)
        research.modification_points = [
            point
            for point in research.modification_points
            if (context.workspace / point.file).resolve().is_relative_to(context.workspace)
            and (context.workspace / point.file).is_file()
        ]
        files = list(dict.fromkeys(point.file for point in research.modification_points))
        dependents = {
            path: users for path, users in context.retriever.dependents(files).items() if users
        }
        return {
            "research": research.model_dump()
            | {
                "citations": [hit.to_dict(content=False) for hit in hits],
                "dependents": dependents,
                "memories": [{"id": m.id, "kind": m.kind, "title": m.title} for m in memories],
                "index": index,
            },
            "context": "\n\n".join(
                part
                for part in (
                    fence(excerpts, "repository excerpts") if excerpts else "",
                    "What was learned in earlier tasks here:\n"
                    + fence(describe_memories(memories), "engineering memory")
                    if memories
                    else "",
                )
                if part
            ),
        }

    @staticmethod
    def _from_hits(hits: list[Any]) -> Research:
        return Research(
            summary="See the excerpts.",
            modification_points=[
                ModificationPoint(file=hit.path, symbol=hit.symbol or "", reason="matches the task")
                for hit in hits[:4]
                if hit.kind != "section"
            ],
            conventions=[],
        )

    def _summarise(self, state: EngineeringState, excerpts: str, hits: list[Any]) -> Research:
        files = self.context.tools().list_files().content.splitlines()[:MAX_FILES_LISTED]
        prompt = (
            f"{self.task_section(state)}\n\n<requirements>\n"
            f"{bullets(state['classification']['requirements'])}\n</requirements>\n\n"
            f"<files>\n{chr(10).join(files)}\n</files>\n\n{fence(excerpts, 'repository excerpts')}"
        )
        try:
            return self.ask(SYSTEM, prompt, Research)
        except StructuredOutputError:
            return self._from_hits(hits)
