# Agent architecture

The multi-agent workflow is a LangGraph state machine (`devpilot/orchestration/graph.py`). Agents produce typed evidence. Which agent runs next is decided by ordinary code from test results, findings and limits. No model can declare a task done.

```mermaid
flowchart LR
    S[supervisor] --> B[baseline tests] --> R[researcher] --> P[planner] --> V{plan valid?}
    V -- no --> P
    V -- yes --> C[coder] --> T[tester] --> W[reviewer] --> D{supervisor decides}
    D -- problems --> X[debugger] --> C
    D -- "limit reached" --> E[report: unverified]
    D -- clean --> O[documenter, if needed] --> F[final verification]
    F -- fails --> E
    F -- passes --> A{{human approval}}
    A -- approved --> U[open pull request] --> Z[report: finished]
    A -- rejected --> Y[report: rejected]
```

## The agents

| Agent | Input | Output (typed) | Tools | Done when |
|---|---|---|---|---|
| **Supervisor** | Task, file list | `Classification`: kind, complexity, requirements, searches, whether docs are needed | none | The answer validates. Later it decides from evidence whether to accept, repair or stop |
| **Researcher** | Task, index, memory | `Research`: how the code works, where to change it, conventions, with citations | retrieval | Every named file exists. Simple tasks skip the model and use the excerpts directly |
| **Planner** | Research, requirements, failing baseline tests | `Plan`: steps with files and dependencies, acceptance criteria, risks | none | The plan passes `validate_plan`: unique ids, no cycles, paths inside the repository |
| **Coder** | Plan, excerpts, callers; in a repair also the diagnosis and the diff | Edited workspace, summary | files, shell, tests, `search_code` | `finish` is accepted only after a full passing run on the current code |
| **Tester** | Task and acceptance criteria, not the coder's reasoning | New test files and a `TestReport` | files (new test files only), tests | pytest's own report files have been read |
| **Reviewer** | Diff, static findings, callers | `Finding` list | none | Every comment has been checked against the code |
| **Debugger** | Failures, stack traces, blocking findings, source | `Diagnosis`: root cause, where the fault is, instructions | none | The answer validates, or the raw evidence is passed on |
| **Documentation** | Diff | Edited documentation | files (`.md`, `.rst`, `.txt` only) | Code files are unchanged, checked by hash |

Each agent starts with its own model context. The reviewer and the tester never see how the coder reached its result.

## Why a claim is not enough

- **Verified finish.** The coder's `finish` needs a full test run since the last change. This is the 1.x rule, unchanged.
- **Independent tests.** The tester writes tests from the requirements. It can't edit the implementation or existing tests: the write policy refuses it, and it has no shell.
- **Existing tests stay.** Overwriting a test file so that a test disappears, loses assertions or is skipped is refused at once. The same check runs again in the review, because files can also change through the shell. If existing test files were edited, the original versions are run against the new code in a second container, and a failure is shown to the approver.
- **Static analysis first.** Ruff, Bandit, optional Semgrep, a credential scan, coverage of the changed lines and an optional vulnerability lookup give the same answer every time. Inline suppressions such as `# nosec` and the repository's own lint configuration are ignored, since an agent could edit them. Only problems on changed lines can block.
- **The model's review has limited power.** A comment can send the work back only if it quotes a line that really is in the change, concerns correctness, security or error handling, agrees with the reviewer's own verdict, and wasn't already sent back once. After that it is shown to a person instead.
- **The approved code is the reviewed code.** A hash of the changed files is taken at review time and checked again at final verification and before publishing.

## Shared state

`EngineeringState` (`devpilot/orchestration/state.py`) is a typed dictionary with one field per result. Agents return Pydantic models; the state stores plain JSON, so reading a checkpoint never imports classes named in it. Files are not in the state: they stay in the workspace, and a copy taken before the first change (`Baseline`) is what every diff is measured against.

## Limits

| Limit | Setting | Default |
|---|---|---|
| Repair rounds | `DEVPILOT_MAX_REPAIR_ITERATIONS` | 3 |
| Plan attempts | `DEVPILOT_MAX_PLAN_ATTEMPTS` | 2 |
| Coder steps (half as many in a repair) | `DEVPILOT_MAX_STEPS` | 40 |
| Cost and tokens, shared by all agents | `DEVPILOT_MAX_COST_USD`, `DEVPILOT_MAX_TOKENS` | $2, 1.5 million |
| Retries of one model request | `DEVPILOT_PROVIDER_MAX_RETRIES` | 2 |
| Retries of a whole node after an outage | fixed | 1 |
| Node executions | `Workflow.recursion_limit()` | derived from the above |

A repair that changes no file ends the task early.

## Checkpoints, interruption and approval

A checkpoint is written after every node (SQLite or PostgreSQL).

- **Shutdown.** The worker stops claiming tasks and lets running ones reach the end of a step. They return to the queue and continue from the last checkpoint.
- **Crash.** Workers write a heartbeat. A task without one for 90 seconds is queued again, at most three times.
- **Error.** An outage that outlasts the retries ends the task as `failed`. `devpilot retry` or **Continue task** resumes it.
- **Approval.** `interrupt()` stops the graph before publishing, and before coding if `DEVPILOT_REQUIRE_PLAN_APPROVAL` is set. A decision belongs to the id of one interrupt, so approving a plan can't count as approving the publication, even if a worker dies between them.

```mermaid
sequenceDiagram
    participant U as User
    participant API
    participant DB as Database
    participant W as Worker
    participant S as Sandbox
    participant GH as GitHub
    U->>API: submit task
    API->>DB: store task (queued)
    API-->>W: notify (Redis or in-process)
    W->>DB: claim, then checkpoint after every node
    W->>S: run commands and tests (no network, no credentials)
    W->>DB: events, findings, test reports
    W->>DB: awaiting_approval, container removed
    U->>API: approve
    API-->>W: notify
    W->>W: check that the files are the reviewed ones
    W->>GH: push branch, open pull request
    W->>DB: finished, store memory
```

## Adding an agent

Subclass `SpecialistAgent`, return the state fields it owns, add a node and its edges in `Workflow.compile`, and list it in `NODE_AGENTS`. Give it a write policy, and don't give it a shell unless it needs one: with a shell, a write policy can be bypassed. Then script it in `tests/test_workflow.py`.
