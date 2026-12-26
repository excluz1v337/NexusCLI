# Local extensions and MCP

NexusCLI only uses extensions explicitly selected by a human. It does not
scan a project for executable plugins, run them when indexing, or execute a
command suggested by an AI model. The same rule applies to MCP tool calls.

## Trusted configuration

The default `nexuscli.toml` lives in the NexusCLI user data directory (see
`nexuscli doctor`). Override its location **before** the subcommand:

```sh
nexuscli --config ./nexuscli.toml plugins list
```

Paths in the file are relative to its directory unless absolute. The working
directory of an extension defaults to the config directory. Only use a config
file you have reviewed and own; do not treat a downloaded repository's config as
trusted merely because it was included in that repository.

## Python plugins

A plugin is a synchronous callable receiving a JSON object and returning a
JSON-serializable value. `plugins/example.py` in the source repository is a
minimal working word/line/character counter. Given a reviewed configuration
at the source repository root:

```toml
[plugins.count]
path = "plugins/example.py"
function = "run"                 # Optional; defaults to run.
description = "Count words and characters"
timeout = 20                     # Optional; 0.1–300 seconds.
inherit_env = []                  # Optional; names, never secret values.
cwd = "."                        # Optional; defaults to config directory.
```

```sh
nexuscli --config ./nexuscli.toml plugins list
nexuscli --config ./nexuscli.toml plugins run count --payload '{"text":"Hello NexusCLI"}'
```

Expected result:

```json
{
  "characters": 14,
  "words": 2,
  "lines": 1
}
```

For an installed package, use an entry point instead of a file:

```toml
# In the plugin package's pyproject.toml:
[project.entry-points."nexuscli.plugins"]
mytool = "my_package:run"
```

Install the reviewed plugin package into the same environment as NexusCLI (for
example, `uv tool install --with /path/to/reviewed-plugin .` from the NexusCLI source directory). In your NexusCLI config:

```toml
[plugins.mytool]
entry_point = "mytool"
```

Choose exactly one of `path` or `entry_point`. Local Python file source is
read and compiled only during an explicit `plugins run` (maximum 4 MiB,
no stale bytecode cache). Installed entry points are resolved by
`importlib.metadata` only during an explicit run. `plugins list`
reads and validates metadata, not plugin code. The worker receives the validated
target instead of re-reading the config. This is not a guarantee against
concurrent edits to trusted files. Ambiguous/missing entry point
registrations produce an error. For multi-file plugins, prefer a proper Python
package and an entry point rather than manipulating `sys.path` from a file.

Plugins run in a separate Python subprocess in isolated-import mode. Ordinary
exceptions, exits without a valid result, excessively large JSON results, and
timeouts produce a readable CLI error. Standard output from `print()` in a
plugin is redirected away from the JSON return protocol. Return values, rather
than printed messages, should be used to communicate results. The subprocess
starts with a limited environment; API keys are not automatically inherited.
`inherit_env` opts specific variables in by **name**. Do not list secrets unless
the reviewed plugin genuinely needs them. Variables that inject code into
interpreters/loaders are rejected.

**A process boundary is not a security sandbox.** A Python plugin runs with your
account permissions: it can read files, write to disk, use the network, spawn
processes, and deliberately bypass its return protocol. The timeout controls the
direct worker process, not all independently spawned processes. JSON argument
and returned bytes are bounded at 1 MiB and 4 MiB respectively. This is not a hard
RAM/disk quota for plugin code (e.g. direct file-descriptor writes). Never enable an
unreviewed plugin or put API keys in the TOML file.

## MCP: local stdio servers

NexusCLI uses the official [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk)
for local stdio servers. Tool names must be explicitly allowlisted in the
config. Discovery returns only that subset; a call to a non-allowlisted tool is
rejected before the subprocess is launched. The server still runs during an
explicit discovery request: **only configure trusted server executables**.

For a local, offline example, save this as `mcp_echo.py` beside the config, in a
Python environment where the `mcp` package is installed:

```python
from mcp.server.fastmcp import FastMCP

server = FastMCP("local-echo")

@server.tool()
def echo(message: str) -> str:
    """Return the supplied content."""
    return message

if __name__ == "__main__":
    server.run(transport="stdio")
```

```toml
[mcp.servers.echo]
command = "/absolute/path/to/venv/bin/python"
args = ["mcp_echo.py"]
tools = ["echo"]
timeout = 20
inherit_env = []
cwd = "."
```

On Windows use the direct Python executable path (in TOML, either use forward
slashes or a literal quoted path such as `'C:\path\to\venv\Scripts\python.exe'`).
Do not use `.bat` or `.cmd` wrappers. The CLI passes arguments directly to the
SDK, without interpreting shell syntax. Bare command names are resolved only
through absolute PATH entries (not the current working directory). A missing executable, unavailable SDK,
invalid configuration, or timeout is reported as an error rather than falling
back to a different server.

```sh
nexuscli --config ./nexuscli.toml mcp list echo
nexuscli --config ./nexuscli.toml mcp call echo echo --arguments '{"message":"NexusCLI"}'
```

The result preserves MCP's `content`, optional `structuredContent`, and `isError`
fields as JSON. Contents are data only. MCP prompts, sampling, roots, elicitation,
remote HTTP transports, and autonomous AI-to-tool invocation are not enabled.
Each operation opens a fresh stdio session, initializes it, performs the requested
list/call, and closes it. A timeout applies to the MCP handshake and request;
SDK shutdown may need additional time to terminate the server. Discovery follows
at most 32 pages and rejects repeated pagination cursors.

The SDK inherits its documented minimal environment; NexusCLI adds only routine
platform variables and variables explicitly named by `inherit_env`. Server stderr
and raw SDK stdio/message-validation diagnostics are suppressed to avoid accidental disclosure of credentials. This cannot prevent
a trusted server from reading local files, using the network, starting children,
or emitting large protocol messages: the returned JSON size is bounded but the
SDK parses protocol messages before NexusCLI can check their size. `tools` is an
allowlist of callable **names**, not a fine-grained permissions or filesystem
sandbox. Review each server and its configuration before enabling it. For tools
with side effects, you remain responsible for reviewing the operation before
issuing the explicit call.

See the [MCP specification](https://modelcontextprotocol.io/specification/) for
protocol-level details.
