"""Explicit, local-first extension runners. Never invoke extensions from AI output."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.metadata
import importlib.util
import json
import logging
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class ExtensionError(RuntimeError):
    """An invalid configuration or failed extension operation."""


_NAME = re.compile(r"[A-Za-z0-9_.-]{1,128}\Z")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_BASE_ENV = {
    "PATH",
    "HOME",
    "USERPROFILE",
    "SYSTEMROOT",
    "WINDIR",
    "TEMP",
    "TMP",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "TERM",
    "PATHEXT",
    "COMSPEC",
}
_UNSAFE_ENV = {
    "BASH_ENV",
    "ENV",
    "NODE_OPTIONS",
    "NODE_PATH",
    "PYTHONHOME",
    "PYTHONPATH",
    "PYTHONSTARTUP",
    "PYTHONINSPECT",
}
_MAX_CONFIG = 256 * 1024
_MAX_PLUGIN_SOURCE = 4 * 1024 * 1024
_MAX_INPUT = 1024 * 1024
_MAX_OUTPUT = 4 * 1024 * 1024
_PLUGIN_GROUP = "nexuscli.plugins"


@dataclass(frozen=True)
class _Plugin:
    name: str
    path: Path | None
    entry_point: str | None
    function: str
    timeout: float
    inherit_env: tuple[str, ...]
    cwd: Path
    description: str


@dataclass(frozen=True)
class _Server:
    command: str
    args: tuple[str, ...]
    tools: tuple[str, ...]
    timeout: float
    inherit_env: tuple[str, ...]
    cwd: Path


def _name(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        raise ExtensionError(
            f"Invalid {label}; expected letters, digits, dot, underscore or hyphen (1–128 characters)."
        )
    return value


def _table(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ExtensionError(f"{label} must be a TOML table.")
    return value


def _string(value: Any, label: str, *, max_length: int = 4096) -> str:
    if not isinstance(value, str) or not value or len(value) > max_length or "\0" in value:
        raise ExtensionError(
            f"{label} must be a non-empty string of at most {max_length} characters."
        )
    return value


def _strings(value: Any, label: str, *, allow_empty: bool = False) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > 256:
        raise ExtensionError(f"{label} must be an array of at most 256 strings.")
    return tuple(item if allow_empty and item == "" else _string(item, label) for item in value)


def _keys(table: dict[str, Any], allowed: set[str], label: str) -> None:
    if table.keys() - allowed:
        # Do not echo arbitrary configuration contents; they might be sensitive.
        raise ExtensionError(f"Unknown field in {label}; inspect the documented config schema.")


def _read_regular(path: Path, limit: int, label: str, *, missing_ok: bool = False) -> bytes | None:
    try:
        # Avoid blocking on pipes/devices; re-check the opened handle as well.
        if not stat.S_ISREG(path.stat().st_mode):
            raise ExtensionError(f"{label} must be a regular file.")
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(path, flags), "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                raise ExtensionError(f"{label} must be a regular file.")
            data = file.read(limit + 1)
    except FileNotFoundError:
        if missing_ok:
            return None
        raise ExtensionError(f"Cannot read {label.lower()}.") from None
    except (OSError, ValueError):
        raise ExtensionError(f"Cannot read {label.lower()}.") from None
    if len(data) > limit:
        raise ExtensionError(f"{label} exceeds {limit // 1024} KiB.")
    return data


def _config_path(path: Path) -> Path:
    try:
        return Path(path).expanduser().resolve()
    except (OSError, ValueError, RuntimeError):
        raise ExtensionError("Cannot resolve extension configuration path.") from None


def _config(path: Path) -> dict[str, Any]:
    data = _read_regular(path, _MAX_CONFIG, "Extension configuration", missing_ok=True)
    if data is None:
        return {}
    try:
        return tomllib.loads(data.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError, RecursionError):
        raise ExtensionError("Malformed extension configuration; expected UTF-8 TOML.") from None


def _timeout(value: Any) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not 0.1 <= value <= 300
        or not math.isfinite(value)
    ):
        raise ExtensionError("Timeout must be a finite number between 0.1 and 300 seconds.")
    return float(value)


def _inherit_names(value: Any) -> tuple[str, ...]:
    names = _strings(value, "inherit_env")
    for name in names:
        upper = name.upper()
        if (
            not _ENV_NAME.fullmatch(name)
            or upper in _UNSAFE_ENV
            or upper.startswith(("LD_", "DYLD_"))
        ):
            raise ExtensionError("inherit_env contains an unsafe or invalid variable name.")
    return names


def _environment(names: tuple[str, ...]) -> dict[str, str]:
    allowed = _BASE_ENV | set(names)
    if os.name == "nt":
        allowed = {name.upper() for name in allowed}
        return {
            key: value
            for key, value in os.environ.items()
            if key.upper() in allowed and not value.startswith("()")
        }
    return {
        key: value
        for key, value in os.environ.items()
        if key in allowed and not value.startswith("()")
    }


def _resolve(base: Path, value: str, label: str, *, directory: bool = False) -> Path:
    try:
        path = (base / value).resolve(strict=True)
        wanted = path.is_dir() if directory else path.is_file()
    except (OSError, RuntimeError, ValueError):
        raise ExtensionError(f"Cannot resolve {label}.") from None
    if not wanted:
        raise ExtensionError(f"{label} is not a {'directory' if directory else 'file'}.")
    return path


def _plugin_table(config_path: Path) -> dict[str, Any]:
    return _table(_config(config_path).get("plugins", {}), "plugins")


def _plugin(config_path: Path, name: str, raw: Any) -> _Plugin:
    name = _name(name, "plugin name")
    table = _table(raw, "plugin")
    _keys(
        table,
        {"path", "entry_point", "function", "timeout", "inherit_env", "cwd", "description"},
        "plugin",
    )
    if ("path" in table) == ("entry_point" in table):
        raise ExtensionError("Configure exactly one of path or entry_point for each plugin.")
    base = config_path.parent.resolve()
    path = None
    entry = None
    if "path" in table:
        path = _resolve(base, _string(table["path"], "plugin path"), "plugin path")
        if path.suffix.casefold() != ".py":
            raise ExtensionError("A local plugin must be a .py file.")
    else:
        entry = _name(table["entry_point"], "entry point")
        if "function" in table:
            raise ExtensionError(
                "An entry point directly names the callable; function is only for local files."
            )
    function = table.get("function", "run")
    if not isinstance(function, str) or not function.isidentifier() or function.startswith("_"):
        raise ExtensionError("Plugin function must be a public Python identifier.")
    description = table.get("description", "")
    if not isinstance(description, str) or len(description) > 1024:
        raise ExtensionError("Plugin description must be a string of at most 1024 characters.")
    return _Plugin(
        name,
        path,
        entry,
        function,
        _timeout(table.get("timeout", 20)),
        _inherit_names(table.get("inherit_env", [])),
        _resolve(base, _string(table.get("cwd", "."), "plugin cwd"), "plugin cwd", directory=True),
        description,
    )


def _get_plugin(config_path: Path, name: str) -> _Plugin:
    name = _name(name, "plugin name")
    table = _plugin_table(config_path)
    if name not in table:
        raise ExtensionError(f"Plugin {name!r} is not configured.")
    return _plugin(config_path, name, table[name])


def list_plugins(config_path: Path) -> list[dict[str, Any]]:
    """Inspect explicitly configured plugin metadata without importing any plugin."""
    config_path = _config_path(config_path)
    plugins = _plugin_table(config_path)
    result = []
    for name, raw in sorted(plugins.items()):
        plugin = _plugin(config_path, name, raw)
        kind = "file" if plugin.path else "entry-point"
        result.append(
            {
                "name": plugin.name,
                "kind": kind,
                "description": plugin.description,
                "timeout": plugin.timeout,
            }
        )
    return result


def _json_bytes(value: Any, limit: int, label: str) -> bytes:
    # Incremental encoding avoids building an unbounded full JSON string
    # before checking the byte limit. An individual string chunk can still
    # require encoding work; plugin execution is isolated in its worker.
    data = bytearray()
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    try:
        for chunk in encoder.iterencode(value):
            remaining = limit - len(data)
            if len(chunk) > remaining:
                raise ExtensionError(f"{label} exceeds {limit // 1024} KiB.")
            encoded = chunk.encode("utf-8")
            if len(encoded) > remaining:
                raise ExtensionError(f"{label} exceeds {limit // 1024} KiB.")
            data.extend(encoded)
    except (TypeError, ValueError, UnicodeError, RecursionError, OverflowError):
        raise ExtensionError(f"{label} must be finite JSON data.") from None
    return bytes(data)


def _strict_json_loads(data: bytes) -> Any:
    def reject_constant(value: str) -> Any:
        raise ValueError("Non-finite JSON number.")

    def finite_float(value: str) -> float:
        number = float(value)
        if not math.isfinite(number):
            reject_constant(value)
        return number

    def unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate JSON key.")
            result[key] = value
        return result

    return json.loads(
        data,
        parse_constant=reject_constant,
        parse_float=finite_float,
        object_pairs_hook=unique_keys,
    )


def _payload(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ExtensionError("Extension arguments must be a JSON object.")
    # Walk depth-first with a bounded call stack; don't enqueue up to millions
    # of pending child nodes for a wide, deeply nested Python object.
    visited = 0
    string_points = 0

    def count_string(text: str) -> None:
        nonlocal string_points
        string_points += len(text)
        if string_points > _MAX_INPUT:
            raise ExtensionError("Extension argument payload exceeds 1024 KiB.")

    def visit(node: Any, depth: int) -> None:
        nonlocal visited
        visited += 1
        if depth > 64 or visited > _MAX_INPUT:
            raise ExtensionError("Extension arguments are too deeply nested or too complex.")
        if isinstance(node, dict):
            if len(node) > _MAX_INPUT:
                raise ExtensionError("Extension arguments are too complex.")
            for key, item in node.items():
                if not isinstance(key, str):
                    raise ExtensionError(
                        "Extension arguments must be a JSON object with string keys."
                    )
                count_string(key)
                visit(item, depth + 1)
        elif isinstance(node, list):
            if len(node) > _MAX_INPUT:
                raise ExtensionError("Extension arguments are too complex.")
            for item in node:
                visit(item, depth + 1)
        elif isinstance(node, str):
            count_string(node)
        elif node is not None and not isinstance(node, (bool, int, float)):
            raise ExtensionError("Extension arguments must be finite JSON data.")

    visit(value, 0)
    return _strict_json_loads(_json_bytes(value, _MAX_INPUT, "Extension arguments"))


def _load_plugin(path: Path | None, entry_point: str | None, function_name: str) -> Any:
    if path is not None:
        spec = importlib.util.spec_from_file_location("_nexuscli_local_plugin", path)
        if spec is None or spec.loader is None:
            raise ExtensionError("Could not load plugin module.")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        # Execute current source bytes, never a timestamp-valid cached .pyc.
        # This also avoids generating bytecode in user-owned plugin folders.
        source = _read_regular(path, _MAX_PLUGIN_SOURCE, "Plugin source")
        if source is None:
            raise ExtensionError("Plugin source is missing.")
        exec(compile(source, str(path), "exec", dont_inherit=True), module.__dict__)
        function = getattr(module, function_name, None)
    else:
        matches = list(importlib.metadata.entry_points(group=_PLUGIN_GROUP, name=entry_point))
        if len(matches) != 1:
            raise ExtensionError(
                "The configured entry point must be present in exactly one installed distribution."
            )
        function = matches[0].load()
    if not callable(function):
        raise ExtensionError("Configured plugin export is not callable.")
    return function


def run_plugin(config_path: Path, name: str, payload: dict[str, Any]) -> Any:
    """Execute a configured, trusted Python callable in a separate process.

    This is not a sandbox: local plugins can access files and the network as the
    current user. JSON arguments and results are bounded; timeout kills the
    plugin's direct process, not necessarily every descendant it spawned.
    """
    config_path = _config_path(config_path)
    plugin = _get_plugin(config_path, name)
    arguments = _json_bytes(_payload(payload), _MAX_INPUT, "Extension arguments")
    # Use a temporary output file so arbitrary plugin output is not buffered in RAM.
    # -I avoids implicit import paths; plugin dependencies come from the active venv.
    # Pass the validated target explicitly; don't re-read a config that could
    # have changed between validation and execution.
    command = [
        sys.executable,
        "-I",
        str(Path(__file__).resolve()),
        "_run-plugin",
        "file" if plugin.path is not None else "entry-point",
        str(plugin.path) if plugin.path is not None else str(plugin.entry_point),
        plugin.function,
    ]
    try:
        with tempfile.TemporaryFile() as output:
            process = subprocess.run(
                command,
                input=arguments,
                stdout=output,
                stderr=subprocess.DEVNULL,
                cwd=plugin.cwd,
                env=_environment(plugin.inherit_env),
                timeout=plugin.timeout,
                check=False,
            )
            output.seek(0)
            response = output.read(_MAX_OUTPUT + 1)
    except subprocess.TimeoutExpired:
        raise ExtensionError(
            f"Plugin {name!r} timed out after {plugin.timeout:g} seconds."
        ) from None
    except OSError:
        raise ExtensionError(f"Could not start plugin {name!r}.") from None
    if len(response) > _MAX_OUTPUT:
        raise ExtensionError("Plugin response exceeds 4 MiB.")
    try:
        envelope = _strict_json_loads(response)
    except (UnicodeError, ValueError, RecursionError):
        raise ExtensionError(
            f"Plugin {name!r} exited without a valid result (exit {process.returncode})."
        ) from None
    if not isinstance(envelope, dict) or not isinstance(envelope.get("ok"), bool):
        raise ExtensionError("Invalid plugin response envelope.")
    if process.returncode != 0 or not envelope["ok"]:
        # Only the worker's fixed/type-only errors are surfaced, never plugin stdout/stderr.
        detail = envelope.get("error")
        if (
            not isinstance(detail, str)
            or len(detail) > 200
            or not re.fullmatch(r"[A-Za-z0-9 ._()'-]+", detail)
        ):
            detail = "Plugin execution failed."
        raise ExtensionError(detail)
    if "value" not in envelope:
        raise ExtensionError("Plugin response is missing its value.")
    return envelope["value"]


def _plugin_worker(kind: str, target: str, function_name: str) -> int:
    try:
        arguments = sys.stdin.buffer.read(_MAX_INPUT + 1)
        if len(arguments) > _MAX_INPUT:
            raise ExtensionError("Plugin input too large.")
        payload = _payload(_strict_json_loads(arguments))
        if kind == "file":
            path, entry_point = Path(target), None
        elif kind == "entry-point":
            path, entry_point = None, _name(target, "entry point")
        else:
            raise ExtensionError("Invalid plugin target kind.")
        with contextlib.redirect_stdout(sys.stderr):
            function = _load_plugin(path, entry_point, function_name)
            value = function(payload)
        response = _json_bytes({"ok": True, "value": value}, _MAX_OUTPUT, "Plugin response")
        code = 0
    except Exception as error:
        # Exception messages from plugins can contain credentials. Report type only.
        detail = f"Plugin execution failed ({type(error).__name__})."
        response = _json_bytes({"ok": False, "error": detail}, _MAX_OUTPUT, "Plugin response")
        code = 1
    sys.stdout.buffer.write(response)
    sys.stdout.buffer.flush()
    return code


def _which_absolute(command: str) -> str | None:
    # A relative PATH entry (including the empty entry, which means cwd) can
    # resolve an executable from an untrusted repository. Search only absolute
    # PATH entries, with an explicit directory-qualified candidate on Windows.
    for directory in os.get_exec_path():
        base = Path(directory)
        if base.is_absolute():
            target = shutil.which(str(base / command))
            if target is not None:
                return target
    return None


def _server(config_path: Path, name: str) -> _Server:
    name = _name(name, "MCP server name")
    cfg = _config(config_path)
    mcp = _table(cfg.get("mcp", {}), "mcp")
    servers = _table(mcp.get("servers", {}), "mcp.servers")
    if name not in servers:
        raise ExtensionError(f"MCP server {name!r} is not configured.")
    raw = _table(servers[name], "MCP server")
    _keys(raw, {"command", "args", "tools", "timeout", "inherit_env", "cwd"}, "MCP server")
    base = config_path.parent.resolve()
    command = _string(raw.get("command"), "MCP command")
    if Path(command).is_absolute() or "/" in command or "\\" in command:
        target = Path(os.path.abspath(base / command))
    else:
        resolved = _which_absolute(command)
        if resolved is None:
            raise ExtensionError("MCP command is not installed or not on PATH.")
        target = Path(os.path.abspath(resolved))
    # Validate the target but retain its lexical path: resolving a Python venv
    # executable symlink would silently invoke a different Python environment.
    real_target = _resolve(base, str(target), "MCP command")
    if not os.access(target, os.X_OK):
        raise ExtensionError("MCP command is not executable.")
    if target.suffix.casefold() in {".cmd", ".bat"} or real_target.suffix.casefold() in {
        ".cmd",
        ".bat",
    }:
        raise ExtensionError("Use a direct executable, not a Windows batch or command script.")
    args = _strings(raw.get("args", []), "MCP args", allow_empty=True)
    # A missing/empty allowlist permits no tool calls, including from model output.
    tools = tuple(
        dict.fromkeys(
            _name(value, "MCP tool name") for value in _strings(raw.get("tools", []), "MCP tools")
        )
    )
    return _Server(
        str(target),
        args,
        tools,
        _timeout(raw.get("timeout", 20)),
        _inherit_names(raw.get("inherit_env", [])),
        _resolve(base, _string(raw.get("cwd", "."), "MCP cwd"), "MCP cwd", directory=True),
    )


@contextlib.contextmanager
def _suppress_raw_sdk_diagnostics():
    # The SDK logs validation exceptions containing raw JSON-RPC messages. They
    # can include secrets sent by a server. Scope filters to the SDK's stdio and
    # shared-session diagnostics (including its calls through the root logger).
    loggers = (logging.getLogger("mcp.client.stdio"), logging.getLogger())

    def no_raw_mcp(record: logging.LogRecord) -> bool:
        location = record.pathname.replace("\\", "/")
        return record.name != "mcp.client.stdio" and not location.endswith("/mcp/shared/session.py")

    for logger in loggers:
        logger.addFilter(no_raw_mcp)
    try:
        yield
    finally:
        for logger in loggers:
            logger.removeFilter(no_raw_mcp)


async def _mcp_operation(
    server: _Server, tool: str | None, arguments: dict[str, Any] | None
) -> Any:
    try:
        import anyio
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
    except ImportError:
        raise ExtensionError(
            "MCP support requires the MCP SDK (reinstall NexusCLI with its declared dependencies)."
        ) from None
    params = StdioServerParameters(
        command=server.command,
        args=list(server.args),
        env=_environment(server.inherit_env),
        cwd=server.cwd,
    )
    # Suppress server stderr so a failing server cannot spill runtime secrets to
    # the CLI. Keep the deadline *inside* the transport/session contexts: cleanup
    # runs outside the cancelled scope and the SDK can terminate the child.
    with _suppress_raw_sdk_diagnostics(), open(os.devnull, "w", encoding="utf-8") as errors:
        async with stdio_client(params, errlog=errors) as (read, write):
            async with ClientSession(read, write) as session:
                with anyio.fail_after(server.timeout):
                    await session.initialize()
                    if tool is not None:
                        result = await session.call_tool(tool, arguments or {})
                        return json.loads(
                            _json_bytes(
                                result.model_dump(mode="json", by_alias=True, exclude_none=True),
                                _MAX_OUTPUT,
                                "MCP result",
                            )
                        )
                    listed = []
                    cursor = None
                    seen_cursors: set[str] = set()
                    seen_tools: set[str] = set()
                    for _ in range(32):
                        page = await session.list_tools(cursor=cursor)
                        for item in page.tools:
                            if item.name in server.tools and item.name not in seen_tools:
                                seen_tools.add(item.name)
                                listed.append(
                                    {
                                        "name": item.name,
                                        "description": item.description,
                                        "inputSchema": item.inputSchema,
                                    }
                                )
                        cursor = page.nextCursor
                        if cursor is None:
                            return json.loads(_json_bytes(listed, _MAX_OUTPUT, "MCP tool list"))
                        if cursor in seen_cursors:
                            raise ExtensionError(
                                "MCP server returned a repeated pagination cursor."
                            )
                        seen_cursors.add(cursor)
                    raise ExtensionError("MCP tool discovery exceeded 32 pages.")


def _has_timeout(error: BaseException) -> bool:
    return isinstance(error, TimeoutError) or (
        isinstance(error, BaseExceptionGroup)
        and any(_has_timeout(item) for item in error.exceptions)
    )


def _known_extension_error(error: BaseException) -> ExtensionError | None:
    if isinstance(error, ExtensionError):
        return error
    if isinstance(error, BaseExceptionGroup):
        for item in error.exceptions:
            known = _known_extension_error(item)
            if known is not None:
                return known
    return None


def _run_mcp(
    server: _Server, tool: str | None = None, arguments: dict[str, Any] | None = None
) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        # The public API is synchronous. Do not start a nested event loop.
        try:
            return asyncio.run(_mcp_operation(server, tool, arguments))
        except ExtensionError:
            raise
        except Exception as error:
            if _has_timeout(error):
                raise ExtensionError(
                    f"MCP server timed out after {server.timeout:g} seconds."
                ) from None
            known = _known_extension_error(error)
            if known is not None:
                # AnyIO wraps exceptions leaving its task groups. Preserve our
                # safe, actionable error but not raw SDK/server exception text.
                raise ExtensionError(str(known)) from None
            raise ExtensionError(
                f"MCP request failed ({type(error).__name__}); check the server command/configuration."
            ) from None
    raise ExtensionError(
        "Synchronous MCP calls cannot run inside an active event loop; use a worker thread."
    )


def list_mcp_tools(config_path: Path, server: str) -> list[dict[str, Any]]:
    """List the explicitly allowlisted tools on a configured server."""
    return _run_mcp(_server(_config_path(config_path), server))


def call_mcp_tool(config_path: Path, server: str, tool: str, arguments: dict[str, Any]) -> Any:
    """Invoke a configured tool only when its exact name is allowlisted."""
    tool = _name(tool, "MCP tool name")
    configured = _server(_config_path(config_path), server)
    if tool not in configured.tools:
        raise ExtensionError(f"Tool {tool!r} is not allowlisted for this MCP server.")
    return _run_mcp(configured, tool, _payload(arguments))


if __name__ == "__main__":
    if len(sys.argv) != 5 or sys.argv[1] != "_run-plugin":
        raise SystemExit("NexusCLI extension worker must be launched by NexusCLI.")
    raise SystemExit(_plugin_worker(sys.argv[2], sys.argv[3], sys.argv[4]))
