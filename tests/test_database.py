from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import text

from devpilot.db import Database, normalize_url
from devpilot.db.models import Base, Organisation, Repository, Task


def test_migrations_produce_the_models_schema(database):
    with database.engine.connect() as connection:
        context = MigrationContext.configure(connection, opts={"compare_type": False})
        differences = compare_metadata(context, Base.metadata)

    # The full-text indexes exist only on PostgreSQL and are created by the migration.
    assert [d for d in differences if not (d[0] == "remove_index" and "search" in d[1].name)] == []


def test_migrating_twice_is_harmless(database):
    database.migrate()
    with database.engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM alembic_version")) == 1


def test_deleting_an_organisation_deletes_its_data(database):
    with database.session() as session:
        org = Organisation(name="Org")
        session.add(org)
        session.flush()
        session.add(Repository(org_id=org.id, kind="github", full_name="o/r"))
        session.add(Task(id="t", org_id=org.id, title="t", description="", provider="p", model="m"))
        session.flush()
        session.delete(org)
    with database.session() as session:
        assert session.query(Repository).count() == session.query(Task).count() == 0


def test_common_postgres_urls_use_psycopg():
    for url in ("postgres://u:p@h/d", "postgresql://u:p@h/d", "postgresql+psycopg://u:p@h/d"):
        assert normalize_url(url) == "postgresql+psycopg://u:p@h/d"
    database = Database("postgres://u:secret@h/d")
    assert database.is_postgres and "secret" not in repr(database.engine)
