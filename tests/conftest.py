import os
import uuid
from dataclasses import dataclass, field

import pytest
from sqlalchemy import create_engine, make_url, text

from devpilot.db import Database, normalize_url
from devpilot.sandbox import CommandResult


@dataclass
class FakeSandbox:
    """Records commands and replays canned results instead of starting Docker."""

    results: list[CommandResult] = field(default_factory=list)
    commands: list[str] = field(default_factory=list)

    def run(self, command: str, timeout: int | None = None) -> CommandResult:
        self.commands.append(command)
        if self.results:
            return self.results.pop(0)
        return CommandResult(exit_code=0, output="1 passed in 0.01s")


@pytest.fixture
def fake_sandbox() -> FakeSandbox:
    return FakeSandbox()


# Set this to a PostgreSQL server (with pgvector) to run every storage test there as well.
POSTGRES_URL = os.environ.get("DEVPILOT_TEST_DATABASE_URL")


@pytest.fixture(
    params=[
        "sqlite",
        pytest.param(
            "postgres",
            marks=pytest.mark.skipif(
                not POSTGRES_URL, reason="set DEVPILOT_TEST_DATABASE_URL to run on PostgreSQL"
            ),
        ),
    ]
)
def database(request, tmp_path):
    """A migrated, empty database. PostgreSQL tests each get a database of their own."""
    if request.param == "sqlite":
        database = Database(f"sqlite:///{(tmp_path / 'test.db').as_posix()}")
        database.migrate()
        yield database
        database.dispose()
        return
    server = make_url(normalize_url(POSTGRES_URL))
    name = f"devpilot_test_{uuid.uuid4().hex[:12]}"
    admin = create_engine(server, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(text(f"CREATE DATABASE {name}"))
    database = Database(server.set(database=name).render_as_string(hide_password=False))
    try:
        database.migrate()
        yield database
    finally:
        database.dispose()
        with admin.connect() as connection:
            connection.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))
        admin.dispose()
