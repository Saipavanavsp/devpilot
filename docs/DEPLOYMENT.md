# Deployment

## One person, one machine

```bash
devpilot web        # http://127.0.0.1:8000
```

This starts the server and a worker in one process and keeps everything in `runs/devpilot.db` (SQLite). It needs Docker for the sandbox. Build the dashboard once with `cd frontend && npm ci && npm run build`; without it the server shows the 1.x page.

## Docker Compose

`docker-compose.yml` runs PostgreSQL with pgvector, Redis, the web server and a worker.

```bash
cat > .env <<EOF
POSTGRES_PASSWORD=$(openssl rand -hex 24)
DEVPILOT_SECRET_KEY=$(openssl rand -hex 32)
DEVPILOT_WEB_TOKEN=$(openssl rand -hex 24)
DOCKER_GID=$(stat -c %g /var/run/docker.sock)
ANTHROPIC_API_KEY=...
GITHUB_TOKEN=...
EOF
docker compose up -d --build
```

Open http://localhost:8000 and create the first account with the value of `DEVPILOT_WEB_TOKEN`.

| Service | Notes |
|---|---|
| `web` | Read-only container without Docker access. Published on 127.0.0.1 only |
| `worker` | Unprivileged user with access to the Docker socket. Scale with `--scale worker=2` |
| `data-permissions` | Runs once and gives the data directory to the worker's user |
| `postgres` | The only service with state worth backing up |
| `redis` | Notifications and rate limits. Losing it delays tasks by seconds and loses none |

**The data directory has the same path inside and outside.** The worker asks the host's Docker daemon to mount workspaces, and the daemon resolves paths on the host. Set it with `DEVPILOT_DATA_DIR` (default `/var/lib/devpilot`). On Docker Desktop for Windows use the form the daemon sees, for example `/run/desktop/mnt/host/c/devpilot-data`.

**The worker controls Docker, which equals root on the host.** See [SECURITY.md](SECURITY.md#remaining-risks).

**Ollama on the host:** `DEVPILOT_PROVIDER=ollama` and `OLLAMA_URL=http://host.docker.internal:11434`. On Linux add `extra_hosts: ["host.docker.internal:host-gateway"]` to the worker and let Ollama listen on the Docker bridge address.

### Public address

Put a reverse proxy with HTTPS in front, set `DEVPILOT_WEB_ALLOWED_HOSTS` to the public name, and consider `DEVPILOT_WEB_ALLOWED_REPOS`. Turn off buffering for `/events/stream` (the server sends `X-Accel-Buffering: no` for nginx).

## Operations

| Task | How |
|---|---|
| Upgrade | Pull, then `docker compose up -d --build`. The schema is migrated at start, under a lock |
| Stop | `docker compose stop` lets tasks reach a safe point for up to 60 seconds. They resume later |
| Back up | `docker compose exec postgres pg_dump -U devpilot devpilot`, plus `DEVPILOT_SECRET_KEY`: without it, stored API keys can't be read |
| Clean up | `devpilot cleanup --days 14` removes leftover containers and old workspaces |
| Watch | `GET /api/v1/health` and `/api/v1/ready`; JSON logs with `trace_id` and `task_id` |

## Settings

Every variable is in [.env.example](../.env.example). The ones that matter for a server:

| Variable | Default | Meaning |
|---|---|---|
| `DEVPILOT_DATABASE_URL` | SQLite in `runs/` | `postgresql://user:password@host/db` |
| `DEVPILOT_REDIS_URL` | none | Without it workers poll every two seconds, and rate limits count per process |
| `DEVPILOT_SECRET_KEY` | none | Needed to store API keys; at least 32 characters |
| `DEVPILOT_WEB_TOKEN` | none | Needed to listen on a public address; also creates the first account |
| `DEVPILOT_ALLOW_REGISTRATION` | `false` | Lets anyone create an account with an organisation of their own |
| `DEVPILOT_WEB_MAX_JOBS` | 2 | Tasks one worker runs at once |
| `DEVPILOT_WEB_RUNS_PER_HOUR` | 20 | Tasks an organisation may submit per hour |
| `DEVPILOT_LOCAL_REPOS_DIR` | none | Folder whose subfolders the default organisation can connect |
| `DEVPILOT_LOG_JSON` | `false` | Structured logs |

## The public demo

The demo is a static site: the normal dashboard, answering from a recording of real runs instead of a server. A public server that runs agents would need paid models and a Docker host that strangers can use, so there is none.

```bash
python scripts/record_demo.py runs/devpilot.db frontend/demo/demo.json
cd frontend && npm run build:demo     # dist-demo/ can be served by any web server
```
