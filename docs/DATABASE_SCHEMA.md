# Database schema

Defined in `devpilot/db/models.py`, created by the Alembic migrations in `devpilot/db/migrations`. The same schema runs on PostgreSQL 15+ with pgvector and on SQLite. The test suite runs the storage tests on both and checks that the migrations produce exactly the models.

```mermaid
erDiagram
    users ||--o{ sessions : has
    users ||--o{ memberships : has
    organisations ||--o{ memberships : has
    organisations ||--o{ credentials : stores
    organisations ||--o{ repositories : connects
    organisations ||--o{ tasks : owns
    repositories ||--o{ documents : "indexed as"
    documents ||--o{ chunks : "split into"
    repositories ||--o{ memories : learned
    repositories |o--o{ tasks : "worked on by"
    tasks ||--o{ task_events : traced
    tasks ||--o{ agent_runs : ran
    tasks ||--o{ model_calls : called
    tasks ||--o{ review_findings : found
    tasks ||--o{ test_reports : tested
    tasks ||--o{ approvals : asked
```

| Table | Holds | Notes |
|---|---|---|
| `users` | E-mail address, name, scrypt hash | |
| `sessions` | SHA-256 of the token, expiry | The token itself is never stored |
| `organisations` | Name, settings | One is the default organisation, used by the command line |
| `memberships` | Role per user and organisation | |
| `credentials` | Encrypted API keys | |
| `audit_log` | Who did what | No foreign keys, so entries outlive what they describe |
| `repositories` | Kind (`github`, `local`, `folder`, `scratch`), index state, statistics | |
| `documents` | One row per indexed file: path, SHA-256, language, imports | Unique per repository and path |
| `chunks` | Repository, path, symbol, kind, line range, content, search terms, embedding and its model, index version, file time | Vector search uses `embedding`; the full-text index is on `search_text` |
| `memories` | Kind, title, content, embedding, evidence, `active` or `stale` | |
| `tasks` | Request, state, workspace, branch, plan, report, diff, totals, heartbeat | `kind` is `engineering` or `index` |
| `task_events` | The ordered trace | Unique per task and `seq` |
| `agent_runs` | Start, end and status of every agent | |
| `model_calls` | Tokens, cost, time, retries and errors of every request | |
| `review_findings` | One row per finding, updated across repair rounds | `resolved` when no longer reported |
| `test_reports` | Counts, coverage, failures of every test run | |
| `approvals` | Question, decision, who and when | Tied to the id of one interrupt |

LangGraph keeps its checkpoints in its own tables (PostgreSQL) or in `runs/checkpoints.db` (SQLite). They are deleted when a task ends, except after an error, so that it can be retried.

## Types

- **Embeddings** are `vector` columns on PostgreSQL and packed 32-bit floats on SQLite. The size isn't fixed, because it depends on the embedding model.
- **JSON** is `JSONB` on PostgreSQL.
- **Times** are UTC with a timezone on both.

## Deleting

Deleting an organisation deletes everything it owns. Deleting a repository deletes its index and memories; its tasks stay in the history.

## Changing the schema

Edit the models, then create a migration against an up-to-date database and check the result by hand:

```python
from alembic import command
from alembic.config import Config
from devpilot.db import MIGRATIONS, Database

database = Database("sqlite:///scratch.db")
database.migrate()
config = Config()
config.set_main_option("script_location", str(MIGRATIONS))
with database.engine.connect() as connection:
    config.attributes["connection"] = connection
    command.revision(config, "What changes", autogenerate=True, rev_id="0002")
```

`devpilot migrate`, `devpilot web` and `devpilot worker` apply migrations at start. On PostgreSQL an advisory lock keeps several processes from doing it at once.
