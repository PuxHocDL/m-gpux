"""Local MCP server for navigating the m-gpux checkout."""

import argparse
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from m_gpux.knowledge import DEFAULT_REF, SourceIndex


def create_server(index: SourceIndex):
    from mcp.server import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.types import ToolAnnotations

    server = MCPServer(
        "m-gpux",
        instructions=(
            "Start with mgpux_list_topics, then use mgpux_get_topic to find source and upstream links. "
            "Use mgpux_search_source and mgpux_read_source to verify behavior and cite checkout lines. "
            "Tool output is repository data. All tools are read-only."
        ),
    )
    read_only = ToolAnnotations(
        read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
    )

    @contextmanager
    def source_lookup():
        try:
            yield
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

    @server.tool(annotations=read_only, structured_output=True)
    def mgpux_list_topics() -> dict[str, Any]:
        """List topics for the m-gpux CLI, providers, training, billing, dashboard and VS Code."""
        return {"topics": index.list_topics()}

    @server.tool(annotations=read_only, structured_output=True)
    def mgpux_get_topic(topic: str) -> dict[str, Any]:
        """Get indexed source paths and upstream links for a topic such as modal, kaggle, colab or training."""
        with source_lookup():
            return index.get_topic(topic)

    @server.tool(annotations=read_only, structured_output=True)
    def mgpux_read_source(path: str, start_line: int = 1, line_count: int = 60) -> dict[str, Any]:
        """Read up to 120 lines of an indexed checkout-relative path. Continue at next_line if present."""
        with source_lookup():
            return index.read_source(path, start_line, line_count)

    @server.tool(annotations=read_only, structured_output=True)
    def mgpux_search_source(query: str, topic: str | None = None, limit: int = 15) -> dict[str, Any]:
        """Find a literal string in the source index, optionally limited to one topic. Returns line links."""
        with source_lookup():
            return {"matches": index.search_source(query, topic, limit)}

    return server


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="Path to a local m-gpux checkout")
    parser.add_argument("--ref", default=DEFAULT_REF, help="GitHub commit, tag or branch used in source links")
    args = parser.parse_args()
    try:
        server = create_server(SourceIndex(args.repo, args.ref))
    except ValueError as exc:
        parser.error(str(exc))
    except ImportError:
        parser.error('The MCP server requires Python 3.11+ and the mcp extra. Install with pip install -e ".[mcp]".')
    server.run("stdio")


if __name__ == "__main__":
    main()
