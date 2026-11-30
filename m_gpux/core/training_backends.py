"""Launch and inspect checkpointable training workers on Modal and Kaggle."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory

from m_gpux.core import kaggle
from m_gpux.core.profiles import load_config

MODAL_APP = "m-gpux-training"
MODAL_CPU = 1.0
MODAL_MEMORY = 2048
MODAL_TIMEOUT_MAX = 24 * 3600
KAGGLE_TIMEOUT_MAX = 12 * 3600
KAGGLE_GPUS = {"T4": "NvidiaTeslaT4", "L4": "NvidiaL4X1"}
KAGGLE_ACTIVE = {"QUEUED", "RUNNING", "CANCEL_REQUESTED"}
KAGGLE_TERMINAL = {"COMPLETE", "ERROR", "CANCEL_ACKNOWLEDGED"}
KAGGLE_REF = re.compile(r"[a-zA-Z0-9_-]+/[a-zA-Z0-9_-]+")
ATTEMPT_MARKER = "# m-gpux-training-attempt: "
TRAINER_PACKAGES = ("torch>=2.6", "transformers==4.57.6", "accelerate==1.12.0", "huggingface_hub==0.36.0")


class TrainingBackendError(RuntimeError):
    """A provider could not safely accept or confirm a training attempt."""


class LaunchRejected(TrainingBackendError):
    """Preflight failed before making a remote worker creation request."""


def _modal_client(account: str):
    from modal.client import Client

    profile = load_config().get(account, {})
    if not profile.get("token_id") or not profile.get("token_secret"):
        raise LaunchRejected(f"Configure credentials for the Modal profile {account!r} before starting training.")
    return Client.from_credentials(str(profile["token_id"]), str(profile["token_secret"]))


def _modal_name(attempt: str) -> str:
    return f"segment-{hashlib.sha256(attempt.encode()).hexdigest()[:24]}"


def _modal_recover(client, attempt: str) -> str | None:
    import modal

    name = _modal_name(attempt)
    # Active GPU Sandboxes can use the V1 backend, even on newer SDKs.
    try:
        return modal.Sandbox.from_name(MODAL_APP, name, client=client).object_id
    except modal.exception.NotFoundError:
        pass
    try:
        return modal.Sandbox.from_name(MODAL_APP, name, client=client, include_terminated=True).object_id
    except modal.exception.NotFoundError:
        return None


def _modal_launch(
    account: str,
    gpu: str,
    script: Path,
    duration_seconds: int,
    secret_name: str,
    attempt: str,
    packages: tuple[str, ...],
) -> str:
    import modal

    client = _modal_client(account)
    app = modal.App.lookup(MODAL_APP, create_if_missing=True, client=client)
    existing = _modal_recover(client, attempt)
    if existing:
        return existing
    remote_path = "/root/mgpux-training-worker.py"
    image = (
        modal.Image.debian_slim(python_version="3.12")
        .pip_install(*TRAINER_PACKAGES, *packages)
        .add_local_file(script, remote_path, copy=True)
    )
    secret = modal.Secret.from_name(secret_name, required_keys=["HF_TOKEN"], client=client)
    try:
        sandbox = modal.Sandbox.create(
            "python",
            "-u",
            remote_path,
            app=app,
            client=client,
            image=image,
            name=_modal_name(attempt),
            cpu=MODAL_CPU,
            memory=MODAL_MEMORY,
            gpu=gpu,
            timeout=duration_seconds,
            secrets=[secret],
        )
    except modal.exception.AlreadyExistsError:
        existing = _modal_recover(client, attempt)
        if existing:
            return existing
        raise
    return sandbox.object_id


def _kaggle_account(account: str, ref: str | None) -> kaggle.KaggleAccount:
    if ref is None or not KAGGLE_REF.fullmatch(ref):
        raise TrainingBackendError("Specify an owner/slug for a prepared private Kaggle kernel.")
    profile = kaggle.get_account(account)
    owner = kaggle.whoami(profile) if profile.name == "default" else profile.name
    if not owner or owner.casefold() != ref.split("/")[0].casefold():
        raise TrainingBackendError("The prepared Kaggle kernel must belong to the selected account.")
    return profile


def _kaggle_pull(profile: kaggle.KaggleAccount, ref: str, folder: Path) -> dict:
    response = kaggle.run(profile, ["kernels", "pull", ref, "-m", "-p", str(folder)])
    if response.returncode:
        raise TrainingBackendError(f"Unable to read metadata for the prepared Kaggle kernel {ref!r}.")
    metadata = kaggle.read_kernel_metadata(folder)
    if (
        metadata["id"].casefold() != ref.casefold()
        or not isinstance(metadata.get("id_no"), int)
        or metadata["id_no"] <= 0
        or str(metadata.get("is_private")).lower() != "true"
        or str(metadata.get("enable_internet")).lower() != "true"
        or metadata.get("language") != "python"
        or metadata.get("kernel_type") not in {"notebook", "script"}
    ):
        raise TrainingBackendError(
            "The prepared Kaggle kernel must be private, use Python and already allow Internet access."
        )
    filename = metadata.get("code_file")
    if not isinstance(filename, str) or filename != Path(filename).name:
        raise TrainingBackendError("The prepared Kaggle kernel returned an invalid code filename.")
    return metadata


def _kaggle_read_attempt(folder: Path, metadata: dict) -> str | None:
    content = (folder / metadata["code_file"]).read_text(encoding="utf-8")
    if metadata["kernel_type"] == "notebook":
        cells = json.loads(content)["cells"]
        if not cells:
            return None
        content = cells[0]["source"]
        if isinstance(content, list):
            content = "".join(content)
    first = content.split("\n", 1)[0]
    return first[len(ATTEMPT_MARKER) :] if first.startswith(ATTEMPT_MARKER) else None


def _kaggle_attempt(profile: kaggle.KaggleAccount, ref: str) -> str | None:
    with TemporaryDirectory(prefix="mgpux-kaggle-check-") as tmp:
        folder = Path(tmp)
        return _kaggle_read_attempt(folder, _kaggle_pull(profile, ref, folder))


def _kaggle_launch(
    account: str,
    gpu: str,
    script: Path,
    duration_seconds: int,
    attempt: str,
    ref: str | None,
    packages: tuple[str, ...],
) -> str:
    acceleration = KAGGLE_GPUS.get(gpu.upper())
    if acceleration is None:
        raise LaunchRejected(f"Kaggle training GPU must be one of: {', '.join(KAGGLE_GPUS)}.")
    try:
        profile = _kaggle_account(account, ref)
    except (TrainingBackendError, kaggle.KaggleError) as exc:
        raise LaunchRejected(str(exc)) from exc
    assert ref is not None
    with TemporaryDirectory(prefix="mgpux-kaggle-launch-") as tmp:
        folder = Path(tmp)
        try:
            metadata = _kaggle_pull(profile, ref, folder)
            if _kaggle_read_attempt(folder, metadata) == attempt:
                return f"{ref}#{attempt}"
            status = kaggle.kernel_status(profile, ref)
        except (TrainingBackendError, kaggle.KaggleError, OSError, ValueError) as exc:
            raise LaunchRejected(f"Could not validate the prepared Kaggle kernel {ref!r}.") from exc
        if status not in KAGGLE_TERMINAL | {"NEW_SCRIPT"}:
            raise LaunchRejected(f"Kaggle kernel {ref!r} must be idle before a training segment can start.")

        # Kaggle's T4 allocation contains two GPUs. Expose only one to the worker.
        requirements = list((*TRAINER_PACKAGES, *packages))
        bootstrap = (
            f"{ATTEMPT_MARKER}{attempt}\n"
            'import os, subprocess, sys, time\nos.environ["CUDA_VISIBLE_DEVICES"] = "0"\n'
            'os.environ["MGPUX_WORKER_STARTED"] = str(time.monotonic())\n'
            f'subprocess.run([sys.executable, "-m", "pip", "install", *{requirements!r}], check=True)\n'
        )
        source = script.read_text(encoding="utf-8")
        if metadata["kernel_type"] == "notebook":
            content = json.dumps(
                {
                    "cells": [
                        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": code}
                        for code in (bootstrap, source)
                    ],
                    "metadata": {"kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"}},
                    "nbformat": 4,
                    "nbformat_minor": 4,
                }
            )
        else:
            # Compile separately to preserve top-of-file future imports in the worker.
            content = f"{bootstrap}exec(compile({source!r}, __file__, 'exec'))\n"
        (folder / metadata["code_file"]).write_text(content, encoding="utf-8")
        metadata.update(enable_gpu=True, enable_tpu=False, machine_shape=acceleration)
        (folder / "kernel-metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
        response = kaggle.run(
            profile,
            ["kernels", "push", "-p", str(folder), "--timeout", str(duration_seconds), "--accelerator", acceleration],
            timeout=600,
        )
    version = re.search(r"Kernel version (\d+) successfully pushed", response.stdout or "")
    if response.returncode or not version:
        raise TrainingBackendError(f"Kaggle did not confirm a new training version for {ref!r}.")
    return f"{ref}/{version.group(1)}#{attempt}"


def launch(
    backend: str,
    account: str,
    gpu: str,
    script: Path,
    *,
    duration_seconds: int,
    secret_name: str,
    attempt: str,
    kaggle_kernel: str | None = None,
    packages: tuple[str, ...] = (),
) -> str:
    """Start one bounded attempt and return a serializable provider handle."""
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", attempt):
        raise LaunchRejected("Training attempt ID must contain only letters, digits, dashes and underscores.")
    if backend == "modal":
        if not 1 <= duration_seconds <= MODAL_TIMEOUT_MAX:
            raise LaunchRejected("A Modal training segment must have a timeout between 1 second and 24 hours.")
        return _modal_launch(account, gpu, script, duration_seconds, secret_name, attempt, packages)
    if backend == "kaggle":
        if not 1 <= duration_seconds <= KAGGLE_TIMEOUT_MAX:
            raise LaunchRejected("A Kaggle training segment must have a timeout between 1 second and 12 hours.")
        return _kaggle_launch(account, gpu, script, duration_seconds, attempt, kaggle_kernel, packages)
    raise LaunchRejected(f"Unsupported training backend: {backend!r}.")


def recover(backend: str, account: str, attempt: str, *, kaggle_kernel: str | None = None) -> str | None:
    """Recover a handle after a launch error without submitting another job."""
    if backend == "modal":
        return _modal_recover(_modal_client(account), attempt)
    if backend == "kaggle":
        profile = _kaggle_account(account, kaggle_kernel)
        assert kaggle_kernel is not None
        if _kaggle_attempt(profile, kaggle_kernel) == attempt:
            return f"{kaggle_kernel}#{attempt}"
        return None
    raise TrainingBackendError(f"Unsupported training backend: {backend!r}.")


def poll(backend: str, account: str, handle: str) -> bool | None:
    """Return True when ended, False when active, or None when still registering."""
    if backend == "modal":
        import modal

        sandbox = modal.Sandbox.from_id(handle, client=_modal_client(account))
        return sandbox.poll() is not None
    if backend == "kaggle":
        versioned_ref, separator, attempt = handle.partition("#")
        ref = "/".join(versioned_ref.split("/")[:2])
        if not separator or not attempt or not KAGGLE_REF.fullmatch(ref):
            raise TrainingBackendError("Invalid Kaggle training handle.")
        profile = _kaggle_account(account, ref)
        # The status RPC reports the current version even when given an explicit version.
        # Verify the attempt marker before relying on a terminal result for this kernel.
        status = kaggle.kernel_status(profile, ref)
        if status == "NEW_SCRIPT":
            return None
        if status in KAGGLE_ACTIVE:
            return False
        if status not in KAGGLE_TERMINAL or _kaggle_attempt(profile, ref) != attempt:
            raise TrainingBackendError(f"Cannot confirm the current state of the Kaggle training attempt on {ref!r}.")
        return True
    raise TrainingBackendError(f"Unsupported training backend: {backend!r}.")
