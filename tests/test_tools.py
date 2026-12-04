import os

import pytest

from devpilot.sandbox import CommandResult
from devpilot.tools import TOOL_SPECS, ToolExecutor, truncate_middle, workspace_fingerprint


@pytest.fixture
def executor(tmp_path, fake_sandbox):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("[core]\n")
    return ToolExecutor(tmp_path, fake_sandbox, command_timeout=60)


def test_every_spec_has_a_handler(executor):
    for spec in TOOL_SPECS:
        assert spec["name"] in executor._handlers


def test_list_files_skips_git(executor):
    result = executor.execute("list_files", {})

    assert result.content == "src/app.py"


def test_read_file_numbers_lines(executor):
    result = executor.execute("read_file", {"path": "src/app.py"})

    assert result.content == "1| def add(a, b):\n2|     return a - b"


def test_read_file_line_range(executor):
    result = executor.execute("read_file", {"path": "src/app.py", "start_line": 2})

    assert result.content == "2|     return a - b"


def test_container_paths_map_to_workspace(executor):
    result = executor.execute("read_file", {"path": "/workspace/src/app.py", "end_line": 1})

    assert result.content == "1| def add(a, b):"


@pytest.mark.parametrize("path", ["../outside.txt", "/etc/passwd", "src/../../x", ".git/config"])
def test_rejects_paths_outside_workspace(executor, path):
    result = executor.execute("write_file", {"path": path, "content": "x"})

    assert result.is_error


def test_write_file_creates_directories(executor, tmp_path):
    result = executor.execute("write_file", {"path": "pkg/new.py", "content": "x = 1\ny = 2\n"})

    assert not result.is_error
    assert result.content == "Wrote 2 lines to pkg/new.py"
    assert (tmp_path / "pkg" / "new.py").read_text() == "x = 1\ny = 2\n"


def test_edit_file_replaces_unique_match(executor, tmp_path):
    result = executor.execute(
        "edit_file", {"path": "src/app.py", "old_text": "a - b", "new_text": "a + b"}
    )

    assert not result.is_error
    assert "return a + b" in (tmp_path / "src" / "app.py").read_text()


def test_edit_file_rejects_missing_text(executor):
    result = executor.execute(
        "edit_file", {"path": "src/app.py", "old_text": "nope", "new_text": "x"}
    )

    assert result.is_error
    assert "not found" in result.content


def test_edit_file_rejects_ambiguous_text(executor, tmp_path):
    (tmp_path / "dup.py").write_text("x = 1\nx = 1\n")

    result = executor.execute("edit_file", {"path": "dup.py", "old_text": "x = 1", "new_text": ""})

    assert result.is_error
    assert "2 times" in result.content


def test_run_command_goes_through_sandbox(executor, fake_sandbox):
    fake_sandbox.results.append(CommandResult(exit_code=0, output="ok\n"))

    result = executor.execute("run_command", {"command": "echo ok"})

    assert fake_sandbox.commands == ["echo ok"]
    assert result.content == "exit code: 0\nok\n"


def test_run_command_blocks_dangerous_commands(executor, fake_sandbox):
    result = executor.execute("run_command", {"command": "sudo rm -rf /"})

    assert result.is_error
    assert "blocked" in result.content
    assert fake_sandbox.commands == []


def test_run_tests_tracks_outcome(executor, fake_sandbox):
    fake_sandbox.results.append(CommandResult(exit_code=1, output="1 failed"))

    executor.execute("run_tests", {"target": "tests/test_app.py"})

    assert fake_sandbox.commands == ["python -m pytest -q tests/test_app.py"]
    assert executor.last_tests_passed is False


def test_pytest_via_run_command_also_tracks_outcome(executor, fake_sandbox):
    fake_sandbox.results.append(CommandResult(exit_code=0, output="3 passed"))
    executor.execute("run_command", {"command": "python3 -m pytest tests/test_app.py"})
    assert executor.last_tests_passed is True

    executor.execute("run_command", {"command": "ls"})
    assert executor.last_tests_passed is True


def test_full_passing_run_verifies_until_the_workspace_changes(executor, tmp_path):
    assert not executor.tests_verified()
    assert executor.tests_passed is None

    executor.execute("run_tests", {})
    assert executor.tests_verified()
    assert executor.tests_passed is True

    # Same size as the original, so only a content check notices it.
    executor.execute("edit_file", {"path": "src/app.py", "old_text": "a - b", "new_text": "a + b"})
    assert not executor.tests_verified()
    assert executor.tests_passed is None


def test_changes_through_commands_also_invalidate(executor, tmp_path):
    executor.execute("run_tests", {})
    (tmp_path / "src" / "new.py").write_text("x = 1\n")  # e.g. written by run_command

    assert not executor.tests_verified()


def test_partial_or_failing_runs_do_not_verify(executor, fake_sandbox):
    executor.execute("run_tests", {"target": "tests/test_app.py"})
    executor.execute("run_command", {"command": "python -m pytest"})
    assert executor.last_tests_passed is True
    assert not executor.tests_verified()

    executor.execute("run_tests", {})
    fake_sandbox.results.append(CommandResult(exit_code=1, output="1 failed"))
    executor.execute("run_tests", {})
    assert not executor.tests_verified()
    assert executor.tests_passed is False


def test_run_with_nothing_passed_does_not_verify(executor, fake_sandbox):
    """E.g. every test skipped because a dependency is missing: pytest still exits 0."""
    fake_sandbox.results.append(CommandResult(exit_code=0, output="3 skipped in 0.01s"))

    result = executor.execute("run_tests", {})

    assert not executor.tests_verified()
    assert executor.tests_passed is False
    assert "no test passed" in result.content


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs POSIX FIFOs")
def test_fingerprint_never_opens_special_files(executor, tmp_path):
    """Sandbox code can create a FIFO in the workspace; opening it on the host would hang."""
    os.mkfifo(tmp_path / "trap")
    os.symlink("/dev/zero", tmp_path / "zero")

    before = workspace_fingerprint(tmp_path)  # returns instead of blocking

    os.remove(tmp_path / "zero")
    os.symlink("/dev/null", tmp_path / "zero")
    assert workspace_fingerprint(tmp_path) != before  # retargeting a link is a change


def test_finish_returns_summary(executor):
    result = executor.execute("finish", {"summary": "Fixed add()"})

    assert not result.is_error
    assert result.content == "Fixed add()"


def test_unknown_tool_and_bad_arguments_are_errors(executor):
    assert executor.execute("delete_everything", {}).is_error
    assert executor.execute("read_file", {"wrong": "arg"}).is_error


def test_truncate_middle_keeps_head_and_tail():
    text = "a" * 100 + "b" * 100

    truncated = truncate_middle(text, limit=50)

    assert truncated.startswith("a" * 25)
    assert truncated.endswith("b" * 25)
    assert "150 characters omitted" in truncated


def test_secret_files_are_refused_and_printed_tokens_redacted(tmp_path, fake_sandbox):
    (tmp_path / ".env").write_text("KEY=value\n")
    (tmp_path / ".env.example").write_text("KEY=\n")
    token = "ghp_" + "a" * 36
    fake_sandbox.results.append(CommandResult(0, f"token: {token}"))
    tools = ToolExecutor(tmp_path, fake_sandbox)

    assert "credentials" in tools.execute("read_file", {"path": ".env"}).content
    assert tools.execute("write_file", {"path": "x/id_rsa", "content": ""}).is_error
    assert not tools.execute("read_file", {"path": ".env.example"}).is_error
    assert token not in tools.execute("run_command", {"command": "env"}).content


def test_git_directory_is_protected_in_any_case(tmp_path, fake_sandbox):
    tools = ToolExecutor(tmp_path, fake_sandbox)

    assert tools.execute("write_file", {"path": ".GIT/hooks/pre-commit", "content": "x"}).is_error


def test_failed_edit_shows_the_closest_lines(tmp_path, fake_sandbox):
    (tmp_path / "a.py").write_text("def f():\n    x = 1\n    return x\n")
    tools = ToolExecutor(tmp_path, fake_sandbox)

    missed = tools.execute(
        "edit_file", {"path": "a.py", "old_text": "    x = 2\n    return x", "new_text": "y"}
    )
    done = tools.execute("edit_file", {"path": "a.py", "old_text": "gone", "new_text": "x = 1"})

    assert "2|     x = 1\n3|     return x" in missed.content
    assert "already contains" in done.content


def test_write_policy_sees_the_resulting_content(tmp_path, fake_sandbox):
    seen = []
    (tmp_path / "a.txt").write_text("one two")
    policy = lambda path, content: seen.append((path, content)) or "no"  # noqa: E731
    tools = ToolExecutor(tmp_path, fake_sandbox, write_policy=policy)

    result = tools.execute("edit_file", {"path": "a.txt", "old_text": "two", "new_text": "three"})

    assert result.is_error and seen == [("a.txt", "one three")]
    assert (tmp_path / "a.txt").read_text() == "one two"


def test_large_files_are_not_read(tmp_path, fake_sandbox):
    (tmp_path / "big.txt").write_text("x" * 5_000_001)

    assert "too large" in ToolExecutor(tmp_path, fake_sandbox).execute(
        "read_file", {"path": "big.txt"}
    ).content  # fmt: skip


def test_double_escaped_code_is_repaired_only_if_that_makes_it_valid(tmp_path, fake_sandbox):
    tools = ToolExecutor(tmp_path, fake_sandbox)

    tools.execute("write_file", {"path": "a.py", "content": "def f():\\n    return 1\\n"})
    assert (tmp_path / "a.py").read_text() == "def f():\n    return 1\n"
    tools.execute(
        "edit_file", {"path": "a.py", "old_text": "return 1", "new_text": "x = 1\\n    return x"}
    )
    assert (tmp_path / "a.py").read_text() == "def f():\n    x = 1\n    return x\n"
    valid = 'text = "a\\nb"\n'
    tools.execute("write_file", {"path": "b.py", "content": valid})
    assert (tmp_path / "b.py").read_text() == valid
    tools.execute("write_file", {"path": "c.txt", "content": "a\\nb"})
    assert (tmp_path / "c.txt").read_text() == "a\\nb"


def test_broken_python_is_reported_right_after_the_write(tmp_path, fake_sandbox):
    tools = ToolExecutor(tmp_path, fake_sandbox)

    result = tools.execute("write_file", {"path": "a.py", "content": "def f(:\n"})

    assert not result.is_error and "not valid Python" in result.content
