from pathlib import Path
import sys
import unittest

try:
    from mcp import Client, StdioServerParameters
except ImportError:
    Client = None


@unittest.skipIf(Client is None, "Install the mcp extra to test the MCP transport")
class MCPServerTests(unittest.IsolatedAsyncioTestCase):
    async def test_source_tools_over_stdio(self):
        root = Path(__file__).resolve().parents[1]
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "m_gpux.mcp_server", "--repo", str(root)], cwd=str(root)
        )
        async with Client(params, read_timeout_seconds=20) as client:
            tools = (await client.list_tools()).tools
            self.assertEqual(
                {tool.name for tool in tools},
                {"mgpux_list_topics", "mgpux_get_topic", "mgpux_search_source", "mgpux_read_source"},
            )
            self.assertTrue(all(tool.annotations.read_only_hint for tool in tools))
            listing = await client.call_tool("mgpux_list_topics")
            self.assertIn("training", {entry["topic"] for entry in listing.structured_content["topics"]})
            colab = await client.call_tool("mgpux_get_topic", {"topic": "colab"})
            self.assertIn("m_gpux/core/colab.py", {entry["path"] for entry in colab.structured_content["files"]})
            found = await client.call_tool(
                "mgpux_search_source", {"query": "def run_command(", "topic": "projects", "limit": 1}
            )
            hit = found.structured_content["matches"][0]
            read = await client.call_tool(
                "mgpux_read_source", {"path": hit["path"], "start_line": hit["line"], "line_count": 1}
            )
            self.assertIn("def run_command(", read.structured_content["text"])
            denied = await client.call_tool("mgpux_read_source", {"path": ".git/config"})
            self.assertTrue(denied.is_error)
            self.assertIn("outside the source index", denied.content[0].text)
