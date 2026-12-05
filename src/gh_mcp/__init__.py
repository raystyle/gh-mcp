"""gh-mcp: read-only MCP server that searches public GitHub repositories and code."""

from importlib import metadata as _metadata

try:
    __version__ = _metadata.version("gh-mcp")
except _metadata.PackageNotFoundError:  # running from a source checkout
    __version__ = "0.0.0+dev"
