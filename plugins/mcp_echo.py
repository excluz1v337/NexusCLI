"""A trusted, local MCP server for smoke-testing NexusCLI without network."""

from mcp.server.fastmcp import FastMCP

server = FastMCP("nexuscli-local-echo")


@server.tool()
def echo(message: str) -> str:
    """Return the supplied message without network or file operations."""
    return message


if __name__ == "__main__":
    server.run(transport="stdio")
