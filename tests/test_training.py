import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from m_gpux.core import training


class TrainingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "train.py").write_text("def build(): pass", encoding="utf-8")
        runs = patch.object(training, "RUNS_DIR", self.root / "runs")
        runs.start()
        self.addCleanup(runs.stop)
        self.spec = {
            "entrypoint": "train.py:build",
            "hub_repo": "me/private-training",
            "max_steps": 100,
            "segment_minutes": 15,
            "max_cost_usd": 10,
            "route": [
                {"backend": "kaggle", "account": "me", "gpu": "T4", "kernel": "me/training"},
                {"backend": "modal", "account": "lab", "gpu": "L4"},
            ],
        }

    def test_route_preserves_order_and_requires_budget_for_modal(self):
        spec = training.resolve("train", self.spec, self.root)
        self.assertEqual([row["backend"] for row in spec["route"]], ["kaggle", "modal"])
        with self.assertRaisesRegex(training.TrainingError, "max_cost_usd"):
            training.resolve("train", {**self.spec, "max_cost_usd": None}, self.root)

    def test_committed_checkpoint_is_reused_across_backends(self):
        record = training.new_record(training.resolve("train", self.spec, self.root))
        hub = Mock()

        def read(_run_id, attempt):
            if len(record["attempts"]) == 1:
                return {
                    "state": "checkpointed",
                    "checkpoint": f"runs/{record['id']}/checkpoints/{attempt}/checkpoint-30",
                    "step": 30,
                }
            return {"state": "completed", "step": 100}

        hub.read.side_effect = read
        with (
            patch.object(training, "_launch", side_effect=["kaggle-handle", "sandbox-handle"]) as launch,
            patch.object(training, "_poll", return_value=True),
        ):
            training.drive(record, hub)
        self.assertEqual(record["status"], "completed")
        self.assertEqual(record["step"], 100)
        self.assertEqual(launch.call_args_list[1].args[3], record["attempts"][0]["checkpoint"])

    def test_provider_poll_error_does_not_launch_another_worker(self):
        record = training.new_record(training.resolve("train", self.spec, self.root))
        with (
            patch.object(training, "_launch", return_value="kaggle-handle") as launch,
            patch.object(training, "_poll", side_effect=RuntimeError("offline")),
        ):
            training.drive(record, Mock())
        self.assertEqual(record["status"], "interrupted")
        self.assertEqual(record["attempts"][0]["handle"], "kaggle-handle")
        launch.assert_called_once()

    def test_safe_stop_targets_only_the_active_attempt(self):
        record = training.new_record(training.resolve("train", self.spec, self.root))
        record["status"] = "running"
        record["attempts"] = [{"id": "attempt"}]
        training.save(record)
        with patch.object(training, "TrainingHub") as hub:
            self.assertEqual(training.request_stop(record["id"])["status"], "stopping")
            hub.return_value.stop.assert_called_once_with(record["id"], "attempt")

    def test_safe_stop_prevents_the_next_allocation_even_if_worker_crashes(self):
        record = training.new_record(training.resolve("train", self.spec, self.root))
        attempt = {
            **record["route"][0],
            "id": "attempt",
            "status": "running",
            "handle": "kaggle-handle",
            "worker_seen": True,
        }
        record["attempts"].append(attempt)
        training.save(record)
        hub = Mock()
        hub.read.return_value = None
        with (
            patch.object(training, "TrainingHub", return_value=hub),
            patch.object(training, "_poll", return_value=True),
            patch.object(training, "_launch") as launch,
        ):
            training.request_stop(record["id"])
            training.drive(record, hub)
        self.assertEqual((record["status"], record["reason"]), ("paused", "user_stop"))
        launch.assert_not_called()

    def test_budget_pauses_before_creating_modal_sandbox(self):
        spec = {**self.spec, "max_cost_usd": 0, "route": self.spec["route"][1:]}
        record = training.new_record(training.resolve("train", spec, self.root))
        with patch.object(training, "_launch") as launch:
            training.drive(record, Mock())
        self.assertEqual((record["status"], record["reason"]), ("paused", "budget_limit"))
        self.assertEqual(record["attempts"], [])
        launch.assert_not_called()

    def test_hub_read_only_token_cannot_start_a_backend(self):
        record = training.new_record(training.resolve("train", self.spec, self.root))
        hub = Mock()
        hub.prepare.side_effect = training.TrainingError("Write access is required.")
        with patch.object(training, "_launch") as launch:
            training.drive(record, hub)
        self.assertEqual((record["status"], record["reason"]), ("paused", "artifact_store_unavailable"))
        launch.assert_not_called()

    def test_two_runs_cannot_reuse_active_dedicated_kaggle_kernel(self):
        spec = training.resolve("train", {**self.spec, "route": self.spec["route"][:1]}, self.root)
        other = training.new_record(spec)
        other["attempts"].append({**spec["route"][0], "id": "existing", "status": "launching"})
        training.save(other)
        record = training.new_record(spec)
        with patch.object(training, "_launch") as launch:
            training.drive(record, Mock())
        self.assertEqual(record["attempts"][0]["reason"], "launch_rejected")
        launch.assert_not_called()
