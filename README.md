# DevPilot

[![CI](https://github.com/Saipavanavsp/devpilot/actions/workflows/ci.yml/badge.svg)](https://github.com/Saipavanavsp/devpilot/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue)
[![Ruff](https://img.shields.io/badge/code%20style-ruff-261230)](https://github.com/astral-sh/ruff)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

DevPilot turns a task, a GitHub issue or a failed CI run into a tested and reviewed change. Eight specialised agents research the repository, plan, code, write tests, review, debug and document. Everything they run stays in a locked-down Docker container, and nothing is pushed until a person approves it.

**[Live demo](https://saipavanavsp.github.io/devpilot/)**: the dashboard with a recording of real runs, which you can replay event by event.

**Author:** Sai Pavan

![A finished run in the dashboard](docs/images/dashboard-task.png)

**Built with** Python 3.12, LangGraph, FastAPI, PostgreSQL with pgvector, Redis, SQLAlchemy and Alembic, Docker, React, TypeScript and Tailwind. Models: Claude, Gemini, or free local ones through Ollama.

## How it works

```mermaid
flowchart LR
    U[task, issue<br/>or failed CI run] --> S[Supervisor] --> R[Researcher] --> P[Planner] --> C[Coder] --> T[Tester] --> W[Reviewer]
    W -- problems --> D[Debugger] --> C
    W -- clean --> F[final check] --> A{{person approves}} --> G[pull request]
```

**Models propose, code decides.** Agents return typed evidence. Whether the work goes back for repair, stops or may be published follows from test results, findings and limits. An agent saying "done" changes nothing:

- A change needs a full passing test run on exactly the files that get published.
- The tester writes its tests from the requirements and can't touch the implementation or existing tests.
- Removing or weakening an existing test is refused, and checked again in review.
- Static analysis runs first and ignores `# noqa` and `# nosec`. A model's comment can block only if it quotes code that is really there.

Details: [agent architecture](docs/AGENT_ARCHITECTURE.md).

## Features

| | |
|---|---|
| **Workflow** | LangGraph with typed state, checkpoints after every step, bounded repair loops, a shared cost and token budget, resume after a crash or restart |
| **Code search** | Incremental AST-based index, vector plus keyword search, citations with line ranges, callers of changed files ([how](docs/RAG_ARCHITECTURE.md)) |
| **Review** | Ruff, Bandit, optional Semgrep, credential scan, vulnerability lookup, coverage of changed lines, then an independent model |
| **Memory** | What earlier tasks taught, per repository; it goes stale when the code it describes changes |
| **GitHub** | Issues, branches, pull requests with test and review results, and explanation of failed Actions runs with a follow-up fix |
| **Server** | Accounts, organisations, roles, encrypted API keys, audit log, versioned API, background workers ([API](docs/API_REFERENCE.md)) |
| **Dashboard** | Live workflow, full trace of every model and tool call, replay, diff, tests, findings, approvals, cost |
| **Sandbox** | No network, unprivileged user, read-only system, limits on memory, CPU, processes, files and output ([security design](docs/SECURITY.md)) |

The simpler single agent of DevPilot 1.x is still there and is the default on the command line.

## Quick start

You need Python 3.12, [Docker](https://docs.docker.com/get-docker/) and git. Node 24 is needed once, to build the dashboard.

```bash
git clone https://github.com/Saipavanavsp/devpilot.git
cd devpilot
python -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -e .
cp .env.example .env                 # then choose a model, see below
cd frontend && npm ci && npm run build && cd ..
devpilot web                         # http://127.0.0.1:8000
```

If Windows reports that an Application Control policy blocked `devpilot.exe`, run `python -m devpilot.cli` instead. If it blocks a very new `cryptography` release, `pip install "cryptography==50.0.2"` installs one that has been tested.

The first account you create owns the server. For a server with PostgreSQL, Redis and separate workers use `docker compose up -d --build` as described in [deployment](docs/DEPLOYMENT.md).

**Choose a model** in `.env`:

| | Settings |
|---|---|
| Claude | `ANTHROPIC_API_KEY` |
| Gemini | `DEVPILOT_PROVIDER=gemini` and `GOOGLE_API_KEY` |
| Free and local | `DEVPILOT_PROVIDER=ollama`, after installing [Ollama](https://ollama.com) and `ollama pull qwen3:8b`. Your code stays on your machine, but an 8B model solves far fewer tasks |

`GITHUB_TOKEN` (scope `repo`; `gh auth token` prints one) is needed for private repositories and pull requests.

## Command line

```bash
# Multi-agent workflow in a local folder
devpilot run "Add a slugify(text) function to text_utils.py" --workspace ./my-project --multi

# Solve an issue. Shows the diff and asks before it opens a pull request
devpilot issue owner/name 12 --multi

# Explain the newest failed GitHub Actions run, and work on a fix
devpilot ci owner/name
devpilot ci owner/name --fix

# Search code by meaning and by words
devpilot search "where are prices rounded" --path ./my-project

devpilot tasks                       # recent multi-agent tasks
devpilot approve <task>              # or --reject
devpilot retry <task>                # continue after an outage

# Single agent, as in 1.x. With a repository it opens the pull request without asking
devpilot run "Add type hints to inventory.py" --repo owner/name
```

All settings are listed in [.env.example](.env.example).

## Benchmark

Eleven small Python tasks, graded by hidden tests the agents never see. One attempt each with `qwen3:8b`, a free 8B model, on a laptop:

| | Single agent | Multi-agent |
|---|---|---|
| Solved | 3 of 11 | 3 of 11 |
| Finished, but wrong | 2 | 2 |
| Average time | 290 s | 916 s |
| Average tokens | 76,454 | 181,988 |

**With this small model the multi-agent workflow solved no more tasks and took about three times as long.** One attempt per task is too few to see small differences, and strong models were not measured because that needs paid API credit. That is why the single agent is still the default on the command line. [Method, discussion and earlier runs](docs/BENCHMARKS.md)

## Verification status

What was checked for 2.0, and how:

| Part | Checked with |
|---|---|
| Workflow, repairs, limits, resume, cancellation, approval | Automated tests on SQLite and on PostgreSQL with pgvector; 11 real runs with a local model |
| Sandbox isolation, static analysis, coverage, grading | Real Docker containers, on Windows and on Linux in CI |
| Index and search | Both databases; real embeddings from Ollama |
| API, roles, isolation between organisations, encrypted keys | Automated tests, and the running server in a browser |
| Docker Compose with PostgreSQL, Redis, web server and worker | Started on Docker Desktop: accounts, a Redis-notified index job on a real GitHub repository, a sandbox started by the worker, graceful stop |
| CI failure analysis | Real failed runs on GitHub |
| Multi-agent pull requests | Tests with a local git remote and a mocked GitHub API. **Not yet with a real pull request** |
| Claude and Gemini in the multi-agent workflow | Mocked. **Not yet live**, for lack of API credit. The single agent has run live with Gemini |
| Gemini and Sentence Transformers embeddings | Gemini's is mocked; Sentence Transformers has **not been run** |

## Known limitations

- **Python first.** Test running, symbols, coverage and most static checks are for Python with pytest. Other files are indexed and edited as text.
- **Verification is as good as the tests and the review.** Read the diff before you approve it.
- **The whole suite must pass.** A repository whose tests already fail for other reasons ends as `unverified`.
- **One task per repository at a time**, since they share an index.
- **Small local models** lose track in longer tasks. The tools compensate for typical mistakes, not for missing understanding.
- Security limits are listed under [remaining risks](docs/SECURITY.md#remaining-risks).

## Documentation

[Architecture](docs/ARCHITECTURE.md), [agents](docs/AGENT_ARCHITECTURE.md), [code search and memory](docs/RAG_ARCHITECTURE.md), [API](docs/API_REFERENCE.md), [database](docs/DATABASE_SCHEMA.md), [security](docs/SECURITY.md), [deployment](docs/DEPLOYMENT.md), [development](docs/DEVELOPMENT_GUIDE.md), [benchmarks](docs/BENCHMARKS.md), [upgrade plan for 2.0](docs/UPGRADE_PLAN.md), [contributing](CONTRIBUTING.md)

## Earlier example

A pull request opened by the single agent of 1.x: [issue](https://github.com/Saipavanavsp/devpilot-demo/issues/1) and [pull request](https://github.com/Saipavanavsp/devpilot-demo/pull/2).

## License

MIT, see [LICENSE](LICENSE). Copyright (c) 2026 Sai Pavan.
