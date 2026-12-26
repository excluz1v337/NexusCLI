"""Private, incremental document index with FTS5 and optional sqlite-vec search.

Indexes are local files. Sending text to an embedding service is an opt-in
decision of the caller; this module never configures an external service.
"""
from __future__ import annotations

import errno
import fnmatch
import io
import json
import math
import os
import re
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, NamedTuple

TEXT_LIMIT = 2 * 1024 * 1024
PDF_LIMIT = 20 * 1024 * 1024
PDF_PAGE_LIMIT = 500
PDF_PAGE_TEXT_LIMIT = 200_000
PDF_TIMEOUT = 20
PDF_OUTPUT_LIMIT = 24 * 1024 * 1024
CHUNK_SIZE = 1_400
CHUNK_OVERLAP = 200
EMBED_BATCH = 16
MAX_DIMENSIONS = 8192
MAX_WARNINGS = 20
MAX_QUERY_TERMS = 64
MAX_QUERY_LENGTH = 16_000
SCHEMA_VERSION = 1
APPLICATION_ID = 0x4E58434C  # NXCL

IGNORED_DIRS = frozenset({
    ".git", ".hg", ".svn", ".venv", "venv", "env", "node_modules",
    "__pycache__", "dist", "build", "target", "vendor", ".tox", ".nox",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", ".cache", ".aws", ".ssh",
    ".idea", ".vscode", ".terraform", "coverage", ".next", ".nuxt",
})
SECRET_NAMES = frozenset({
    ".env", ".netrc", ".npmrc", ".pypirc", ".git-credentials", ".htpasswd",
    "credentials", "credentials.json", "credentials.yaml", "credentials.yml",
    "credentials.toml", "credentials.py", "token.json", "tokens.json",
    "secrets", "secrets.json", "secrets.yaml", "secrets.yml", "secrets.toml",
    "secrets.py", "secret.py", "secret.json", "secret.yaml", "secret.yml", "secret.toml",
    "id_rsa", "id_dsa", "id_ed25519", "id_ecdsa", "service-account.json",
    "kubeconfig", "terraform.tfstate", "terraform.tfstate.backup",
})
SECRET_SUFFIXES = frozenset({".pem", ".key", ".pfx", ".p12", ".jks", ".keystore"})
TEXT_SUFFIXES = frozenset({
    ".txt", ".md", ".markdown", ".rst", ".adoc", ".org", ".tex",
    ".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".html",
    ".htm", ".css", ".scss", ".sass", ".less", ".vue", ".svelte",
    ".c", ".h", ".cpp", ".cxx", ".cc", ".hpp", ".cs", ".java", ".kt",
    ".kts", ".go", ".rs", ".rb", ".php", ".swift", ".dart", ".lua", ".r",
    ".jl", ".scala", ".clj", ".cljs", ".ex", ".exs", ".erl", ".hs", ".ml",
    ".mli", ".fs", ".fsx", ".zig", ".nim", ".pl", ".pm", ".sh", ".bash",
    ".zsh", ".fish", ".ps1", ".bat", ".cmd", ".sql", ".json", ".jsonc",
    ".toml", ".yaml", ".yml", ".ini", ".cfg", ".conf", ".xml", ".xsd",
    ".graphql", ".gql", ".proto", ".tf", ".hcl", ".dockerfile", ".gradle",
    ".cmake", ".properties", ".nginx", ".asm", ".s", ".sol", ".ipynb",
})
TEXT_NAMES = frozenset({
    "dockerfile", "containerfile", "makefile", "gnumakefile", "cmakelists.txt",
    "gemfile", "rakefile", "jenkinsfile", "procfile", "readme",
    "license", "copying", "authors", "changelog", "contributing",
})


# Best-effort defense against accidental secret retention and outbound embeddings.
# This is not a DLP system; arbitrary secrets and encoded values cannot all be detected.
_TOKEN_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])(?:sk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{20,}|"
    r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"(?:AKIA|ASIA)[A-Z0-9]{16}|xox[baprs]-[A-Za-z0-9-]{15,})"
)
_KEY_BLOCK = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?"
    r"(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
)
_QUOTED_SECRET = re.compile(
    r"(?i)(\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|client[_-]?secret|"
    r"secret[_-]?key|password|passwd|private[_-]?key|refresh[_-]?token|"
    r"aws[_-]?secret[_-]?access[_-]?key|openai[_-]?api[_-]?key|github[_-]?token)"
    r"[\x22\x27]?\s*[:=]\s*)([\x22\x27])([^\r\n\x22\x27]{8,})(\2)"
)
# Match common YAML/config literal assignments, not calls or variable references.
_UNQUOTED_SECRET = re.compile(
    r"(?im)^(\s*(?:api[_-]?key|access[_-]?token|auth[_-]?token|client[_-]?secret|"
    r"secret[_-]?key|password|passwd|private[_-]?key|refresh[_-]?token|"
    r"aws[_-]?secret[_-]?access[_-]?key|openai[_-]?api[_-]?key|github[_-]?token)"
    r"[ \t]*[:=][ \t]*)([A-Za-z0-9_+/.-]{12,})([ \t]*(?:#.*)?$)"
)
_BEARER = re.compile(r"(?i)(\bbearer[ \t]+)[A-Za-z0-9._~+/-]{20,}={0,2}")


class _SkipFile(Exception):
    """Recognized file intentionally excluded by the size/content policy."""


class _IgnoreRule(NamedTuple):
    base: Path
    pattern: str
    negate: bool
    directories_only: bool
    relative: bool


class _Chunk(NamedTuple):
    text: str
    start_line: int
    end_line: int
    page: int | None


def _secret(name: str) -> bool:
    lowered = name.casefold()
    return (
        lowered in SECRET_NAMES
        or lowered.startswith((".env.", ".envrc", ".env-", "id_rsa.", "id_ed25519."))
        or lowered.endswith(("-credentials.json", "_credentials.json", ".tfstate"))
        or Path(lowered).suffix in SECRET_SUFFIXES
    )


def _recognized(path: Path) -> bool:
    name = path.name.casefold()
    return (
        not name.startswith(".")
        and not _secret(name)
        and (name in TEXT_NAMES or path.suffix.casefold() in TEXT_SUFFIXES | {".pdf"})
    )


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _open_contained(path: Path, root: Path, flags: int) -> int:
    if _is_link(path) or not path.resolve(strict=True).is_relative_to(root):
        raise _SkipFile("symlink or path outside root")
    if os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY"):
        # POSIX: every directory component is opened relative to its verified
        # parent descriptor with NOFOLLOW. No project symlink is ever followed.
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        parts = path.relative_to(root).parts
        parent = os.open(root, directory_flags)
        try:
            for part in parts[:-1]:
                child = os.open(part, directory_flags, dir_fd=parent)
                os.close(parent)
                parent = child
            return os.open(parts[-1], flags, dir_fd=parent)
        finally:
            os.close(parent)
    # Windows: containment + identity checks; not a sandbox against concurrent
    # adversarial filesystem changes or junctions swapped during open.
    expected = path.stat(follow_symlinks=False)
    fd = os.open(path, flags)
    try:
        actual = os.fstat(fd)
        current = path.stat(follow_symlinks=False)
        if (
            _is_link(path)
            or not path.resolve(strict=True).is_relative_to(root)
            or (expected.st_dev, expected.st_ino) != (actual.st_dev, actual.st_ino)
            or (current.st_dev, current.st_ino) != (actual.st_dev, actual.st_ino)
        ):
            raise _SkipFile("file identity or containment changed")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read_bounded(path: Path, limit: int, root: Path) -> tuple[bytes, os.stat_result]:
    """Read only regular, non-symlink, singly-linked files inside the root."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    # O_NONBLOCK prevents waiting indefinitely if an untrusted file is replaced
    # by a fifo between the directory scan and open.
    flags |= getattr(os, "O_NONBLOCK", 0)
    fd = _open_contained(path, root, flags)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_size > limit
            or before.st_nlink > 1
        ):
            raise _SkipFile("not a singly-linked regular file or exceeds size limit")
        content = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
        if len(content) > limit:
            raise _SkipFile("exceeds size limit")
        if _signature(before) != _signature(after) or after.st_nlink > 1:
            raise OSError("file changed while reading")
    return content, before


def _signature(info: os.stat_result) -> tuple[int, int, int]:
    return info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _path_key(path: Path) -> str:
    value = str(path)
    # POSIX names can contain undecodable bytes; SQLite TEXT requires valid
    # Unicode. Refuse rather than mangling, colliding or aborting the whole scan.
    value.encode("utf-8")
    return value


def _strip_ignore_spaces(line: str) -> str:
    end = len(line)
    while end and line[end - 1] == " ":
        beginning = end - 1
        while beginning and line[beginning - 1] == "\\":
            beginning -= 1
        if (end - 1 - beginning) % 2:
            break
        end -= 1
    return line[:end]


def _ignore_rules(directory: Path, root: Path) -> tuple[_IgnoreRule, ...]:
    """Read bounded .gitignore rules; invalid existing rules fail closed."""
    try:
        raw, _ = _read_bounded(directory / ".gitignore", 64 * 1024, root)
    except FileNotFoundError:
        return ()
    content = raw.decode("utf-8-sig")
    # Git uses LF records; Unicode separators (such as U+2028) can be
    # literal filename characters, not extra ignore rules.
    lines = content.split("\n")
    if lines[-1] == "" and content.endswith("\n"):
        lines.pop()
    if "\x00" in content or len(lines) > 1024:
        raise ValueError("invalid or overly complex .gitignore")
    rules: list[_IgnoreRule] = []
    for line in lines:
        line = _strip_ignore_spaces(line.removesuffix("\r"))
        if not line or line.startswith("#"):
            continue
        negate = line.startswith("!")
        if negate:
            line = line[1:]
        elif line.startswith(("\\#", "\\!")):
            line = line[1:]
        if not line:
            continue
        directories_only = line.endswith("/")
        line = line.rstrip("/")
        relative = line.startswith("/") or "/" in line
        line = line.lstrip("/")
        if line:
            rules.append(_IgnoreRule(directory, line, negate, directories_only, relative))
    return tuple(rules)


def _literal_glob(token: str) -> str:
    """Translate escaped glob metacharacters into fnmatch literal character classes."""
    literals = {"*": "[*]", "?": "[?]", "[": "[[]"}
    return re.sub(r"\\(.)", lambda found: literals.get(found[1], found[1]), token)


def _glob_match(value: str, pattern: str) -> bool:
    """Match path components; a standalone ** matches zero or more directories."""
    components = value.split("/")
    tokens = pattern.split("/")
    positions = {0}
    for number, token in enumerate(tokens):
        if not positions:
            return False
        if token == "**":
            # 'folder/**' matches descendants, not the folder itself: this
            # allows a later negation to include a file inside that directory.
            minimum = min(positions) + int(number == len(tokens) - 1 and len(tokens) > 1)
            positions = set(range(minimum, len(components) + 1))
        else:
            pattern = _literal_glob(token)
            positions = {
                pos + 1 for pos in positions
                if pos < len(components) and fnmatch.fnmatchcase(components[pos], pattern)
            }
    return len(components) in positions


def _ignored(path: Path, is_dir: bool, rules: Sequence[_IgnoreRule]) -> bool:
    result = False
    for rule in rules:
        if rule.directories_only and not is_dir:
            continue
        try:
            relative = path.relative_to(rule.base).as_posix()
        except ValueError:
            continue
        value = relative if rule.relative else path.name
        if _glob_match(value, rule.pattern):
            result = not rule.negate
    return result


def _clean(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    text = _KEY_BLOCK.sub(lambda found: "[REDACTED PRIVATE KEY]" + "\n" * found[0].count("\n"), text)
    text = _TOKEN_PATTERN.sub("[REDACTED]", text)
    text = _BEARER.sub(lambda found: f"{found[1]}[REDACTED]", text)
    text = _QUOTED_SECRET.sub(lambda found: f"{found[1]}{found[2]}[REDACTED]{found[4]}", text)
    return _UNQUOTED_SECRET.sub(lambda found: f"{found[1]}[REDACTED]{found[3]}", text)


def _chunk(text: str, page: int | None = None) -> Iterator[_Chunk]:
    """Overlapping character windows with source line or PDF page coordinates."""
    text = _clean(text)
    start = 0
    start_line = 1
    while start < len(text):
        end = min(len(text), start + CHUNK_SIZE)
        if end < len(text):
            split = text.rfind("\n", start + CHUNK_SIZE // 2, end)
            if split >= start:
                end = split + 1
        segment = text[start:end]
        if segment.strip():
            yield _Chunk(
                segment,
                start_line,
                start_line + text.count("\n", start, end - 1),
                page,
            )
        if end == len(text):
            break
        next_start = max(start + 1, end - CHUNK_OVERLAP)
        start_line += text.count("\n", start, next_start)
        start = next_start


def _extract(raw: bytes, suffix: str) -> tuple[list[_Chunk], bool]:
    """Return bounded chunks and whether content hit extraction limits."""
    if suffix.casefold() != ".pdf":
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            text = raw.decode("utf-16")
        else:
            if b"\x00" in raw:
                raise _SkipFile("binary data")
            text = raw.decode("utf-8-sig")
        return list(_chunk(text)), False

    return _extract_pdf_isolated(raw)


def _extract_pdf(raw: bytes) -> tuple[list[_Chunk], bool]:
    # Only the subprocess imports the PDF parser. Plain source indexing remains
    # usable even if the PDF dependency is unavailable.
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(raw), strict=False)
    if reader.is_encrypted:
        raise _SkipFile("encrypted PDF")
    page_count = len(reader.pages)
    remaining = TEXT_LIMIT
    truncated = page_count > PDF_PAGE_LIMIT
    chunks: list[_Chunk] = []
    for number in range(min(page_count, PDF_PAGE_LIMIT)):
        text = reader.pages[number].extract_text() or ""
        limit = min(PDF_PAGE_TEXT_LIMIT, remaining)
        if len(text) > limit:
            truncated = True
        text = text[:limit]
        chunks.extend(_chunk(text, page=number + 1))
        remaining -= len(text)
        if remaining <= 0:
            truncated = truncated or number + 1 < page_count
            break
    return chunks, truncated


def _set_pdf_worker_limits() -> None:
    try:
        import resource
    except ImportError:
        return  # Windows still has a wall-clock timeout and bounded parent output.
    bounds = (
        (getattr(resource, "RLIMIT_AS", None), 512 * 1024 * 1024),
        (getattr(resource, "RLIMIT_CPU", None), PDF_TIMEOUT - 2),
        (getattr(resource, "RLIMIT_FSIZE", None), PDF_OUTPUT_LIMIT),
    )
    for kind, requested in bounds:
        if kind is None:
            continue
        try:
            soft, hard = resource.getrlimit(kind)
            finite = [value for value in (requested, soft, hard) if value != resource.RLIM_INFINITY]
            cap = min(finite)
            resource.setrlimit(kind, (cap, cap))
        except (OSError, ValueError):
            # Some POSIX systems do not permit every limit; wall-clock timeout
            # and bounded parent output remain in effect.
            continue


def _pdf_worker() -> int:
    _set_pdf_worker_limits()
    try:
        raw = sys.stdin.buffer.read(PDF_LIMIT + 1)
        if len(raw) > PDF_LIMIT:
            return 2
        chunks, truncated = _extract_pdf(raw)
        output = json.dumps([chunks, truncated], ensure_ascii=False).encode("utf-8")
        if len(output) > PDF_OUTPUT_LIMIT:
            return 2
        sys.stdout.buffer.write(output)
        return 0
    except _SkipFile:
        return 2
    except Exception:
        return 1


def _extract_pdf_isolated(raw: bytes) -> tuple[list[_Chunk], bool]:
    # A worker timeout/exit cannot hang or crash the index process. Use a temp
    # file, not an unbounded pipe buffer, and verify length before parsing output.
    env_keys = ("SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "LANG", "LC_ALL")
    environment = {key: os.environ[key] for key in env_keys if key in os.environ}
    with tempfile.TemporaryFile() as output:
        try:
            process = subprocess.run(
                [sys.executable, "-I", str(Path(__file__).resolve()), "--pdf-worker"],
                input=raw,
                stdout=output,
                stderr=subprocess.DEVNULL,
                env=environment,
                timeout=PDF_TIMEOUT,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise TimeoutError("PDF extraction deadline exceeded") from None
        if process.returncode == 2:
            raise _SkipFile("encrypted PDF or extraction limit reached")
        if process.returncode != 0:
            raise ValueError("PDF worker failed")
        if output.seek(0, os.SEEK_END) > PDF_OUTPUT_LIMIT:
            raise _SkipFile("PDF output limit reached")
        output.seek(0)
        data = output.read(PDF_OUTPUT_LIMIT + 1)
        if len(data) > PDF_OUTPUT_LIMIT:
            raise _SkipFile("PDF output limit reached")
        decoded = json.loads(data)
        max_chunks = PDF_PAGE_LIMIT + 2 * TEXT_LIMIT // (CHUNK_SIZE // 2 - CHUNK_OVERLAP) + 1
        if (
            not isinstance(decoded, list)
            or len(decoded) != 2
            or not isinstance(decoded[0], list)
            or len(decoded[0]) > max_chunks
            or not isinstance(decoded[1], bool)
        ):
            raise ValueError("invalid PDF worker result")
        chunks = []
        for row in decoded[0]:
            if (
                not isinstance(row, list)
                or len(row) != 4
                or not isinstance(row[0], str)
                or not 1 <= len(row[0]) <= CHUNK_SIZE
                or any(type(value) is not int for value in row[1:])
                or not 1 <= row[1] <= row[2] <= PDF_PAGE_TEXT_LIMIT + 1
                or not 1 <= row[3] <= PDF_PAGE_LIMIT
            ):
                raise ValueError("invalid PDF worker chunk")
            chunks.append(_Chunk(*row))
        return chunks, decoded[1]


def _vector(value: Sequence[float]) -> tuple[bytes, int]:
    if isinstance(value, (str, bytes, bytearray, memoryview)) or not 1 <= len(value) <= MAX_DIMENSIONS:
        raise ValueError("invalid embedding dimension")
    if any(isinstance(x, (str, bytes, bytearray, bool)) for x in value):
        raise ValueError("embedding elements must be numeric")
    floats = [float(x) for x in value]
    if not all(math.isfinite(x) for x in floats) or not any(floats):
        raise ValueError("embedding must be finite and nonzero")
    # Normalize before serialization to avoid float32 overflow/underflow; cosine
    # distance is invariant under scaling.
    scale = max(abs(x) for x in floats)
    scaled = [x / scale for x in floats]
    size = math.sqrt(sum(x * x for x in scaled))
    return struct.pack(f"<{len(scaled)}f", *(x / size for x in scaled)), len(scaled)


class Index:
    """A local SQLite index with optional semantic retrieval.

    Use a distinct embedding_id for each provider/model configuration. Embeddings
    from different models never participate in the same vector query. Without
    sqlite-vec or a working embedder, indexing and search remain purely lexical.
    """

    def __init__(
        self,
        db_path: Path,
        embedder: Callable[[list[str]], list[list[float]]] | None = None,
        embedding_id: str | None = None,
    ) -> None:
        requested_db = Path(db_path).expanduser().absolute()
        if _is_link(requested_db):
            raise ValueError("index database must not be a symlink or junction")
        # Canonicalize parent aliases so scans through equivalent paths use the
        # exact same lock file. The database itself must not be a link.
        self.db_path = requested_db.resolve()
        self.embedder = embedder
        self.embedding_id = embedding_id if embedding_id is not None else "default"
        if not isinstance(self.embedding_id, str) or not 1 <= len(self.embedding_id) <= 256:
            raise ValueError("embedding_id must be a nonempty string of at most 256 characters")
        self.embedding_id.encode("utf-8")
        self.db_path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        if _is_link(self.db_path):
            raise ValueError("index database must not be a symlink or junction")
        try:
            fd = os.open(self.db_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            info = self.db_path.stat(follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
                raise ValueError("index database must be a singly-linked regular file") from None
        else:
            os.close(fd)
        self._conn = sqlite3.connect(self.db_path, timeout=10)
        self._conn.row_factory = sqlite3.Row
        self._closed = False
        try:
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.execute("PRAGMA busy_timeout = 10000")
            self._init_schema()
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA synchronous = NORMAL")
            self.vector_extension = self._load_vector()
        except BaseException:
            self.close()
            raise

    def _init_schema(self) -> None:
        version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, SCHEMA_VERSION):
            raise ValueError(f"unsupported index schema {version}; rebuild the index")
        application = self._conn.execute("PRAGMA application_id").fetchone()[0]
        if application not in (0, APPLICATION_ID):
            raise ValueError("database is not a NexusCLI index")
        objects = self._conn.execute(
            "SELECT name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
        ).fetchall()
        if application == 0 and objects:
            raise ValueError("database is not a NexusCLI index")
        self._conn.executescript("""
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS files (
                id INTEGER PRIMARY KEY,
                root TEXT NOT NULL,
                path TEXT NOT NULL,
                size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                ctime_ns INTEGER NOT NULL,
                UNIQUE(root, path)
            );
            CREATE TABLE IF NOT EXISTS chunks (
                id INTEGER PRIMARY KEY,
                file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
                text TEXT NOT NULL,
                start_line INTEGER NOT NULL,
                end_line INTEGER NOT NULL,
                page INTEGER
            );
            CREATE INDEX IF NOT EXISTS chunks_file_id ON chunks(file_id);
            CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
                text, content='chunks', content_rowid='id'
            );
            CREATE TRIGGER IF NOT EXISTS chunks_insert AFTER INSERT ON chunks BEGIN
                INSERT INTO chunks_fts(rowid, text) VALUES (new.id, new.text);
            END;
            CREATE TRIGGER IF NOT EXISTS chunks_delete AFTER DELETE ON chunks BEGIN
                INSERT INTO chunks_fts(chunks_fts, rowid, text)
                VALUES ('delete', old.id, old.text);
            END;
            CREATE TABLE IF NOT EXISTS vectors (
                chunk_id INTEGER NOT NULL REFERENCES chunks(id) ON DELETE CASCADE,
                model TEXT NOT NULL,
                dimension INTEGER NOT NULL,
                data BLOB NOT NULL,
                PRIMARY KEY(chunk_id, model)
            );
            CREATE INDEX IF NOT EXISTS vectors_model_dim ON vectors(model, dimension);
        """)
        if version == 0:
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        if application == 0:
            self._conn.execute(f"PRAGMA application_id = {APPLICATION_ID}")
        self._conn.commit()

    def _load_vector(self) -> bool:
        try:
            import sqlite_vec
        except ImportError:
            return False
        loaded = False
        try:
            self._conn.enable_load_extension(True)
            # The only loadable extension is from the installed sqlite-vec
            # package, never a path downloaded/discovered in an indexed project.
            sqlite_vec.load(self._conn)
            self._conn.execute("SELECT vec_version()").fetchone()
            loaded = True
        except (sqlite3.Error, OSError, AttributeError):
            loaded = False
        finally:
            try:
                self._conn.enable_load_extension(False)
            except (sqlite3.Error, AttributeError):
                loaded = False
        return loaded

    @property
    def vector_available(self) -> bool:
        return bool(self.vector_extension and self.embedder is not None)

    def __enter__(self) -> Index:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        if not self._closed:
            self._conn.close()
            self._closed = True

    def _walk(self, root: Path, stats: dict[str, Any]) -> Iterator[Path]:
        inherited: dict[Path, tuple[_IgnoreRule, ...]] = {root: ()}

        def on_error(error: OSError) -> None:
            self._warn(stats, Path(error.filename or root), error)

        for dirname, dirs, names in os.walk(root, topdown=True, followlinks=False, onerror=on_error):
            directory = Path(dirname)
            parent_rules = inherited.pop(directory, ())
            try:
                rules = parent_rules + _ignore_rules(directory, root)
            except (OSError, UnicodeError, _SkipFile, RuntimeError, ValueError) as error:
                # A malformed/unreadable existing ignore file may exclude files
                # we cannot safely identify. Fail closed for this subtree.
                self._warn(stats, directory / ".gitignore", error)
                stats["skipped"] += len(dirs) + len(names)
                dirs[:] = []
                continue
            keep: list[str] = []
            for name in sorted(dirs):
                path = directory / name
                try:
                    _path_key(path)
                except UnicodeEncodeError as error:
                    self._warn(stats, path, error)
                    stats["skipped"] += 1
                    continue
                if (
                    name.casefold() in IGNORED_DIRS
                    or (name.startswith(".") and name != ".github")
                    or _secret(name)
                    or _is_link(path)
                    or _ignored(path, True, rules)
                ):
                    stats["skipped"] += 1
                else:
                    keep.append(name)
                    inherited[path] = rules
            dirs[:] = keep
            for name in sorted(names):
                path = directory / name
                try:
                    _path_key(path)
                except UnicodeEncodeError as error:
                    self._warn(stats, path, error)
                    stats["skipped"] += 1
                    continue
                if (
                    not _recognized(path)
                    or _is_link(path)
                    or _ignored(path, False, rules)
                ):
                    stats["skipped"] += 1
                    continue
                yield path

    @staticmethod
    def _warn(stats: dict[str, Any], path: Path, error: BaseException) -> None:
        stats["errors"] += 1
        if len(stats["warnings"]) < MAX_WARNINGS:
            # Do not include embedding-provider error payloads, which may contain
            # request data or credentials. File names never leave this process.
            printable = str(path).encode("utf-8", "backslashreplace").decode("utf-8")
            stats["warnings"].append(f"{printable}: {type(error).__name__}")

    def _embed_root(self, root_key: str, stats: dict[str, Any]) -> None:
        if not self.vector_available or self.embedder is None:
            return
        # Batch missing vectors across all files of this root. Small source
        # files otherwise trigger one provider round-trip per file. Use a
        # keyset cursor and indexed existence checks so Python memory stays
        # bounded and SQLite need not sort the whole corpus for each batch.
        expected = self._conn.execute(
            "SELECT dimension FROM vectors WHERE model=? LIMIT 1", (self.embedding_id,)
        ).fetchone()
        dimension = expected[0] if expected else None
        last_id = 0
        while True:
            rows = self._conn.execute("""
                SELECT c.id, c.text FROM chunks c
                WHERE c.id>?
                AND EXISTS (SELECT 1 FROM files f WHERE f.id=c.file_id AND f.root=?)
                AND NOT EXISTS (SELECT 1 FROM vectors v WHERE v.chunk_id=c.id AND v.model=?)
                ORDER BY c.id LIMIT ?
            """, (last_id, root_key, self.embedding_id, EMBED_BATCH)).fetchall()
            if not rows:
                break
            embeddings = self.embedder([row["text"] for row in rows])
            if len(embeddings) != len(rows):
                raise ValueError("embedding count does not match chunk count")
            values = []
            for row, embedding in zip(rows, embeddings, strict=True):
                blob, dim = _vector(embedding)
                if dimension is not None and dimension != dim:
                    raise ValueError("embedding dimension changed for model")
                dimension = dim
                values.append((row["id"], self.embedding_id, dim, blob))
            with self._conn:
                self._conn.executemany("""
                    INSERT OR REPLACE INTO vectors(chunk_id, model, dimension, data)
                    VALUES (?, ?, ?, ?)
                """, values)
            last_id = rows[-1]["id"]
            stats["embedded"] += len(values)

    @contextmanager
    def _scan_lock(self) -> Iterator[None]:
        """Serialize writers across processes without blocking WAL readers."""
        lock_path = self.db_path.with_name(self.db_path.name + ".scan.lock")
        if _is_link(lock_path):
            raise ValueError("index scan lock must not be a symlink or junction")
        fd = os.open(
            lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0), 0o600,
        )
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
                raise ValueError("index scan lock must be a singly-linked regular file")
            try:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as error:
                if error.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise RuntimeError("another index scan is running; retry when it finishes") from None
                raise
            yield
        finally:
            # Closing the descriptor releases the OS lock, including process
            # exit/crashes. Keep the inode; unlinking it would split lock owners.
            os.close(fd)

    def scan(self, root: Path) -> dict[str, Any]:
        """Index directory changes and remove stale documents from that exact root."""
        with self._scan_lock():
            return self._scan(root)

    def _scan(self, root: Path) -> dict[str, Any]:
        root = Path(root).expanduser().absolute()
        if _is_link(root):
            raise ValueError("index root must not be a symlink")
        root = root.resolve(strict=True)
        if not root.is_dir():
            raise ValueError("index root must be a directory")
        # A failed top-level permission check must not erase the existing index.
        with os.scandir(root) as iterator:
            next(iterator, None)
        root_key = _path_key(root)
        stats: dict[str, Any] = {
            "files": 0, "chunks": 0, "indexed": 0, "unchanged": 0,
            "skipped": 0, "deleted": 0, "errors": 0, "warnings": [],
            "embedding_errors": 0, "embedded": 0, "truncated": 0,
            "vector_available": self.vector_available,
        }
        # Track the current scan in SQLite rather than retaining every old file
        # and path in Python memory. Each connection owns this temporary table.
        with self._conn:
            self._conn.execute("CREATE TEMP TABLE IF NOT EXISTS scan_seen(path TEXT PRIMARY KEY)")
            self._conn.execute("DELETE FROM scan_seen")
        for path in self._walk(root, stats):
            path_key = _path_key(path)
            previous = self._conn.execute(
                "SELECT id, size, mtime_ns, ctime_ns FROM files WHERE root=? AND path=?",
                (root_key, path_key),
            ).fetchone()
            stats["files"] += 1
            suffix = path.suffix.casefold()
            limit = PDF_LIMIT if suffix == ".pdf" else TEXT_LIMIT
            try:
                info = path.stat(follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_size > limit or info.st_nlink > 1:
                    raise _SkipFile("not singly-linked regular file or exceeds size limit")
                signature = _signature(info)
                if previous is not None and signature == (
                    previous["size"], previous["mtime_ns"], previous["ctime_ns"]
                ):
                    stats["unchanged"] += 1
                else:
                    raw, info = _read_bounded(path, limit, root)
                    chunks, truncated = _extract(raw, suffix)
                    with self._conn:
                        if previous is not None:
                            self._conn.execute("DELETE FROM files WHERE id=?", (previous["id"],))
                        cursor = self._conn.execute("""
                            INSERT INTO files(root, path, size, mtime_ns, ctime_ns)
                            VALUES (?, ?, ?, ?, ?)
                        """, (root_key, path_key, *_signature(info)))
                        file_id = cursor.lastrowid
                        self._conn.executemany("""
                            INSERT INTO chunks(file_id, text, start_line, end_line, page)
                            VALUES (?, ?, ?, ?, ?)
                        """, ((file_id, *chunk) for chunk in chunks))
                    stats["indexed"] += 1
                    stats["truncated"] += int(truncated)
            except _SkipFile:
                stats["skipped"] += 1
                if previous is not None:
                    with self._conn:
                        self._conn.execute("DELETE FROM files WHERE id=?", (previous["id"],))
                    stats["deleted"] += 1
                continue
            except sqlite3.Error:
                # A DB write error must not be reported as merely a corrupt file.
                raise
            except Exception as error:
                self._warn(stats, path, error)
                if previous is not None:
                    with self._conn:
                        self._conn.execute("DELETE FROM files WHERE id=?", (previous["id"],))
                    stats["deleted"] += 1
                continue
            with self._conn:
                self._conn.execute("INSERT OR IGNORE INTO scan_seen(path) VALUES (?)", (path_key,))
        # Entries that disappeared, became ignored, or became unreadable are
        # removed so search cannot return an old copy of excluded documents.
        with self._conn:
            cursor = self._conn.execute("""
                DELETE FROM files WHERE root=?
                AND NOT EXISTS (SELECT 1 FROM scan_seen WHERE scan_seen.path=files.path)
            """, (root_key,))
            self._conn.execute("DELETE FROM scan_seen")
        stats["deleted"] += cursor.rowcount
        # Only send text to a configured embedding provider after lexical
        # indexing and stale-file deletion. Batches can span files but never
        # roots, and one failed request stops this scan's semantic backfill.
        if self.vector_available:
            try:
                self._embed_root(root_key, stats)
            except sqlite3.Error:
                raise
            except Exception as error:
                stats["embedding_errors"] += 1
                if len(stats["warnings"]) < MAX_WARNINGS:
                    stats["warnings"].append(f"Embedding unavailable: {type(error).__name__}")
        stats["chunks"] = self._conn.execute("""
            SELECT count(*) FROM chunks c JOIN files f ON f.id=c.file_id WHERE f.root=?
        """, (root_key,)).fetchone()[0]
        return stats

    def search(
        self, query: str, limit: int = 10, root: Path | None = None
    ) -> list[dict[str, Any]]:
        """Search safe lexical terms and optional exact cosine neighbors, via RRF."""
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("search limit must be between 1 and 100")
        query = query.strip()[:MAX_QUERY_LENGTH]
        if not query:
            return []
        pool = min(500, max(50, limit * 5))
        scope = " AND f.root=?" if root is not None else ""
        scope_args = (_path_key(Path(root).expanduser().resolve()),) if root is not None else ()
        lexical: list[int] = []
        # Never pass unchecked input into the FTS5 query language.
        terms = list(dict.fromkeys(re.findall(r"[^\W]+", query, flags=re.UNICODE)))[:MAX_QUERY_TERMS]
        if terms:
            expression = " OR ".join('"' + term + '"' for term in terms)
            lexical = [row[0] for row in self._conn.execute("""
                SELECT c.id FROM chunks_fts
                JOIN chunks c ON c.id=chunks_fts.rowid
                JOIN files f ON f.id=c.file_id
                WHERE chunks_fts MATCH ?
            """ + scope + " ORDER BY bm25(chunks_fts), c.id LIMIT ?",
                (expression, *scope_args, pool),
            )]

        semantic: list[int] = []
        has_vectors = self.vector_available and self._conn.execute("""
            SELECT 1 FROM vectors v JOIN chunks c ON c.id=v.chunk_id
            JOIN files f ON f.id=c.file_id WHERE v.model=?
        """ + scope + " LIMIT 1", (self.embedding_id, *scope_args)).fetchone()
        if has_vectors and self.embedder is not None:
            try:
                vectors = self.embedder([_clean(query)])
                if len(vectors) != 1:
                    raise ValueError("expected one query embedding")
                blob, dimension = _vector(vectors[0])
                # Exact cosine ranking with the sqlite-vec scalar function. It
                # avoids fixed-dimension virtual table schemas and scopes safely.
                semantic = [row[0] for row in self._conn.execute("""
                    SELECT c.id FROM vectors v
                    JOIN chunks c ON c.id=v.chunk_id
                    JOIN files f ON f.id=c.file_id
                    WHERE v.model=? AND v.dimension=?
                """ + scope + " ORDER BY vec_distance_cosine(v.data, ?), c.id LIMIT ?",
                    (self.embedding_id, dimension, *scope_args, blob, pool),
                )]
            except Exception:
                # Query services can be offline; no fabricated similarity score.
                semantic = []

        mode = "hybrid" if lexical and semantic else ("vector" if semantic else "lexical")
        scores: dict[int, float] = {}
        # A small lexical weight prevents a lone exact code identifier from
        # losing a tie to a semantically unrelated nearest neighbor.
        for ranked, weight in ((lexical, 1.15), (semantic, 1.0)):
            for rank, chunk_id in enumerate(ranked, 1):
                scores[chunk_id] = scores.get(chunk_id, 0.0) + weight / (60 + rank)
        ids = sorted(scores, key=lambda chunk_id: (-scores[chunk_id], chunk_id))[:limit]
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        rows = self._conn.execute(
            "SELECT c.id, f.path, c.text, c.start_line, c.end_line, c.page "
            "FROM chunks c JOIN files f ON f.id=c.file_id "
            f"WHERE c.id IN ({placeholders})",
            ids,
        ).fetchall()
        by_id = {row["id"]: dict(row) for row in rows}
        return [
            {**by_id[chunk_id], "score": scores[chunk_id], "search_mode": mode}
            for chunk_id in ids if chunk_id in by_id
        ]


if __name__ == "__main__":
    if sys.argv[1:] != ["--pdf-worker"]:
        raise SystemExit("Internal PDF extraction worker; use NexusCLI commands instead.")
    raise SystemExit(_pdf_worker())
