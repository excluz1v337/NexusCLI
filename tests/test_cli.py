import json

from typer.testing import CliRunner

from nexuscli.cli import app, safe

runner = CliRunner()


def test_version_and_help():
    assert "NexusCLI 0.1.0" in runner.invoke(app, ["--version"]).stdout
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for command in ["doctor", "index", "search", "ask", "dashboard", "review", "commit", "pr", "mcp"]:
        assert command in result.stdout


def test_doctor_is_offline(monkeypatch, tmp_path):
    monkeypatch.setenv("NEXUS_HOME", str(tmp_path / "nexus"))
    monkeypatch.delenv("NEXUS_PROVIDER", raising=False)
    result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 0
    assert "offline" in result.stdout and "not probed" in result.stdout
    assert not (tmp_path / "nexus").exists()


def test_remote_requires_invocation_consent():
    result = runner.invoke(app, ["--provider", "openai", "doctor"])
    assert result.exit_code == 1
    assert "--allow-remote" in result.output


def test_cli_index_search_ask(tmp_path, monkeypatch):
    monkeypatch.setenv("NEXUS_HOME", str(tmp_path / "nexus"))
    monkeypatch.setenv("NEXUS_PROVIDER", "offline")
    project = tmp_path / "project"
    project.mkdir()
    (project / "README.md").write_text("The Saturn scheduler handles deferred jobs.", encoding="utf-8")
    indexed = runner.invoke(app, ["index", str(project), "--json"])
    assert indexed.exit_code == 0, indexed.output
    results = runner.invoke(app, ["search", "Saturn", "--json"])
    assert results.exit_code == 0, results.output
    payload = json.loads(results.stdout)
    assert payload and "Saturn" in payload[0]["text"]
    answer = runner.invoke(app, ["ask", "Saturn"])
    assert answer.exit_code == 0
    assert "Saturn" in answer.stdout and "source evidence" in answer.output


def test_invalid_path_and_plugin_payload(tmp_path, monkeypatch):
    monkeypatch.setenv("NEXUS_HOME", str(tmp_path / "nexus"))
    result = runner.invoke(app, ["index", str(tmp_path / "does-not-exist")])
    assert result.exit_code == 1
    result = runner.invoke(app, ["plugins", "run", "sample", "--payload", "{oops"])
    assert result.exit_code == 1
    assert "JSON object" in result.output


def test_safe_terminal_text():
    assert "\x1b" not in safe("\x1b[31mred\x1b[0m")
    assert "\u202e" not in safe("abc\u202e")
    assert "\u2028" not in safe("abc\u2028")
    assert "\u2029" not in safe("abc\u2029")
    assert "\n" in safe("a\nb")


def test_git_cli_real_repo(tmp_path):
    import shutil
    import subprocess

    import pytest

    if not shutil.which("git"):
        pytest.skip("Git not installed")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "demo.py").write_text("print('hello')\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "demo.py"], check=True)
    review = runner.invoke(app, ["review", "--repo", str(tmp_path)])
    commit = runner.invoke(app, ["commit", "--repo", str(tmp_path)])
    pr = runner.invoke(app, ["pr", "--repo", str(tmp_path)])
    assert review.exit_code == commit.exit_code == pr.exit_code == 0
    assert commit.stdout.startswith(("feat:", "feat(", "chore:", "chore("))
    assert "Summary" in pr.stdout


def test_plugin_cli_explicit_config(tmp_path):
    plugin = tmp_path / "plugin.py"
    plugin.write_text("def run(payload):\n    return {'echo': payload['value']}\n", encoding="utf-8")
    config = tmp_path / "config.toml"
    config.write_text('[plugins.echo]\npath="plugin.py"\n', encoding="utf-8")
    listed = runner.invoke(app, ["--config", str(config), "plugins", "list"])
    assert listed.exit_code == 0 and "echo" in listed.stdout
    result = runner.invoke(app, [
        "--config", str(config), "plugins", "run", "echo", "--payload", '{"value":"ok"}'
    ])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"echo": "ok"}


def test_ai_answer_received_and_source_evidence_remains(tmp_path, monkeypatch):
    from nexuscli.provider import AIClient

    monkeypatch.setenv("NEXUS_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("NEXUS_PROVIDER", "offline")
    project = tmp_path / "project"
    project.mkdir()
    (project / "README.md").write_text("The Saturn scheduler handles deferred jobs.", encoding="utf-8")
    assert runner.invoke(app, ["index", str(project)]).exit_code == 0
    seen = []

    def answer(self, messages):
        seen.extend(messages)
        return "Saturn is the scheduler [1]."

    monkeypatch.setattr(AIClient, "chat", answer)
    result = runner.invoke(app, ["--provider", "ollama", "ask", "Saturn"])
    assert result.exit_code == 0
    assert "Saturn is the scheduler" in result.stdout
    assert "untrusted data" in seen[0]["content"]
    assert "README.md" in seen[1]["content"]


def test_dashboard_cli_dispatch(monkeypatch):
    from nexuscli import dashboard

    calls = []
    monkeypatch.setattr(dashboard, "run_dashboard", lambda: calls.append("started"))
    assert runner.invoke(app, ["dashboard"]).exit_code == 0
    assert calls == ["started"]


def test_review_failure_threshold_is_opt_in(tmp_path):
    import shutil
    import subprocess

    import pytest

    if not shutil.which("git"):
        pytest.skip("Git not installed")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "demo.py").write_text("value = eval('1+1')\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "demo.py"], check=True)
    args = ["review", "--repo", str(tmp_path)]
    warning = runner.invoke(app, args)
    blocked = runner.invoke(app, [*args, "--fail-on", "high"])
    assert warning.exit_code == 0
    assert blocked.exit_code == 2 and "Dynamic evaluation" in blocked.stdout


def test_remote_answer_minimizes_absolute_path(tmp_path, monkeypatch):
    from nexuscli.provider import AIClient

    monkeypatch.setenv("NEXUS_HOME", str(tmp_path / "state"))
    project = tmp_path / "private-directory-name"
    project.mkdir()
    (project / "manual.md").write_text("The Saturn scheduler handles deferred jobs.", encoding="utf-8")
    assert runner.invoke(app, ["--provider", "offline", "index", str(project)]).exit_code == 0
    captured = []
    def answer(self, messages):
        captured.extend(messages)
        return "Supported by [1]."
    monkeypatch.setattr(AIClient, "chat", answer)
    result = runner.invoke(app, [
        "--provider", "openai", "--allow-remote", "ask", "Saturn", "--root", str(project)
    ])
    assert result.exit_code == 0
    request = json.loads(captured[1]["content"])
    assert request["sources"][0]["path"] == "manual.md"
    assert "private-directory-name" not in captured[1]["content"]


def test_legacy_console_encoding_does_not_crash(tmp_path):
    import os
    import shutil
    import subprocess
    import sys

    env = {**os.environ, "PYTHONIOENCODING": "cp1252:strict",
           "NEXUS_PROVIDER": "offline", "NEXUS_HOME": str(tmp_path / "состояние"),
           "NO_COLOR": "1"}
    project = tmp_path / "проект"
    project.mkdir()
    (project / "кириллица.py").write_text("value = eval(user_input)  # поиск\n", encoding="utf-8")

    def cli(*args):
        process = subprocess.run([sys.executable, "-m", "nexuscli", *args],
                                 env=env, capture_output=True, timeout=30)
        assert process.returncode == 0, process.stderr.decode("cp1252", "replace")
        assert b"Traceback" not in process.stderr
        return process.stdout.decode("cp1252")

    assert "NexusCLI" in cli("--version")
    assert "FTS5" in cli("doctor")
    assert json.loads(cli("index", str(project), "--json"))["indexed"] == 1
    assert "eval" in cli("search", "eval")
    assert "eval" in cli("ask", "eval")
    assert "dashboard" in cli("--help")
    if shutil.which("git"):
        subprocess.run(["git", "init", "-q", str(project)], check=True)
        subprocess.run(["git", "-C", str(project), "add", "."], check=True)
        assert "Dynamic evaluation" in cli("review", "--repo", str(project))


def test_extension_arguments_are_unambiguous_json(tmp_path):
    plugin = tmp_path / "plugin.py"
    marker = tmp_path / "ran"
    plugin.write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).touch()\ndef run(payload):\n    return payload\n",
        encoding="utf-8",
    )
    config = tmp_path / "config.toml"
    config.write_text('[plugins.echo]\npath="plugin.py"\n', encoding="utf-8")
    for payload in ('{"key":1,"key":2}', '{"x":NaN}', '{"x":1e999}', "[" * 1000 + "]" * 1000):
        result = runner.invoke(app, ["--config", str(config), "plugins", "run",
                                     "echo", "--payload", payload])
        assert result.exit_code == 1
        assert "JSON object" in result.output
        assert not marker.exists()


def test_unresolvable_home_has_clean_error(tmp_path, monkeypatch):
    from nexuscli.settings import LocalPaths

    def missing(*args, **kwargs):
        raise RuntimeError("private home path diagnostic")

    monkeypatch.setattr(LocalPaths, "from_env", missing)
    result = runner.invoke(app, ["--provider", "offline", "doctor"])
    assert result.exit_code == 1
    assert "Could not resolve local paths" in result.output
    assert "private home path diagnostic" not in result.output
    assert "Traceback" not in result.output
