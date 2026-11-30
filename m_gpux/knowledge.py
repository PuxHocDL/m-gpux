"""Repository source and upstream references for agent lookups."""

from pathlib import Path
from urllib.parse import quote

import tomlkit

REPOSITORY = "https://github.com/PuxHocDL/m-gpux"
DEFAULT_REF = "feat/workspace-tools"
MAX_FILE_BYTES = 256 * 1024

TOPICS: dict[str, tuple[str, tuple[str, ...], dict[str, str]]] = {
    "overview": (
        "CLI entry point, plugin registration and project layout.",
        (
            "README.md",
            "pyproject.toml",
            "docs/architecture.md",
            "docs/commands.md",
            "docs/agent-tools.md",
            "m_gpux/main.py",
            "m_gpux/core/plugin.py",
            "m_gpux/plugins/__init__.py",
            "m_gpux/core/menu.py",
        ),
        {},
    ),
    "projects": (
        "Project manifests, one-shot tasks, run history and routing.",
        (
            "docs/projects.md",
            "m_gpux/core/project.py",
            "m_gpux/plugins/project/plugin.py",
            "m_gpux/core/router.py",
            "m_gpux/core/runner.py",
            "tests/test_workspace_tools.py",
        ),
        {},
    ),
    "modal": (
        "Modal CLI and SDK integration, profiles, compute, sessions and workspace resources.",
        (
            "m_gpux/core/modal_cli.py",
            "m_gpux/core/runner.py",
            "m_gpux/core/profiles.py",
            "m_gpux/core/workspaces.py",
            "m_gpux/core/gpus.py",
            "m_gpux/core/images.py",
            "m_gpux/core/training_backends.py",
            "m_gpux/plugins/dev/devbox.py",
            "m_gpux/plugins/hub/plugin.py",
            "m_gpux/plugins/serve/plugin.py",
            "m_gpux/plugins/volume/plugin.py",
            "m_gpux/plugins/secrets/plugin.py",
            "m-gpux-vscode/src/modalCli.ts",
            "docs/dev-container.md",
            "docs/workspaces.md",
        ),
        {
            "Modal SDK source": "https://github.com/modal-labs/modal-client",
            "Modal SDK reference": "https://modal.com/docs/sdk/py/latest/",
            "Modal CLI reference": "https://modal.com/docs/cli/latest/",
        },
    ),
    "kaggle": (
        "Kaggle profiles, quota and notebook operations, plus the long training adapter.",
        (
            "m_gpux/core/kaggle.py",
            "m_gpux/plugins/kaggle/plugin.py",
            "m_gpux/core/router.py",
            "m_gpux/plugins/project/plugin.py",
            "m_gpux/core/training_backends.py",
            "docs/other-clouds.md",
            "tests/test_clouds.py",
            "tests/test_training_backends.py",
        ),
        {
            "Kaggle CLI source": "https://github.com/Kaggle/kaggle-cli/tree/main/src/kaggle",
            "Kaggle kernel commands": "https://github.com/Kaggle/kaggle-cli/blob/main/docs/kernels.md",
            "KaggleHub source": "https://github.com/Kaggle/kagglehub",
        },
    ),
    "colab": (
        "Colab accounts, runtime commands, one-shot routing and Windows compatibility.",
        (
            "m_gpux/core/colab.py",
            "m_gpux/plugins/colab/plugin.py",
            "m_gpux/core/router.py",
            "m_gpux/plugins/project/plugin.py",
            "m_gpux/core/colab_shim/termios.py",
            "m_gpux/core/colab_shim/tty.py",
            "docs/other-clouds.md",
            "tests/test_clouds.py",
        ),
        {
            "Google Colab CLI source": "https://github.com/googlecolab/google-colab-cli/tree/main/src/colab_cli",
            "Google Colab CLI reference": "https://github.com/googlecolab/google-colab-cli#command-index",
        },
    ),
    "training": (
        "Long Training configuration, ordered Kaggle/Modal stages, checkpointing and safe stop.",
        (
            "docs/training.md",
            "examples/training/mgpux.toml",
            "examples/training/train.py",
            "m_gpux/plugins/project/training_cli.py",
            "m_gpux/core/training.py",
            "m_gpux/core/training_backends.py",
            "m_gpux/core/training_worker.py",
            "tests/test_training.py",
            "tests/test_training_worker.py",
            "tests/test_training_backends.py",
        ),
        {
            "Hugging Face Trainer": "https://huggingface.co/docs/transformers/main/main_classes/trainer",
            "Hugging Face Hub source": "https://github.com/huggingface/huggingface_hub",
        },
    ),
    "billing": (
        "UTC billing windows, resource filters, GPU pricing and account budgets.",
        (
            "docs/costs.md",
            "m_gpux/core/billing.py",
            "m_gpux/core/pricing.py",
            "m_gpux/core/budget.py",
            "m_gpux/core/profiles.py",
            "m_gpux/plugins/billing/plugin.py",
            "m_gpux/plugins/budget/plugin.py",
            "tests/test_billing.py",
        ),
        {"Modal Billing SDK": "https://modal.com/docs/sdk/py/latest/Workspace#billing"},
    ),
    "dashboard": (
        "Local dashboard API, views and run actions.",
        (
            "docs/dashboard.md",
            "m_gpux/plugins/ui/plugin.py",
            "m_gpux/plugins/ui/server.py",
            "m_gpux/plugins/ui/data.py",
            "m_gpux/plugins/ui/static/app.js",
            "m_gpux/plugins/ui/static/core.js",
            "m_gpux/plugins/ui/static/views.js",
            "m_gpux/plugins/ui/static/app.css",
            "tests/test_ui.py",
        ),
        {},
    ),
    "vscode": (
        "VS Code activation, CLI bootstrap, Jupyter kernels and workspace tools.",
        (
            "docs/vscode.md",
            "m-gpux-vscode/package.json",
            "m-gpux-vscode/src/extension.ts",
            "m-gpux-vscode/src/jupyterKernel.ts",
            "m-gpux-vscode/src/config.ts",
            "m-gpux-vscode/src/workspaceTools.ts",
            "m-gpux-vscode/src/cliBootstrap.ts",
            "m-gpux-vscode/src/homeView.ts",
            "m-gpux-vscode/src/cliActions.ts",
        ),
        {},
    ),
}


class SourceIndex:
    """Read only the curated repository paths, rooted at the supplied checkout."""

    def __init__(self, root: Path, ref: str = DEFAULT_REF):
        self.root = root.resolve()
        self.ref = ref
        try:
            metadata = tomlkit.parse(self._read_file("pyproject.toml"))
        except (OSError, ValueError) as exc:
            raise ValueError("Pass the m-gpux checkout root with --repo.") from exc
        if metadata.get("project", {}).get("name") != "m-gpux":
            raise ValueError("Pass the m-gpux checkout root with --repo.")
        self.paths = tuple(dict.fromkeys(path for _, paths, _ in TOPICS.values() for path in paths))

    def _read_file(self, path: str) -> str:
        indexed = self.root / path
        target = indexed.resolve(strict=True)
        if target != indexed or not target.is_file():
            raise ValueError("The indexed path must be a file inside the m-gpux checkout.")
        with target.open("rb") as file:
            content = file.read(MAX_FILE_BYTES + 1)
        if len(content) > MAX_FILE_BYTES:
            raise ValueError("The indexed file exceeds the source reading limit.")
        return content.decode("utf-8-sig")

    def _url(self, path: str) -> str:
        return f"{REPOSITORY}/blob/{quote(self.ref, safe='/')}/{quote(path, safe='/')}"

    def list_topics(self) -> list[dict[str, str]]:
        return [{"topic": key, "summary": summary} for key, (summary, _, _) in TOPICS.items()]

    def get_topic(self, topic: str) -> dict:
        if topic not in TOPICS:
            raise ValueError("Unknown topic. Use mgpux_list_topics to find a topic.")
        summary, paths, upstream = TOPICS[topic]
        return {
            "topic": topic,
            "summary": summary,
            "files": [{"path": path, "url": self._url(path)} for path in paths],
            "upstream": [{"title": title, "url": url} for title, url in upstream.items()],
        }

    def read_source(self, path: str, start_line: int = 1, line_count: int = 60) -> dict:
        if path not in self.paths:
            raise ValueError("Path is outside the source index. Use mgpux_get_topic to find indexed paths.")
        if start_line < 1 or not 1 <= line_count <= 120:
            raise ValueError("Use a positive start_line and a line_count from 1 to 120.")
        try:
            lines = self._read_file(path).splitlines()
        except OSError as exc:
            raise ValueError("The indexed file is unavailable in this checkout.") from exc
        if start_line > max(1, len(lines)):
            raise ValueError("start_line is past the end of the file.")
        chunk = lines[start_line - 1 : start_line - 1 + line_count]
        end = start_line - 1 + len(chunk)
        anchor = f"#L{start_line}" if len(chunk) == 1 else f"#L{start_line}-L{end}" if chunk else ""
        return {
            "path": path,
            "start_line": start_line,
            "end_line": end,
            "total_lines": len(lines),
            "text": "\n".join(chunk),
            "url": self._url(path) + anchor,
            "next_line": end + 1 if end < len(lines) else None,
        }

    def search_source(self, query: str, topic: str | None = None, limit: int = 15) -> list[dict]:
        query = query.strip().casefold()
        if not 1 <= len(query) <= 120 or not 1 <= limit <= 30:
            raise ValueError("Use a query of 1 to 120 characters and a limit from 1 to 30.")
        paths = self.paths if topic is None else [item["path"] for item in self.get_topic(topic)["files"]]
        hits = []
        for path in paths:
            try:
                lines = self._read_file(path).splitlines()
            except (OSError, ValueError):
                continue
            for number, line in enumerate(lines, 1):
                offset = line.casefold().find(query)
                if offset >= 0:
                    start = max(0, offset - 80)
                    hits.append(
                        {
                            "path": path,
                            "line": number,
                            "text": line[start : start + 300].strip(),
                            "url": f"{self._url(path)}#L{number}",
                        }
                    )
                    if len(hits) == limit:
                        return hits
        return hits
