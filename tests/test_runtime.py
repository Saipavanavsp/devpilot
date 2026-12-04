"""Queue notification, rate limits and logging."""

import json
import logging

import fakeredis
import pytest

from devpilot import cli
from devpilot.db.models import Task
from devpilot.observability import JsonFormatter, TextFormatter, task_scope
from devpilot.runtime.local import LocalRunner
from devpilot.runtime.worker import LocalNotifier, RedisNotifier
from devpilot.web.ratelimit import RateLimiter
from tests.scripted import ScriptedProvider, WorkspaceSandbox
from tests.test_workflow import BUGGY, TESTER, check, edit, finish


def test_redis_notifier_wakes_a_worker_and_is_bounded():
    client = fakeredis.FakeRedis()
    notifier = RedisNotifier(client)
    for n in range(1_100):
        notifier.notify(str(n))

    assert client.llen("devpilot:tasks") == 1_000
    notifier.wait(1)
    assert client.llen("devpilot:tasks") == 999


def test_a_lost_redis_does_not_break_submission(monkeypatch):
    server = fakeredis.FakeServer()
    server.connected = False
    monkeypatch.setattr("devpilot.runtime.worker.POLL_SECONDS", 0)
    notifier = RedisNotifier(fakeredis.FakeRedis(server=server))

    notifier.notify("t")  # the worker finds the task in the database
    notifier.wait(0)
    LocalNotifier().wait(0)


@pytest.mark.parametrize("client", [None, fakeredis.FakeRedis()])
def test_rate_limit_counts_per_key(client):
    limiter = RateLimiter(client)

    assert [limiter.hit("a", 2, 3600) is None for _ in range(3)] == [True, True, False]
    assert limiter.hit("b", 2, 3600) is None


def test_rate_limits_survive_a_lost_redis():
    server = fakeredis.FakeServer()
    server.connected = False
    limiter = RateLimiter(fakeredis.FakeRedis(server=server))

    assert limiter.hit("a", 1, 3600) is None
    assert limiter.hit("a", 1, 3600) is not None


@pytest.mark.parametrize("formatter", [JsonFormatter(), TextFormatter()])
def test_logs_carry_ids_and_no_credentials(formatter):
    token = "sk-ant-" + "q" * 40
    record = logging.makeLogRecord(
        {"name": "devpilot", "levelname": "INFO", "msg": f"using {token}", "key": token, "n": 3}
    )
    with task_scope("task-1", "trace-1"):
        line = formatter.format(record)

    assert token not in line and "task-1" in line and "[REDACTED]" in line
    if isinstance(formatter, JsonFormatter):
        entry = json.loads(line)
        assert (entry["trace_id"], entry["n"]) == ("trace-1", 3)


def test_multi_agent_run_from_the_command_line(tmp_path, monkeypatch, capsys):
    project = tmp_path / "project"
    project.mkdir()
    (project / "calc.py").write_text(BUGGY)
    (project / "tests").mkdir()
    (project / "tests" / "test_calc.py").write_text("def test_zero():\n    assert True\n")
    for name in ("DEVPILOT_DATABASE_URL", "DEVPILOT_PROVIDER", "DEVPILOT_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DEVPILOT_RUNS_DIR", str(tmp_path / "runs"))
    provider = ScriptedProvider(coder=[[[edit("a - b", "a + b")], finish()]], tester=[TESTER])
    original = LocalRunner.__init__

    def scripted(self, settings):
        original(
            self, settings, provider=provider,
            sandbox_opener=lambda path, _settings: WorkspaceSandbox(path, check),
        )  # fmt: skip

    monkeypatch.setattr(LocalRunner, "__init__", scripted)
    arguments = ["--env-file", str(tmp_path / "none")]

    code = cli.main([*arguments, "run", "Fix add", "--multi", "--workspace", str(project)])

    out = capsys.readouterr().out
    assert code == 0, out
    assert "--- reviewer: reviewer" in out and "Status: finished" in out
    assert "return a + b" in (project / "calc.py").read_text()
    assert cli.main([*arguments, "tasks"]) == 0
    assert "finished" in capsys.readouterr().out
    assert cli.main([*arguments, "search", "add numbers", "--path", str(project)]) == 0
    assert "calc.py:1-2" in capsys.readouterr().out
    assert cli.main([*arguments, "approve", "unknown"]) == 2
    with LocalRunner(cli.load_settings(None)).database.session() as session:
        assert session.query(Task).count() == 1
