# DevPilot 2.0 upgrade plan

This file records what 1.x looked like when the upgrade started, what was wrong with it, what 2.0 changes, and how each change is verified.

## Baseline (commit `6d0a0cc`, 4 December 2026)

| Check | Result |
|---|---|
| `pytest` (Windows 11, Python 3.12.10, Docker 29.9.2 running) | 173 passed, 1 skipped (a FIFO test that needs POSIX) |
| `ruff check .` | clean |
| CI on `main` | green |
| Full local benchmark (`qwen3:8b`, 30 October 2026) | 4/22 solved |

## Architecture before the upgrade

One agent in one loop. `pipeline.py` cloned a repository, `planner.py` asked for a list of steps, `agent.py` ran a tool loop until `finish` was accepted, and `github_client.py` opened a pull request. State lived in memory plus a JSON file per run. The web app kept its jobs in a dictionary.

What was already good, and is kept: the provider adapters, the Docker sandbox, the rule that `finish` needs a full passing test run on the current code, the second check before publishing, host git with hooks disabled, and benchmark grading with hidden tests.

## Weaknesses found in the audit

| # | Weakness | 2.0 response |
|---|---|---|
| 1 | The same model context writes the code, writes the tests and declares success. 7 of 24 benchmark attempts "finished" with wrong code. | Separate tester and reviewer with their own context; deterministic checks decide. |
| 2 | Nothing detects an agent weakening existing tests. | AST comparison with the starting tests, and a re-run of the original test files against the final code. |
| 3 | The agent finds code only by listing and reading files. | Repository index with hybrid retrieval and line citations. |
| 4 | Jobs are lost when the web process stops. | Database-backed tasks, LangGraph checkpoints, resume after a crash. |
| 5 | One shared token, no users or roles. | Users, organisations, roles, sessions, audit log. |
| 6 | `exec_run` buffers all command output in host memory, so `yes` in a sandbox could exhaust the host. | Output is streamed with a hard cap. |
| 7 | Files such as `.env` in a target repository could be read and sent to the model provider. | Secret files are refused and known credential formats are redacted. |
| 8 | A hard kill leaves containers behind. | Containers are labelled; `devpilot cleanup` and the worker remove old ones. |
| 9 | Local models silently lose the start of a long conversation. | Old tool results are elided before the context window fills. |
| 10 | Provider errors reach the caller as SDK-specific exceptions. | Normalised errors, bounded retries, and fallback only when configured. |

## Phases

1. Audit and baseline (this document).
2. Shared typed state, budget, normalised providers.
3. LangGraph orchestration with checkpoints, retries, limits and approval gates.
4. Repository index, embeddings, hybrid retrieval.
5. Review engine (deterministic tools first, then the model) and debugging loop.
6. Test generation, test reports, coverage, test-integrity checks.
7. GitHub Actions failure analysis and follow-up fixes.
8. Engineering memory.
9. Database, migrations, versioned API, queue and worker.
10. React dashboard.
11. Security hardening and observability.
12. Benchmark expansion and single-agent versus multi-agent comparison.
13. Documentation and deployment files.

## Design decisions

- **The single-agent mode stays.** `run_task` and `run_on_github` keep their behaviour, so the two architectures can be compared and existing users are not broken.
- **Control flow is code, not conversation.** Agents produce validated, typed output. Whether to repair, stop or publish is decided from test results and findings, never from a model saying that it is done.
- **PostgreSQL with pgvector for a server, SQLite for one person on a laptop.** Both run the same models, migrations and tests. The command line needs no services.
- **The database is the record; Redis only carries task ids.** Losing Redis loses no tasks.
- **No agent gets credentials.** Publishing is done by the pipeline after approval.

## Outcome

All thirteen phases are implemented. The default on the command line stays the single agent, because the benchmark showed no advantage of the multi-agent workflow with a small local model. Open points:

- a live multi-agent run with a strong model, and the benchmark with several attempts per task
- a live pull request from the multi-agent workflow
- test running and symbols for languages other than Python
- an approximate vector index for very large repositories

## Verification strategy

- Deterministic unit and API tests with scripted models and fake sandboxes.
- The same storage tests against SQLite and against a real PostgreSQL with pgvector.
- Real Docker tests for isolation, static analysis, coverage and grading.
- At least one real multi-agent run with a local model, recorded as evidence.
- Lint, type checking, frontend lint, tests and build, dependency audit and secret scan in CI.

What was and was not verified live is listed in the [README](../README.md#verification-status).
