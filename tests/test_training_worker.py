"""Worker contract tests with an in-memory Hub and a fake Trainer."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from m_gpux.core import training_worker


class MissingFile(Exception):
    pass


class Hub:
    def __init__(self, directory: Path):
        self.directory = directory
        self.files: dict[str, bytes] = {}
        self.states: list[dict] = []
        self.uploads: list[str] = []
        self.private = True
        self.fail_weights = False

    def repo_info(self, **_kwargs):
        return SimpleNamespace(private=self.private)

    def upload_file(self, *, path_or_fileobj, path_in_repo, **_kwargs):
        self.files[path_in_repo] = path_or_fileobj
        self.states.append(json.loads(path_or_fileobj))

    def upload_folder(self, *, folder_path, path_in_repo, ignore_patterns, **_kwargs):
        if self.fail_weights and path_in_repo.endswith("/weights"):
            raise RuntimeError("the backend returned a secret test-token")
        self.uploads.append(path_in_repo)
        for path in Path(folder_path).iterdir():
            if path.name not in ignore_patterns:
                self.files[f"{path_in_repo}/{path.name}"] = path.read_bytes()

    def hf_hub_download(self, *, filename, **_kwargs):
        if filename not in self.files:
            raise MissingFile
        path = self.directory / "control.json"
        path.write_bytes(self.files[filename])
        return str(path)

    def snapshot_download(self, *, allow_patterns, local_dir, **_kwargs):
        prefix = allow_patterns.removesuffix("/**")
        for label, content in self.files.items():
            if label.startswith(f"{prefix}/"):
                path = Path(local_dir) / label
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)


class Trainer:
    def __init__(self):
        self.args = SimpleNamespace(
            output_dir="unused",
            push_to_hub=False,
            save_only_model=False,
            world_size=1,
            device=SimpleNamespace(type="cuda"),
            n_gpu=1,
            max_steps=3,
        )
        self.state = SimpleNamespace(global_step=0, max_steps=3)
        self.callback = None
        self.resume_step = None

    def add_callback(self, callback):
        self.callback = callback

    def train(self, resume_from_checkpoint):
        start = 0
        if resume_from_checkpoint:
            start = json.loads((Path(resume_from_checkpoint) / "trainer_state.json").read_text())["global_step"]
        self.resume_step = start
        self.state.global_step = start
        self.state.max_steps = self.args.max_steps
        control = SimpleNamespace(should_save=False, should_training_stop=False)
        self.callback.on_train_begin(self.args, self.state, control)
        for step in range(start + 1, self.args.max_steps + 1):
            self.state.global_step = step
            control.should_save = False
            self.callback.on_log(self.args, self.state, control, logs={"loss": 1 / step, "secret": "test-token"})
            self.callback.on_step_end(self.args, self.state, control)
            if control.should_save:
                target = Path(self.args.output_dir) / f"checkpoint-{step}"
                target.mkdir(parents=True)
                for filename in ("optimizer.pt", "scheduler.pt", "rng_state.pth", "model.safetensors"):
                    (target / filename).write_bytes(b"test")
                (target / "training_args.bin").write_text("test-token")
                (target / "trainer_state.json").write_text(
                    json.dumps({"global_step": step, "log_history": [{"loss": 1 / step, "secret": "test-token"}]})
                )
                self.callback.on_save(self.args, self.state, control)
            if control.should_training_stop:
                return

    def save_model(self, output_dir):
        target = Path(output_dir)
        target.mkdir(parents=True)
        (target / "model.safetensors").write_bytes(b"weights")


class TrainingWorkerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.hub = Hub(Path(tmp.name))
        self.trainer = Trainer()
        self.settings = {
            "run_id": "run-1",
            "attempt": "try-1",
            "repo": "owner/checkpoints",
            "factory": "create_trainer",
            "resume": None,
            "duration_seconds": 100,
            "idle_seconds": 0,
            "save_seconds": 60,
            "max_steps": 3,
            "backend": "modal",
        }
        patches = [
            patch.dict("os.environ", {"HF_TOKEN": "test-token"}),
            patch.dict(
                "sys.modules",
                {
                    "huggingface_hub": SimpleNamespace(HfApi=lambda **_kwargs: self.hub),
                    "huggingface_hub.errors": SimpleNamespace(EntryNotFoundError=MissingFile),
                    "transformers": SimpleNamespace(Trainer=Trainer, TrainerCallback=object, __version__="4.57.6"),
                    "user_task": SimpleNamespace(create_trainer=lambda: self.trainer),
                },
            ),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def run_worker(self, **settings):
        training_worker.run_worker({**self.settings, **settings}, "from user_task import create_trainer")

    def run_to_deadline(self):
        train = self.trainer.train
        with patch.object(training_worker.time, "monotonic", return_value=0.0) as clock:

            def advance(resume_from_checkpoint):
                clock.return_value = 2.0
                return train(resume_from_checkpoint=resume_from_checkpoint)

            with patch.object(self.trainer, "train", side_effect=advance):
                self.run_worker(duration_seconds=1)

    def test_a_matching_stop_commits_a_full_checkpoint_before_pausing(self):
        stop = "runs/run-1/stops/try-1.json"
        original = self.hub.hf_hub_download

        def download(**kwargs):
            if self.trainer.state.global_step:
                self.hub.files[stop] = b'{"attempt":"try-1"}'
            return original(**kwargs)

        with patch.object(self.hub, "hf_hub_download", side_effect=download):
            self.run_worker()

        final = self.hub.states[-1]
        self.assertEqual((final["state"], final["step"], final["reason"]), ("paused", 1, "user_stop"))
        self.assertIn(final["checkpoint"] + "/optimizer.pt", self.hub.files)
        self.assertIn(final["checkpoint"] + "/metrics.jsonl", self.hub.files)
        self.assertNotIn(final["checkpoint"] + "/training_args.bin", self.hub.files)
        self.assertNotIn("test-token", self.hub.files[final["checkpoint"] + "/metrics.jsonl"].decode())
        self.assertNotIn("test-token", self.hub.files[final["checkpoint"] + "/trainer_state.json"].decode())

    def test_stale_stop_is_ignored_and_completed_weights_are_saved(self):
        self.hub.files["runs/run-1/stops/old-try.json"] = b'{"attempt":"old-try"}'
        self.run_worker()
        final = self.hub.states[-1]
        self.assertEqual((final["state"], final["step"]), ("completed", 3))
        self.assertIn(final["weights"] + "/model.safetensors", self.hub.files)

    def test_resume_keeps_global_step_and_failure_keeps_verified_checkpoint(self):
        self.run_to_deadline()
        checkpoint = self.hub.states[-1]["checkpoint"]
        self.hub.fail_weights = True
        self.trainer = Trainer()
        with self.assertRaises(SystemExit):
            self.run_worker(attempt="try-2", resume=checkpoint, max_steps=3)
        final = self.hub.states[-1]
        self.assertEqual(self.trainer.resume_step, 1)
        self.assertEqual((final["state"], final["step"]), ("failed", 3))
        self.assertIn(final["checkpoint"] + "/rng_state.pth", self.hub.files)
        self.assertNotIn("test-token", str(final))

    def test_a_public_repository_never_receives_worker_data(self):
        self.hub.private = False
        with self.assertRaises(SystemExit):
            self.run_worker()
        self.assertEqual(self.hub.files, {})
        self.assertIsNone(self.trainer.callback)

    def test_resume_at_target_recovers_failed_weights_upload_without_training_again(self):
        self.hub.fail_weights = True
        with self.assertRaises(SystemExit):
            self.run_worker()
        checkpoint = self.hub.states[-1]["checkpoint"]
        self.hub.fail_weights = False
        self.trainer = Trainer()
        self.run_worker(attempt="try-2", resume=checkpoint, checkpoint_step=3)
        final = self.hub.states[-1]
        self.assertEqual(final["weights"], "runs/run-1/attempts/try-2/weights")
        self.assertEqual(self.hub.files[final["weights"] + "/model.safetensors"], b"test")
        self.assertNotIn(final["weights"] + "/optimizer.pt", self.hub.files)
        self.assertIsNone(self.trainer.resume_step)

    def test_time_budget_ends_the_chapter_at_a_verified_step(self):
        self.run_to_deadline()
        final = self.hub.states[-1]
        self.assertEqual((final["state"], final["step"], final["reason"]), ("checkpointed", 1, "segment_deadline"))
        self.assertIn(final["checkpoint"] + "/scheduler.pt", self.hub.files)

    def test_measured_idle_asks_for_checkpoint_then_pauses(self):
        with patch.object(training_worker.GPUIdle, "expired", return_value=True):
            self.run_worker()
        final = self.hub.states[-1]
        self.assertEqual((final["state"], final["step"], final["reason"]), ("paused", 1, "gpu_idle"))
        self.assertIn(final["checkpoint"] + "/optimizer.pt", self.hub.files)

    def test_idle_requires_consecutive_recent_gpu_samples(self):
        monitor = training_worker.GPUIdle(10)
        self.assertFalse(monitor.expired(20))
        monitor.sample = (10, 20)
        self.assertTrue(monitor.expired(20))
        self.assertFalse(monitor.expired(30))
