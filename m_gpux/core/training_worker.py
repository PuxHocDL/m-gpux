"""Portable, single-GPU Transformers worker copied into provider jobs."""

import json
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import ModuleType


class WorkerError(RuntimeError):
    """An error whose text is safe to put in the shared run journal."""


class GPUIdle:
    def __init__(self, seconds: int):
        self.seconds = seconds
        self.period = min(5, max(1, seconds / 4))
        self.sample: tuple[float | None, float] = (None, 0.0)
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._sample, daemon=True)

    def start(self):
        if self.seconds:
            self.thread.start()

    def close(self):
        self.stopped.set()
        if self.thread.is_alive():
            self.thread.join(timeout=4)

    def expired(self, now: float) -> bool:
        since, sampled_at = self.sample
        return since is not None and now - since >= self.seconds and now - sampled_at <= self.period + 3

    def _sample(self):
        while not self.stopped.is_set():
            try:
                result = subprocess.run(
                    [
                        "nvidia-smi",
                        "-i",
                        os.environ.get("CUDA_VISIBLE_DEVICES", "0").split(",")[0],
                        "--query-gpu=utilization.gpu",
                        "--format=csv,noheader,nounits",
                    ],
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=3,
                )
                utilization = [int(line.strip()) for line in result.stdout.splitlines()]
                idle = bool(utilization) and all(value == 0 for value in utilization)
            except (OSError, subprocess.SubprocessError, ValueError):
                idle = False
            now = time.monotonic()
            previous, _ = self.sample
            self.sample = ((now if previous is None else previous) if idle else None, now)
            self.stopped.wait(self.period)


def _checkpoint_step(folder: Path) -> int:
    for name in ("optimizer.pt", "scheduler.pt", "rng_state.pth", "trainer_state.json"):
        if not (folder / name).is_file():
            raise WorkerError(f"Checkpoint is missing {name}. Use a standard single-GPU Trainer with full saves.")
    weights = (
        "model.safetensors",
        "pytorch_model.bin",
        "adapter_model.safetensors",
        "adapter_model.bin",
    )
    if not any((folder / name).is_file() for name in weights):
        indexes = [folder / f"{name}.index.json" for name in weights]
        index = next((path for path in indexes if path.is_file()), None)
        if index is None:
            raise WorkerError("Checkpoint is missing model weights.")
        shards = set(json.loads(index.read_text(encoding="utf-8"))["weight_map"].values())
        if not shards or any(Path(shard).name != shard or not (folder / shard).is_file() for shard in shards):
            raise WorkerError("Checkpoint is missing model weight shards.")
    step = json.loads((folder / "trainer_state.json").read_text(encoding="utf-8"))["global_step"]
    if type(step) is not int or step < 0 or folder.name != f"checkpoint-{step}":
        raise WorkerError("Checkpoint directory and Trainer step disagree.")
    return step


def _numeric_metrics(values: dict) -> dict:
    return {key: value for key, value in values.items() if type(value) in (float, int) and math.isfinite(value)}


class Journal:
    def __init__(self, api, params: dict):
        run_id = params["run_id"]
        attempt = params["attempt"]
        if not all(re.fullmatch(r"[a-zA-Z0-9_-]+", value) for value in (run_id, attempt)):
            raise WorkerError("Invalid training run or attempt ID.")
        self.api = api
        self.repo = params["repo"]
        self.run_path = f"runs/{run_id}"
        self.attempt = attempt
        self.attempt_path = f"{self.run_path}/attempts/{attempt}"
        self.checkpoint = None
        self.checkpoint_step = 0
        self.step = 0
        self.observed_step = 0
        self.log_path = None
        self.logs: list[dict] = []
        self.metrics: dict = {}
        self.runtime: dict = {}
        self.weights = None
        self.started = time.monotonic()

    def write_metrics(self, folder: Path):
        (folder / "metrics.jsonl").write_text(
            "".join(f"{json.dumps(record, allow_nan=False)}\n" for record in self.logs), encoding="utf-8"
        )

    def publish(self, state: str, reason: str, error: str | None = None):
        self.api.upload_file(
            repo_id=self.repo,
            repo_type="model",
            path_in_repo=f"{self.attempt_path}/state.json",
            path_or_fileobj=json.dumps(
                {
                    "state": state,
                    "step": self.step,
                    "observed_step": self.observed_step,
                    "checkpoint": self.checkpoint,
                    "checkpoint_step": self.checkpoint_step,
                    "reason": reason,
                    "error": error,
                    "metrics": self.metrics,
                    "log_path": self.log_path,
                    "weights": self.weights,
                    "elapsed_seconds": round(time.monotonic() - self.started, 2),
                },
                allow_nan=False,
            ).encode("utf-8"),
        )

    def stop_requested(self) -> bool:
        try:
            path = self.api.hf_hub_download(
                repo_id=self.repo,
                repo_type="model",
                filename=f"{self.run_path}/stops/{self.attempt}.json",
                force_download=True,
                etag_timeout=4,
            )
            marker = json.loads(Path(path).read_text(encoding="utf-8"))
            return isinstance(marker, dict) and marker.get("attempt") == self.attempt
        except Exception:
            # A missing marker or transient lookup failure must not discard a live training step.
            return False

    def restore(self, path: str, folder: Path, expected_step: int | None) -> str:
        pattern = rf"{re.escape(self.run_path)}/checkpoints/[a-zA-Z0-9_-]+/checkpoint-[0-9]+"
        if re.fullmatch(pattern, path) is None:
            raise WorkerError("Cannot resume from a checkpoint outside this training run.")
        self.api.snapshot_download(
            repo_id=self.repo,
            repo_type="model",
            allow_patterns=f"{path}/**",
            local_dir=folder,
        )
        checkpoint = folder / path
        step = _checkpoint_step(checkpoint)
        if expected_step is not None and step != expected_step:
            raise WorkerError("The remote checkpoint does not match the recorded step.")
        self.step = self.observed_step = self.checkpoint_step = step
        self.checkpoint = path
        return str(checkpoint)

    def save(self, folder: Path, step: int):
        if _checkpoint_step(folder) != step:
            raise WorkerError("The checkpoint step does not match the completed optimizer step.")
        target = f"{self.run_path}/checkpoints/{self.attempt}/{folder.name}"
        if self.checkpoint == target:
            return
        self.write_metrics(folder)
        (folder / "mgpux-runtime.json").write_text(json.dumps(self.runtime), encoding="utf-8")
        state_path = folder / "trainer_state.json"
        trainer_state = json.loads(state_path.read_text(encoding="utf-8"))
        if "log_history" in trainer_state:
            trainer_state["log_history"] = [_numeric_metrics(record) for record in trainer_state["log_history"]]
            state_path.write_text(json.dumps(trainer_state), encoding="utf-8")
        self.upload_folder(folder, target)
        self.step = self.checkpoint_step = step
        self.checkpoint = target
        self.log_path = f"{target}/metrics.jsonl"
        self.publish("running", "checkpoint_saved")

    def upload_folder(self, folder: Path, target: str, *, weights_only: bool = False):
        # Trainer can serialize credential-bearing TrainingArguments in this file.
        ignore = ["training_args.bin"]
        if weights_only:
            ignore.extend(("optimizer.pt", "scheduler.pt", "rng_state.pth", "trainer_state.json", "scaler.pt"))
        self.api.upload_folder(
            repo_id=self.repo,
            repo_type="model",
            folder_path=folder,
            path_in_repo=target,
            ignore_patterns=ignore,
        )

    def finish(self, folder: Path, step: int):
        target = f"{self.attempt_path}/weights"
        self.upload_folder(folder, target, weights_only=True)
        self.weights = target
        self.log_path = f"{target}/metrics.jsonl" if (folder / "metrics.jsonl").is_file() else None
        self.step = self.observed_step = step
        self.publish("completed", "finished")


def _hf_token(params: dict) -> str:
    token = os.environ.get("HF_TOKEN", "").strip()
    if not token and params["backend"] == "kaggle":
        from kaggle_secrets import UserSecretsClient

        token = UserSecretsClient().get_secret(params.get("secret_name", "HF_TOKEN")).strip()
    if not token:
        raise WorkerError("Configure the Hugging Face token in the selected backend's secrets.")
    return token


def _load_trainer(source: str, factory: str):
    from transformers import Trainer

    module = ModuleType("mgpux_training_task")
    module.__file__ = "training_task.py"
    sys.modules[module.__name__] = module
    exec(compile(source, module.__file__, "exec"), module.__dict__)
    create = getattr(module, factory, None)
    if not callable(create):
        raise WorkerError(f"Training script must define a zero-argument {factory} function.")
    trainer = create()
    if not isinstance(trainer, Trainer):
        raise WorkerError("The factory must return a Transformers Trainer.")
    args = trainer.args
    args.save_total_limit = min(getattr(args, "save_total_limit", None) or 2, 2)
    if args.world_size != 1 or args.n_gpu != 1 or args.device.type != "cuda":
        raise WorkerError("Managed training requires one CUDA GPU in one process.")
    if args.push_to_hub or args.save_only_model or getattr(args, "load_best_model_at_end", False):
        raise WorkerError("Disable push_to_hub, save_only_model and load_best_model_at_end in the managed Trainer.")
    if getattr(args, "save_strategy", None) == "best":
        raise WorkerError("Use step or epoch saves in the managed Trainer.")
    return trainer


def _train(journal: Journal, params: dict, source: str, work: Path):
    deadline = journal.started + params["duration_seconds"]
    if journal.stop_requested():
        journal.publish("paused", "user_stop")
        return
    restored = None
    if params["resume"]:
        restored = journal.restore(params["resume"], work, params.get("checkpoint_step"))
        if journal.stop_requested():
            journal.publish("paused", "user_stop")
            return
        if params["max_steps"] is not None and journal.step >= params["max_steps"]:
            journal.finish(Path(restored), journal.step)
            return

    # A route may allocate multiple devices (for example Kaggle's T4 x2).
    os.environ["CUDA_VISIBLE_DEVICES"] = os.environ.get("CUDA_VISIBLE_DEVICES", "0").split(",")[0]
    from transformers import TrainerCallback, __version__

    output = work / "output"
    output.mkdir()
    os.environ["MGPUX_OUTPUT_DIR"] = str(output)
    trainer = _load_trainer(source, params["factory"])
    trainer.args.output_dir = str(output)
    if params["max_steps"] is not None:
        trainer.args.max_steps = params["max_steps"]
    args = trainer.args
    journal.runtime = {
        "transformers": __version__,
        "max_steps": args.max_steps,
        "per_device_train_batch_size": getattr(args, "per_device_train_batch_size", None),
        "gradient_accumulation_steps": getattr(args, "gradient_accumulation_steps", None),
        "fp16": getattr(args, "fp16", False),
        "bf16": getattr(args, "bf16", False),
    }
    if restored:
        metadata = Path(restored) / "mgpux-runtime.json"
        if metadata.is_file() and json.loads(metadata.read_text(encoding="utf-8")) != journal.runtime:
            raise WorkerError("Resume with the same Transformers version, target steps, batch settings and precision.")
    if restored and (trainer.args.max_steps > 0 and journal.step >= trainer.args.max_steps):
        journal.finish(Path(restored), journal.step)
        return

    if time.monotonic() >= deadline:
        raise WorkerError("Worker setup consumed the stage time. Increase segment_minutes before retrying.")

    monitor = GPUIdle(params["idle_seconds"])
    save_every = params["save_seconds"]

    class Callbacks(TrainerCallback):
        reason = ""
        next_save = time.monotonic() + save_every
        next_poll = 0.0
        next_update = time.monotonic() + 60

        def on_train_begin(self, args, state, control, **kwargs):
            self.training_started = time.monotonic()
            self.initial_step = state.global_step
            monitor.start()
            return control

        def on_log(self, args, state, control, logs=None, **kwargs):
            metrics = _numeric_metrics(logs or {})
            journal.metrics.update(metrics)
            if metrics:
                journal.logs.append({**metrics, "step": state.global_step})
            return control

        def on_step_end(self, args, state, control, **kwargs):
            journal.observed_step = state.global_step
            now = time.monotonic()
            elapsed = now - self.training_started
            if elapsed >= 1:
                journal.metrics["steps_per_second"] = round((state.global_step - self.initial_step) / elapsed, 4)
            if now >= self.next_poll:
                self.next_poll = now + 10
                if journal.stop_requested():
                    self.reason = "user_stop"
            finished = 0 < state.max_steps <= state.global_step
            if not finished and not self.reason:
                if now >= deadline:
                    self.reason = "segment_deadline"
                elif monitor.expired(now):
                    self.reason = "gpu_idle"
            if self.reason or finished or now >= self.next_save:
                control.should_save = True
            elif now >= self.next_update:
                self.next_update = now + 60
                try:
                    journal.publish("running", "progress")
                except Exception:
                    # A dashboard update can wait. A checkpoint upload cannot.
                    pass
            if self.reason:
                control.should_training_stop = True
            return control

        def on_save(self, args, state, control, **kwargs):
            journal.save(output / f"checkpoint-{state.global_step}", state.global_step)
            self.next_save = time.monotonic() + save_every
            self.next_update = time.monotonic() + 60
            return control

    callbacks = Callbacks()
    trainer.add_callback(callbacks)
    journal.publish("running", "started")
    try:
        trainer.train(resume_from_checkpoint=restored)
    finally:
        monitor.close()

    if callbacks.reason:
        if not journal.checkpoint or journal.step != trainer.state.global_step:
            raise WorkerError("Training stopped without a verified checkpoint at the stopping step.")
        state = "checkpointed" if callbacks.reason == "segment_deadline" else "paused"
        journal.publish(state, callbacks.reason)
        return

    weights = work / "weights"
    trainer.save_model(str(weights))
    journal.write_metrics(weights)
    journal.finish(weights, trainer.state.global_step)


def run_worker(params: dict, source: str):
    journal = None
    try:
        from huggingface_hub import HfApi

        token = _hf_token(params)
        os.environ["HF_TOKEN"] = token
        api = HfApi(token=token)
        if api.repo_info(repo_id=params["repo"], repo_type="model").private is not True:
            raise WorkerError("Training artifacts require a private Hugging Face model repository.")
        journal = Journal(api, params)
        started = os.environ.get("MGPUX_WORKER_STARTED") if params["backend"] == "kaggle" else None
        if started is not None:
            journal.started = min(journal.started, float(started))
        journal.publish("running", "preparing")
        with tempfile.TemporaryDirectory(prefix="mgpux-training-") as directory:
            _train(journal, params, source, Path(directory))
    except Exception as exc:
        error = str(exc) if type(exc) is WorkerError else type(exc).__name__
        if journal is not None:
            try:
                journal.publish("failed", "worker_error", error=error)
            except Exception:
                pass
        print(f"m-gpux training failed: {error}", file=sys.stderr)
        raise SystemExit(1) from None
