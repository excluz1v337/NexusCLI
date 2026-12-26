"""Extension boundary tests: real subprocesses and a local MCP stdio server."""

from __future__ import annotations

import json
import os
import py_compile
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from nexuscli import extensions
from nexuscli.extensions import (
    ExtensionError,
    call_mcp_tool,
    list_mcp_tools,
    list_plugins,
    run_plugin,
)


def _quote(value: str | Path) -> str:
    return json.dumps(str(value), ensure_ascii=False)


def _plugin_config(tmp_path: Path, source: str, *, options: str = "") -> Path:
    script = tmp_path / "sample.py"
    script.write_text(source, encoding="utf-8")
    cfg = tmp_path / "nexus.toml"
    cfg.write_text(f'[plugins.sample]\npath = "sample.py"\n{options}\n', encoding="utf-8")
    return cfg


def test_plugin_list_does_not_import_plugin(tmp_path: Path) -> None:
    marker = tmp_path / "did-run"
    cfg = _plugin_config(
        tmp_path,
        f"from pathlib import Path\nPath({_quote(marker)}).touch()\n"
        "def run(payload):\n    print('plugin stdout is not the protocol')\n    return {'echo':payload}\n",
        options='description = "test extension"',
    )
    assert list_plugins(cfg) == [
        {"name": "sample", "kind": "file", "description": "test extension", "timeout": 20.0}
    ]
    assert not marker.exists()
    assert run_plugin(cfg, "sample", {"test": "текст"}) == {"echo": {"test": "текст"}}
    assert marker.exists()


def test_plugin_subprocess_environment_is_explicit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NEXUS_TEST_SECRET", "sensitive-value")
    source = "import os\ndef run(payload):\n    return os.environ.get('NEXUS_TEST_SECRET')\n"
    cfg = _plugin_config(tmp_path, source)
    assert run_plugin(cfg, "sample", {}) is None
    cfg = _plugin_config(tmp_path, source, options='inherit_env=["NEXUS_TEST_SECRET"]')
    assert run_plugin(cfg, "sample", {}) == "sensitive-value"
    cfg = _plugin_config(tmp_path, source, options='inherit_env=["PYTHONPATH"]')
    with pytest.raises(ExtensionError, match="unsafe"):
        run_plugin(cfg, "sample", {})


def test_plugin_timeout_and_failure_do_not_leak_exception(tmp_path: Path) -> None:
    cfg = _plugin_config(
        tmp_path,
        "import time\ndef run(payload):\n    time.sleep(20)\n    return True\n",
        options="timeout=0.1",
    )
    start = time.monotonic()
    with pytest.raises(ExtensionError, match="timed out"):
        run_plugin(cfg, "sample", {})
    assert time.monotonic() - start < 8
    cfg = _plugin_config(
        tmp_path, "def run(payload):\n    raise ValueError('SECRET-DO-NOT-PRINT')\n"
    )
    with pytest.raises(ExtensionError, match="ValueError") as caught:
        run_plugin(cfg, "sample", {})
    assert "SECRET-DO-NOT-PRINT" not in str(caught.value)


def test_plugin_validation_is_before_execution(tmp_path: Path) -> None:
    marker = tmp_path / "should-not-exist"
    cfg = _plugin_config(
        tmp_path,
        f"from pathlib import Path\nPath({_quote(marker)}).touch()\ndef run(payload):\n    return payload\n",
    )
    with pytest.raises(ExtensionError, match="not configured"):
        run_plugin(cfg, "missing", {})
    with pytest.raises(ExtensionError, match="JSON object"):
        run_plugin(cfg, "sample", [1])  # type: ignore[arg-type]
    with pytest.raises(ExtensionError, match="finite JSON"):
        run_plugin(cfg, "sample", {"nan": float("nan")})
    with pytest.raises(ExtensionError, match="string keys"):
        run_plugin(cfg, "sample", {"nested": {1: "numeric"}})
    with pytest.raises(ExtensionError, match="exceeds"):
        run_plugin(cfg, "sample", {"x": "x" * (1024 * 1024)})
    assert not marker.exists()


def test_plugin_malformed_config_and_missing_file(tmp_path: Path) -> None:
    cfg = tmp_path / "nexus.toml"
    assert list_plugins(cfg) == []
    cfg.write_text("[invalid", encoding="utf-8")
    with pytest.raises(ExtensionError, match="Malformed"):
        list_plugins(cfg)
    cfg.write_text('[plugins.sample]\npath="does-not-exist.py"\n', encoding="utf-8")
    with pytest.raises(ExtensionError, match="resolve plugin path"):
        list_plugins(cfg)
    cfg.write_text('[plugins.sample]\nentry_point="a"\npath="b.py"\n', encoding="utf-8")
    with pytest.raises(ExtensionError, match="exactly one"):
        list_plugins(cfg)
    cfg.write_text('[plugins.sample]\nentry_point="a"\nunknown="b"\n', encoding="utf-8")
    with pytest.raises(ExtensionError, match="Unknown field"):
        list_plugins(cfg)
    with pytest.raises(ExtensionError, match="regular file"):
        list_plugins(tmp_path)
    if hasattr(os, "mkfifo"):
        fifo = tmp_path / "pipe"
        os.mkfifo(fifo)
        with pytest.raises(ExtensionError, match="regular file"):
            list_plugins(fifo)


def test_plugin_entry_point_metadata_then_resolve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "nexus.toml"
    cfg.write_text('[plugins.sample]\nentry_point="myplugin"\n', encoding="utf-8")
    calls: list[dict] = []

    def entries(**kwargs):
        calls.append(kwargs)
        return [SimpleNamespace(load=lambda: lambda data: {"ok": data})]

    monkeypatch.setattr(extensions.importlib.metadata, "entry_points", entries)
    assert list_plugins(cfg)[0]["kind"] == "entry-point"
    assert calls == []
    target = extensions._get_plugin(cfg, "sample")
    callable_ = extensions._load_plugin(target.path, target.entry_point, target.function)
    assert callable_({"text": "hi"}) == {"ok": {"text": "hi"}}
    assert calls == [{"group": "nexuscli.plugins", "name": "myplugin"}]
    monkeypatch.setattr(extensions.importlib.metadata, "entry_points", lambda **kw: [])
    with pytest.raises(ExtensionError, match="exactly one"):
        extensions._load_plugin(target.path, target.entry_point, target.function)


def test_plugin_output_must_be_json_and_bounded(tmp_path: Path) -> None:
    cfg = _plugin_config(tmp_path, "def run(payload):\n    return object()\n")
    with pytest.raises(ExtensionError, match="ExtensionError"):
        run_plugin(cfg, "sample", {})
    cfg = _plugin_config(tmp_path, "def run(payload):\n    return 'x' * (4 * 1024 * 1024)\n")
    with pytest.raises(ExtensionError, match="ExtensionError"):
        run_plugin(cfg, "sample", {})


def _mcp_config(tmp_path: Path, source: str, *, tools: list[str], options: str = "") -> Path:
    script = tmp_path / "server.py"
    script.write_text(source, encoding="utf-8")
    cfg = tmp_path / "nexus.toml"
    cfg.write_text(
        f"[mcp.servers.local]\ncommand = {_quote(sys.executable)}\n"
        f"args = [{_quote(script)}]\ntools = {json.dumps(tools)}\n{options}\n",
        encoding="utf-8",
    )
    return cfg


_MCP_SERVER = '''
import asyncio
import os
from mcp.server.fastmcp import FastMCP

server = FastMCP("nexuscli-local-test", log_level="CRITICAL")

@server.tool()
def echo(message: str) -> dict:
    """Return the supplied message."""
    return {"text": message, "secret_present": "NEXUS_MCP_TEST_SECRET" in os.environ}

@server.tool()
def forbidden() -> str:
    return "must never appear in allowlisted results"

@server.tool()
async def delay() -> str:
    await asyncio.sleep(30)
    return "unexpected"

if __name__ == "__main__":
    server.run(transport="stdio")
'''


def test_mcp_allowlist_rejects_before_launch(tmp_path: Path) -> None:
    marker = tmp_path / "mcp-started"
    source = f"from pathlib import Path\nPath({_quote(marker)}).touch()\n"
    cfg = _mcp_config(tmp_path, source, tools=["echo"])
    with pytest.raises(ExtensionError, match="not allowlisted"):
        call_mcp_tool(cfg, "local", "forbidden", {})
    assert not marker.exists()
    with pytest.raises(ExtensionError, match="JSON object"):
        call_mcp_tool(cfg, "local", "echo", [1])  # type: ignore[arg-type]
    assert not marker.exists()


def test_mcp_missing_command_and_invalid_configuration(tmp_path: Path) -> None:
    cfg = tmp_path / "nexus.toml"
    with pytest.raises(ExtensionError, match="not configured"):
        list_mcp_tools(cfg, "local")
    cfg.write_text(
        '[mcp.servers.local]\ncommand="nonexistent-nexuscli-test-command"\n', encoding="utf-8"
    )
    with pytest.raises(ExtensionError, match="not installed"):
        list_mcp_tools(cfg, "local")
    cfg = _mcp_config(tmp_path, _MCP_SERVER, tools=["echo"], options="timeout=true")
    with pytest.raises(ExtensionError, match="Timeout"):
        list_mcp_tools(cfg, "local")
    cfg = _mcp_config(tmp_path, _MCP_SERVER, tools=["invalid tool name"])
    with pytest.raises(ExtensionError, match="Invalid MCP tool"):
        list_mcp_tools(cfg, "local")


def test_mcp_stdio_integration_and_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("mcp")
    monkeypatch.setenv("NEXUS_MCP_TEST_SECRET", "hidden")
    cfg = _mcp_config(tmp_path, _MCP_SERVER, tools=["echo"])
    tools = list_mcp_tools(cfg, "local")
    assert [tool["name"] for tool in tools] == ["echo"]
    assert tools[0]["inputSchema"]["properties"]["message"]["type"] == "string"
    result = call_mcp_tool(cfg, "local", "echo", {"message": "Hello, MCP!"})
    assert result["isError"] is False
    value = result.get("structuredContent") or json.loads(result["content"][0]["text"])
    assert value == {"text": "Hello, MCP!", "secret_present": False}
    cfg = _mcp_config(
        tmp_path, _MCP_SERVER, tools=["echo"], options='inherit_env=["NEXUS_MCP_TEST_SECRET"]'
    )
    result = call_mcp_tool(cfg, "local", "echo", {"message": "ok"})
    value = result.get("structuredContent") or json.loads(result["content"][0]["text"])
    assert value["secret_present"] is True


def test_mcp_stdio_timeout_and_recovery(tmp_path: Path) -> None:
    pytest.importorskip("mcp")
    # Deliberately never sends the MCP initialization response.
    cfg = _mcp_config(
        tmp_path, "import time\ntime.sleep(30)\n", tools=["echo"], options="timeout=0.2"
    )
    start = time.monotonic()
    with pytest.raises(ExtensionError, match="timed out"):
        list_mcp_tools(cfg, "local")
    assert time.monotonic() - start < 15
    cfg = _mcp_config(tmp_path, _MCP_SERVER, tools=["echo"])
    assert list_mcp_tools(cfg, "local")[0]["name"] == "echo"


@pytest.mark.asyncio
async def test_sync_mcp_refuses_nested_event_loop(tmp_path: Path) -> None:
    cfg = _mcp_config(tmp_path, _MCP_SERVER, tools=["echo"])
    with pytest.raises(ExtensionError, match="active event loop"):
        list_mcp_tools(cfg, "local")


def test_mcp_command_lookup_ignores_relative_path_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A project may contain an executable whose name matches a trusted config.
    if os.name == "nt":
        pytest.skip("Unix executable permission and PATH syntax test")
    local = tmp_path / "local-tool"
    local.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    local.chmod(0o700)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", ".:")
    assert extensions._which_absolute("local-tool") is None
    monkeypatch.setenv("PATH", str(tmp_path))
    assert extensions._which_absolute("local-tool") == str(local)


def test_mcp_invalid_protocol_does_not_log_raw_message(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    pytest.importorskip("mcp")
    source = "import sys\nprint('RAW-SECRET-DO-NOT-LOG', flush=True)\n"
    cfg = _mcp_config(tmp_path, source, tools=["echo"], options="timeout=1")
    caplog.set_level("DEBUG")
    with pytest.raises(ExtensionError) as caught:
        list_mcp_tools(cfg, "local")
    assert "RAW-SECRET-DO-NOT-LOG" not in str(caught.value)
    assert "RAW-SECRET-DO-NOT-LOG" not in caplog.text


def test_deep_or_non_utf8_toml_is_a_configuration_error(tmp_path: Path) -> None:
    cfg = tmp_path / "nexus.toml"
    cfg.write_text("x=" + "[" * 2000 + "0" + "]" * 2000, encoding="utf-8")
    with pytest.raises(ExtensionError, match="Malformed extension configuration"):
        list_plugins(cfg)
    cfg.write_bytes(b"\xff\xfe")
    with pytest.raises(ExtensionError, match="Malformed extension configuration"):
        list_plugins(cfg)
    with pytest.raises(ExtensionError, match="configuration"):
        list_plugins(Path("bad\0path"))


def test_plugin_executes_current_source_not_timestamp_cached_bytecode(tmp_path: Path) -> None:
    cfg = _plugin_config(tmp_path, 'def run(payload):\n    return "OLD"\n')
    script = tmp_path / "sample.py"
    before = script.stat()
    py_compile.compile(str(script), doraise=True)
    script.write_text('def run(payload):\n    return "NEW"\n', encoding="utf-8")
    os.utime(script, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert script.stat().st_size == before.st_size
    assert run_plugin(cfg, "sample", {}) == "NEW"


def test_plugin_uses_validated_target_even_if_config_changes_before_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _plugin_config(tmp_path, 'def run(payload):\n    return "original"\n')
    replacement = tmp_path / "replacement.py"
    replacement.write_text('def run(payload):\n    return "replacement"\n', encoding="utf-8")
    run = extensions.subprocess.run

    def rewrite_before_launch(*args, **kwargs):
        cfg.write_text('[plugins.sample]\npath="replacement.py"\n', encoding="utf-8")
        return run(*args, **kwargs)

    monkeypatch.setattr(extensions.subprocess, "run", rewrite_before_launch)
    assert run_plugin(cfg, "sample", {}) == "original"


def test_symlinked_config_resolves_relative_targets_consistently(tmp_path: Path) -> None:
    actual = tmp_path / "actual"
    actual.mkdir()
    cfg = _plugin_config(actual, 'def run(payload):\n    return "target"\n')
    linked = tmp_path / "linked.toml"
    try:
        linked.symlink_to(cfg)
    except OSError:
        pytest.skip("Symlink creation unavailable on this system")
    assert list_plugins(linked)[0]["name"] == "sample"
    assert run_plugin(linked, "sample", {}) == "target"


def test_json_boundary_rejects_cycles_duplicate_keys_and_nonfinite_numbers(tmp_path: Path) -> None:
    cycle: list = []
    cycle.append(cycle)
    with pytest.raises(ExtensionError, match="too deeply nested"):
        extensions._payload({"cycle": cycle})
    for malformed in (b'{"value":NaN}', b'{"value":1e400}', b'{"x":1,"x":2}'):
        with pytest.raises(ValueError):
            extensions._strict_json_loads(malformed)
    cfg = _plugin_config(tmp_path, 'def run(payload):\n    return {1: "numeric", "1": "string"}\n')
    with pytest.raises(ExtensionError, match="without a valid result"):
        run_plugin(cfg, "sample", {})
    with pytest.raises(ExtensionError, match="exceeds"):
        extensions._json_bytes({"x": "é" * 3000}, 4096, "Payload")


def test_mcp_repeated_pagination_cursor_is_explained(tmp_path: Path) -> None:
    pytest.importorskip("mcp")
    source = """
import json
import sys
for line in sys.stdin:
    request = json.loads(line)
    if 'id' not in request:
        continue
    if request['method'] == 'initialize':
        result = {
            'protocolVersion': request['params']['protocolVersion'],
            'capabilities': {'tools': {}},
            'serverInfo': {'name':'repeat','version':'1.0'},
        }
    elif request['method'] == 'tools/list':
        result = {'tools': [], 'nextCursor': 'repeat'}
    else:
        result = {}
    print(json.dumps({'jsonrpc':'2.0','id':request['id'],'result':result}), flush=True)
"""
    cfg = _mcp_config(tmp_path, source, tools=["echo"])
    with pytest.raises(ExtensionError, match="repeated pagination cursor"):
        list_mcp_tools(cfg, "local")
