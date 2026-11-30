import typer
from rich.console import Console
from rich.prompt import Prompt
from rich.panel import Panel
import hashlib
import subprocess
import os
from typing import Optional
from m_gpux.core.metrics import FUNCTIONS as _METRICS_FUNCTIONS
from m_gpux.core.ui import arrow_select
from m_gpux.core.runner import execute_modal_temp_script
from m_gpux.core.state import new_session_id, save_preset
from m_gpux.core.modal_cli import deploy_cmd, modal_env

app = typer.Typer(no_args_is_help=True)
console = Console()

MODAL_CONFIG_PATH = os.path.expanduser("~/.modal.toml")


def _load_profiles():
    """Deprecated shim — use :func:`m_gpux.core.profiles.load_profiles`."""
    from m_gpux.core.profiles import load_profiles

    return load_profiles()


def _select_profile() -> Optional[str]:
    """Shim over :func:`m_gpux.core.profiles.select_profile` (AUTO, budgets, low-credit switch)."""
    from m_gpux.core.profiles import select_profile

    return select_profile()


def _activate_profile(profile_name: str):
    """Shim over :func:`m_gpux.core.profiles.activate_profile`."""
    from m_gpux.core.profiles import activate_profile

    return activate_profile(profile_name)


from m_gpux.core.gpus import AVAILABLE_CPUS, AVAILABLE_GPUS, GPU_MAX_COUNT  # noqa: E402
from m_gpux.core.images import apply_base_image, pick_published_image  # noqa: E402

AVAILABLE_PYTHON_VERSIONS = [
    ("3.12", "Default, broadly compatible"),
    ("3.11", "Stable for older ML packages"),
    ("3.10", "Minimum supported by m-gpux"),
    ("3.13", "Newer runtime, package support may vary"),
    ("3.14", "Latest runtime, package support may vary"),
    ("Custom", "Type a Modal-supported Python version"),
]


def _select_gpu_count(max_count: int = 8) -> int:
    """Ask how many GPUs to attach to a single container.

    Modal accepts ``gpu="<type>:<count>"`` to pin multiple GPUs to one
    container (used for tensor parallelism or models that don't fit on a
    single card). Returns the chosen count (>= 1).
    """
    console.print("\n[bold cyan]Step 1c: Number of GPUs[/bold cyan]")
    console.print(
        "  [dim]Attach several GPUs to one container for tensor parallelism "
        "or models too large for a single card.[/dim]"
    )
    while True:
        raw = Prompt.ask("How many GPUs per container?", default="1").strip()
        if raw.isdigit() and 1 <= int(raw) <= max_count:
            count = int(raw)
            if count > 1:
                console.print(f"[green]Using [bold]{count}[/bold] GPUs per container.[/green]")
            return count
        console.print(f"[bold red]Enter a whole number between 1 and {max_count}.[/bold red]")


def _select_jupyter_persistence() -> tuple[str, str, str]:
    """Choose how the notebook container stays alive when no browser is connected.

    Returns ``(min_containers, scaledown_window_expr, label)`` ready to be
    spliced into the generated Modal script. ``keep-warm`` pins one container so
    a long-running kernel (e.g. training) survives disconnects; the idle modes
    scale to zero after a quiet period to save cost.
    """
    console.print("\n[bold cyan]Step 6: Notebook Session Persistence[/bold cyan]")
    console.print(
        "  [dim]Controls how long the kernel keeps running with no browser "
        "connected. Keep-warm protects long training runs.[/dim]"
    )
    options = [
        ("Keep-warm (always on)", "Pin one container — long jobs survive disconnects. Costs run until you stop."),
        ("Idle 1 hour", "Scale to zero after 1h with no activity (balanced)."),
        ("Idle 15 minutes", "Scale to zero quickly when idle (cheapest)."),
    ]
    idx = arrow_select(options, title="Session Persistence", default=0)
    if idx == 0:
        return "1", "60 * MINUTE", "keep-warm"
    if idx == 1:
        return "0", "60 * MINUTE", "idle-1h"
    return "0", "15 * MINUTE", "idle-15m"


def _select_python_version() -> str:
    console.print("\n[bold cyan]Step 3: Choose Python Version[/bold cyan]")
    choice_idx = arrow_select(AVAILABLE_PYTHON_VERSIONS, title="Python Version", default=0)
    selected = AVAILABLE_PYTHON_VERSIONS[choice_idx][0]
    if selected != "Custom":
        console.print(f"[green]Python version: [bold]{selected}[/bold][/green]")
        return selected

    while True:
        custom = Prompt.ask("Enter Python version", default="3.12").strip()
        if custom and custom.count(".") == 1:
            major, minor = custom.split(".", 1)
            if major.isdigit() and minor.isdigit():
                console.print(f"[green]Python version: [bold]{custom}[/bold][/green]")
                return custom
        console.print("[bold red]Please enter a version like 3.12 or 3.13.[/bold red]")


JUPYTER_SCRIPT = """
import modal
import os
import subprocess

# __METRICS__

app = modal.App("m-gpux-jupyter")
workspace_volume = modal.Volume.from_name("{workspace_volume}", create_if_missing=True)
image = (
    modal.Image.debian_slim(python_version="{python_version}")
    {pip_section}
    .pip_install(
        "jupyterlab>=4.2",
        "jupyter-server>=2.14",
        "ipywidgets",
        # Real-time collaboration keeps notebook + cell outputs in a CRDT
        # Y.Doc on the server. Reconnecting from a new browser tab resyncs
        # the live state (including in-progress cell output).
        "jupyter-collaboration>=3.0",
    )
    .add_local_dir("{local_dir}", remote_path="/workspace_seed", ignore={exclude_patterns})
)

MINUTE = 60
HOUR = 60 * MINUTE

def _prepare_workspace():
    os.makedirs("/workspace", exist_ok=True)
    subprocess.run(["cp", "-a", "/workspace_seed/.", "/workspace/"], check=False)
    workspace_volume.commit()

def _install_sync_helper():
    # No background auto-commit on purpose: re-uploading multi-GB checkpoints
    # every few seconds is slow and wastes bandwidth. Sync when you actually
    # want it -- `msync` pushes /workspace to the volume, `msync pull` brings
    # remote changes in. Modal still commits the volume when the container exits.
    helper = '''#!/usr/bin/env python3
import sys
import modal

vol = modal.Volume.from_name("{workspace_volume}")
mode = (sys.argv[1:] or ["push"])[0]
if mode in ("pull", "down"):
    vol.reload()
    print("[sync] volume -> /workspace")
else:
    vol.commit()
    print("[sync] /workspace -> volume")
'''
    with open("/usr/local/bin/msync", "w") as f:
        f.write(helper)
    os.chmod("/usr/local/bin/msync", 0o755)
    print("[sync] manual sync only: run 'msync' to push, 'msync pull' to pull", flush=True)

@app.function(
    image=image,
    {compute_spec},
    timeout=24 * HOUR,
    scaledown_window={scaledown_window},
    min_containers={min_containers},
    max_containers=1,
    volumes={"/workspace": workspace_volume},
)
@modal.concurrent(max_inputs=100)
@modal.web_server(port=8888, startup_timeout=10 * MINUTE)
def serve():
    _print_metrics()
    _prepare_workspace()
    _install_sync_helper()
    subprocess.Popen(
        [
            "jupyter", "lab",
            "--no-browser",
            "--allow-root",
            "--ip=0.0.0.0",
            "--port", "8888",
            "--ServerApp.token=",
            "--ServerApp.password=",
            "--ServerApp.disable_check_xsrf=True",
            "--ServerApp.allow_origin=*",
            "--ServerApp.allow_remote_access=True",
            "--ServerApp.root_dir=/workspace",
            "--ServerApp.iopub_data_rate_limit=1.0e10",
            "--ServerApp.iopub_msg_rate_limit=1.0e10",
            "--ServerApp.rate_limit_window=3.0",
            "--ServerApp.shutdown_no_activity_timeout=0",
        ],
        env={**os.environ, "JUPYTER_PLATFORM_DIRS": "1"},
    )
"""


def _workspace_volume_name(local_dir: str) -> str:
    """Return a stable Modal Volume name for the current local workspace."""
    root = os.path.abspath(local_dir)
    base = os.path.basename(root.rstrip("\\/")) or "workspace"
    slug = "".join(ch.lower() if ch.isalnum() else "-" for ch in base)
    slug = "-".join(part for part in slug.split("-") if part)[:32] or "workspace"
    digest = hashlib.sha1(root.encode("utf-8"), usedforsecurity=False).hexdigest()[:10]
    return f"m-gpux-workspace-{slug}-{digest}"


def _session_metadata(
    *,
    kind: str,
    profile: str,
    compute_label: str,
    python_version: str,
    workspace_volume: str,
    local_dir: str,
    app_name: str,
    preset: Optional[str] = None,
) -> dict:
    return {
        "id": new_session_id(),
        "kind": kind,
        "profile": profile,
        "compute": compute_label,
        "python_version": python_version,
        "workspace_volume": workspace_volume,
        "local_dir": os.path.abspath(local_dir),
        "app_name": app_name,
        "preset": preset,
    }


def _maybe_save_workload_preset(
    *,
    action: str,
    profile: str,
    compute_spec: str,
    compute_label: str,
    python_version: str,
    pip_section: str,
    exclude_patterns: list[str],
) -> Optional[str]:
    save_choice = Prompt.ask(
        "[bold cyan]Save this workload as a preset?[/bold cyan]",
        choices=["y", "n"],
        default="n",
    )
    if save_choice.lower() != "y":
        return None
    name = Prompt.ask("Preset name", default=f"{action}-{compute_label}".lower().replace(" ", "-"))
    save_preset(
        name,
        {
            "action": action,
            "profile": profile,
            "compute_spec": compute_spec,
            "compute_label": compute_label,
            "python_version": python_version,
            "pip_section": pip_section,
            "exclude_patterns": exclude_patterns,
        },
    )
    console.print(f"[green]Saved preset:[/green] [bold]{name}[/bold]")
    return name


VLLM_SCRIPT = """
import modal
import subprocess

# __METRICS__

app = modal.App("m-gpux-vllm")

MODEL_NAME = "{model_name}"

vllm_image = (
    modal.Image.from_registry("nvidia/cuda:12.9.1-devel-ubuntu22.04", add_python="{python_version}")
    .entrypoint([])
    .pip_install("vllm", "transformers", "hf-xet")
)

hf_cache = modal.Volume.from_name("m-gpux-hf-cache", create_if_missing=True)
vllm_cache = modal.Volume.from_name("m-gpux-vllm-cache", create_if_missing=True)

MINUTES = 60

@app.function(
    image=vllm_image,
    {compute_spec},
    timeout=24 * 60 * MINUTES,
    scaledown_window=5 * MINUTES,
    volumes={{
        "/root/.cache/huggingface": hf_cache,
        "/root/.cache/vllm": vllm_cache,
    }},
)
@modal.concurrent(max_inputs=50)
@modal.web_server(port=8000, startup_timeout=10 * MINUTES)
def serve():
    _print_metrics()
    _monitor_metrics()
    cmd = [
        "vllm", "serve", MODEL_NAME,
        "--served-model-name", MODEL_NAME,
        "--host", "0.0.0.0",
        "--port", "8000",
        "--enforce-eager",
        "--tensor-parallel-size", "{tensor_parallel}",
    ]
    print("Starting vLLM:", " ".join(cmd))
    subprocess.Popen(" ".join(cmd), shell=True)
"""


def hub_main():
    """
    Launch the M-GPUX Interactive Provisioning Hub.

    This command initiates a wizard-like CLI interface that allows you to easily
    select compute resources (GPU or CPU) and deploy your workloads entirely serverless.

    Features:
    Launch Jupyter notebooks or vLLM inference.
    """

    console.print(
        Panel.fit(
            "[bold magenta]m-gpux Compute Hub[/bold magenta]\nAllocate powerful compute in seconds.",
            border_style="cyan",
        )
    )

    # --- Step 0: Workspace / Profile selection ---
    selected_profile = _select_profile()
    if selected_profile is None:
        raise typer.Exit(1)
    if not _activate_profile(selected_profile):
        raise typer.Exit(1)

    # --- Step 1: Compute Type ---
    console.print("\n[bold cyan]Step 1: Choose Compute Type[/bold cyan]")
    compute_type_options = [
        ("GPU", "GPU acceleration (recommended for ML/LLM workloads)"),
        ("CPU", "CPU-only (cheaper, good for light tasks or small models)"),
    ]
    compute_type_idx = arrow_select(compute_type_options, title="Compute Type", default=0)
    use_cpu = compute_type_idx == 1
    gpu_count = 1  # GPUs per container; bumped below for GPU workloads.

    if use_cpu:
        console.print("\n[bold cyan]Step 1b: Choose CPU Configuration[/bold cyan]")
        console.print("  [dim]More cores = faster but costs more. Memory scales with cores.[/dim]")
        cpu_keys = list(AVAILABLE_CPUS.keys())
        cpu_options = []
        for k in cpu_keys:
            cores, mem, desc = AVAILABLE_CPUS[k]
            cpu_options.append((f"{cores} cores", desc))
        cpu_idx = arrow_select(cpu_options, title="Select CPU", default=3)
        selected_cores, selected_memory, _ = AVAILABLE_CPUS[cpu_keys[cpu_idx]]
        compute_spec = f"cpu={selected_cores}, memory={selected_memory}"
        compute_label = f"CPU ({selected_cores} cores, {selected_memory} MB)"
        console.print(f"\n[green]You selected: [bold]{compute_label}[/bold][/green]")
    else:
        console.print("\n[bold cyan]Step 1b: Choose GPU[/bold cyan]")
        gpu_options = [(v[0], v[1]) for v in AVAILABLE_GPUS.values()]
        gpu_idx = arrow_select(gpu_options, title="Select GPU", default=1)
        selected_gpu = list(AVAILABLE_GPUS.values())[gpu_idx][0]
        gpu_count = _select_gpu_count(GPU_MAX_COUNT.get(selected_gpu, 8))
        if gpu_count > 1:
            compute_spec = f'gpu="{selected_gpu}:{gpu_count}"'
            compute_label = f"{selected_gpu} x{gpu_count}"
        else:
            compute_spec = f'gpu="{selected_gpu}"'
            compute_label = selected_gpu
        console.print(f"\n[green]You selected: [bold]{compute_label}[/bold][/green]")

    console.print("\n[bold cyan]Step 2: Choose Application[/bold cyan]")
    action_options = [
        ("Jupyter Notebook", "Interactive lab session"),
        ("vLLM Inference", "OpenAI-compatible API server"),
    ]
    action_idx = arrow_select(action_options, title="Select Action", default=0)
    python_version = _select_python_version()
    if action_idx == 0:
        base_image = pick_published_image(selected_profile, python_version)
        # --- Environment Setup ---
        console.print("\n[bold cyan]Step 4: Environment Setup[/bold cyan]")
        pip_section = '.pip_install(\n    "torch", "numpy", "pandas"\n)'
        if os.path.exists("requirements.txt"):
            use_req = Prompt.ask(
                "[green]Found requirements.txt.[/green] Install dependencies from it?", choices=["y", "n"], default="y"
            )
            if use_req == "y":
                req_escaped = os.path.abspath("requirements.txt").replace("\\", "/")
                pip_section = f'.pip_install_from_requirements("{req_escaped}")'
        else:
            specify_req = Prompt.ask(
                "No requirements.txt found. Specify a custom path?", choices=["y", "n"], default="n"
            )
            if specify_req == "y":
                req_input = Prompt.ask("Enter path to requirements.txt")
                if os.path.exists(req_input):
                    req_escaped = os.path.abspath(req_input).replace("\\", "/")
                    pip_section = f'.pip_install_from_requirements("{req_escaped}")'
                else:
                    console.print(f"[bold red]File {req_input} not found. Using default packages.[/bold red]")

        # --- File upload config ---
        console.print("\n[bold cyan]Step 5: Configure File Upload[/bold cyan]")
        console.print("[dim]Files and directories in current workspace:[/dim]")
        entries = sorted(os.listdir("."))
        for entry in entries:
            if os.path.isdir(entry):
                console.print(f"  [bold blue]{entry}/[/bold blue]")
            else:
                size = os.path.getsize(entry)
                if size > 1024 * 1024:
                    size_str = f" ({size / (1024 * 1024):.1f} MB)"
                elif size > 1024:
                    size_str = f" ({size / 1024:.1f} KB)"
                else:
                    size_str = ""
                console.print(f"  {entry}{size_str}")

        default_excludes = ".venv,venv,__pycache__,.git,node_modules,.mypy_cache,.pytest_cache,*.egg-info,.tox"
        exclude_input = Prompt.ask(
            "\n[bold cyan]Comma-separated patterns to exclude from upload (glob supported)[/bold cyan]",
            default=default_excludes,
        )
        exclude_patterns = [p.strip() for p in exclude_input.split(",") if p.strip()]

        min_containers, scaledown_window, persistence_label = _select_jupyter_persistence()

        local_dir_escaped = os.path.abspath(".").replace("\\", "/")
        workspace_volume = _workspace_volume_name(".")
        preset_name = _maybe_save_workload_preset(
            action="jupyter",
            profile=selected_profile,
            compute_spec=compute_spec,
            compute_label=compute_label,
            python_version=python_version,
            pip_section=pip_section,
            exclude_patterns=exclude_patterns,
        )
        script = (
            apply_base_image(JUPYTER_SCRIPT, base_image)
            .replace("{compute_spec}", compute_spec)
            .replace("{python_version}", python_version)
            .replace("{local_dir}", local_dir_escaped)
            .replace("{workspace_volume}", workspace_volume)
            .replace("{exclude_patterns}", repr(to_recursive_ignore(exclude_patterns)))
            .replace("{pip_section}", pip_section)
            .replace("{min_containers}", min_containers)
            .replace("{scaledown_window}", scaledown_window)
        )
        execute_modal_temp_script(
            script,
            f"Jupyter Lab on {compute_label} ({persistence_label})",
            deploy=True,
            session_metadata=_session_metadata(
                kind="jupyter",
                profile=selected_profile,
                compute_label=compute_label,
                python_version=python_version,
                workspace_volume=workspace_volume,
                local_dir=".",
                app_name="m-gpux-jupyter",
                preset=preset_name,
            ),
        )

    else:
        models = {
            "1": ("Qwen/Qwen2.5-1.5B-Instruct", "Tiny 1.5B — T4/L4 friendly, fast"),
            "2": ("Qwen/Qwen2.5-7B-Instruct", "7B — A10/A100, good quality"),
            "3": ("meta-llama/Llama-3.1-8B-Instruct", "Llama 8B — A10/A100"),
            "4": ("google/gemma-2-9b-it", "Gemma 9B — A10/A100"),
            "5": ("mistralai/Mistral-7B-Instruct-v0.3", "Mistral 7B — A10/A100"),
        }
        model_options = [(name, desc) for name, desc in models.values()]
        model_idx = arrow_select(model_options, title="Select model to serve", default=0)
        selected_model = list(models.values())[model_idx][0]

        script = (
            VLLM_SCRIPT.replace("{compute_spec}", compute_spec)
            .replace("{python_version}", python_version)
            .replace("{model_name}", selected_model)
            .replace("{tensor_parallel}", str(gpu_count))
        )

        console.print(
            Panel(
                f"[bold]After deploying, you'll get an OpenAI-compatible URL like:[/bold]\n"
                f"  https://<workspace>--m-gpux-vllm-serve.modal.run\n\n"
                f"[bold cyan]To connect OpenClaw, add to ~/.openclaw/openclaw.json:[/bold cyan]\n"
                f"  {{\n"
                f'    "agent": {{\n'
                f'      "model": "openai-compatible/{selected_model}"\n'
                f"    }},\n"
                f'    "providers": {{\n'
                f'      "openai-compatible": {{\n'
                f'        "baseUrl": "https://<workspace>--m-gpux-vllm-serve.modal.run/v1"\n'
                f"      }}\n"
                f"    }}\n"
                f"  }}\n\n"
                f"[dim]Replace <workspace> with your Modal workspace name.[/dim]\n"
                f"[dim]Use `modal deploy modal_runner.py` instead of `modal run` for persistent serving.[/dim]",
                title="OPENCLAW INTEGRATION",
                border_style="magenta",
            )
        )

        deploy_options = [
            ("deploy", "Persistent deployment (recommended for serving)"),
            ("run", "One-time run (stops when terminal closes)"),
        ]
        deploy_idx = arrow_select(deploy_options, title="Deploy mode", default=0)
        deploy_mode = deploy_options[deploy_idx][0]

        if deploy_mode == "deploy":
            script = script.replace("# __METRICS__", _METRICS_FUNCTIONS)
            runner_file = "modal_runner.py"
            with open(runner_file, "w", encoding="utf-8") as f:
                f.write(script)
            console.print(
                f"[dim]Wrote {runner_file}. Edit it before deploying if needed (set MGPUX_VERBOSE=1 to print the source).[/dim]"
            )
            if os.environ.get("MGPUX_VERBOSE", "").strip() in ("1", "true", "yes"):
                from rich.syntax import Syntax

                console.print(Syntax(script, "python", theme="monokai", line_numbers=True))

            choice = Prompt.ask("[bold cyan][Enter][/bold cyan] deploy  •  [bold cyan]c[/bold cyan] cancel", default="")
            if choice.strip().lower() in ("c", "cancel"):
                console.print("[yellow]Cancelled.[/yellow]")
                return

            console.print(f"[bold green]Deploying vLLM server with {selected_model} on {compute_label}...[/bold green]")
            try:
                result = subprocess.run(deploy_cmd(runner_file), env=modal_env(selected_profile))
                if result.returncode != 0:
                    console.print(f"[red]modal deploy failed (exit {result.returncode}).[/red]")
                    raise typer.Exit(result.returncode)
                console.print(
                    "\n[green]vLLM deployed. When done, stop with:[/green] [bold yellow]m-gpux stop[/bold yellow]"
                )
            except KeyboardInterrupt:
                console.print("\n[yellow]Interrupted.[/yellow]")
        else:
            execute_modal_temp_script(script, f"vLLM {selected_model} on {compute_label}")


# ─── Plugin registration ──────────────────────────────────────
from m_gpux.core.plugin import PluginBase as _PluginBase
from m_gpux.core.ignore import to_recursive_ignore


class HubPlugin(_PluginBase):
    name = "hub"
    help = "Launch JupyterLab or vLLM inference on Modal."
    rich_help_panel = "Compute Engine"

    def register(self, root_app):
        root_app.command(
            name=self.name,
            help=self.help,
            rich_help_panel=self.rich_help_panel,
        )(hub_main)
