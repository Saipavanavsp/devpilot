# Development guide

## Setup

Python 3.12, Node 24 for the dashboard, Docker for the sandbox.

```bash
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
cd frontend && npm ci && npm run build && cd ..
devpilot web
```

`cd frontend && npm run dev` serves the dashboard with live reload and forwards `/api` to port 8000.

## Checks

| Command | What it covers |
|---|---|
| `pytest` | Everything below that the machine supports |
| `ruff check . && ruff format --check .` | Lint and format |
| `mypy` | Types |
| `bandit -q -ll -r devpilot` | Insecure patterns in DevPilot itself |
| `pip-audit --skip-editable` | Known vulnerabilities in dependencies |
| `cd frontend && npm run lint && npm test && npm run build` | Dashboard |

CI runs all of them, plus a container build and a credential scan.

### Optional parts of the test suite

| Set | To also run |
|---|---|
| nothing, with Docker running | Real containers: isolation, limits, static analysis, coverage, grading |
| `DEVPILOT_TEST_DATABASE_URL=postgresql://...` | Every storage, workflow and API test on PostgreSQL too. Each test gets its own database |
| `DEVPILOT_TEST_OLLAMA=1` | Retrieval with real embeddings (`nomic-embed-text`) |

```bash
docker run -d --name devpilot-test-pg -p 127.0.0.1:55432:5432 \
  -e POSTGRES_USER=devpilot -e POSTGRES_PASSWORD=devpilot pgvector/pgvector:pg17
DEVPILOT_TEST_DATABASE_URL=postgresql://devpilot:devpilot@127.0.0.1:55432/devpilot pytest
```

## How the tests work

No test calls a paid API.

- `tests/fakes.py` replays Claude responses for the single agent.
- `tests/scripted.py` has `ScriptedProvider`, which answers each agent by the schema it asks for, and `WorkspaceSandbox`, which runs the code under test with a Python function instead of pytest in a container.
- `tests/test_workflow.py` runs the whole multi-agent workflow with them: repairs, limits, resume, approval, publishing to a local bare repository.
- `tests/test_api.py` does the same through HTTP, and tries every route without a session and from another organisation.

## Where things are

```
devpilot/
  agent.py, planner.py, pipeline.py   the single agent of 1.x
  agents/            the eight agents of the multi-agent workflow
  orchestration/     shared state, graph, final verification
  runtime/           engine, worker, approvals, publishing, encrypted keys
  rag/               chunking, embeddings, index, retrieval
  memory.py          engineering memory
  review.py          static analysis
  testing.py         test reports and test-integrity checks
  changes.py         diff against the state before the task
  ci.py              GitHub Actions failures
  providers/         model adapters, errors, retries, structured output
  sandbox.py         Docker
  tools.py           what agents can call
  db/                models and migrations
  web/               server, accounts, API
frontend/            dashboard (React, TypeScript, Tailwind)
benchmarks/          graded tasks and the runner
scripts/             demo recorder
```

## Conventions

- Agents return evidence; code decides. Don't add a branch that depends on a model saying it is done.
- A rule for an agent belongs in a tool or a check, not only in a prompt.
- A check that couldn't run must be reported as unavailable, never as a clean result.
- Anything stored or logged goes through `secretscan.redact`.
- Every query for tenant data starts from an organisation or repository id.
