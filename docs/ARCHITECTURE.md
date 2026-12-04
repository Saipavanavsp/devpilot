# Architecture

DevPilot 2.0 has two ways to solve a task. They share the sandbox, the tools and the model providers:

- the **single agent** of 1.x: one model in one loop (`devpilot run`, `devpilot issue`)
- the **multi-agent workflow**: eight specialised agents, repairs, review and approval (`--multi` and the web server)

```mermaid
flowchart TB
    CLI[cli.py] --> Pipeline[pipeline.py<br/>single agent]
    CLI --> Local[runtime/local.py]
    Browser[dashboard] --> API[web/api]
    API --> DB[(PostgreSQL + pgvector<br/>or SQLite)]
    API -. notify .-> Redis[(Redis, optional)]
    Redis -.-> Worker[runtime/worker.py]
    DB --> Worker
    Worker --> Engine[runtime/engine.py]
    Local --> Engine
    Engine --> Graph[orchestration/graph.py<br/>LangGraph]
    Graph --> Agents[agents/]
    Agents --> RAG[rag/ and memory.py] --> DB
    Agents --> Review[review.py, testing.py]
    Agents --> Tools[tools.py]
    Pipeline --> Tools
    Agents --> Providers[providers/]
    Pipeline --> Providers
    Providers --> LLM[(Claude, Gemini, Ollama)]
    Tools --> Sandbox[sandbox.py]
    Review --> Sandbox
    Sandbox --> Docker[(Docker)]
    Engine -- after approval --> Publish[runtime/publishing.py] --> GitHub[(GitHub)]
    Engine -- checkpoints, events --> DB
```

| Read next | For |
|---|---|
| [AGENT_ARCHITECTURE.md](AGENT_ARCHITECTURE.md) | Agents, control flow, limits, checkpoints, approval |
| [RAG_ARCHITECTURE.md](RAG_ARCHITECTURE.md) | Index, search, memory |
| [DATABASE_SCHEMA.md](DATABASE_SCHEMA.md) | Tables |
| [API_REFERENCE.md](API_REFERENCE.md) | HTTP API |
| [SECURITY.md](SECURITY.md) | Boundaries and remaining risks |
| [DEPLOYMENT.md](DEPLOYMENT.md) | Running it |
| [DEVELOPMENT_GUIDE.md](DEVELOPMENT_GUIDE.md) | Working on it |
| [BENCHMARKS.md](BENCHMARKS.md) | What was measured |

## The path of a task on the server

1. `POST /tasks` checks role and limits, stores the task as `queued` and notifies a worker.
2. The worker claims it in the database. One task runs per repository at a time, because they share an index.
3. `WorkspaceManager` clones the repository and creates a branch, or copies a local folder. `Baseline` copies the starting state.
4. The graph runs. Each node writes a checkpoint, and every event goes through `RunLog` to a JSON file and through `TaskRecorder` to the database, with credentials removed.
5. The browser follows the events as a stream read from the database, so any server process can serve it.
6. Before publishing the graph stops, the container is removed and the worker is free. The decision queues the task again, and it continues in the node where it stopped.

## Observability

Every task has a trace id. `task_events` is the complete ordered history: transitions with their reasons, agent starts and ends, tool calls with inputs and trimmed results, model calls with tokens, cost, latency, retries and errors, test runs, findings, retrieved excerpts, approvals, and the sandbox's peak memory and CPU time. The dashboard replays it. Process logs are text or JSON (`DEVPILOT_LOG_JSON`) and carry the same ids.

## Modules of the single agent and shared modules

### `config.py`
Loads settings from the environment after reading `.env` with python-dotenv. Variables already set in the shell win over the file. It holds the provider choice, model name, safety limits (steps, cost, tokens, command timeout), sandbox options and output folders. It also has the per-model price table used for cost estimates; unknown models are priced at the most expensive known tier so the cost limit errs on the safe side. Bad values (for example `DEVPILOT_MAX_STEPS=lots`) raise `ConfigError` at startup instead of failing halfway through a run.

### `providers/`
A thin layer that hides the differences between model APIs from the rest of the code.

- `base.py` defines the shared types: `ToolCall`, `ToolOutput`, `ModelTurn` (text, tool calls, a normalised stop reason, token usage), and the `Provider` and `Conversation` protocols.
- `claude.py` talks to the Claude Messages API through the official `anthropic` SDK. It sends the tool definitions, appends each response to an append-only history, turns `tool_use` blocks into `ToolCall`s and returns tool results as `tool_result` blocks. It enables prompt caching, the configured effort level, server-side refusal fallbacks and progress-update thinking blocks (short notes the model writes between tool calls, shown in the log and UI) on the models that support them.
- `gemini.py` does the same with Google's `google-genai` SDK: tool specs become function declarations, the model's content is appended unchanged (Gemini needs its thought signatures back), and function responses are sent back with the call ids the API issued. It retries rate-limited requests with backoff because the free tier allows only a few requests per minute.

- `ollama.py` talks to a local [Ollama](https://ollama.com) server's `/api/chat` with the standard library (no SDK). Tool specs become function tools, tool results go back as `tool` messages, and `format` carries the planner's JSON schema. It sets `num_ctx` explicitly because Ollama's default context is small and it truncates silently. Thinking is on unless the effort is `low`. Plain http is accepted only for localhost, since the repository's code is sent to the server, and requests to localhost bypass any configured proxy. A response that isn't a JSON object with a well-formed `message` raises `ProviderError` instead of crashing the agent. Local models are priced at zero, so only the step and token limits bound a run.

All providers implement `complete_json`, which returns schema-constrained JSON.

- `errors.py` maps SDK and network errors to a few exceptions, and tells those worth retrying from the rest.
- `managed.py` wraps a provider for the multi-agent workflow: it checks the task's shared budget before each request, retries transient errors, records every call, and uses a fallback provider only if `DEVPILOT_FALLBACK_PROVIDER` is set. It never switches models inside a conversation.
- `structured.py` turns a Pydantic model into a strict schema and validates the answer, sending the error back once.

Before a conversation with Ollama outgrows the context window, the oldest tool results are replaced by a note, because Ollama would otherwise drop the instructions.

### `planner.py`
Sends the task and the repository's file list to the model and asks for a JSON object with 3 to 7 steps. The JSON schema is enforced by the API (structured outputs), so parsing is a single `json.loads`. The plan is stored in the run log and given to the agent as context.

### `agent.py`
The tool-use loop. It starts a conversation with the system prompt, the task and the plan, then repeats:

1. Check the step, cost and token budgets.
2. Ask the model for its next turn.
3. Execute every tool call in that turn through `ToolExecutor` and send all results back in one message.
4. Log the step (thought text, tool calls, trimmed results, tokens, cost so far).

The loop ends when the model makes a verified `finish` call, when a limit is hit, or when the model refuses. Verification is enforced in code, not left to the prompt: `finish` is rejected with an error result unless `ToolExecutor.tests_verified()` is true, meaning a full `run_tests` (no target) passed and the workspace's file hashes haven't changed since. After `MAX_UNVERIFIED_FINISHES` (3) rejected calls the run ends with status `unverified`. If the model stops without calling a tool it is nudged once; stopping again ends the run as `stopped`. Only a verified `finish` produces `finished`. If a response was cut off by the output limit, the last tool call is not executed (its arguments may be incomplete) and the model is told to work in smaller pieces.

### `tools.py`
The seven tools the model can call and their JSON schemas: `list_files`, `read_file`, `write_file`, `edit_file`, `run_command`, `run_tests` and `finish`.

- File tools work directly on the host workspace folder. Every path goes through `resolve()`, which rejects anything outside the workspace (including `..` tricks and absolute paths) and the `.git` directory.
- `edit_file` is search and replace. The old text must match exactly once; zero or multiple matches return an error that tells the model what to do instead.
- `run_command` and `run_tests` never run on the host. They check the command against the blocklist and then run it in the sandbox.
- After a full, passing `run_tests`, the executor stores a hash of every workspace file. `tests_verified()` compares it with the current state, so any later change, through a file tool or a shell command, makes the agent run the tests again before it can finish. A run counts as passing only if pytest exits 0 and reports at least one passed test (`tests_passed_in`), so an all-skipped or empty suite doesn't verify anything. DevPilot's own run-log directory is excluded from the hash: `devpilot run` defaults to the current directory, so `runs/` is often inside the workspace and is rewritten every step. The hash uses `lstat` and never opens symlinks or special files: sandbox code can create a FIFO or a link to `/dev/zero`, and reading those on a Linux host would hang or exhaust memory.
- Writes to Python files are parsed at once. A broken file is reported in the same step, and double-escaped line breaks are repaired if that makes the file valid. A failed edit shows the closest lines, and a repeated failing call says that repeating it can't work.
- Files that usually hold credentials can't be read or written, and known credential formats are removed from results.
- Long outputs are trimmed in the middle, keeping the start and the end, because test failures usually show up at the end.

### `safety.py`
A regex blocklist of commands the agent should never try: recursive deletes outside the workspace, `sudo`, `mkfs`, raw device writes, fork bombs, piping downloads into a shell, reverse shells, `docker`, `mount`, `git push` and shutdown commands. It is a second line of defence; the container is the real boundary.

### `secretscan.py` and `injection.py`
`secretscan` recognises credential formats and files that hold credentials. It redacts tool results, logs, the index and everything stored. `injection` marks text from outside as data and reports typical injection phrases to the approver.

### `sandbox.py`
Runs commands in a Docker container started from `python:3.12-slim`, pinned by its multi-architecture digest, with a pinned pytest preinstalled in a derived image that is built once and cached. The image tag includes the base image and pytest version, so changing either builds a fresh image. The container is locked down:

- only the workspace is mounted, at `/workspace`, and its `.git` directory is mounted read-only on top, because git runs on the host and would execute hooks or config planted there
- no network by default (`network_mode="none"`)
- read-only root filesystem, with a tmpfs for `/tmp`
- all Linux capabilities dropped, `no-new-privileges`, non-root user
- memory (without extra swap), CPU, process-count and file-size limits
- output streamed with a cap, so a command can't fill the host's memory
- every command wrapped in coreutils `timeout`, which kills it after the configured number of seconds

The container lives for one run and is removed afterwards.

Before it starts, `install_dependencies` looks for `requirements.txt`, `requirements-dev.txt` and similar files, and for `[project].dependencies` plus test/dev extras and dependency groups in `pyproject.toml`. The project itself is not installed, so tests import the code being edited. If anything is found, a short-lived setup container with the same hardening, network access and the workspace mounted read-only creates a virtualenv in a host temp directory and pip-installs them. The run container mounts that virtualenv read-only and puts it first on `PATH`, and stays offline. An install that fails or times out doesn't stop the run: the agent is told what failed, and the report is saved in the run log.

### `github_client.py`
Two classes:

- `GitRepo` drives a local clone with the git CLI: clone, create a branch, add local-only ignores, commit, push and show the diff stat. Every call passes `core.hooksPath` set to the null device and `core.fsmonitor=false`, so no repository-configured code runs on the host. The GitHub token is passed to git as an HTTP header through `GIT_CONFIG_*` environment variables, so it never appears in process arguments or in the clone's `.git/config`.
- `GitHubClient` uses PyGithub for the API side: reading an issue, opening a pull request, and getting the token owner's noreply email for commit authorship.

### `pipeline.py`
Ties everything together.

- `run_task` solves a task in a local folder: create the run log, start the sandbox, plan, run the agent, record the outcome.
- `run_on_github` covers task and issue modes on a GitHub repository: load the issue (if any), clone into `workspace/`, create a `devpilot/...` branch, solve, then commit, push and open a pull request whose body has the summary, plan, diff stat and test status. `pr_block_reason` checks the outcome again before publishing, independently of the agent: no PR is opened unless the status is `finished` and the tests passed on the final code. The reason is recorded in `RunOutcome.pr_skipped` and the run log. No PR is opened either if nothing changed.

### `runlog.py`
`RunLog` writes `runs/<run_id>.json` after every change (atomically, through a temp file), so a crash never loses earlier steps. On Windows the final rename fails while another process, such as a sync client, briefly has the file open, so it is retried a few times. It also forwards each change as an event to listeners; the CLI prints them and the web UI streams them to the browser.

### `cli.py`
`devpilot run`, `devpilot issue` and `devpilot web`, built with argparse. Known failures (missing key, Docker not running, GitHub errors) print a one-line error and exit with code 2; an unfinished run exits with 1.

### `web/`
A FastAPI app with a single static page. `POST /api/runs` starts a run on a background thread and returns a job id; `GET /api/runs/{id}/events` streams the run's events with Server-Sent Events until it is done. The page renders the plan, each agent step with expandable tool inputs and outputs, running cost, and the final summary and PR link.

Access control: `TrustedHostMiddleware` only accepts `localhost`/`127.0.0.1` Host headers by default, which stops DNS rebinding. With `DEVPILOT_WEB_TOKEN` set, every `/api` route needs `Authorization: Bearer <token>`; the page reads the event stream with `fetch` so it can send that header. `serve()` refuses non-loopback bind addresses without a token. `JobManager` caps concurrent runs and runs started per hour (HTTP 429) and forgets old finished jobs, and an optional repository allowlist rejects other repos (HTTP 403).

### `benchmarks/`
Eight small tasks, each with `task.md` (the prompt), `repo/` (starting code with a few visible tests) and `hidden/` (grading tests). `run_benchmark.py` copies each repo into a fresh workspace, runs the agent, then copies the hidden tests in and runs them in the sandbox. A task counts as solved only if the hidden tests pass, so the agent can't game the result by editing its own tests. Grading treats the workspace as untrusted. It runs with `--noconftest` and a fresh `pytest.ini`, so the agent's conftest files and pytest config are ignored. It fails any workspace with a module that would shadow pytest, and it requires passing tests with nothing failed, skipped or deselected. `--repeats N` runs each task several times for a success rate. Attempts that end in an API or infrastructure error are listed separately and excluded from the rate, and a run where every attempt errored isn't written to `results.md`. Each task's untouched starting code is graded too, as a no-agent baseline. Results record the provider, model, sandbox image digest, pytest version and DevPilot commit.

## Testing

Unit tests in `tests/` mock the network and the model APIs:

- `FakeAnthropic` replays scripted Claude responses, and a fake `genai` client returns real `google.genai` response objects.
- `FakeSandbox` records commands instead of starting Docker.
- PyGithub objects are `MagicMock`s, while git itself runs for real against a local bare repository, so clone, branch, commit and push are exercised without touching GitHub.

Tests marked `docker` start real containers. They check the mount, the read-only root, the missing network and the timeout, that the container can't write to `.git`, that dependency setup installs packages and leaves the run container offline, and that benchmark grading rejects planted `conftest.py`, `pytest.ini` and `pytest.py` files. They're skipped when Docker isn't running and run in CI.
