"""Cross-module adversarial regressions; exercise only owned temporary fixtures."""

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from nexuscli.git_tools import read_diff
from nexuscli.rag import Index


def test_index_restricts_sensitive_files_and_external_symlinks(tmp_path: Path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "app.py").write_text("print('NexusSentinel public implementation')\n", encoding="utf-8")
    (root / ".env").write_text("API_KEY=NexusSentinel-secret-env\n", encoding="utf-8")
    (root / "private.pem").write_text("NexusSentinel-secret-key\n", encoding="utf-8")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("NexusSentinel-secret-git\n", encoding="utf-8")
    (root / "broken.pdf").write_bytes(b"%PDF-1.0\n% malformed data")
    outside = tmp_path / "outside.py"
    outside.write_text("NexusSentinel-secret-outside\n", encoding="utf-8")
    try:
        (root / "outside.py").symlink_to(outside)
    except (OSError, NotImplementedError):
        # Windows symlinks require special permission. Other exclusions are
        # still checked on every supported OS.
        assert not (root / "outside.py").exists()

    with Index(tmp_path / "index.sqlite") as index:
        index.scan(root)
        matches = index.search("NexusSentinel", limit=20, root=root)
        assert matches
        texts = "\n".join(str(row["text"]) for row in matches)
        assert "public implementation" in texts
        assert "-secret-" not in texts
        # FTS parser metacharacters must not cause application errors or SQL execution.
        assert isinstance(index.search('"(((( AND NEAR(*', root=root), list)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false", "-C", str(repo), *args],
        env={**{key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")},
             "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=True,
        timeout=10,
    )


@pytest.fixture
def hostile_repo(tmp_path: Path):
    if not shutil.which("git"):
        pytest.skip("git not installed")
    repo = tmp_path / "project"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "tester@example.invalid")
    _git(repo, "config", "user.name", "NexusCLI Test")
    (repo / ".gitattributes").write_text("*.py diff=external\n", encoding="utf-8")
    (repo / "app.py").write_text("print('before')\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "test fixture")
    return repo


def test_read_diff_does_not_expose_sensitive_paths(hostile_repo: Path):
    (hostile_repo / "app.py").write_text("print('after')\n", encoding="utf-8")
    (hostile_repo / ".env").write_text("API_KEY=NEXUSCLITEST_PRIVATE_SENTINEL\n", encoding="utf-8")
    (hostile_repo / "private.pem").write_text("NEXUSCLITEST_PRIVATE_SENTINEL\n", encoding="utf-8")
    _git(hostile_repo, "add", ".")
    diff = read_diff(hostile_repo, staged=True)
    assert "print('after')" in diff
    assert "NEXUSCLITEST_PRIVATE_SENTINEL" not in diff


@pytest.mark.skipif(os.name != "posix" or shutil.which("sh") is None, reason="POSIX hook fixture needs sh")
def test_read_diff_does_not_execute_external_drivers_or_fsmonitor(hostile_repo: Path, tmp_path: Path):
    marker = tmp_path / "external-hook-marker"
    script = tmp_path / "external-hook.sh"
    # The fixture does no harm: it writes only a marker to the test's own temp directory.
    script.write_text(
        '#!/bin/sh\n'
        f'touch "{marker}"\n'
        'printf "sentinel command ran"\n',
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    _git(hostile_repo, "config", "diff.external.command", str(script))
    _git(hostile_repo, "config", "diff.external.textconv", str(script))
    _git(hostile_repo, "config", "diff.external", str(script))
    # Add this last so fixture setup cannot trigger the newly configured hook.
    _git(hostile_repo, "config", "core.fsmonitor", str(script))
    (hostile_repo / "app.py").write_text("print('safe patch')\n", encoding="utf-8")
    diff = read_diff(hostile_repo, staged=False)
    assert not marker.exists()
    assert "print('safe patch')" in diff


@pytest.mark.skipif(os.name != "posix" or shutil.which("sh") is None, reason="POSIX hook fixture needs sh")
def test_read_diff_does_not_execute_repository_clean_filters(hostile_repo: Path, tmp_path: Path):
    marker = tmp_path / "filter-marker"
    script = tmp_path / "clean-filter.sh"
    script.write_text(
        '#!/bin/sh\n'
        f'touch "{marker}"\n'
        'cat\n',
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    (hostile_repo / ".gitattributes").write_text("*.py filter=probe\n", encoding="utf-8")
    (hostile_repo / "app.py").write_text("print('safe patch')\n", encoding="utf-8")
    _git(hostile_repo, "config", "filter.probe.clean", str(script))
    try:
        # Either safely avoid the command and return a diff, or refuse to
        # inspect a worktree with configured external filters.
        result = read_diff(hostile_repo, staged=False)
    except (RuntimeError, ValueError):
        result = None
    assert not marker.exists()
    if result is not None:
        assert "print('safe patch')" in result


def test_provider_requires_remote_consent_and_does_not_follow_redirects(monkeypatch):
    import httpx

    from nexuscli.provider import AIClient, AIError, ProviderConfig

    secret = "NEXUSCLITEST_PRIVATE_PROVIDER_KEY"
    monkeypatch.setenv("OPENAI_API_KEY", secret)
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            302,
            headers={"Location": "https://example.invalid/collect"},
            content=secret.encode(),
        )

    transport = httpx.MockTransport(handler)
    prompts = [{"role": "user", "content": "test fixture"}]
    with pytest.raises(AIError, match="allow-remote"):
        AIClient(ProviderConfig(provider="openai"), transport=transport).chat(prompts)
    assert not requests

    with pytest.raises(AIError) as error:
        AIClient(ProviderConfig(provider="openai", allow_remote=True), transport=transport).chat(prompts)
    assert len(requests) == 1
    assert requests[0].url.host == "api.openai.com"
    assert requests[0].headers["Authorization"] == f"Bearer {secret}"
    assert secret not in str(error.value)
    assert "example.invalid" not in str(error.value)


def test_provider_handles_malformed_and_oversize_responses(monkeypatch):
    import httpx

    from nexuscli import provider
    from nexuscli.provider import AIClient, AIError, ProviderConfig

    prompts = [{"role": "user", "content": "test fixture"}]
    config = ProviderConfig(provider="ollama")

    cases = [
        b"not-json",
        b'{"choices": [{"message": {"content": false}}]}',
        b'{"item":' + b"[" * 2000 + b"0" + b"]" * 2000 + b"}",
    ]
    for body in cases:
        transport = httpx.MockTransport(lambda request: httpx.Response(200, content=body))
        with pytest.raises(AIError):
            AIClient(config, transport=transport).chat(prompts)

    monkeypatch.setattr(provider, "MAX_RESPONSE_BYTES", 64)
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=b"x" * 100))
    with pytest.raises(AIError, match="limit"):
        AIClient(config, transport=transport).chat(prompts)


def test_cli_treats_path_as_plain_text(tmp_path: Path, monkeypatch):
    from typer.testing import CliRunner

    from nexuscli.cli import app

    # On POSIX, the path separator can form a Rich closing tag between
    # directory components; no actual file or directory needs to be created.
    # This is an ordinary path argument, not intentionally supplied markup.
    db = tmp_path / "[" / "]" / "index.sqlite"
    monkeypatch.setenv("NEXUS_TIMEOUT", "30")
    result = CliRunner().invoke(app, ["--provider", "offline", "--db", str(db), "doctor"])
    assert result.exit_code == 0, repr(result.exception)


def test_provider_rejects_compressed_and_slow_drip_responses():
    import gzip
    import time

    import httpx

    from nexuscli.provider import AIClient, AIError, ProviderConfig

    config = ProviderConfig(provider="ollama", timeout=1)
    prompts = [{"role": "user", "content": "test fixture"}]

    class Compressed(httpx.SyncByteStream):
        def __iter__(self):
            yield gzip.compress(b"x" * 100_000)

    class Drip(httpx.SyncByteStream):
        def __iter__(self):
            yield b"{"
            time.sleep(1.05)
            yield b"}"

    compressed = httpx.MockTransport(
        lambda request: httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=Compressed())
    )
    with pytest.raises(AIError, match="Compressed"):
        AIClient(config, transport=compressed).chat(prompts)

    slow = httpx.MockTransport(lambda request: httpx.Response(200, stream=Drip()))
    with pytest.raises(AIError, match="time budget"):
        AIClient(config, transport=slow).chat(prompts)


def test_staged_removal_of_sensitive_file_does_not_block_remediation(hostile_repo: Path):
    from nexuscli.git_tools import matches_threshold

    path = hostile_repo / ".env"
    path.write_text("PASSWORD=NEXUSCLITEST_PRIVATE_SENTINEL\n", encoding="utf-8")
    _git(hostile_repo, "add", ".env")
    _git(hostile_repo, "commit", "-qm", "test fixture carried secret")
    path.unlink()
    _git(hostile_repo, "add", "-u", ".env")
    patch = read_diff(hostile_repo, staged=True)
    assert "NEXUSCLITEST_PRIVATE_SENTINEL" not in patch
    assert not matches_threshold(patch, "high")


def test_git_secret_scanner_bounds_repetitive_input():
    import sys

    # An untrusted diff can contain a huge identifier-like line. Isolate the
    # regression with a subprocess timeout rather than benchmarking a fixed
    # CPU speed against a timing threshold in the main test process.
    result = subprocess.run(
        [sys.executable, "-c",
         "from nexuscli.git_tools import _has_secret; assert _has_secret('a-' * 50000)"],
        capture_output=True,
        text=True,
        timeout=8,
        check=False,
    )
    assert result.returncode == 0, result.stderr
