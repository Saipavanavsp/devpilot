"""Hybrid search over the repository index, with ranking, deduplication and a token budget."""

import math
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from typing import Any

import numpy as np
from sqlalchemy import Float, Select, func, literal_column, select

from devpilot.db import Database
from devpilot.db.models import Chunk, Document
from devpilot.rag.embeddings import Embedder
from devpilot.rag.index import INDEX_FORMAT
from devpilot.rag.text import estimate_tokens, search_terms

CANDIDATES = 40
RRF_K = 60  # the usual constant for reciprocal rank fusion
SYMBOL_BOOST = 0.02
TEST_PENALTY = 0.004
BM25_K1 = 1.5
BM25_B = 0.75
MAX_QUERY_TERMS = 60


@dataclass(frozen=True)
class SearchHit:
    chunk_id: str
    path: str
    symbol: str | None
    kind: str
    language: str
    start_line: int
    end_line: int
    content: str
    score: float
    matched_by: tuple[str, ...]
    index_version: int

    @property
    def citation(self) -> str:
        return f"{self.path}:{self.start_line}-{self.end_line}"

    def to_dict(self, *, content: bool = True) -> dict[str, Any]:
        data = asdict(self) | {"citation": self.citation}
        if not content:
            data.pop("content")
        return data


@dataclass(frozen=True)
class SearchFilter:
    path_prefix: str | None = None
    language: str | None = None
    kinds: tuple[str, ...] = ()


class Retriever:
    """Searches one repository. Every query is restricted to its id, so tenants never mix."""

    def __init__(self, database: Database, embedder: Embedder, repository_id: str) -> None:
        self.database = database
        self.embedder = embedder
        self.repository_id = repository_id
        self.model_key = f"{embedder.name}#{INDEX_FORMAT}"

    def search(
        self,
        query: str,
        *,
        limit: int = 8,
        mode: str = "hybrid",
        where: SearchFilter | None = None,
    ) -> list[SearchHit]:
        """mode is hybrid, semantic or keyword."""
        where = where or SearchFilter()
        rankings: dict[str, list[Chunk]] = {}
        if mode in {"hybrid", "semantic"}:
            rankings["semantic"] = self._semantic(query, where)
        if mode in {"hybrid", "keyword"}:
            rankings["keyword"] = self._keyword(query, where)
        return self._fuse(query, rankings)[:limit]

    def _scope(self, where: SearchFilter) -> Select[tuple[Chunk]]:
        statement = select(Chunk).where(Chunk.repository_id == self.repository_id)
        if where.path_prefix:
            statement = statement.where(Chunk.path.startswith(where.path_prefix, autoescape=True))
        if where.language:
            statement = statement.where(Chunk.language == where.language)
        if where.kinds:
            statement = statement.where(Chunk.kind.in_(where.kinds))
        return statement

    def _semantic(self, query: str, where: SearchFilter) -> list[Chunk]:
        vector = self.embedder.embed([query], query=True)[0]
        if not vector.any():
            return []
        statement = self._scope(where).where(Chunk.embedding_model == self.model_key)
        with self.database.session() as session:
            if self.database.is_postgres:
                # Exact search within one repository; see docs/RAG_ARCHITECTURE.md on scaling.
                distance = Chunk.embedding.op("<=>", return_type=Float)(vector)
                return list(session.scalars(statement.order_by(distance).limit(CANDIDATES)))
            chunks = [c for c in session.scalars(statement) if c.embedding is not None]
        if not chunks:
            return []
        scores = np.stack([chunk.embedding for chunk in chunks]) @ vector
        return [chunks[i] for i in np.argsort(-scores, kind="stable")[:CANDIDATES]]

    def _keyword(self, query: str, where: SearchFilter) -> list[Chunk]:
        terms = list(dict.fromkeys(search_terms(query)))[:MAX_QUERY_TERMS]
        if not terms:
            return []
        statement = self._scope(where)
        with self.database.session() as session:
            if self.database.is_postgres:
                # Terms contain only lower-case letters and digits, so they can't alter the query.
                tsquery = func.to_tsquery(literal_column("'simple'"), " | ".join(terms))
                document = func.to_tsvector(literal_column("'simple'"), Chunk.search_text)
                # Enough matches for BM25 to rank well without reading the whole repository.
                statement = (
                    statement.where(document.op("@@")(tsquery))
                    .order_by(func.ts_rank_cd(document, tsquery, 1).desc())
                    .limit(CANDIDATES * 5)
                )
            chunks = list(session.scalars(statement))
        return bm25(terms, chunks)[:CANDIDATES]

    def _fuse(self, query: str, rankings: dict[str, list[Chunk]]) -> list[SearchHit]:
        """Reciprocal rank fusion, then small corrections for exact names and test files."""
        scores: dict[str, float] = {}
        matched: dict[str, list[str]] = {}
        chunks: dict[str, Chunk] = {}
        for method, ranking in rankings.items():
            for rank, chunk in enumerate(ranking):
                chunks[chunk.id] = chunk
                scores[chunk.id] = scores.get(chunk.id, 0.0) + 1 / (RRF_K + rank + 1)
                matched.setdefault(chunk.id, []).append(method)
        query_terms = set(search_terms(query))
        wants_tests = "test" in query_terms or "tests" in query_terms
        for chunk_id, chunk in chunks.items():
            name = (chunk.symbol or "").rsplit(".", 1)[-1].replace("_", "").lower()
            if len(name) > 3 and name in query_terms and chunk.kind != "section":
                scores[chunk_id] += SYMBOL_BOOST
            if not wants_tests and is_test_path(chunk.path):
                scores[chunk_id] -= TEST_PENALTY
        ordered = sorted(chunks.values(), key=lambda c: (-scores[c.id], c.path, c.start_line))
        return [
            SearchHit(
                chunk.id, chunk.path, chunk.symbol, chunk.kind, chunk.language, chunk.start_line,
                chunk.end_line, chunk.content, round(scores[chunk.id], 5),
                tuple(matched[chunk.id]), chunk.index_version,
            )
            for chunk in deduplicate(ordered)
        ]  # fmt: skip

    def dependents(self, paths: Iterable[str]) -> dict[str, list[str]]:
        """Which indexed Python files import each of these files."""
        modules = {path: module_names(path) for path in paths if path.endswith(".py")}
        if not modules:
            return {}
        with self.database.session() as session:
            documents = session.execute(
                select(Document.path, Document.imports).where(
                    Document.repository_id == self.repository_id, Document.language == "python"
                )
            ).all()
        return {
            path: sorted(
                other for other, imports in documents if other != path and names & set(imports)
            )
            for path, names in modules.items()
        }

    def build_context(self, hits: Sequence[SearchHit], token_budget: int) -> str:
        return build_context(hits, token_budget)


def is_test_path(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return (
        name.startswith("test_")
        or name.endswith(("_test.py", ".test.ts", ".test.tsx", ".test.js", ".spec.ts", ".spec.js"))
        or name == "conftest.py"
        or any(part in {"tests", "test", "__tests__"} for part in path.split("/")[:-1])
    )


def module_names(path: str) -> set[str]:
    """Dotted names a file may be imported as, with and without a src/ prefix."""
    parts = path.removesuffix(".py").split("/")
    if parts[-1] == "__init__":
        parts = parts[:-1]
    names = {".".join(parts)}
    if len(parts) > 1 and parts[0] in {"src", "lib"}:
        names.add(".".join(parts[1:]))
    return names - {""}


def bm25(terms: Sequence[str], chunks: Sequence[Chunk]) -> list[Chunk]:
    if not chunks:
        return []
    counts = [Counter(chunk.search_text.split()) for chunk in chunks]
    lengths = [sum(count.values()) for count in counts]
    average = sum(lengths) / len(lengths) or 1.0
    frequency = {term: sum(term in count for count in counts) for term in terms}
    scored = []
    for chunk, count, length in zip(chunks, counts, lengths, strict=True):
        score = 0.0
        for term in terms:
            occurrences = count.get(term, 0)
            if occurrences:
                idf = math.log(1 + (len(chunks) - frequency[term] + 0.5) / (frequency[term] + 0.5))
                weight = BM25_K1 * (1 - BM25_B + BM25_B * length / average)
                score += idf * occurrences * (BM25_K1 + 1) / (occurrences + weight)
        if score > 0:
            scored.append((score, chunk))
    scored.sort(key=lambda item: (-item[0], item[1].path, item[1].start_line))
    return [chunk for _, chunk in scored]


def deduplicate(chunks: Iterable[Chunk]) -> list[Chunk]:
    """Drop copies of the same content and chunks mostly covered by a better-ranked one."""
    kept: list[Chunk] = []
    hashes: set[str] = set()
    for chunk in chunks:
        if chunk.content_hash in hashes:
            continue
        length = chunk.end_line - chunk.start_line + 1
        covered = any(
            other.path == chunk.path
            and min(other.end_line, chunk.end_line) - max(other.start_line, chunk.start_line) + 1
            > length / 2
            for other in kept
        )
        if not covered:
            kept.append(chunk)
            hashes.add(chunk.content_hash)
    return kept


def build_context(hits: Sequence[SearchHit], token_budget: int) -> str:
    """Excerpts with citations, best first, within the budget. Long ones are cut short."""
    parts: list[str] = []
    remaining = token_budget
    for hit in hits:
        label = f" ({hit.symbol})" if hit.symbol else ""
        numbered = [
            f"{number}| {line}"
            for number, line in enumerate(hit.content.split("\n"), start=hit.start_line)
        ]
        header = f"[{hit.citation}]{label}"
        while numbered and estimate_tokens("\n".join([header, *numbered])) > remaining:
            numbered = numbered[: len(numbered) * 3 // 4]
        if len(numbered) < min(3, hit.end_line - hit.start_line + 1):
            break
        excerpt = "\n".join([header, *numbered])
        remaining -= estimate_tokens(excerpt)
        parts.append(excerpt)
    return "\n\n".join(parts)
