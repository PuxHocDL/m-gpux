from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import modal

from m_gpux.core import kaggle, training_backends as backends


class ModalTrainingBackendTests(unittest.TestCase):
    def test_launch_uses_bounded_sandbox_and_named_secret(self):
        image = Mock()
        image.pip_install.return_value = image
        image.add_local_file.return_value = image
        with (
            patch.object(backends, "_modal_client", return_value="client"),
            patch.object(modal.Sandbox, "from_name", side_effect=modal.exception.NotFoundError("absent")),
            patch.object(modal.App, "lookup", return_value="app"),
            patch.object(modal.Image, "debian_slim", return_value=image),
            patch.object(modal.Secret, "from_name", return_value="secret") as secret,
            patch.object(modal.Sandbox, "create", return_value=SimpleNamespace(object_id="sb-abc")) as create,
        ):
            handle = backends.launch(
                "modal", "lab", "L4", Path("segment.py"), duration_seconds=600, secret_name="trainer", attempt="test-1"
            )
        self.assertEqual(handle, "sb-abc")
        self.assertEqual(create.call_args.kwargs["timeout"], 600)
        self.assertEqual(create.call_args.kwargs["gpu"], "L4")
        self.assertEqual(create.call_args.kwargs["cpu"], 1.0)
        self.assertEqual(create.call_args.kwargs["memory"], 2048)
        self.assertEqual(create.call_args.kwargs["secrets"], ["secret"])
        secret.assert_called_once_with("trainer", required_keys=["HF_TOKEN"], client="client")

    def test_recover_uses_sandbox_from_running_backend(self):
        with (
            patch.object(backends, "_modal_client", return_value="client"),
            patch.object(modal.Sandbox, "from_name", return_value=SimpleNamespace(object_id="sb-abc")) as lookup,
        ):
            self.assertEqual(backends.recover("modal", "lab", "test-1"), "sb-abc")
        self.assertFalse(lookup.call_args.kwargs.get("include_terminated", False))

    def test_poll_propagates_uncertain_status(self):
        sandbox = Mock()
        sandbox.poll.side_effect = [None, 0, TimeoutError("connection interrupted")]
        with patch.object(backends, "_modal_client"), patch.object(modal.Sandbox, "from_id", return_value=sandbox):
            self.assertFalse(backends.poll("modal", "lab", "sb-abc"))
            self.assertTrue(backends.poll("modal", "lab", "sb-abc"))
            with self.assertRaises(TimeoutError):
                backends.poll("modal", "lab", "sb-abc")


class KaggleTrainingBackendTests(unittest.TestCase):
    def test_launch_updates_only_prepared_kernel_preserving_its_type_and_privacy(self):
        def run(_account, args, **_kwargs):
            folder = Path(args[args.index("-p") + 1])
            if args[:2] == ["kernels", "pull"]:
                (folder / "kernel-metadata.json").write_text(
                    json.dumps(
                        {
                            "id": "me/runner",
                            "id_no": 42,
                            "language": "python",
                            "kernel_type": "notebook",
                            "code_file": "runner.ipynb",
                            "is_private": True,
                            "enable_internet": True,
                        }
                    ),
                    encoding="utf-8",
                )
                (folder / "runner.ipynb").write_text('{"cells": []}', encoding="utf-8")
            else:
                self.assertEqual(args[:2], ["kernels", "push"])
                self.assertEqual(args[args.index("--timeout") + 1], "600")
                metadata = json.loads((folder / "kernel-metadata.json").read_text(encoding="utf-8"))
                self.assertEqual(
                    (metadata["id"], metadata["id_no"], metadata["machine_shape"]), ("me/runner", 42, "NvidiaTeslaT4")
                )
                notebook = json.loads((folder / metadata["code_file"]).read_text(encoding="utf-8"))
                self.assertIn('os.environ["CUDA_VISIBLE_DEVICES"] = "0"', notebook["cells"][0]["source"])
                self.assertIn("from __future__ import annotations", notebook["cells"][1]["source"])
            return subprocess.CompletedProcess(args, 0, "Kernel version 9 successfully pushed.", "")

        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "worker.py"
            script.write_text("from __future__ import annotations\nprint(42)", encoding="utf-8")
            with (
                patch.object(kaggle, "get_account", return_value=kaggle.KaggleAccount(name="me", token="token")),
                patch.object(kaggle, "kernel_status", return_value="NEW_SCRIPT"),
                patch.object(kaggle, "run", side_effect=run),
            ):
                result = backends.launch(
                    "kaggle",
                    "me",
                    "T4",
                    script,
                    duration_seconds=600,
                    secret_name="HF_TOKEN",
                    attempt="test-1",
                    kaggle_kernel="me/runner",
                )
        self.assertEqual(result, "me/runner/9#test-1")

    def test_missing_prepared_kernel_fails_before_any_provider_call(self):
        with patch.object(kaggle, "get_account") as account:
            with self.assertRaisesRegex(backends.TrainingBackendError, "prepared private Kaggle kernel"):
                backends.launch(
                    "kaggle",
                    "me",
                    "T4",
                    Path("missing.py"),
                    duration_seconds=600,
                    secret_name="HF_TOKEN",
                    attempt="test-1",
                )
        account.assert_not_called()

    def test_unrecognized_kaggle_status_does_not_confirm_exit(self):
        profile = kaggle.KaggleAccount(name="me", token="fake")
        with (
            patch.object(kaggle, "get_account", return_value=profile),
            patch.object(kaggle, "kernel_status", return_value="UNKNOWN"),
        ):
            with self.assertRaisesRegex(backends.TrainingBackendError, "confirm"):
                backends.poll("kaggle", "me", "me/runner/9#test-1")

    def test_kaggle_terminal_status_requires_the_expected_attempt_marker(self):
        profile = kaggle.KaggleAccount(name="me", token="fake")
        with (
            patch.object(kaggle, "get_account", return_value=profile),
            patch.object(kaggle, "kernel_status", return_value="COMPLETE"),
            patch.object(backends, "_kaggle_attempt", side_effect=["other-attempt", "test-1"]),
        ):
            with self.assertRaisesRegex(backends.TrainingBackendError, "confirm"):
                backends.poll("kaggle", "me", "me/runner/9#test-1")
            self.assertTrue(backends.poll("kaggle", "me", "me/runner/9#test-1"))
