"""CLI for long, checkpointed Hugging Face Trainer workloads."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import tomlkit
import typer
from rich.table import Table

from m_gpux.core import training
from m_gpux.core.console import console
from m_gpux.core.project import find_project

app = typer.Typer(no_args_is_help=True, help="Plan and run checkpointed training across GPU providers.")


def _config(name: Optional[str], file: Optional[Path]) -> tuple[Path, dict]:
    path = file or find_project(Path.cwd())
    if path is None:
        raise training.TrainingError("No mgpux.toml found. Add a [training.NAME] table in your project.")
    try:
        path = path.resolve()
        doc = tomlkit.parse(path.read_text(encoding="utf-8")).unwrap()
    except (OSError, ValueError) as exc:
        raise training.TrainingError("Could not read the training configuration from mgpux.toml.") from exc
    tasks = doc.get("training")
    if not isinstance(tasks, dict) or not tasks:
        raise training.TrainingError("Declare a [training.NAME] table in mgpux.toml.")
    if name is None and len(tasks) == 1:
        name = next(iter(tasks))
    if name not in tasks:
        raise training.TrainingError("Choose a configured training name: " + ", ".join(tasks))
    return path, training.resolve(name, tasks[name], path.parent)


def _plan(spec: dict) -> None:
    table = Table(title=f"Training route · {spec['task']}")
    table.add_column("Stage", justify="right")
    table.add_column("Backend")
    table.add_column("Account")
    table.add_column("GPU")
    table.add_column("Modal allocation", justify="right")
    for i, item in enumerate(spec["route"], 1):
        table.add_row(
            str(i),
            item["backend"],
            item["account"],
            item["gpu"],
            f"${item['estimate']:.4f}" if item["backend"] == "modal" else "—",
        )
    console.print(table)
    console.print(
        f"{spec['max_steps']:,} steps · "
        f"{spec['duration_seconds'] // 60}m per stage + {spec['grace_seconds'] // 60}m for shutdown · "
        f"Modal estimate budget ${spec['max_cost_usd']:.2f}"
    )
    console.print(f"Checkpoint repo: {spec['hub_repo']}")


def show(record: dict) -> None:
    attempts = Table(title=f"Training · {record['id']}")
    for name in ("Backend", "Account", "GPU", "Status", "Step", "Checkpoint"):
        attempts.add_column(name)
    for item in record["attempts"]:
        attempts.add_row(
            item["backend"],
            item["account"],
            item["gpu"],
            item["status"],
            str(item.get("step", "—")),
            (item.get("checkpoint") or "").rsplit("/", 1)[-1] or "—",
        )
    console.print(attempts)
    console.print(
        f"{record['status']} · {record['step']:,}/{record['max_steps']:,} steps · "
        f"${record['estimated_cost']:.4f} reserved from the Modal estimate budget"
    )
    if record.get("reason"):
        console.print(f"Reason: {record['reason'].replace('_', ' ')}")
    if record.get("error"):
        console.print(record["error"], markup=False)
    if record.get("checkpoint"):
        console.print(f"Checkpoint: {record['checkpoint']} (step {record['checkpoint_step']:,})")
    if record.get("weights"):
        console.print(f"Weights: {record['weights']}")
    if record["status"] in ("paused", "interrupted", "stopping", "failed"):
        console.print(f"Continue or reattach: m-gpux train resume {record['id']}")
    console.print(f"Artifacts: https://huggingface.co/{record['hub_repo']}/tree/main/runs/{record['id']}")


def _drive(record: dict, hub: training.TrainingHub) -> None:
    console.print(f"Training run: {record['id']}")
    console.print(f"Safe stop: m-gpux train stop {record['id']}")
    training.drive(record, hub)
    show(record)
    if record["status"] in ("failed", "interrupted"):
        raise typer.Exit(1)


def _show_error(error: training.TrainingError) -> None:
    console.print(f"[red]{error}[/red]", highlight=False)
    raise typer.Exit(1)


@app.command("start")
def start(
    name: Optional[str] = typer.Argument(None, help="Name from [training.NAME] in mgpux.toml."),
    file: Optional[Path] = typer.Option(None, "--file", help="Path to mgpux.toml."),
    plan_only: bool = typer.Option(False, "--plan", help="Validate and show the route without launching compute."),
) -> None:
    """Start a training run in the configured order."""
    try:
        path, spec = _config(name, file)
        if plan_only:
            _plan(spec)
            return
        hub = training.TrainingHub(spec["hub_repo"])
        record = training.new_record(spec)
        record["config_path"] = str(path)
        with training.run_lock(record["id"]):
            _drive(record, hub)
    except training.TrainingError as exc:
        _show_error(exc)


@app.command("resume")
def resume(
    run_id: str = typer.Argument(..., help="Training run ID."),
    update_route: bool = typer.Option(
        False, "--update-route", help="Use the updated route and budget from mgpux.toml."
    ),
) -> None:
    """Reattach to an active stage or continue the run from its last uploaded checkpoint."""
    try:
        with training.run_lock(run_id):
            record = training.load(run_id)
            if record["status"] == "completed":
                show(record)
                return
            if update_route:
                _, spec = _config(record["task"], Path(record["config_path"]))
                if any(record.get(k) != value for k, value in spec.items() if k not in {"route", "max_cost_usd"}):
                    raise training.TrainingError("An existing run can update its route and budget only.")
                used = len(record["attempts"])
                route = spec["route"]

                def identity(row):
                    return row["backend"], row["account"], row["gpu"], row.get("kernel")

                if [identity(row) for row in route[:used]] != [identity(row) for row in record["route"][:used]]:
                    raise training.TrainingError("Keep already attempted route entries in their original order.")
                record["route"] = record["route"][:used] + route[used:]
                record["max_cost_usd"] = spec["max_cost_usd"]
                training.save(record)
            if not record["attempts"] or record["attempts"][-1]["status"] not in training.ACTIVE:
                if len(record["attempts"]) == len(record["route"]):
                    raise training.TrainingError("The route is exhausted. Extend it and resume with --update-route.")
                training.clear_stop(run_id)
            hub = training.TrainingHub(record["hub_repo"])
            _drive(record, hub)
    except training.TrainingError as exc:
        _show_error(exc)


@app.command("stop")
def stop(run_id: str = typer.Argument(..., help="Training run ID.")) -> None:
    """Ask the active worker to upload a checkpoint and exit at a safe boundary."""
    try:
        training.request_stop(run_id)
    except training.TrainingError as exc:
        _show_error(exc)
    console.print("Safe stop requested. The GPU is released after the worker checkpoints and exits.")
