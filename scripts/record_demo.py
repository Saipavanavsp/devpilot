"""Record a DevPilot database as a read-only demo for a static web site.

The demo is the normal dashboard with every answer taken from this recording, so it shows only what
real runs produced. Local folder names are replaced, because they contain the user's home directory.

    python scripts/record_demo.py runs/devpilot.db frontend/demo/demo.json
    cd frontend && npm run build:demo
"""

import argparse
import json
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import select

from devpilot.config import Settings
from devpilot.db import Database
from devpilot.db.models import Repository, Task
from devpilot.secretscan import redact, scan
from devpilot.web.app import create_app

ACCOUNT = {"email": "demo@example.com", "name": "Demo", "password": "only-for-the-recording"}
STATUSES = [
    "active",
    "awaiting_approval",
    "finished",
    "unverified",
    "failed",
    "rejected",
    "cancelled",
]
SEVERITIES = ["critical", "high", "medium", "low"]
TASK_VIEWS = ["events?count=1000", "diff", "tests", "review", "model-calls"]


def folder_names(database: Database) -> dict[str, str]:
    """Absolute paths in the recording and the short names that replace them."""
    names: dict[str, str] = {}
    with database.session() as session:
        for path in session.scalars(
            select(Repository.full_name).where(Repository.kind == "folder")
        ):
            name = re.sub(r"-(multi|single)-\d+$", "", Path(path).name)
            names[path] = f"benchmark/{name}"
        for path in session.scalars(select(Task.workspace)):
            if path:
                names.setdefault(path, f"workspace/{Path(path).name}")
    return names


def record(client: TestClient) -> dict[str, Any]:
    client.post("/api/v1/auth/register", json=ACCOUNT).raise_for_status()
    login = client.post(
        "/api/v1/auth/login", json={k: ACCOUNT[k] for k in ("email", "password")}
    ).json()
    headers = {"Authorization": f"Bearer {login['token']}"}
    data: dict[str, Any] = {}

    def get(path: str, key: str | None = None) -> Any:
        response = client.get(f"/api/v1{path}", headers=headers)
        response.raise_for_status()
        is_json = "json" in response.headers["content-type"]
        data[key or path.split("?")[0]] = response.json() if is_json else response.text
        return data[key or path.split("?")[0]]

    org = f"/orgs/{get('/auth/me')['organisations'][0]['id']}"
    for path in ("/stats", "/settings", "/members", "/pull-requests"):
        get(org + path)
    for status in STATUSES:
        path = f"{org}/tasks?limit=20&offset=0&status={status}"
        get(path, path)
    for severity in ["", *SEVERITIES]:
        query = f"limit=20&offset=0&severity={severity}" if severity else "limit=100"
        get(f"{org}/findings?{query}", f"{org}/findings?{query}" if severity else None)
    for task in get(f"{org}/tasks?limit=100")["items"]:
        get(f"{org}/tasks/{task['id']}")
        for view in TASK_VIEWS:
            get(f"{org}/tasks/{task['id']}/{view}")
    for repository in get(f"{org}/repositories?limit=100")["items"]:
        get(f"{org}/repositories/{repository['id']}")
        get(f"{org}/repositories/{repository['id']}/memories?limit=100")
    return data


def replace_paths(text: str, names: dict[str, str]) -> str:
    for path, name in sorted(names.items(), key=lambda item: -len(item[0])):
        for variant in {path, path.replace("\\", "/")}:
            text = text.replace(json.dumps(variant)[1:-1], name)
    return text


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("database", type=Path, help="SQLite database of DevPilot.")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
        # A copy, so the demo account never ends up in the real database.
        copy = Path(directory) / "devpilot.db"
        for suffix in ("", "-wal"):
            source = args.database.with_name(args.database.name + suffix)
            if source.exists():
                shutil.copyfile(source, copy.with_name(copy.name + suffix))
        settings = Settings(
            anthropic_api_key=None, github_token=None, provider="ollama", model="qwen3:8b",
            runs_dir=Path(directory), database_url=f"sqlite:///{copy.as_posix()}",
            web_runs_per_hour=10_000,
        )  # fmt: skip
        with TestClient(create_app(settings), base_url="http://localhost") as client:
            names = folder_names(client.app.state.services.get().database)  # type: ignore[attr-defined]
            data = record(client)
    text = replace_paths(json.dumps(data, ensure_ascii=False, separators=(",", ":")), names)
    home = json.dumps(str(Path.home()))[1:-1]
    if home in text or Path.home().as_posix() in text:
        print("The recording still contains the home directory; not written.", file=sys.stderr)
        return 1
    if redact(text) != text or any(m.kind != "Hardcoded credential" for m in scan(text)):
        print("The recording contains something like a credential; not written.", file=sys.stderr)
        return 1
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(text, encoding="utf-8")
    print(f"Wrote {args.output} ({len(text) / 1e6:.1f} MB, {len(data)} answers)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
