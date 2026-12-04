# API reference

Base path `/api/v1`, JSON in and out. The server generates the full schema: `/api/v1/openapi.json`, or `/api/docs` to browse it.

## Conventions

- **Authentication.** `POST /auth/login` returns a token. Send it as `Authorization: Bearer <token>`. It expires after `DEVPILOT_SESSION_HOURS` (12).
- **Organisations.** Everything else is below `/orgs/{org_id}`. Ids of other organisations answer 404, the same as ids that don't exist.
- **Roles.** `viewer` reads; `developer` also submits, cancels and retries tasks and connects repositories; `admin` also approves, changes settings, keys and members, and removes repositories; `owner` can also make other owners.
- **Lists** take `limit` (1 to 100) and `offset` and return `{"items", "total", "limit", "offset"}`.
- **Errors** have one format: `{"error": {"code": "rate_limited", "message": "...", "details": null}}`.

| Status | Meaning |
|---|---|
| 401, 403, 404 | Not signed in, role too low, unknown |
| 409 | Not possible in the current state, such as approving a task that isn't waiting |
| 411, 413 | No `Content-Length`, or a body over 1 MB |
| 422 | Invalid body; `details` names the fields. Values are never repeated, since they can be passwords |
| 429 | Limit reached; see `Retry-After` |
| 502 | GitHub refused or failed |

## Endpoints

| Method and path | Role | Purpose |
|---|---|---|
| `GET /health`, `GET /ready` | none | Process is up; database answers |
| `GET /auth/setup` | none | Whether the first account still has to be created |
| `POST /auth/register`, `/auth/login` | none | Create an account (if open), sign in |
| `POST /auth/logout`, `/auth/password`, `GET /auth/me` | any | Session and account |
| `POST /orgs` | any | Create an organisation |
| `GET /orgs/{id}/members` | viewer | Members and roles |
| `POST /members`, `PUT` and `DELETE /members/{user}` | admin | Manage members |
| `GET /audit` | admin | Who did what |
| `GET /repositories`, `/repositories/{id}` | viewer | Connected repositories with index state |
| `POST /repositories`, `POST /repositories/{id}/index` | developer | Connect; queue an index update |
| `DELETE /repositories/{id}` | admin | Remove with index and memories |
| `POST /repositories/{id}/search` | viewer | Code search with citations |
| `GET /repositories/{id}/memories`, `DELETE .../{memory}` | viewer, developer | Engineering memory |
| `GET /repositories/{id}/ci-runs`, `.../{run}/analysis` | viewer | Workflow runs; why one failed |
| `POST /tasks` | developer | Submit a task |
| `GET /tasks`, `/tasks/{id}` | viewer | List (filter by `status`, `repository_id`, `query`); detail with plan, agents, approvals, report |
| `GET /tasks/{id}/diff`, `/review`, `/tests`, `/model-calls` | viewer | Results and cost |
| `GET /tasks/{id}/events`, `/events/stream` | viewer | The trace, as a list or as Server-Sent Events |
| `POST /tasks/{id}/decision` | admin | Approve or reject the plan or the publication |
| `POST /tasks/{id}/cancel`, `/retry` | developer | Stop; continue a failed task from its checkpoint |
| `GET /findings`, `/pull-requests`, `/stats` | viewer | Overviews |
| `GET /settings`, `PUT /settings` | viewer, admin | Models and limits. A limit can only be lowered below the server's own |
| `PUT` and `DELETE /credentials/{anthropic,gemini,github}` | admin | Write-only API keys |

## Example

```bash
API=http://localhost:8000/api/v1
TOKEN=$(curl -s $API/auth/login -H 'Content-Type: application/json' \
  -d '{"email":"me@example.com","password":"..."}' | jq -r .token)
AUTH="Authorization: Bearer $TOKEN"
ORG=$(curl -s $API/auth/me -H "$AUTH" | jq -r '.organisations[0].id')

REPO=$(curl -s $API/orgs/$ORG/repositories -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"full_name":"octocat/hello-world"}' | jq -r .id)

# Solve an issue. Use "description" for a free-text task or "ci_run_id" for a failed CI run.
TASK=$(curl -s $API/orgs/$ORG/tasks -H "$AUTH" -H 'Content-Type: application/json' \
  -d "{\"repository_id\":\"$REPO\",\"issue_number\":12}" | jq -r .id)

curl -N $API/orgs/$ORG/tasks/$TASK/events/stream -H "$AUTH"

# Nothing is pushed until someone approves.
curl -s $API/orgs/$ORG/tasks/$TASK/decision -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"approved":true,"comment":"Looks right"}'
```

The stream sends `trace` events with `seq`, `type`, `agent` and `payload`, `status` when the task's status changes, and `end` when it is over. It closes after ten minutes; reconnect with `?after=<last seq>`.

## Task states

`queued`, `running`, `awaiting_approval`, then one of:

| State | Meaning |
|---|---|
| `finished` | Verified, and published if that was asked for and approved |
| `unverified` | Tests or blocking findings could not be resolved; nothing is published |
| `rejected`, `cancelled` | A person decided so |
| `budget_exceeded`, `refused` | Cost or token limit; the model declined |
| `failed` | An error such as an outage. Can be retried |

## The 1.x API

`GET /api/config`, `POST` and `GET /api/runs`, and `GET /api/runs/{id}/events` still work and run the single agent. They use `DEVPILOT_WEB_TOKEN` instead of accounts and are for one person on one machine. `DEVPILOT_LEGACY_API=false` removes them; the Compose file does that.
