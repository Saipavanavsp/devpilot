"""Engineering memory: what earlier tasks in the same repository taught DevPilot.

A memory points at the code it describes by content hash. When indexing finds that the code is gone
or different, the memory becomes stale and is no longer given to agents; if the code comes back
(for example when the pull request is merged), it becomes active again.
"""

import hashlib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from devpilot.db import Database
from devpilot.db.models import Chunk, Memory, Repository
from devpilot.rag.embeddings import Embedder
from devpilot.rag.text import search_terms, search_text
from devpilot.secretscan import redact

KINDS = ("solved_issue", "convention", "build_problem", "test_failure", "verified_solution")
MAX_CONTENT = 4_000
MAX_PER_REPOSITORY = 1_000


@dataclass(frozen=True)
class NewMemory:
    kind: str
    title: str
    content: str
    evidence: dict[str, Any]


def refresh_memories(session: Session, repository_id: str) -> int:
    """Recompute which memories still match the indexed code. Returns the number of stale ones."""
    memories = list(session.scalars(select(Memory).where(Memory.repository_id == repository_id)))
    wanted = {
        chunk["content_hash"] for memory in memories for chunk in memory.evidence.get("chunks", [])
    }
    present: set[str] = set()
    hashes = sorted(wanted)
    for start in range(0, len(hashes), 500):
        present.update(
            session.scalars(
                select(Chunk.content_hash).where(
                    Chunk.repository_id == repository_id,
                    Chunk.content_hash.in_(hashes[start : start + 500]),
                )
            )
        )
    stale = 0
    for memory in memories:
        chunks = memory.evidence.get("chunks", [])
        current = all(chunk["content_hash"] in present for chunk in chunks)
        memory.status = "active" if current else "stale"
        stale += not current
    return stale


class MemoryStore:
    """Memories of one repository. Every query is restricted to its id."""

    def __init__(self, database: Database, embedder: Embedder, repository_id: str) -> None:
        self.database = database
        self.embedder = embedder
        self.repository_id = repository_id

    def remember(self, memories: Sequence[NewMemory]) -> list[str]:
        """Store memories without credentials. Repeating a known one refreshes it."""
        if not memories:
            return []
        prepared = []
        for memory in memories:
            if memory.kind not in KINDS:
                raise ValueError(f"Unknown memory kind: {memory.kind}")
            title = redact(memory.title)[:300]
            content = redact(memory.content)[:MAX_CONTENT]
            prepared.append((memory, title, content))
        vectors = self.embedder.embed([f"{title}\n{content}" for _, title, content in prepared])
        ids: list[str] = []
        with self.database.session() as session:
            version = session.get_one(Repository, self.repository_id).index_version
            for (memory, title, content), vector in zip(prepared, vectors, strict=True):
                fingerprint = hashlib.sha256(f"{memory.kind}\0{title}".encode()).hexdigest()
                row = session.scalar(
                    select(Memory).where(
                        Memory.repository_id == self.repository_id,
                        Memory.fingerprint == fingerprint,
                    )
                )
                if row is None:
                    row = Memory(
                        repository_id=self.repository_id, kind=memory.kind, fingerprint=fingerprint
                    )
                    session.add(row)
                row.title, row.content = title, content
                row.search_text = search_text(title, content)
                row.embedding, row.embedding_model = vector, self.embedder.name
                row.evidence, row.index_version = memory.evidence, version
                row.status = "active"
                session.flush()
                ids.append(row.id)
            self._trim(session)
        return ids

    def _trim(self, session: Session) -> None:
        extra = list(
            session.scalars(
                select(Memory.id)
                .where(Memory.repository_id == self.repository_id)
                .order_by(Memory.updated_at.desc())
                .offset(MAX_PER_REPOSITORY)
            )
        )
        if extra:
            session.execute(delete(Memory).where(Memory.id.in_(extra)))

    def search(self, query: str, *, limit: int = 5, include_stale: bool = False) -> list[Memory]:
        statement = select(Memory).where(Memory.repository_id == self.repository_id)
        if not include_stale:
            statement = statement.where(Memory.status == "active")
        with self.database.session() as session:
            memories = list(session.scalars(statement))
        terms = set(search_terms(query))
        if not memories or not terms:
            return []
        vector = self.embedder.embed([query], query=True)[0]
        scored = []
        for memory in memories:
            words = set(memory.search_text.split())
            overlap = len(terms & words) / len(terms)
            similarity = 0.0
            if memory.embedding_model == self.embedder.name and memory.embedding is not None:
                similarity = float(np.dot(memory.embedding, vector))
            # A memory that shares no words with the task and isn't clearly similar is noise.
            if overlap >= 0.1 or similarity >= 0.6:
                scored.append((overlap + similarity, memory))
        scored.sort(key=lambda item: -item[0])
        return [memory for _, memory in scored[:limit]]

    def chunk_evidence(self, paths: Iterable[str], limit: int = 40) -> list[dict[str, Any]]:
        """Hashes of the indexed code in these files, to tie a memory to a version of the code."""
        with self.database.session() as session:
            rows = session.execute(
                select(Chunk.path, Chunk.symbol, Chunk.content_hash)
                .where(
                    Chunk.repository_id == self.repository_id,
                    Chunk.path.in_(list(paths)),
                    Chunk.symbol.is_not(None),
                )
                .order_by(Chunk.path, Chunk.start_line)
                .limit(limit)
            ).all()
        return [{"path": p, "symbol": s, "content_hash": h} for p, s, h in rows]

    def delete(self, memory_id: str) -> bool:
        with self.database.session() as session:
            memory = session.get(Memory, memory_id)
            if memory is None or memory.repository_id != self.repository_id:
                return False
            session.delete(memory)
        return True


def describe_memories(memories: Sequence[Memory]) -> str:
    return "\n\n".join(f"[{memory.kind}] {memory.title}\n{memory.content}" for memory in memories)
