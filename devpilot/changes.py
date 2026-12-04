"""What an agent changed, measured against a copy of the workspace taken before it started.

A copy works the same for git repositories and plain folders, can't be altered by anything in the
sandbox, and survives a restart.
"""

import difflib
import os
import shutil
import stat
from dataclasses import dataclass, field
from pathlib import Path

from devpilot.secretscan import is_secret_file, redact
from devpilot.tools import IGNORED_DIRS

ARTIFACT_DIRS = IGNORED_DIRS | {".mypy_cache", "htmlcov", ".tox"}
ARTIFACT_SUFFIXES = (".pyc", ".pyo", ".coverage")
MAX_FILE_BYTES = 2_000_000
MAX_DIFF_CHARS = 400_000


@dataclass
class FileChange:
    path: str
    status: str  # added, modified or deleted
    diff: str
    # Line numbers in the new version that were added or changed.
    changed_lines: set[int] = field(default_factory=set)
    additions: int = 0
    deletions: int = 0


@dataclass
class ChangeSet:
    files: list[FileChange]

    def __bool__(self) -> bool:
        return bool(self.files)

    @property
    def paths(self) -> list[str]:
        """Files that still exist after the change."""
        return [change.path for change in self.files if change.status != "deleted"]

    def lines(self, path: str) -> set[int]:
        return next((c.changed_lines for c in self.files if c.path == path), set())

    def text(self, limit: int = MAX_DIFF_CHARS) -> str:
        """The unified diff, redacted. Over the limit, every file gets a fair share."""
        diffs = [change.diff for change in self.files]
        if sum(map(len, diffs)) > limit:
            share = max(limit // len(diffs), 400)
            diffs = [
                diff if len(diff) <= share else f"{diff[:share]}\n... [diff truncated]\n"
                for diff in diffs
            ]
        return redact("\n".join(diffs))

    def stat(self) -> str:
        lines = [f" {c.status:<8} {c.path} (+{c.additions} -{c.deletions})" for c in self.files]
        return "\n".join(lines)


def workspace_files(root: Path, skip: frozenset[Path] = frozenset()) -> dict[str, Path]:
    """Regular files under root by relative path, without caches, links and special files."""
    found: dict[str, Path] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            name
            for name in dirnames
            if name not in ARTIFACT_DIRS and (Path(dirpath) / name).resolve() not in skip
        )
        for filename in sorted(filenames):
            path = Path(dirpath) / filename
            if filename.endswith(ARTIFACT_SUFFIXES) or is_secret_file(filename):
                continue
            try:
                info = path.lstat()
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode) and info.st_size <= MAX_FILE_BYTES:
                found[path.relative_to(root).as_posix()] = path
    return found


def read_text(path: Path) -> str | None:
    """The file's text, or None for binary files and files that are gone."""
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if b"\0" in raw[:8_000]:
        return None
    return raw.decode("utf-8", errors="replace").replace("\r\n", "\n")


class Baseline:
    """The workspace as it was before the first change."""

    def __init__(self, directory: Path, workspace: Path, skip: frozenset[Path] = frozenset()):
        self.directory = directory
        self.workspace = workspace
        self.skip = skip | {directory.resolve()}

    def create(self) -> None:
        """Copy the workspace once. A resumed task keeps the copy made before the restart."""
        marker = self.directory / ".complete"
        if marker.exists():
            return
        shutil.rmtree(self.directory, ignore_errors=True)
        files = self.directory / "files"
        files.mkdir(parents=True)
        for relative, source in workspace_files(self.workspace, self.skip).items():
            target = files / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        marker.touch()

    def remove(self) -> None:
        shutil.rmtree(self.directory, ignore_errors=True)

    def files(self) -> dict[str, Path]:
        return workspace_files(self.directory / "files")

    def text(self, path: str) -> str | None:
        return read_text(self.directory / "files" / path)

    def changes(self) -> ChangeSet:
        before, after = self.files(), workspace_files(self.workspace, self.skip)
        changes: list[FileChange] = []
        for path in sorted(before.keys() | after.keys()):
            old_file, new_file = before.get(path), after.get(path)
            if old_file and new_file and old_file.read_bytes() == new_file.read_bytes():
                continue
            old = read_text(old_file) if old_file else ""
            new = read_text(new_file) if new_file else ""
            status = "added" if not old_file else "deleted" if not new_file else "modified"
            if old is None or new is None:
                changes.append(FileChange(path, status, f"Binary file {path} {status}\n"))
            elif old != new or status != "modified":
                changes.append(_text_change(path, status, old, new))
        return ChangeSet(changes)


def _text_change(path: str, status: str, old: str, new: str) -> FileChange:
    old_lines, new_lines = old.splitlines(), new.splitlines()
    changed: set[int] = set()
    additions = deletions = 0
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag != "equal":
            changed.update(range(j1 + 1, j2 + 1))
            additions += j2 - j1
            deletions += i2 - i1
    diff = "\n".join(
        difflib.unified_diff(
            old_lines,
            new_lines,
            "/dev/null" if status == "added" else f"a/{path}",
            "/dev/null" if status == "deleted" else f"b/{path}",
            lineterm="",
        )
    )
    return FileChange(path, status, diff + "\n", changed, additions, deletions)
