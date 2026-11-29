from __future__ import annotations

import io
import json
import os
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from m_gpux.core import modal_cli
from m_gpux.core.profiles import activate_profile, select_profile
from m_gpux.core.state import _write_json
from m_gpux.plugins.dev import devbox


class StateWriteTests(unittest.TestCase):
    def test_json_write_is_complete_and_leaves_no_temp_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "state.json"
            _write_json(target, {"b": 2, "a": [1, 2, 3]})

            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"a": [1, 2, 3], "b": 2})
            self.assertEqual(list(Path(tmp).glob("*.tmp")), [])


class ProfileActivationTests(unittest.TestCase):
    @mock.patch("m_gpux.core.profiles.load_profiles", return_value=[("Tool1", False)])
    def test_modal_profile_env_resolves_configured_case(self, _profiles: mock.Mock) -> None:
        with mock.patch.dict(os.environ, {"MODAL_PROFILE": "tool1"}):
            self.assertEqual(select_profile(), "Tool1")
            self.assertEqual(os.environ["MODAL_PROFILE"], "Tool1")

    @mock.patch("m_gpux.core.profiles.subprocess.run")
    def test_failed_activation_is_reported_to_caller(self, run: mock.Mock) -> None:
        run.return_value = SimpleNamespace(returncode=1, stderr="bad profile", stdout="")
        self.assertFalse(activate_profile("missing"))
        self.assertEqual(run.call_args.kwargs["encoding"], "utf-8")
        self.assertEqual(run.call_args.kwargs["errors"], "replace")

    @mock.patch("m_gpux.core.profiles.subprocess.run", side_effect=FileNotFoundError("modal"))
    def test_missing_modal_executable_is_reported_to_caller(self, _run: mock.Mock) -> None:
        self.assertFalse(activate_profile("account"))


class ModalExecutableTests(unittest.TestCase):
    def setUp(self) -> None:
        modal_cli.modal_executable.cache_clear()
        self.addCleanup(modal_cli.modal_executable.cache_clear)

    def test_prefers_modal_script_next_to_interpreter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / ("modal.exe" if os.name == "nt" else "modal")
            script.write_text("", encoding="utf-8")
            script.chmod(0o755)
            with (
                mock.patch.dict(os.environ, {"MGPUX_MODAL_CLI": ""}),
                mock.patch.object(modal_cli, "_script_dirs", return_value=[Path(tmp)]),
            ):
                self.assertEqual(modal_cli.modal_cmd("app", "list"), [str(script), "app", "list"])

    def test_falls_back_to_this_interpreter_when_script_is_missing(self) -> None:
        with (
            mock.patch.dict(os.environ, {"MGPUX_MODAL_CLI": ""}),
            mock.patch.object(modal_cli, "_script_dirs", return_value=[]),
        ):
            cmd = modal_cli.modal_cmd("profile", "current")
        self.assertEqual(cmd[:2], [modal_cli.sys.executable, "-c"])
        self.assertEqual(cmd[3:], ["profile", "current"])


class DevboxSyncTests(unittest.TestCase):
    def test_pack_dir_excludes_ignored_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "keep.txt").write_text("keep", encoding="utf-8")
            (root / ".git").mkdir()
            (root / ".git" / "secret").write_text("skip", encoding="utf-8")

            data, count = devbox.pack_dir(tmp, [".git"])
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
                names = {member.name for member in archive.getmembers()}

            self.assertEqual(count, 1)
            self.assertEqual(names, {"keep.txt"})

    def test_pull_never_extracts_outside_destination(self) -> None:
        payload = io.BytesIO()
        with tarfile.open(fileobj=payload, mode="w:gz") as archive:
            good = b"ok"
            good_info = tarfile.TarInfo("good.txt")
            good_info.size = len(good)
            archive.addfile(good_info, io.BytesIO(good))

            escaped = b"no"
            escaped_info = tarfile.TarInfo("../escaped.txt")
            escaped_info.size = len(escaped)
            archive.addfile(escaped_info, io.BytesIO(escaped))

            link = tarfile.TarInfo("link")
            link.type = tarfile.SYMTYPE
            link.linkname = "../escaped.txt"
            archive.addfile(link)

        class Process:
            returncode = 0
            stderr = io.StringIO("")

            def wait(self):
                return 0

        class Filesystem:
            @staticmethod
            def read_bytes(_path: str) -> bytes:
                return payload.getvalue()

        class Sandbox:
            filesystem = Filesystem()

            @staticmethod
            def exec(*_args):
                return Process()

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "workspace"
            dest.mkdir()
            count = devbox.pull(Sandbox(), str(dest), [])

            self.assertEqual(count, 1)
            self.assertEqual((dest / "good.txt").read_text(encoding="utf-8"), "ok")
            self.assertFalse((Path(tmp) / "escaped.txt").exists())
            self.assertFalse((dest / "link").exists())


class InteractiveMenuTests(unittest.TestCase):
    @staticmethod
    def _cli_commands() -> dict[tuple[str, ...], object]:
        import typer.main

        from m_gpux.main import app

        found: dict[tuple[str, ...], object] = {}

        def walk(cmd, path: tuple[str, ...]) -> None:
            if hasattr(cmd, "commands"):
                for name, sub in cmd.commands.items():
                    walk(sub, (*path, name))
            else:
                found[path] = cmd

        walk(typer.main.get_command(app), ())
        return found

    @staticmethod
    def _menu_paths() -> list[tuple[str, ...]]:
        from m_gpux.core.menu import MENU

        paths = []
        for _, _, items in MENU:
            for _, _, steps in items:
                paths.append(tuple(step for step in steps if isinstance(step, str)))
        return paths

    def test_every_cli_command_is_reachable_from_the_menu(self) -> None:
        commands = self._cli_commands()
        menu = self._menu_paths()
        missing = [path for path in commands if path != ("menu",) and path not in menu]
        self.assertEqual(missing, [])

    def test_every_menu_entry_runs_a_real_command(self) -> None:
        commands = self._cli_commands()
        unknown = [path for path in self._menu_paths() if path not in commands]
        self.assertEqual(unknown, [])

    def test_menu_returns_after_a_nested_command_error(self) -> None:
        from typer.testing import CliRunner

        from m_gpux.core import menu
        from m_gpux.main import app

        with (
            mock.patch.object(menu, "MENU", [("Test", "", [("Info", "", ["info", "--bad-option"])])]),
            mock.patch.object(menu, "arrow_select", side_effect=[0, 1]) as choose,
            mock.patch.object(menu, "_active_profile", return_value="none"),
            mock.patch.object(menu.Prompt, "ask", return_value=""),
        ):
            result = CliRunner().invoke(app, ["menu"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("--bad-option", result.output)
        self.assertIn("No such option", result.output)
        self.assertEqual(choose.call_count, 2)

    def test_removed_workflows_are_unavailable(self) -> None:
        from typer.testing import CliRunner

        from m_gpux.main import app

        for path in [("sweep",), ("host",), ("compose",), ("load", "probe"), ("dev", "web")]:
            with self.subTest(command=path):
                result = CliRunner().invoke(app, [*path, "--help"])
                self.assertEqual(result.exit_code, 2, result.output)

    def test_hub_offers_only_jupyter_and_inference(self) -> None:
        from m_gpux.plugins.hub import plugin

        def choose(options, *, title, **_kwargs):
            if title == "Select Action":
                self.assertEqual([label for label, _ in options], ["Jupyter Notebook", "vLLM Inference"])
                raise InterruptedError
            return 1

        with (
            mock.patch.object(plugin, "_select_profile", return_value="test"),
            mock.patch.object(plugin, "_activate_profile", return_value=True),
            mock.patch.object(plugin, "arrow_select", side_effect=choose),
            self.assertRaises(InterruptedError),
        ):
            plugin.hub_main()

    def test_legacy_web_preset_cannot_launch(self) -> None:
        from typer.testing import CliRunner

        from m_gpux.main import app
        from m_gpux.plugins.preset import plugin

        with (
            mock.patch.object(plugin, "get_preset", return_value={"action": "bash"}),
            mock.patch.object(plugin, "execute_modal_temp_script") as launch,
        ):
            result = CliRunner().invoke(app, ["preset", "run", "old-web-shell"])
        self.assertEqual(result.exit_code, 1, result.output)
        launch.assert_not_called()

    def test_jupyter_preset_deploys_a_complete_script(self) -> None:
        from typer.testing import CliRunner

        from m_gpux.main import app
        from m_gpux.plugins.preset import plugin

        with (
            mock.patch.object(plugin, "get_preset", return_value={"action": "jupyter"}),
            mock.patch.object(plugin, "execute_modal_temp_script") as launch,
        ):
            result = CliRunner().invoke(app, ["preset", "run", "notebook"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertTrue(launch.call_args.kwargs["deploy"])
        script = launch.call_args.args[0]
        self.assertNotIn("{min_containers}", script)
        self.assertNotIn("{scaledown_window}", script)


if __name__ == "__main__":
    unittest.main()
