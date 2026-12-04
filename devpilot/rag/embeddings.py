"""Embedding providers.

`hash` needs nothing and sends nothing anywhere, but only captures shared words. The others are
real semantic models: `ollama` and `sentence-transformers` run locally, `gemini` is an API and
therefore sends the repository's code to Google.
"""

import hashlib
from typing import Any, Protocol

import numpy as np

from devpilot.config import ConfigError, Settings
from devpilot.providers.ollama import Post, http_post, validate_base_url
from devpilot.rag.text import search_terms

DEFAULT_EMBEDDING_MODELS = {
    "hash": "hash-512",
    "ollama": "nomic-embed-text",
    "gemini": "gemini-embedding-001",
    "sentence-transformers": "sentence-transformers/all-MiniLM-L6-v2",
}
HASH_DIMENSIONS = 512
BATCH_SIZE = 32
# Embedding models have small context windows; the start of a chunk identifies it well enough.
MAX_EMBED_CHARS = 6_000


class EmbeddingError(Exception):
    pass


class Embedder(Protocol):
    name: str

    def embed(self, texts: list[str], *, query: bool = False) -> np.ndarray: ...


def normalise(vectors: Any) -> np.ndarray:
    array = np.asarray(vectors, dtype=np.float32)
    if array.ndim != 2 or not np.isfinite(array).all():
        raise EmbeddingError("The embedding provider returned malformed vectors.")
    norms = np.linalg.norm(array, axis=1, keepdims=True)
    return array / np.where(norms == 0, 1, norms)


class HashEmbedder:
    """Feature hashing of words: deterministic and offline, but lexical rather than semantic."""

    name = f"hash:{DEFAULT_EMBEDDING_MODELS['hash']}"

    def embed(self, texts: list[str], *, query: bool = False) -> np.ndarray:
        vectors = np.zeros((len(texts), HASH_DIMENSIONS), dtype=np.float32)
        for row, text in enumerate(texts):
            for term in search_terms(text):
                digest = hashlib.blake2b(term.encode(), digest_size=8).digest()
                value = int.from_bytes(digest, "big")
                vectors[row, value % HASH_DIMENSIONS] += 1.0 if value >> 63 else -1.0
        return normalise(np.sign(vectors) * np.log1p(np.abs(vectors)))


class OllamaEmbedder:
    def __init__(self, post: Post, model: str) -> None:
        self.post = post
        self.model = model
        self.name = f"ollama:{model}"
        # nomic models are trained with these task prefixes and retrieve poorly without them.
        self.prefixes = ("search_document: ", "search_query: ") if "nomic" in model else ("", "")

    def embed(self, texts: list[str], *, query: bool = False) -> np.ndarray:
        vectors: list[list[float]] = []
        for start in range(0, len(texts), BATCH_SIZE):
            batch = [
                self.prefixes[query] + text[:MAX_EMBED_CHARS]
                for text in texts[start : start + BATCH_SIZE]
            ]
            response = self.post(
                "/api/embed", {"model": self.model, "input": batch, "truncate": True}
            )
            result = response.get("embeddings")
            if not isinstance(result, list) or len(result) != len(batch):
                raise EmbeddingError("Ollama returned the wrong number of embeddings.")
            vectors += result
        return normalise(vectors)


class GeminiEmbedder:
    def __init__(self, client: Any, model: str) -> None:
        self.client = client
        self.model = model
        self.name = f"gemini:{model}"

    def embed(self, texts: list[str], *, query: bool = False) -> np.ndarray:
        task = "CODE_RETRIEVAL_QUERY" if query else "RETRIEVAL_DOCUMENT"
        vectors: list[list[float]] = []
        for start in range(0, len(texts), BATCH_SIZE):
            batch = [text[:MAX_EMBED_CHARS] for text in texts[start : start + BATCH_SIZE]]
            response = self.client.models.embed_content(
                model=self.model,
                contents=batch,
                config={"task_type": task, "output_dimensionality": 768},
            )
            vectors += [list(item.values) for item in response.embeddings]
        if len(vectors) != len(texts):
            raise EmbeddingError("Gemini returned the wrong number of embeddings.")
        return normalise(vectors)


class SentenceTransformerEmbedder:
    def __init__(self, encoder: Any, model: str) -> None:
        self.encoder = encoder
        self.name = f"sentence-transformers:{model}"

    @classmethod
    def load(cls, model: str) -> "SentenceTransformerEmbedder":
        try:
            from sentence_transformers import SentenceTransformer
        except ImportError as exc:
            raise ConfigError(
                "DEVPILOT_EMBEDDING_PROVIDER=sentence-transformers needs "
                '`pip install "devpilot[local-embeddings]"`.'
            ) from exc
        return cls(SentenceTransformer(model), model)

    def embed(self, texts: list[str], *, query: bool = False) -> np.ndarray:
        return normalise(self.encoder.encode([text[:MAX_EMBED_CHARS] for text in texts]))


def make_embedder(settings: Settings) -> Embedder:
    kind = settings.embedding_provider
    model = settings.embedding_model or DEFAULT_EMBEDDING_MODELS[kind]
    if kind == "ollama":
        return OllamaEmbedder(http_post(validate_base_url(settings.ollama_url)), model)
    if kind == "gemini":
        if not settings.google_api_key:
            raise ConfigError("DEVPILOT_EMBEDDING_PROVIDER=gemini needs GOOGLE_API_KEY.")
        from google import genai

        return GeminiEmbedder(genai.Client(api_key=settings.google_api_key), model)
    if kind == "sentence-transformers":
        return SentenceTransformerEmbedder.load(model)
    return HashEmbedder()
