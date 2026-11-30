from pathlib import Path
import tempfile
import unittest

from m_gpux.knowledge import SourceIndex


ROOT = Path(__file__).resolve().parents[1]


class KnowledgeTests(unittest.TestCase):
    def test_provider_topics_link_local_and_upstream_code(self):
        index = SourceIndex(ROOT, "feat/workspace-tools")
        for provider, adapter in (
            ("modal", "modal_cli.py"),
            ("kaggle", "kaggle.py"),
            ("colab", "colab.py"),
        ):
            with self.subTest(provider=provider):
                topic = index.get_topic(provider)
                paths = {item["path"] for item in topic["files"]}
                self.assertIn(f"m_gpux/core/{adapter}", paths)
                self.assertTrue(topic["upstream"])
                self.assertTrue(all((ROOT / item).is_file() for item in paths))

    def test_read_and_search_cite_checkout_lines(self):
        index = SourceIndex(ROOT, "feat/workspace-tools")
        result = index.search_source("def run_command(", topic="projects", limit=1)
        hit = result[0]
        excerpt = index.read_source(hit["path"], start_line=hit["line"], line_count=1)
        self.assertIn("def run_command(", excerpt["text"])
        self.assertTrue(excerpt["url"].endswith(f"#L{hit['line']}"))

    def test_excludes_private_files_and_traversal(self):
        index = SourceIndex(ROOT)
        for path in ("../README.md", ".env", ".git/config", "m_gpux/core/../../README.md"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                index.read_source(path)

    def test_symlink_outside_checkout_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            repo = parent / "repo"
            repo.mkdir()
            (repo / "pyproject.toml").write_text('[project]\nname = "m-gpux"\n', encoding="utf-8")
            outside = parent / "other.md"
            outside.write_text("outside", encoding="utf-8")
            try:
                (repo / "README.md").symlink_to(outside)
            except OSError:
                self.skipTest("Symlinks unavailable")
            with self.assertRaises(ValueError):
                SourceIndex(repo).read_source("README.md")

    def test_catalog_points_to_existing_files(self):
        index = SourceIndex(ROOT)
        for entry in index.list_topics():
            for item in index.get_topic(entry["topic"])["files"]:
                with self.subTest(path=item["path"]):
                    self.assertTrue((ROOT / item["path"]).is_file())
