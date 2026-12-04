"""Finding indexable files and cutting them into chunks with symbol names and line ranges."""

import ast
import hashlib
import os
import stat
import warnings
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from devpilot.secretscan import is_secret_file, redact

LANGUAGES = {
    ".py": "python", ".pyi": "python", ".js": "javascript", ".jsx": "javascript",
    ".mjs": "javascript", ".ts": "typescript", ".tsx": "typescript", ".java": "java",
    ".go": "go", ".rs": "rust", ".rb": "ruby", ".php": "php", ".c": "c", ".h": "c", ".cpp": "cpp",
    ".hpp": "cpp", ".cs": "csharp", ".kt": "kotlin", ".swift": "swift", ".scala": "scala",
    ".sh": "shell", ".sql": "sql", ".html": "html", ".css": "css", ".md": "markdown",
    ".rst": "text", ".txt": "text", ".toml": "config", ".yaml": "config", ".yml": "config",
    ".ini": "config", ".cfg": "config", ".json": "config",
}  # fmt: skip
NAMED_FILES = {"Dockerfile": "config", "Makefile": "config", "Procfile": "config"}
SKIPPED_DIRS = {
    ".git", ".hg", ".svn", "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache", ".tox",
    ".nox", ".venv", "venv", "env", "node_modules", "dist", "build", "target", "vendor", ".next",
    "coverage", "htmlcov", "site-packages", ".idea", ".vscode", ".eggs",
}  # fmt: skip
GENERATED_NAMES = {
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "uv.lock", "Cargo.lock",
    "composer.lock", "go.sum",
}  # fmt: skip
GENERATED_SUFFIXES = (".min.js", ".min.css", ".map", "_pb2.py", ".generated.ts")
MAX_FILE_BYTES = 400_000
MAX_FILES = 20_000
MAX_CHUNK_LINES = 120
WINDOW_LINES = 60
WINDOW_OVERLAP = 10


@dataclass(frozen=True)
class SourceFile:
    path: str  # relative, with forward slashes
    language: str
    text: str
    sha256: str
    size: int
    modified: float


@dataclass(frozen=True)
class CodeChunk:
    path: str
    language: str
    kind: str  # module, class, function, method, section or block
    symbol: str | None
    start_line: int
    end_line: int
    content: str
    docstring: str = ""

    @property
    def content_hash(self) -> str:
        return hashlib.sha256(self.content.encode()).hexdigest()


@dataclass
class ParsedFile:
    chunks: list[CodeChunk]
    imports: list[str] = field(default_factory=list)


def language_of(path: str) -> str | None:
    pure = PurePosixPath(path)
    return NAMED_FILES.get(pure.name) or LANGUAGES.get(pure.suffix.lower())


def is_indexable(path: str) -> bool:
    pure = PurePosixPath(path)
    if any(part in SKIPPED_DIRS or part.endswith(".egg-info") for part in pure.parts[:-1]):
        return False
    if pure.name in GENERATED_NAMES or pure.name.endswith(GENERATED_SUFFIXES):
        return False
    return language_of(path) is not None and not is_secret_file(pure.name)


def scan_files(root: Path, skip: frozenset[Path] = frozenset()) -> Iterator[SourceFile]:
    """Yield readable text files. Links and special files are never followed or opened."""
    count = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            name
            for name in dirnames
            if name not in SKIPPED_DIRS
            and not name.endswith(".egg-info")
            and (Path(dirpath) / name).resolve() not in skip
        )
        for filename in sorted(filenames):
            full = Path(dirpath) / filename
            path = full.relative_to(root).as_posix()
            if not is_indexable(path):
                continue
            try:
                info = full.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE_BYTES:
                    continue
                raw = full.read_bytes()
            except OSError:
                continue
            if b"\0" in raw[:8_000]:
                continue
            count += 1
            if count > MAX_FILES:
                return
            yield SourceFile(
                path=path,
                language=language_of(path) or "text",
                text=raw.decode("utf-8", errors="replace").replace("\r\n", "\n"),
                sha256=hashlib.sha256(raw).hexdigest(),
                size=len(raw),
                modified=info.st_mtime,
            )


def parse_file(source: SourceFile) -> ParsedFile:
    text = redact(source.text)
    if source.language == "python":
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")  # e.g. invalid escapes in the target repository
                tree = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError):
            return ParsedFile(_windows(source, text))
        return ParsedFile(_python_chunks(source, text, tree), python_imports(tree, source.path))
    if source.language == "markdown":
        return ParsedFile(_markdown_chunks(source, text))
    return ParsedFile(_windows(source, text))


def python_imports(tree: ast.AST, path: str) -> list[str]:
    """Absolute dotted names of everything a module imports."""
    package = list(PurePosixPath(path).parts[:-1])
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = package[: len(package) - node.level + 1] if node.level else []
            module = ".".join([*base, *([node.module] if node.module else [])])
            if module:
                names.add(module)
            names.update(f"{module}.{a.name}".strip(".") for a in node.names if a.name != "*")
    return sorted(names)


def _slice(lines: list[str], start: int, end: int) -> str:
    return "\n".join(lines[start - 1 : end])


def _windows(
    source: SourceFile,
    text: str,
    *,
    kind: str = "block",
    symbol: str | None = None,
    first: int = 1,
    last: int | None = None,
) -> list[CodeChunk]:
    lines = text.split("\n")
    last = last or len(lines)
    chunks = []
    start = first
    while start <= last:
        end = min(start + WINDOW_LINES - 1, last)
        content = _slice(lines, start, end)
        if content.strip():
            chunks.append(
                CodeChunk(source.path, source.language, kind, symbol, start, end, content)
            )
        if end == last:
            break
        start = end - WINDOW_OVERLAP + 1
    return chunks


Definition = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef


def _first_line(node: Definition) -> int:
    return min([node.lineno, *(decorator.lineno for decorator in node.decorator_list)])


def _python_chunks(source: SourceFile, text: str, tree: ast.Module) -> list[CodeChunk]:
    lines = text.split("\n")
    chunks: list[CodeChunk] = []

    def add(node: Definition, symbol: str, kind: str) -> None:
        start, end = _first_line(node), node.end_lineno or node.lineno
        if isinstance(node, ast.ClassDef) and end - start >= MAX_CHUNK_LINES:
            # A long class becomes a header (fields, docstring) plus one chunk per method.
            members = [n for n in node.body if isinstance(n, Definition)]
            header_end = _first_line(members[0]) - 1 if members else end
            for member in members:
                add(member, f"{symbol}.{member.name}", "method")
            end = max(header_end, start)
        if end - start >= MAX_CHUNK_LINES:
            chunks.extend(_windows(source, text, kind=kind, symbol=symbol, first=start, last=end))
            return
        chunks.append(
            CodeChunk(
                source.path,
                source.language,
                kind,
                symbol,
                start,
                end,
                _slice(lines, start, end),
                (ast.get_docstring(node) or "")[:500],
            )
        )

    covered: set[int] = set()
    for node in tree.body:
        if isinstance(node, Definition):
            add(node, node.name, "class" if isinstance(node, ast.ClassDef) else "function")
            covered.update(range(_first_line(node), (node.end_lineno or node.lineno) + 1))

    # Everything between the definitions: imports, constants, scripts.
    start: int | None = None
    for number in range(1, len(lines) + 2):
        outside = number <= len(lines) and number not in covered
        if outside and start is None:
            start = number
        elif not outside and start is not None:
            chunks.extend(_windows(source, text, kind="module", first=start, last=number - 1))
            start = None
    return sorted(chunks, key=lambda chunk: (chunk.start_line, chunk.end_line))


def _markdown_chunks(source: SourceFile, text: str) -> list[CodeChunk]:
    lines = text.split("\n")
    starts: list[tuple[int, str | None]] = []
    in_code = False
    for number, line in enumerate(lines, start=1):
        if line.lstrip().startswith("```"):
            in_code = not in_code
        elif not in_code and line.startswith("#"):
            starts.append((number, line.lstrip("#").strip()[:200] or None))
    if not starts or starts[0][0] > 1:
        starts.insert(0, (1, None))
    chunks: list[CodeChunk] = []
    for index, (start, title) in enumerate(starts):
        end = starts[index + 1][0] - 1 if index + 1 < len(starts) else len(lines)
        chunks.extend(_windows(source, text, kind="section", symbol=title, first=start, last=end))
    return chunks
