# Repository index and retrieval

Agents get excerpts of a repository with exact file and line references, never the whole repository.

```mermaid
flowchart LR
    F[files] --> S[scan<br/>skip secrets, binaries, generated files] --> H{hash changed?}
    H -- no --> K[keep]
    H -- yes --> C[chunk<br/>AST or headings] --> R[redact credentials] --> E[embed] --> D[(chunks)]
    Q[question] --> V[vector search] & B[keyword search]
    D --> V & B --> M[rank fusion] --> U[remove duplicates] --> X[fit token budget] --> A[agent]
```

## Indexing (`devpilot/rag/chunking.py`, `index.py`)

- **What is read.** Regular text files with a known extension, up to 400 kB. Version control, virtual environments, build output, lock files, minified files, binaries and files that usually hold credentials (`.env`, `*.pem`, `id_rsa` and similar) are skipped. Links are never followed.
- **Python** is parsed with `ast`. Every function and class becomes a chunk with its name, docstring and line range; a class over 120 lines is split into a header and its methods; code between definitions becomes module chunks. Imports are stored per file, which is how the callers of a changed file are found. Files that don't parse are cut into windows.
- **Markdown** is cut at headings. **Everything else** is cut into overlapping windows of 60 lines.
- **Credentials** in known formats are replaced before anything is embedded or stored. Line numbers stay correct.
- **Incremental.** A file is processed again only if its SHA-256 changed. Deleted files are removed. Changing the embedding model rebuilds the index, because vectors from different models can't be compared.

## Embeddings (`devpilot/rag/embeddings.py`)

| `DEVPILOT_EMBEDDING_PROVIDER` | Default model | Runs | Finds |
|---|---|---|---|
| `hash` (default) | feature hashing, 512 dimensions | in the process | shared words, including parts of identifiers |
| `ollama` | `nomic-embed-text` | local server | meaning |
| `sentence-transformers` | `all-MiniLM-L6-v2` | in the process; needs `pip install "devpilot[local-embeddings]"` | meaning |
| `gemini` | `gemini-embedding-001` | Google's API, so code leaves the machine | meaning |

`hash` is the default because it needs no model and sends nothing anywhere. It is not semantic; use one of the others if questions and code use different words.

## Search (`devpilot/rag/retrieval.py`)

1. **Vector search** orders chunks by cosine distance. PostgreSQL does this with pgvector's `<=>`; on SQLite it is computed with NumPy.
2. **Keyword search** uses terms where identifiers are kept whole and also split (`apply_discount`, `HTTPServer`). PostgreSQL preselects with a full-text index; both databases rank with BM25.
3. **Reciprocal rank fusion** combines the two lists. An exact symbol name in the question counts extra, and test files rank slightly lower unless the question is about tests.
4. **Duplicates** go: equal content, and chunks more than half covered by a better one.
5. **`build_context`** adds numbered excerpts until the token budget (`DEVPILOT_RETRIEVAL_TOKEN_BUDGET`, default 6000) is used, shortening long ones.

Filters by path prefix, language and kind apply to both searches. Every query is restricted to one repository id, and the API resolves that id through the caller's organisation.

Try it with `devpilot search "where are prices rounded"`.

## Engineering memory (`devpilot/memory.py`)

After a verified task DevPilot stores what was solved, test failures with their cause and fix, conventions it found, and dependency installs that fail. Each memory belongs to one repository and lists the task and the content hashes of the code it describes.

Indexing compares those hashes with the current code. If the code is gone or different, the memory becomes **stale** and agents no longer see it. If the code comes back, for example when a pull request is merged, the memory is active again. Memories can be read and deleted in the dashboard and through the API. Credentials are removed before storing.

## Limits

- Vector search is exact, over the chunks of one repository. That is fast for the sizes tested (hundreds to thousands of chunks). Very large repositories would need an approximate index, which needs a fixed vector size per table.
- Only Python has symbols and an import graph.
- All memories of a repository are compared in memory, at most 1000 of them.
