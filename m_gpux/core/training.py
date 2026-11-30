"""Coordinate checkpointed training on an explicitly ordered GPU route."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from m_gpux.core import training_backends
from m_gpux.core.pricing import cpu_hourly, gpu_hourly, load_rates
from m_gpux.core.state import STATE_DIR, _read_json, _write_json, utc_now

RUNS_DIR = STATE_DIR / "runs"
ACTIVE = {"launching", "running"}
SETTINGS = {
    "entrypoint",
    "hub_repo",
    "route",
    "max_steps",
    "max_cost_usd",
    "segment_minutes",
    "checkpoint_minutes",
    "checkpoint_grace_minutes",
    "idle_minutes",
    "modal_secret",
    "kaggle_secret",
    "packages",
}
WORKER_REASONS = {
    "gpu_idle": "idle",
    "segment_deadline": "time_limit",
    "user_stop": "user_stop",
    "finished": "completed",
    "worker_error": "worker_failed",
}


class TrainingError(ValueError):
    """A training configuration or lifecycle error safe to display."""


def _integer(value: Any, name: str, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise TrainingError(f"{name} must be an integer from {low} to {high}.")
    return value


def _repo_id(value: Any, label: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_][\w.-]*/[A-Za-z0-9_][\w.-]*", value):
        raise TrainingError(f"{label} must have the form owner/name.")
    return value


def _secret_name(raw: dict, key: str, default: str) -> str:
    value = raw.get(key, default)
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", value):
        raise TrainingError(f"{key} must be a secret name.")
    return value


def resolve(name: str, raw: dict, root: Path) -> dict:
    if not isinstance(raw, dict) or set(raw) - SETTINGS:
        raise TrainingError(f"[training.{name}] must contain only supported training settings.")
    root = root.resolve()
    entrypoint = raw.get("entrypoint")
    if not isinstance(entrypoint, str) or ":" not in entrypoint:
        raise TrainingError("entrypoint must be a relative Python file and factory, such as train.py:build_trainer.")
    filename, factory = entrypoint.rsplit(":", 1)
    source = (root / filename).resolve()
    if (
        Path(filename).is_absolute()
        or not source.is_relative_to(root)
        or source.suffix != ".py"
        or not source.is_file()
    ):
        raise TrainingError("The training entrypoint must be a Python file inside the project.")
    if not re.fullmatch(r"[A-Za-z_]\w*", factory):
        raise TrainingError("The training factory must be a Python function name.")
    route = raw.get("route")
    if not isinstance(route, list) or not 1 <= len(route) <= 32:
        raise TrainingError("route must contain between 1 and 32 GPU allocations.")
    rates = load_rates()
    allocations = []
    for entry in route:
        if not isinstance(entry, dict) or set(entry) - {"backend", "account", "gpu", "kernel"}:
            raise TrainingError("Each route entry needs a backend, account and one GPU.")
        backend, account, gpu = (entry.get(key) for key in ("backend", "account", "gpu"))
        if backend not in ("kaggle", "modal"):
            raise TrainingError("Long training routes support kaggle and modal.")
        if not isinstance(account, str) or not account.strip() or not isinstance(gpu, str) or ":" in gpu:
            raise TrainingError("Each route entry needs an explicit account and one GPU.")
        gpu = gpu.upper()
        if backend == "kaggle":
            if gpu not in training_backends.KAGGLE_GPUS:
                raise TrainingError("Kaggle training routes support T4 or L4.")
            kernel = _repo_id(entry.get("kernel"), "The dedicated private Kaggle kernel")
            if not training_backends.KAGGLE_REF.fullmatch(kernel):
                raise TrainingError("The Kaggle kernel must have a valid owner/slug.")
            allocations.append({"backend": backend, "account": account, "gpu": gpu, "kernel": kernel})
        else:
            if "kernel" in entry or gpu_hourly(gpu, rates) is None:
                raise TrainingError("The Modal route needs a recognized, priced GPU and no Kaggle kernel.")
            allocations.append({"backend": backend, "account": account, "gpu": gpu})

    budget = raw.get("max_cost_usd")
    if budget is None:
        if any(row["backend"] == "modal" for row in allocations):
            raise TrainingError("Set max_cost_usd to authorize Modal compute in a training route.")
        budget = 0
    if type(budget) not in (int, float) or not math.isfinite(budget) or budget < 0:
        raise TrainingError("max_cost_usd must be a finite, nonnegative number.")

    duration = _integer(raw.get("segment_minutes", 45), "segment_minutes", 1, 660)
    checkpoint = _integer(raw.get("checkpoint_minutes", min(10, duration)), "checkpoint_minutes", 1, duration)
    grace = _integer(raw.get("checkpoint_grace_minutes", 15), "checkpoint_grace_minutes", 1, 60)
    idle = _integer(raw.get("idle_minutes", min(10, duration)), "idle_minutes", 0, duration)
    packages = raw.get("packages", [])
    if not isinstance(packages, list) or not all(
        isinstance(package, str) and re.fullmatch(r"[A-Za-z0-9_][\w.+,=<>!~;\[\]-]{0,159}", package)
        for package in packages
    ):
        raise TrainingError("packages must contain pip distribution requirements, such as datasets==4.0.0.")
    for entry in allocations:
        if entry["backend"] == "modal":
            hourly = gpu_hourly(entry["gpu"], rates)
            sandbox_rate = cpu_hourly(
                training_backends.MODAL_CPU, training_backends.MODAL_MEMORY, sandbox=True, rates=rates
            )
            estimate = (hourly + sandbox_rate) * (duration + grace) / 60
            if not math.isfinite(estimate) or estimate <= 0:
                raise TrainingError("Could not verify the Modal cost estimate. Refresh your billing rates.")
            entry["estimate"] = math.ceil(estimate * 10_000) / 10_000
        else:
            entry["estimate"] = 0.0

    return {
        "task": name,
        "project": root.name,
        "entrypoint": str(source),
        "factory": factory,
        "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "hub_repo": _repo_id(raw.get("hub_repo"), "hub_repo"),
        "route": allocations,
        "max_steps": _integer(raw.get("max_steps"), "max_steps", 1, 1_000_000_000),
        "max_cost_usd": float(budget),
        "duration_seconds": duration * 60,
        "grace_seconds": grace * 60,
        "save_seconds": checkpoint * 60,
        "idle_seconds": idle * 60,
        "modal_secret": _secret_name(raw, "modal_secret", "hf"),
        "kaggle_secret": _secret_name(raw, "kaggle_secret", "HF_TOKEN"),
        "packages": packages,
    }


def new_record(spec: dict) -> dict:
    return {
        **spec,
        "kind": "training",
        "id": datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8],
        "status": "planned",
        "started_at": utc_now(),
        "attempts": [],
        "step": 0,
        "checkpoint": None,
        "checkpoint_step": 0,
        "estimated_cost": 0.0,
        "cost_estimate": 0.0,
        "results": [],
    }


def _path(run_id: str) -> Path:
    if not re.fullmatch(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{8}", run_id):
        raise TrainingError("Invalid training run ID.")
    return RUNS_DIR / f"{run_id}.json"


def load(run_id: str) -> dict:
    record = _read_json(_path(run_id), None)
    if not isinstance(record, dict) or record.get("kind") != "training" or record.get("id") != run_id:
        raise TrainingError("Training run not found.")
    return record


def save(record: dict) -> None:
    _write_json(_path(record["id"]), record)


@contextmanager
def _locked(path: Path, busy: Exception):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise busy from exc
        yield


def run_lock(run_id: str):
    return _locked(_path(run_id).with_suffix(".lock"), TrainingError("Another process is coordinating this run."))


@contextmanager
def _claim_allocation(run_id: str, entry: dict):
    kernel = entry.get("kernel")
    if kernel is None:
        yield
        return
    key = hashlib.sha256(kernel.lower().encode()).hexdigest()
    busy = training_backends.LaunchRejected("The dedicated Kaggle kernel is already assigned to a local run.")
    with _locked(RUNS_DIR / "allocations" / f"{key}.lock", busy):
        for path in RUNS_DIR.glob("*.json"):
            if path.stem == run_id:
                continue
            other = _read_json(path, {})
            attempts = other.get("attempts") if isinstance(other, dict) else None
            if attempts and attempts[-1].get("status") in ACTIVE:
                if str(attempts[-1].get("kernel", "")).lower() == kernel.lower():
                    raise busy
        yield


class TrainingHub:
    def __init__(self, repo: str):
        try:
            from huggingface_hub import HfApi, get_token
        except ImportError as exc:
            raise TrainingError("Install the Hugging Face Hub client with pip install huggingface-hub.") from exc
        token = get_token()
        if not token:
            raise TrainingError("Set HF_TOKEN or log in locally with hf auth login.")
        self.repo = repo
        self.api = HfApi(token=token)
        try:
            private = self.api.repo_info(repo, repo_type="model").private
        except Exception as exc:
            raise TrainingError("Could not access the checkpoint repo with the configured Hugging Face token.") from exc
        if not private:
            raise TrainingError("Training artifacts require a private Hugging Face model repo.")

    def read(self, run_id: str, attempt: str) -> dict | None:
        from huggingface_hub.errors import EntryNotFoundError

        name = f"runs/{run_id}/attempts/{attempt}/state.json"
        try:
            path = self.api.hf_hub_download(self.repo, name, repo_type="model", force_download=True)
        except EntryNotFoundError:
            return None
        state = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            raise TrainingError("The worker returned an invalid progress record.")
        return state

    def prepare(self, run_id: str) -> None:
        try:
            self.api.upload_file(
                path_or_fileobj=json.dumps({"id": run_id, "kind": "training"}).encode(),
                path_in_repo=f"runs/{run_id}/run.json",
                repo_id=self.repo,
                repo_type="model",
                commit_message="Prepare a checkpointed training run",
            )
        except Exception as exc:
            raise TrainingError(
                "Verify write access to the private Hugging Face repo before allocating a GPU."
            ) from exc

    def stop(self, run_id: str, attempt: str) -> None:
        try:
            self.api.upload_file(
                path_or_fileobj=json.dumps({"attempt": attempt}).encode(),
                path_in_repo=f"runs/{run_id}/stops/{attempt}.json",
                repo_id=self.repo,
                repo_type="model",
                commit_message="Request a training checkpoint and stop",
            )
        except Exception as exc:
            raise TrainingError("Could not deliver the safe stop request to Hugging Face.") from exc


def request_stop(run_id: str) -> dict:
    record = load(run_id)
    attempts = record["attempts"]
    if not attempts or attempts[-1].get("status", "running") not in ACTIVE:
        raise TrainingError("This training run has no active attempt to stop.")
    hub = TrainingHub(record["hub_repo"])
    _write_json(_path(run_id).with_suffix(".stop"), {"requested": True})
    hub.stop(run_id, attempts[-1]["id"])
    return {"id": run_id, "status": "stopping"}


def _stop_requested(run_id: str) -> bool:
    state = _read_json(_path(run_id).with_suffix(".stop"), {})
    return isinstance(state, dict) and state.get("requested") is True


def clear_stop(run_id: str) -> None:
    if _stop_requested(run_id):
        _write_json(_path(run_id).with_suffix(".stop"), {})


def _launch(record: dict, entry: dict, attempt: dict, checkpoint: str | None) -> str:
    from m_gpux.core import training_worker

    content = Path(record["entrypoint"]).read_bytes()
    if hashlib.sha256(content).hexdigest() != record["source_sha256"]:
        raise TrainingError("The model training script changed after this run started.")
    params = {
        "run_id": record["id"],
        "attempt": attempt["id"],
        "repo": record["hub_repo"],
        "factory": record["factory"],
        "resume": checkpoint,
        "duration_seconds": record["duration_seconds"],
        "idle_seconds": record["idle_seconds"],
        "save_seconds": record["save_seconds"],
        "max_steps": record["max_steps"],
        "backend": entry["backend"],
        "secret_name": record["kaggle_secret"],
        "packages": record["packages"],
        "checkpoint_step": record["checkpoint_step"],
    }
    worker = Path(training_worker.__file__).read_text(encoding="utf-8")
    with tempfile.TemporaryDirectory(prefix="mgpux-training-") as tmp:
        script = Path(tmp) / "train_segment.py"
        script.write_text(f"{worker}\n\nrun_worker({params!r}, {content.decode('utf-8-sig')!r})\n", encoding="utf-8")
        return training_backends.launch(
            entry["backend"],
            entry["account"],
            entry["gpu"],
            script,
            duration_seconds=record["duration_seconds"] + record["grace_seconds"],
            secret_name=record["modal_secret"],
            attempt=attempt["id"],
            kaggle_kernel=entry.get("kernel"),
            packages=record["packages"],
        )


def _poll(attempt: dict) -> bool | None:
    from m_gpux.core.training_backends import poll

    return poll(attempt["backend"], attempt["account"], attempt["handle"])


def _recover(attempt: dict) -> str | None:
    from m_gpux.core.training_backends import recover

    return recover(attempt["backend"], attempt["account"], attempt["id"], kaggle_kernel=attempt.get("kernel"))


def _apply_progress(record: dict, attempt: dict, progress: dict | None) -> None:
    if not progress:
        return
    step = progress.get("step")
    if type(step) is int and 0 <= step <= record["max_steps"]:
        attempt["step"] = max(attempt.get("step", 0), step)
        record["step"] = max(record["step"], step)
    observed = progress.get("observed_step")
    if type(observed) is int and 0 <= observed <= record["max_steps"]:
        attempt["observed_step"] = max(attempt.get("observed_step", 0), observed)
    weights = progress.get("weights")
    if weights == f"runs/{record['id']}/attempts/{attempt['id']}/weights":
        record["weights"] = weights
    marker = progress.get("checkpoint")
    prefix = f"runs/{record['id']}/checkpoints/{attempt['id']}/"
    saved_step = progress.get("checkpoint_step", step)
    if (
        isinstance(marker, str)
        and marker.startswith(prefix)
        and re.fullmatch(r"checkpoint-\d+", marker.removeprefix(prefix))
        and type(saved_step) is int
        and record["checkpoint_step"] <= saved_step <= record["max_steps"]
    ):
        attempt["checkpoint"] = marker
        record["checkpoint"] = marker
        record["checkpoint_step"] = saved_step
    if isinstance(progress.get("metrics"), dict):
        attempt["metrics"] = {
            k: v
            for k, v in progress["metrics"].items()
            if isinstance(k, str)
            and re.fullmatch(r"[A-Za-z0-9_/.-]{1,80}", k)
            and type(v) in (float, int)
            and math.isfinite(v)
        }


def _follow(record: dict, attempt: dict, hub: TrainingHub) -> bool:
    if not attempt.get("handle"):
        attempt["handle"] = _recover(attempt)
        if not attempt["handle"]:
            raise TrainingError("Could not verify the launch. Check the provider before starting another run.")
        attempt["status"] = "running"
        save(record)
    deadline = time.monotonic() + record["duration_seconds"] + record["grace_seconds"] + 3600
    while True:
        stop_requested = _stop_requested(record["id"])
        if stop_requested and not attempt.get("stop_sent"):
            hub.stop(record["id"], attempt["id"])
            attempt["stop_sent"] = True
            record["status"] = "stopping"
            save(record)
        ended = _poll(attempt)
        if ended is False:
            attempt["provider_active"] = True
        progress = hub.read(record["id"], attempt["id"])
        _apply_progress(record, attempt, progress)
        if progress:
            attempt["worker_seen"] = True
        if ended:
            if attempt["backend"] == "kaggle" and not (attempt.get("worker_seen") or attempt.get("provider_active")):
                # The Kaggle status API can briefly describe the previous version.
                if time.monotonic() >= deadline:
                    raise TrainingError(
                        "Could not confirm the Kaggle worker started. Check its status before resuming."
                    )
                time.sleep(15)
                continue
            state = (progress or {}).get("state")
            attempt["status"] = state if state in ("completed", "paused", "checkpointed", "failed") else "failed"
            attempt["reason"] = WORKER_REASONS.get((progress or {}).get("reason"), "provider_ended")
            attempt["ended_at"] = utc_now()
            if state == "completed" and attempt.get("step", 0) >= record["max_steps"]:
                record.update(status="completed", reason="completed", finished_at=attempt["ended_at"])
                return False
            stop_requested = _stop_requested(record["id"])
            if state == "paused" or stop_requested:
                record.update(status="paused", reason="user_stop" if stop_requested else attempt["reason"])
                return False
            if state == "checkpointed" and not attempt.get("checkpoint"):
                record.update(status="failed", reason="worker_failed")
                return False
            return True
        save(record)
        if time.monotonic() >= deadline:
            raise TrainingError("Provider status is still active. Resume the coordinator to reattach.")
        time.sleep(15)


def drive(record: dict, hub: TrainingHub) -> dict:
    """Run each allocation in order. A new launch always requires a terminal predecessor."""
    if record["status"] == "completed":
        return record
    try:
        attempts = record["attempts"]
        record.pop("error", None)
        record["status"] = "running"
        if attempts and attempts[-1]["status"] in ACTIVE:
            if not _follow(record, attempts[-1], hub):
                return record
        prepared = False
        for entry in record["route"][len(attempts) :]:
            if _stop_requested(record["id"]):
                record.update(status="paused", reason="user_stop")
                return record
            estimate = round(record["estimated_cost"] + entry["estimate"], 4)
            if estimate > record["max_cost_usd"]:
                record.update(status="paused", reason="budget_limit")
                return record
            if not prepared:
                try:
                    hub.prepare(record["id"])
                except TrainingError as exc:
                    record.update(status="paused", reason="artifact_store_unavailable", error=str(exc))
                    return record
                prepared = True
            attempt = {**entry, "id": uuid.uuid4().hex[:16], "status": "launching", "started_at": utc_now()}
            try:
                with _claim_allocation(record["id"], entry):
                    attempts.append(attempt)
                    record.update(estimated_cost=estimate, cost_estimate=estimate)
                    save(record)
                    attempt["handle"] = _launch(record, entry, attempt, record["checkpoint"])
                    attempt["status"] = "running"
                    save(record)
            except training_backends.LaunchRejected:
                if attempts and attempts[-1] is attempt:
                    record["estimated_cost"] = record["cost_estimate"] = round(estimate - entry["estimate"], 4)
                else:
                    attempts.append(attempt)
                attempt.update(status="failed", reason="launch_rejected", ended_at=utc_now())
                save(record)
                continue
            if not _follow(record, attempt, hub):
                return record
        record.update(status="paused" if record["checkpoint"] else "failed", reason="route_exhausted")
    except KeyboardInterrupt:
        record.update(status="interrupted", reason="coordinator_stopped")
        if record["attempts"] and record["attempts"][-1]["status"] in ACTIVE:
            try:
                _write_json(_path(record["id"]).with_suffix(".stop"), {"requested": True})
                hub.stop(record["id"], record["attempts"][-1]["id"])
                record.update(status="stopping", reason="user_stop")
            except TrainingError:
                record["reason"] = "stop_delivery_failed"
    except TrainingError as exc:
        record.update(status="interrupted", reason="provider_status_unknown", error=str(exc))
    except Exception:
        record.update(status="interrupted", reason="provider_status_unknown")
    finally:
        save(record)
    return record
