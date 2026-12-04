import os
from pathlib import Path

import numpy as np
import pytest
from sqlalchemy import select

from devpilot.config import ConfigError, Settings
from devpilot.db.models import Chunk, Memory, Organisation, Repository
from devpilot.memory import MemoryStore, NewMemory
from devpilot.rag.chunking import parse_file, scan_files
from devpilot.rag.embeddings import (
    EmbeddingError,
    GeminiEmbedder,
    HashEmbedder,
    OllamaEmbedder,
    make_embedder,
)
from devpilot.rag.index import RepositoryIndexer
from devpilot.rag.retrieval import Retriever, SearchFilter, build_context, module_names
from devpilot.rag.text import search_terms

BILLING = '''"""Invoices."""
import math

from shop.tax import vat_rate

ROUNDING = 2


class InvoiceCalculator:
    """Adds up invoice lines."""

    def total(self, lines):
        return round(sum(lines) * (1 + vat_rate()), ROUNDING)


def apply_discount(price, percent):
    """Reduce a price by a percentage."""
    return price * (100 - percent) / 100
'''


@pytest.fixture
def repo(tmp_path) -> Path:
    root = tmp_path / "repo"
    files = {
        "shop/__init__.py": "",
        "shop/billing.py": BILLING,
        "shop/tax.py": "def vat_rate():\n    return 0.2\n",
        "shop/users.py": "def find_user(email):\n    '''Look up an account by email.'''\n",
        "tests/test_billing.py": "from shop.billing import apply_discount\n\n\n"
        "def test_apply_discount():\n    assert apply_discount(100, 10) == 90\n",
        "README.md": "# Shop\n\nIntro.\n\n## Deployment\n\nRun the deploy script.\n",
        ".env": "PASSWORD=hunter2hunter2\n",
        "node_modules/x/index.js": "function apply_discount() {}\n",
        "package-lock.json": "{}",
    }
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    (root / "shop" / "blob.py").write_bytes(b"\0\1\2")
    return root


def add_repository(database, name="o/r") -> str:
    with database.session() as session:
        org = Organisation(name="Org")
        session.add(org)
        session.flush()
        repository = Repository(org_id=org.id, kind="github", full_name=name)
        session.add(repository)
        session.flush()
        return repository.id


def test_scan_skips_secrets_binaries_and_generated_files(repo):
    paths = {source.path for source in scan_files(repo)}

    assert paths == {
        "shop/__init__.py", "shop/billing.py", "shop/tax.py", "shop/users.py",
        "tests/test_billing.py", "README.md",
    }  # fmt: skip


def test_python_chunks_have_symbols_and_exact_line_ranges(repo):
    source = next(s for s in scan_files(repo) if s.path == "shop/billing.py")

    parsed = parse_file(source)

    by_symbol = {chunk.symbol: chunk for chunk in parsed.chunks if chunk.symbol}
    assert set(by_symbol) == {"InvoiceCalculator", "apply_discount"}
    lines = BILLING.split("\n")
    for chunk in parsed.chunks:
        assert chunk.content == "\n".join(lines[chunk.start_line - 1 : chunk.end_line])
    assert by_symbol["apply_discount"].docstring == "Reduce a price by a percentage."
    assert {"math", "shop.tax", "shop.tax.vat_rate"} <= set(parsed.imports)


def test_long_classes_are_split_into_methods(tmp_path):
    body = "".join(
        f"    def method_{n}(self):\n" + "        x = 1\n" * 30 + "        return x\n\n"
        for n in range(6)
    )
    (tmp_path / "big.py").write_text(f"class Big:\n    size = 1\n\n{body}")

    parsed = parse_file(next(scan_files(tmp_path)))

    assert [c.symbol for c in parsed.chunks if c.kind == "method"] == [
        f"Big.method_{n}" for n in range(6)
    ]
    header = next(c for c in parsed.chunks if c.symbol == "Big")
    assert header.end_line < 5


def test_invalid_python_and_markdown_are_still_indexed(tmp_path):
    (tmp_path / "broken.py").write_text("def broken(:\n    pass\n")
    (tmp_path / "doc.md").write_text(
        "# One\n\ntext\n\n```\n# not a heading\n```\n\n## Two\n\nmore\n"
    )

    parsed = {source.path: parse_file(source) for source in scan_files(tmp_path)}

    assert parsed["broken.py"].chunks[0].kind == "block"
    assert [c.symbol for c in parsed["doc.md"].chunks] == ["One", "Two"]


def test_credentials_in_source_are_redacted_before_storage(tmp_path):
    token = "ghp_" + "a" * 36
    (tmp_path / "config.py").write_text(f'TOKEN = "{token}"\n')

    parsed = parse_file(next(scan_files(tmp_path)))

    assert token not in parsed.chunks[0].content
    assert "[REDACTED]" in parsed.chunks[0].content


def test_search_terms_split_identifiers():
    assert search_terms("apply_discount HTTPServerError") == [
        "applydiscount", "apply", "discount", "httpservererror", "http", "server", "error",
    ]  # fmt: skip


def test_index_and_hybrid_search_return_citations(database, repo):
    repository_id = add_repository(database)
    report = RepositoryIndexer(database, HashEmbedder()).index(repository_id, repo, commit="abc")

    assert (report.added, report.updated, report.files) == (6, 0, 6)
    retriever = Retriever(database, HashEmbedder(), repository_id)
    hits = retriever.search("apply a percentage discount to a price")

    assert hits[0].symbol == "apply_discount"
    assert hits[0].citation == "shop/billing.py:16-18"
    assert set(hits[0].matched_by) == {"semantic", "keyword"}
    for mode in ("semantic", "keyword"):
        assert retriever.search("apply discount", mode=mode)[0].symbol == "apply_discount"
    with database.session() as session:
        repository = session.get_one(Repository, repository_id)
        assert repository.index_status == "ready"
        assert repository.indexed_commit == "abc"
        assert repository.languages["python"] == 5


def test_search_filters(database, repo):
    repository_id = add_repository(database)
    RepositoryIndexer(database, HashEmbedder()).index(repository_id, repo)
    retriever = Retriever(database, HashEmbedder(), repository_id)

    only_tests = retriever.search("discount", where=SearchFilter(path_prefix="tests/"))
    docs = retriever.search("deploy script", where=SearchFilter(language="markdown"))

    assert {hit.path for hit in only_tests} == {"tests/test_billing.py"}
    assert docs[0].symbol == "Deployment"
    assert retriever.search("discount", where=SearchFilter(path_prefix="%")) == []
    assert retriever.search("!!! ???") == []


def test_indexing_is_incremental(database, repo):
    repository_id = add_repository(database)
    indexer = RepositoryIndexer(database, HashEmbedder())
    indexer.index(repository_id, repo)
    embedded = []
    original = HashEmbedder.embed

    class Counting(HashEmbedder):
        def embed(self, texts, *, query=False):
            embedded.extend(texts)
            return original(self, texts, query=query)

    (repo / "shop" / "tax.py").write_text("def vat_rate():\n    return 0.25\n")
    (repo / "shop" / "users.py").unlink()
    report = RepositoryIndexer(database, Counting()).index(repository_id, repo)

    assert (report.added, report.updated, report.removed, report.unchanged) == (0, 1, 1, 4)
    assert len(embedded) == 1 and "0.25" in embedded[0]
    hits = Retriever(database, HashEmbedder(), repository_id).search("find user email account")
    assert all(hit.path != "shop/users.py" for hit in hits)


def test_changing_the_embedding_model_rebuilds_the_index(database, repo):
    class Other(HashEmbedder):
        name = "other"

    repository_id = add_repository(database)
    RepositoryIndexer(database, HashEmbedder()).index(repository_id, repo)

    assert RepositoryIndexer(database, Other()).index(repository_id, repo).added == 6
    # Vectors from a different model are never compared.
    assert (
        Retriever(database, HashEmbedder(), repository_id).search("discount", mode="semantic") == []
    )


def test_repositories_are_isolated(database, repo, tmp_path):
    first, second = add_repository(database, "a/one"), add_repository(database, "b/two")
    other = tmp_path / "other"
    other.mkdir()
    (other / "secret_plan.py").write_text("def apply_discount():\n    return 'confidential'\n")
    indexer = RepositoryIndexer(database, HashEmbedder())
    indexer.index(first, repo)
    indexer.index(second, other)

    hits = Retriever(database, HashEmbedder(), first).search(
        "apply discount confidential", limit=50
    )

    assert hits and all(hit.path != "secret_plan.py" for hit in hits)
    memory = MemoryStore(database, HashEmbedder(), second)
    [memory_id] = memory.remember([NewMemory("convention", "Discount rule", "Confidential", {})])
    outsider = MemoryStore(database, HashEmbedder(), first)
    assert outsider.search("discount rule confidential") == []
    assert outsider.delete(memory_id) is False


def test_failed_indexing_is_recorded(database, repo):
    class Broken(HashEmbedder):
        def embed(self, texts, *, query=False):
            raise EmbeddingError("model is down")

    repository_id = add_repository(database)
    with pytest.raises(EmbeddingError):
        RepositoryIndexer(database, Broken()).index(repository_id, repo)

    with database.session() as session:
        repository = session.get_one(Repository, repository_id)
        assert repository.index_status == "failed"
        assert "model is down" in repository.index_error


def test_dependents_follow_imports(database, repo):
    repository_id = add_repository(database)
    RepositoryIndexer(database, HashEmbedder()).index(repository_id, repo)

    dependents = Retriever(database, HashEmbedder(), repository_id).dependents(
        ["shop/tax.py", "shop/billing.py"]
    )

    assert dependents == {
        "shop/tax.py": ["shop/billing.py"],
        "shop/billing.py": ["tests/test_billing.py"],
    }
    assert module_names("src/pkg/__init__.py") == {"src.pkg", "pkg"}


def test_context_respects_the_token_budget(database, repo):
    repository_id = add_repository(database)
    RepositoryIndexer(database, HashEmbedder()).index(repository_id, repo)
    hits = Retriever(database, HashEmbedder(), repository_id).search(
        "invoice discount vat", limit=10
    )

    full, small = build_context(hits, 5_000), build_context(hits, 100)

    assert "[shop/billing.py:" in full and "16| def apply_discount" in full
    assert 0 < len(small) <= 100 * 4 + 50


def test_memory_goes_stale_when_its_code_changes_and_recovers(database, repo):
    repository_id = add_repository(database)
    indexer = RepositoryIndexer(database, HashEmbedder())
    indexer.index(repository_id, repo)
    store = MemoryStore(database, HashEmbedder(), repository_id)
    evidence = {"task_id": "t1", "chunks": store.chunk_evidence(["shop/tax.py"])}
    store.remember([NewMemory("solved_issue", "VAT rate was wrong", "Fixed vat_rate.", evidence)])
    assert [m.title for m in store.search("vat rate")] == ["VAT rate was wrong"]

    original = (repo / "shop" / "tax.py").read_text()
    (repo / "shop" / "tax.py").write_text("def vat_rate(country):\n    return 0.1\n")
    assert indexer.index(repository_id, repo).stale_memories == 1
    assert store.search("vat rate") == []
    assert store.search("vat rate", include_stale=True)[0].status == "stale"

    (repo / "shop" / "tax.py").write_text(original)
    indexer.index(repository_id, repo)
    assert store.search("vat rate")[0].evidence["task_id"] == "t1"


def test_memories_are_deduplicated_redacted_and_deletable(database):
    repository_id = add_repository(database)
    store = MemoryStore(database, HashEmbedder(), repository_id)
    token = "sk-ant-" + "x" * 40
    first = store.remember([NewMemory("build_problem", "Build needs a key", f"Used {token}", {})])
    second = store.remember([NewMemory("build_problem", "Build needs a key", f"Now {token}", {})])

    assert first == second
    with database.session() as session:
        [memory] = session.scalars(select(Memory)).all()
    assert memory.content == "Now [REDACTED]"
    assert store.delete(first[0]) is True
    assert store.search("build key") == []
    with pytest.raises(ValueError):
        store.remember([NewMemory("gossip", "x", "y", {})])


def test_embeddings_round_trip_through_the_database(database, repo):
    repository_id = add_repository(database)
    RepositoryIndexer(database, HashEmbedder()).index(repository_id, repo)

    with database.session() as session:
        chunk = session.scalars(select(Chunk).where(Chunk.symbol == "apply_discount")).one()

    assert chunk.embedding.dtype == np.float32
    assert np.linalg.norm(chunk.embedding) == pytest.approx(1.0, abs=1e-5)


def test_ollama_embedder_batches_and_prefixes():
    calls = []

    def post(path, body):
        calls.append((path, body))
        return {"embeddings": [[3.0, 4.0]] * len(body["input"])}

    embedder = OllamaEmbedder(post, "nomic-embed-text")
    vectors = embedder.embed(["text"] * 40)
    embedder.embed(["question"], query=True)

    assert vectors.shape == (40, 2)
    assert vectors[0].tolist() == pytest.approx([0.6, 0.8])
    assert [len(body["input"]) for _, body in calls] == [32, 8, 1]
    assert calls[0][1]["input"][0] == "search_document: text"
    assert calls[2][1]["input"][0] == "search_query: question"
    with pytest.raises(EmbeddingError):
        OllamaEmbedder(lambda *_: {"embeddings": []}, "m").embed(["x"])


def test_gemini_embedder_uses_query_and_document_tasks():
    tasks = []

    class Models:
        def embed_content(self, *, model, contents, config):
            tasks.append(config["task_type"])
            item = type("E", (), {"values": [1.0, 0.0]})
            return type("R", (), {"embeddings": [item] * len(contents)})

    client = type("C", (), {"models": Models()})
    embedder = GeminiEmbedder(client, "gemini-embedding-001")

    assert embedder.embed(["a", "b"]).shape == (2, 2)
    embedder.embed(["q"], query=True)
    assert tasks == ["RETRIEVAL_DOCUMENT", "CODE_RETRIEVAL_QUERY"]


def test_embedder_selection():
    settings = Settings(anthropic_api_key=None, github_token=None)
    assert make_embedder(settings).name == "hash:hash-512"
    with pytest.raises(ConfigError, match="GOOGLE_API_KEY"):
        make_embedder(
            Settings(anthropic_api_key=None, github_token=None, embedding_provider="gemini")
        )


@pytest.mark.skipif(
    os.environ.get("DEVPILOT_TEST_OLLAMA") != "1", reason="set DEVPILOT_TEST_OLLAMA=1"
)
def test_real_semantic_search_finds_code_without_shared_words(database, repo):
    settings = Settings(anthropic_api_key=None, github_token=None, embedding_provider="ollama")
    embedder = make_embedder(settings)
    repository_id = add_repository(database)
    RepositoryIndexer(database, embedder).index(repository_id, repo)

    hits = Retriever(database, embedder, repository_id).search(
        "make something cheaper for customers", mode="semantic"
    )

    assert "apply_discount" in [hit.symbol for hit in hits[:2]]
