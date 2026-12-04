"""Incremental repository index."""

from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import delete, func, select

from devpilot.db import Database
from devpilot.db.models import Chunk, Document, Repository, utcnow
from devpilot.memory import refresh_memories
from devpilot.rag.chunking import CodeChunk, SourceFile, parse_file, scan_files
from devpilot.rag.embeddings import Embedder
from devpilot.rag.text import search_text

# Bumped when chunking or search text changes, so unchanged files are indexed again.
INDEX_FORMAT = 1
FILES_PER_BATCH = 25


class IndexingError(Exception):
    pass


@dataclass(frozen=True)
class IndexReport:
    index_version: int
    files: int
    chunks: int
    added: int
    updated: int
    removed: int
    unchanged: int
    stale_memories: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def embedding_text(chunk: CodeChunk) -> str:
    header = f"{chunk.path} {chunk.symbol or ''}".strip()
    return f"{header}\n{chunk.content}"


class RepositoryIndexer:
    def __init__(self, database: Database, embedder: Embedder) -> None:
        self.database = database
        self.embedder = embedder
        # Part of every chunk: vectors of different models are never compared with each other.
        self.model_key = f"{embedder.name}#{INDEX_FORMAT}"

    def index(
        self,
        repository_id: str,
        root: Path,
        *,
        commit: str | None = None,
        skip: frozenset[Path] = frozenset(),
        should_stop: Callable[[], bool] = lambda: False,
    ) -> IndexReport:
        """Process files whose content changed since the last run, and forget deleted ones."""
        with self.database.session() as session:
            repository = session.get(Repository, repository_id)
            if repository is None:
                raise IndexingError("Unknown repository")
            version = repository.index_version + 1
            rebuild = repository.embedding_model != self.model_key
            repository.index_status = "indexing"
            known = (
                {}
                if rebuild
                else {
                    path: sha
                    for path, sha in session.execute(
                        select(Document.path, Document.sha256).where(
                            Document.repository_id == repository_id
                        )
                    )
                }
            )
            if rebuild:
                session.execute(delete(Document).where(Document.repository_id == repository_id))
        try:
            return self._index(repository_id, root, version, known, commit, skip, should_stop)
        except Exception as exc:
            with self.database.session() as session:
                repository = session.get(Repository, repository_id)
                if repository is not None:
                    repository.index_status = "failed"
                    repository.index_error = f"{type(exc).__name__}: {exc}"[:1000]
            raise

    def _index(
        self,
        repository_id: str,
        root: Path,
        version: int,
        known: dict[str, str],
        commit: str | None,
        skip: frozenset[Path],
        should_stop: Callable[[], bool],
    ) -> IndexReport:
        seen: set[str] = set()
        languages: Counter[str] = Counter()
        added = updated = unchanged = 0
        batch: list[SourceFile] = []
        for source in scan_files(root, skip):
            if should_stop():
                raise IndexingError("Indexing was cancelled")
            seen.add(source.path)
            languages[source.language] += 1
            if known.get(source.path) == source.sha256:
                unchanged += 1
                continue
            if source.path in known:
                updated += 1
            else:
                added += 1
            batch.append(source)
            if len(batch) >= FILES_PER_BATCH:
                self._store(repository_id, batch, version)
                batch = []
        if batch:
            self._store(repository_id, batch, version)

        removed = sorted(set(known) - seen)
        with self.database.session() as session:
            for start in range(0, len(removed), 500):
                session.execute(
                    delete(Document).where(
                        Document.repository_id == repository_id,
                        Document.path.in_(removed[start : start + 500]),
                    )
                )
            chunk_count = session.scalar(
                select(func.count()).select_from(Chunk).where(Chunk.repository_id == repository_id)
            )
            stale = refresh_memories(session, repository_id)
            repository = session.get_one(Repository, repository_id)
            repository.index_version = version
            repository.index_status = "ready"
            repository.index_error = None
            repository.indexed_commit = commit
            repository.last_indexed_at = utcnow()
            repository.embedding_model = self.model_key
            repository.file_count = len(seen)
            repository.chunk_count = chunk_count or 0
            repository.languages = dict(languages.most_common())
        return IndexReport(
            version, len(seen), chunk_count or 0, added, updated, len(removed), unchanged, stale
        )

    def _store(self, repository_id: str, sources: list[SourceFile], version: int) -> None:
        parsed = [(source, parse_file(source)) for source in sources]
        chunks = [chunk for _, result in parsed for chunk in result.chunks]
        # The slow part, done outside the transaction.
        vectors: Any = (
            self.embedder.embed([embedding_text(chunk) for chunk in chunks]) if chunks else []
        )
        rows = iter(zip(chunks, vectors, strict=True))
        with self.database.session() as session:
            session.execute(
                delete(Document).where(
                    Document.repository_id == repository_id,
                    Document.path.in_([source.path for source in sources]),
                )
            )
            for source, result in parsed:
                modified = datetime.fromtimestamp(source.modified, UTC)
                document = Document(
                    repository_id=repository_id, path=source.path, sha256=source.sha256,
                    language=source.language, size=source.size, imports=result.imports,
                    index_version=version, modified_at=modified,
                )  # fmt: skip
                session.add(document)
                session.flush()
                for _ in result.chunks:
                    chunk, vector = next(rows)
                    session.add(
                        Chunk(
                            document_id=document.id, repository_id=repository_id, path=chunk.path,
                            symbol=chunk.symbol, kind=chunk.kind, language=chunk.language,
                            start_line=chunk.start_line, end_line=chunk.end_line,
                            content=chunk.content, content_hash=chunk.content_hash,
                            search_text=search_text(
                                chunk.path, chunk.symbol or "", chunk.symbol or "", chunk.content
                            ),
                            embedding=vector, embedding_model=self.model_key,
                            meta={"docstring": chunk.docstring} if chunk.docstring else {},
                            index_version=version, modified_at=modified,
                        )
                    )  # fmt: skip
