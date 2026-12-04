"""What the agents of one task work with: models, files, sandbox, index, memory and log."""

import hashlib
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from devpilot.changes import Baseline, ChangeSet, read_text
from devpilot.config import Settings
from devpilot.memory import MemoryStore
from devpilot.providers.managed import ManagedProvider
from devpilot.rag.index import RepositoryIndexer
from devpilot.rag.retrieval import Retriever, SearchFilter, SearchHit
from devpilot.review import StaticReviewer
from devpilot.runlog import RunLog
from devpilot.sandbox import Sandbox
from devpilot.tools import TOOL_SPECS, ToolError, ToolExecutor, ToolResult, WritePolicy

logger = logging.getLogger(__name__)

DOC_SUFFIXES = (".md", ".rst", ".txt")
MAX_SEARCH_RESULTS = 6
SEARCH_RESULT_TOKENS = 2_500

SEARCH_TOOL: dict[str, Any] = {
    "name": "search_code",
    "description": "Search the repository by meaning and by words. Returns excerpts with file, line "
    "range and symbol. Use it to find where something is implemented or used.",
    "input_schema": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "What to look for, e.g. 'parse dates'."},
            "path_prefix": {"type": "string", "description": "Only search below this directory."},
        },
        "required": ["query"],
    },
}


class Publisher(Protocol):
    """Performs the external action that needs approval, such as opening a pull request."""

    def describe(self) -> dict[str, Any]: ...

    def publish(self, report: dict[str, Any], changes: ChangeSet) -> dict[str, Any]: ...


def is_documentation(path: str) -> bool:
    name = path.rsplit("/", 1)[-1].lower()
    if name.startswith("requirements") or name == "cmakelists.txt":
        return False
    return name.endswith(DOC_SUFFIXES)


@dataclass
class RunContext:
    task_id: str
    settings: Settings
    workspace: Path
    sandbox: Sandbox
    open_sandbox: Callable[[Path], Any]
    provider: ManagedProvider
    baseline: Baseline
    retriever: Retriever
    indexer: RepositoryIndexer
    memory: MemoryStore
    log: RunLog
    publisher: Publisher | None = None
    # None while the task may go on; otherwise "cancel" (by a user) or "shutdown" (of the worker).
    stop_reason: Callable[[], str | None] = lambda: None
    untrusted_task: bool = False
    skip: frozenset[Path] = field(default_factory=frozenset)

    def should_stop(self) -> bool:
        return self.stop_reason() is not None

    @property
    def environment(self) -> str | None:
        """What dependency setup did, for the agents; None if there was nothing to install."""
        return getattr(self.sandbox, "setup_report", None)

    def index(self) -> dict[str, Any]:
        """Bring the index up to date with the workspace; only changed files are processed."""
        report = self.indexer.index(
            self.retriever.repository_id,
            self.workspace,
            skip=self.skip,
            should_stop=self.should_stop,
        )
        return report.to_dict()

    def search(self, queries: list[str], limit: int = 10) -> list[SearchHit]:
        """Search several phrasings, keeping the best rank of every excerpt."""
        best: dict[str, SearchHit] = {}
        for query in queries:
            for hit in self.retriever.search(query, limit=limit):
                if hit.chunk_id not in best or hit.score > best[hit.chunk_id].score:
                    best[hit.chunk_id] = hit
        hits = sorted(best.values(), key=lambda hit: (-hit.score, hit.path, hit.start_line))[:limit]
        self.log.event(
            "retrieval",
            {
                "queries": queries,
                "results": [hit.to_dict(content=False) for hit in hits],
            },
        )
        return hits

    def changes(self) -> ChangeSet:
        return self.baseline.changes()

    def code_fingerprint(self, changes: ChangeSet | None = None) -> str:
        """Hash of every changed file that isn't documentation."""
        digest = hashlib.sha256()
        for change in (changes or self.changes()).files:
            if not is_documentation(change.path):
                text = read_text(self.workspace / change.path)
                digest.update(f"{change.path}\0{change.status}\0{text}\n".encode())
        return digest.hexdigest()

    def static_reviewer(self) -> StaticReviewer:
        return StaticReviewer(
            self.sandbox,
            self.baseline,
            block_severity=self.settings.block_severity,
            audit_dependencies=self.settings.audit_dependencies,
            timeout=self.settings.command_timeout,
        )

    def tools(
        self, write_policy: WritePolicy | None = None, *, allow_shell: bool = True
    ) -> ToolExecutor:
        def search_code(query: str, path_prefix: str | None = None) -> ToolResult:
            if executor.changed:
                self.index()
                executor.changed = False
            return self._search_code(query, path_prefix)

        executor = ToolExecutor(
            self.workspace,
            self.sandbox,
            command_timeout=self.settings.command_timeout,
            untracked_dirs=self.skip,
            write_policy=write_policy,
            extra_handlers={"search_code": search_code},
        )
        if not allow_shell:
            # Not offering the tool isn't enough: a model can call it anyway.
            executor.disable("run_command")
        return executor

    def tool_specs(self, *, allow_shell: bool = True) -> list[dict[str, Any]]:
        """Without the shell, the write policy of an agent can't be bypassed."""
        specs = [spec for spec in TOOL_SPECS if allow_shell or spec["name"] != "run_command"]
        return [*specs[:-1], SEARCH_TOOL, specs[-1]]

    def _search_code(self, query: str, path_prefix: str | None) -> ToolResult:
        if not isinstance(query, str) or not query.strip():
            raise ToolError("query must be a non-empty string")
        prefix = (path_prefix or "").removeprefix("/workspace").strip("./") or None
        hits = self.retriever.search(
            query, limit=MAX_SEARCH_RESULTS, where=SearchFilter(path_prefix=prefix)
        )
        if not hits:
            return ToolResult("No matches.")
        return ToolResult(self.retriever.build_context(hits, SEARCH_RESULT_TOKENS))
