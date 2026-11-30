import * as vscode from "vscode";
import { GPU_CATALOG, gpuDescription } from "./gpus";
import * as path from "path";
import * as fs from "fs";
import * as crypto from "crypto";
import { loadProfiles, switchProfile, getActiveProfile } from "./config";
import { launchModalScript } from "./sessionLauncher";

// ---------------------------------------------------------------------------
// GPU catalogue (mirrors CLI)
// ---------------------------------------------------------------------------
interface GpuOption {
  id: string;
  label: string;
  description: string;
}

const AVAILABLE_GPUS: GpuOption[] = GPU_CATALOG.map((g) => ({
  id: g.id, label: g.id, description: gpuDescription(g),
}));

const PYTHON_VERSIONS = [
  { label: "3.12", description: "Default, broadly compatible" },
  { label: "3.11", description: "Stable for older ML packages" },
  { label: "3.10", description: "Minimum supported by m-gpux" },
  { label: "3.13", description: "Newer runtime, package support may vary" },
  { label: "3.14", description: "Latest runtime, package support may vary" },
  { label: "Custom", description: "Type a Modal-supported Python version" },
];

// Turn user-facing exclude names into patterns Modal actually honours at every
// depth.
//
// Image.add_local_dir(ignore=[...]) uses dockerignore-style matching, which
// anchors a bare name to the root: "node_modules" excludes "./node_modules"
// but NOT "m-gpux-vscode/node_modules". That silently shipped every nested
// node_modules/.venv/__pycache__ into the workspace volume — in one real case
// 8,153 files / 144 MB, of which only ~213 files / 2 MB were actual work.
// Prefixing each name with a globstar matches at any depth (and still matches
// the root).
export function toRecursiveIgnore(patterns: string[]): string[] {
  const out = new Set<string>();
  for (const raw of patterns) {
    // Strip a leading "./" and any trailing slash — but never leading dots,
    // or dotfile excludes like ".venv" / ".git" would become "venv" / "git".
    const p = raw.trim().replace(/^(?:\.\/)+/, "").replace(/\/+$/, "");
    if (!p) { continue; }
    out.add(p.startsWith("**/") ? p : `**/${p}`);
  }
  return Array.from(out);
}

// ---------------------------------------------------------------------------
// Script templates (mirrors hub.py)
// ---------------------------------------------------------------------------
const METRICS_SNIPPET = `
import threading, subprocess, time, json, re

def _print_metrics():
    try:
        out = subprocess.check_output(["nvidia-smi","--query-gpu=name,driver_version,memory.total,memory.used,memory.free,utilization.gpu,temperature.gpu","--format=csv,noheader,nounits"], text=True)
        for line in out.strip().split("\\n"):
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 7:
                print(f"[GPU] {parts[0]} | Driver {parts[1]} | VRAM {parts[3]}/{parts[2]} MB ({parts[4]} free) | Util {parts[5]}% | Temp {parts[6]}°C")
    except Exception as e:
        print(f"[metrics] GPU info unavailable: {e}")
    try:
        with open("/proc/meminfo") as f:
            mi = {k.strip(): v.strip() for line in f for k, v in [line.split(":") ]}
        total = int(mi["MemTotal"].split()[0]) / 1048576
        avail = int(mi["MemAvailable"].split()[0]) / 1048576
        print(f"[SYS] RAM {total - avail:.1f}/{total:.1f} GB used | {avail:.1f} GB free")
    except Exception:
        pass

def _monitor_metrics(interval=30):
    def _loop():
        while True:
            time.sleep(interval)
            try:
                out = subprocess.check_output(["nvidia-smi","--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw","--format=csv,noheader,nounits"], text=True)
                for line in out.strip().split("\\n"):
                    p = [x.strip() for x in line.split(",")]
                    if len(p) >= 5:
                        print(f"[monitor] GPU util {p[0]}% | VRAM {p[1]}/{p[2]} MB | Temp {p[3]}°C | Power {p[4]}W")
            except Exception:
                pass
            try:
                with open("/proc/loadavg") as f:
                    load = f.read().split()[:3]
                print(f"[monitor] CPU load avg: {' '.join(load)}")
            except Exception:
                pass
    t = threading.Thread(target=_loop, daemon=True)
    t.start()
`;

// ---------------------------------------------------------------------------
// Container-side workspace sync
// ---------------------------------------------------------------------------
// The container used to commit() + reload() the volume every 5 seconds. On a
// real workspace that re-uploads multi-GB checkpoints over and over, which is
// slow and mostly pointless. Nothing syncs on a timer any more -- the user
// decides when, from inside the session:
//   - `msync`      push /workspace -> volume (in a notebook cell: !msync)
//   - `msync pull` pull volume -> /workspace (after a push from the extension)
// Modal still commits the volume once when the container exits.
export function syncHelperBlock(workspaceVolume: string): string {
  return `def _install_sync_helper():
    helper = """#!/usr/bin/env python3
import sys
import modal

vol = modal.Volume.from_name("${workspaceVolume}")
mode = (sys.argv[1:] or ["push"])[0]
if mode in ("pull", "down"):
    vol.reload()
    print("[sync] volume -> /workspace")
else:
    vol.commit()
    print("[sync] /workspace -> volume")
"""
    with open("/usr/local/bin/msync", "w") as f:
        f.write(helper)
    os.chmod("/usr/local/bin/msync", 0o755)
    print("[sync] manual sync only: run 'msync' to push, 'msync pull' to pull", flush=True)
`;
}

function jupyterScript(computeSpec: string, pythonVersion: string, localDir: string, pipSection: string, excludePatterns: string[], minContainers: number, scaledownWindow: string): string {
  const workspaceVolume = workspaceVolumeName(localDir);
  return `import modal
import subprocess
import time
import os
import threading

${METRICS_SNIPPET}

app = modal.App("m-gpux-jupyter")
workspace_volume = modal.Volume.from_name("${workspaceVolume}", create_if_missing=True)
image = (
    modal.Image.debian_slim(python_version="${pythonVersion}")
    ${pipSection}
    .pip_install(
        "jupyterlab>=4.2",
        "jupyter-server>=2.14",
        "ipywidgets",
        # Real-time collaboration keeps notebook + cell outputs in a CRDT
        # Y.Doc on the server. Reconnecting from a new browser tab resyncs
        # the live state (including in-progress cell output) instead of
        # loading a stale snapshot from disk.
        "jupyter-collaboration>=3.0",
    )
    .add_local_dir("${localDir}", remote_path="/workspace_seed", ignore=${JSON.stringify(toRecursiveIgnore(excludePatterns))})
)

MINUTE = 60
HOUR = 60 * MINUTE

def _prepare_workspace():
    os.makedirs("/workspace", exist_ok=True)
    # Local files should win on every launch, while remote-only outputs remain.
    subprocess.run(["cp", "-a", "/workspace_seed/.", "/workspace/"], check=False)
    workspace_volume.commit()

${syncHelperBlock(workspaceVolume)}
@app.function(
    image=image,
    ${computeSpec},
    timeout=24 * HOUR,
    scaledown_window=${scaledownWindow},
    min_containers=${minContainers},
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
            # Collaborative mode is enabled by installing jupyter-collaboration —
            # we just don't disable it. The flag below would be the kill-switch.
            # "--LabApp.collaborative=False",
        ],
        env={**os.environ, "JUPYTER_PLATFORM_DIRS": "1"},
    )
`;
}

function vllmScript(computeSpec: string, pythonVersion: string, modelName: string, tensorParallel: number): string {
  return `import modal
import subprocess

${METRICS_SNIPPET}

app = modal.App("m-gpux-vllm")

MODEL_NAME = "${modelName}"

vllm_image = (
    modal.Image.from_registry("nvidia/cuda:12.9.1-devel-ubuntu22.04", add_python="${pythonVersion}")
    .entrypoint([])
    .pip_install("vllm", "transformers", "hf-xet")
)

hf_cache = modal.Volume.from_name("m-gpux-hf-cache", create_if_missing=True)
vllm_cache = modal.Volume.from_name("m-gpux-vllm-cache", create_if_missing=True)

MINUTES = 60

@app.function(
    image=vllm_image,
    ${computeSpec},
    timeout=24 * 60 * MINUTES,
    scaledown_window=5 * MINUTES,
    volumes={
        "/root/.cache/huggingface": hf_cache,
        "/root/.cache/vllm": vllm_cache,
    },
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
        "--tensor-parallel-size", "${tensorParallel}",
    ]
    print("Starting vLLM:", " ".join(cmd))
    subprocess.Popen(" ".join(cmd), shell=True)
`;
}

function workspaceVolumeName(localDir: string): string {
  const normalized = path.resolve(localDir);
  const base = path.basename(normalized) || "workspace";
  const slug = base
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 32) || "workspace";
  const digest = crypto.createHash("sha1").update(normalized).digest("hex").slice(0, 10);
  return `m-gpux-workspace-${slug}-${digest}`;
}

// ---------------------------------------------------------------------------
// Wizard
// ---------------------------------------------------------------------------
/** `presetAction` skips the "Choose Application" step (e.g. the notebook kernel picker asks for Jupyter). */
export async function runHubWizard(presetAction?: "jupyter" | "vllm"): Promise<void> {
  // Step 0: Select profile
  const profiles = loadProfiles();
  if (profiles.length === 0) {
    const action = await vscode.window.showWarningMessage(
      "No Modal accounts configured.",
      "Add Account"
    );
    if (action === "Add Account") {
      vscode.commands.executeCommand("mgpux.addAccount");
    }
    return;
  }

  const profileItems: vscode.QuickPickItem[] = [
    {
      label: "$(sparkle) AUTO",
      description: "Smart pick — most credit remaining",
      detail: "Automatically selects the best profile",
    },
    ...profiles.map((p) => ({
      label: p.active ? `$(check) ${p.name}` : `$(person) ${p.name}`,
      description: p.active ? "Active" : "",
      detail: `Token: ${p.token_id.substring(0, 8)}...`,
    })),
  ];

  let selectedProfileName: string;

  if (profiles.length === 1) {
    selectedProfileName = profiles[0].name;
  } else {
    const profilePick = await vscode.window.showQuickPick(profileItems, {
      title: "M-GPUX Hub — Step 1/5: Select Workspace",
      placeHolder: "Choose a Modal profile or AUTO for smart selection",
    });
    if (!profilePick) { return; }

    if (profilePick.label.includes("AUTO")) {
      // For AUTO, just use the active profile (full balance check requires Modal SDK)
      const active = getActiveProfile();
      if (!active) {
        vscode.window.showErrorMessage("No active profile found.");
        return;
      }
      selectedProfileName = active.name;
      vscode.window.showInformationMessage(`Auto-selected profile: ${selectedProfileName}`);
    } else {
      selectedProfileName = profilePick.label.replace(/^\$\([^)]+\)\s*/, "");
    }
  }

  // Activate selected profile
  switchProfile(selectedProfileName);

  // Step 2: Choose action FIRST so we know whether GPU is required (vLLM).
  const actionPick = presetAction ? { action: presetAction } : await vscode.window.showQuickPick(
    [
      {
        label: "$(notebook) Jupyter Lab",
        description: "Interactive notebook with auto-tunneling",
        action: "jupyter" as const,
      },
      {
        label: "$(server) vLLM Inference Server",
        description: "OpenAI-compatible LLM API endpoint (GPU only)",
        action: "vllm" as const,
      },
    ],
    {
      title: "M-GPUX Hub — Step 2/5: Choose Application",
      placeHolder: "What do you want to run?",
    }
  );
  if (!actionPick) { return; }
  const action = actionPick.action;

  // Step 3: Compute type — vLLM is GPU-only, everything else can run on CPU.
  let computeSpec: string;
  let computeLabel: string;
  let gpuCount = 1; // GPUs per container; >1 enables tensor parallelism / large models.
  if (action === "vllm") {
    const gpuPick = await pickGpu("M-GPUX Hub — Step 3/5: Choose GPU");
    if (!gpuPick) { return; }
    const count = await pickGpuCount();
    if (count === undefined) { return; }
    gpuCount = count;
    computeSpec = gpuCount > 1 ? `gpu="${gpuPick}:${gpuCount}"` : `gpu="${gpuPick}"`;
    computeLabel = gpuCount > 1 ? `${gpuPick} x${gpuCount}` : gpuPick;
  } else {
    const typePick = await vscode.window.showQuickPick(
      [
        { label: "$(symbol-misc) GPU",      description: "NVIDIA accelerator (T4 / L4 / A100 / H100 …)", value: "gpu" as const },
        { label: "$(circuit-board) CPU",    description: "CPU-only — much cheaper for non-GPU workloads", value: "cpu" as const },
      ],
      { title: "M-GPUX Hub — Step 3/5: Choose Compute Type" }
    );
    if (!typePick) { return; }
    if ((typePick as any).value === "cpu") {
      const cpuPick = await pickCpu();
      if (!cpuPick) { return; }
      computeSpec = cpuPick.spec;
      computeLabel = cpuPick.label;
    } else {
      const gpuPick = await pickGpu("M-GPUX Hub — Choose GPU");
      if (!gpuPick) { return; }
      const count = await pickGpuCount();
      if (count === undefined) { return; }
      gpuCount = count;
      computeSpec = gpuCount > 1 ? `gpu="${gpuPick}:${gpuCount}"` : `gpu="${gpuPick}"`;
      computeLabel = gpuCount > 1 ? `${gpuPick} x${gpuCount}` : gpuPick;
    }
  }
  // Step 3: Select Python version
  const pythonVersion = await pickPythonVersion();
  if (!pythonVersion) { return; }

  // Get workspace directory
  const workspaceFolder = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath;
  if (!workspaceFolder) {
    vscode.window.showErrorMessage("No workspace folder open. Please open a folder first.");
    return;
  }
  const localDir = workspaceFolder.replace(/\\/g, "/");

  // Default exclude patterns
  const defaultExcludes = [
    ".venv", "venv", "__pycache__", ".git", "node_modules",
    ".mypy_cache", ".pytest_cache", "*.egg-info", ".tox",
  ];

  let scriptContent: string;
  switch (action) {
    case "jupyter": {
      const pipSection = await askPipSection(localDir);
      const excludes = await askExcludePatterns(defaultExcludes);
      if (!excludes) { return; }
      const persistence = await pickJupyterPersistence();
      if (!persistence) { return; }
      scriptContent = jupyterScript(computeSpec, pythonVersion, localDir, pipSection, excludes, persistence.minContainers, persistence.scaledownWindow);
      break;
    }
    case "vllm": {
      const model = await pickVllmModel();
      if (!model) { return; }
      // computeSpec is guaranteed GPU-shape here (e.g. gpu="H100:2"); reuse it
      // directly and run vLLM with tensor parallelism across the chosen GPUs.
      scriptContent = vllmScript(computeSpec, pythonVersion, model, gpuCount);
      break;
    }
  }

  await launchModalScript({
    scriptContent,
    cwd: localDir,
    kind: action,
    computeLabel,
    profile: selectedProfileName,
    workspaceVolume: action === "jupyter" ? workspaceVolumeName(localDir) : undefined,
  });
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

const AVAILABLE_CPUS = [
  { label: "CPU 1c / 0.5GB",  cores: 1,  memory: 512,   description: "Smallest — quick scripts" },
  { label: "CPU 2c / 1GB",    cores: 2,  memory: 1024,  description: "Light tasks" },
  { label: "CPU 4c / 2GB",    cores: 4,  memory: 2048,  description: "Balanced default" },
  { label: "CPU 8c / 4GB",    cores: 8,  memory: 4096,  description: "Bigger workloads" },
  { label: "CPU 16c / 8GB",   cores: 16, memory: 8192,  description: "Heavier preprocessing" },
  { label: "CPU 32c / 16GB",  cores: 32, memory: 16384, description: "Max single-container" },
];

async function pickGpu(title: string): Promise<string | undefined> {
  const pick = await vscode.window.showQuickPick(
    AVAILABLE_GPUS.map((g) => ({ label: g.label, description: g.description, id: g.id })),
    { title, placeHolder: "Select an NVIDIA GPU accelerator" }
  );
  return pick?.label;
}

async function pickGpuCount(): Promise<number | undefined> {
  // Modal pins multiple GPUs to one container via `gpu="<type>:<count>"`.
  const input = await vscode.window.showInputBox({
    title: "M-GPUX Hub — Number of GPUs",
    value: "1",
    prompt: "How many GPUs to attach to the container? (1–8). Multiple GPUs enable tensor parallelism / larger models.",
    validateInput: (value) => {
      const n = Number(value.trim());
      return Number.isInteger(n) && n >= 1 && n <= 8
        ? undefined
        : "Enter a whole number between 1 and 8";
    },
  });
  if (input === undefined) { return undefined; }
  return Number(input.trim());
}

async function pickJupyterPersistence(): Promise<{ minContainers: number; scaledownWindow: string; label: string } | undefined> {
  // Keep-warm pins one container so a long-running kernel survives browser
  // disconnects; idle modes scale to zero after a quiet period to save cost.
  const pick = await vscode.window.showQuickPick(
    [
      { label: "$(pin) Keep-warm (always on)", description: "Pin one container — long jobs survive disconnects. Costs run until you stop.", min: 1, win: "60 * MINUTE", id: "keep-warm" },
      { label: "$(clock) Idle 1 hour", description: "Scale to zero after 1h with no activity (balanced).", min: 0, win: "60 * MINUTE", id: "idle-1h" },
      { label: "$(watch) Idle 15 minutes", description: "Scale to zero quickly when idle (cheapest).", min: 0, win: "15 * MINUTE", id: "idle-15m" },
    ],
    {
      title: "M-GPUX Hub — Notebook Session Persistence",
      placeHolder: "How long should the kernel stay alive when no browser is connected?",
    }
  );
  if (!pick) { return undefined; }
  return { minContainers: (pick as any).min, scaledownWindow: (pick as any).win, label: (pick as any).id };
}

async function pickCpu(): Promise<{ spec: string; label: string } | undefined> {
  const pick = await vscode.window.showQuickPick(
    AVAILABLE_CPUS.map((c) => ({ label: c.label, description: c.description, cores: c.cores, memory: c.memory })),
    { title: "M-GPUX Hub — Select CPU", placeHolder: "Cores / memory" }
  );
  if (!pick) { return undefined; }
  return { spec: `cpu=${pick.cores}, memory=${pick.memory}`, label: pick.label };
}

async function pickPythonVersion(): Promise<string | undefined> {
  const pick = await vscode.window.showQuickPick(PYTHON_VERSIONS, {
    title: "M-GPUX Hub — Step 4/5: Choose Python Version",
    placeHolder: "Select the Python runtime for the Modal image",
  });
  if (!pick) { return undefined; }
  if (pick.label !== "Custom") {
    return pick.label;
  }

  const custom = await vscode.window.showInputBox({
    title: "Custom Python version",
    value: "3.12",
    prompt: "Enter a Modal-supported Python version, for example 3.12 or 3.13",
    validateInput: (value) => /^\d+\.\d+$/.test(value.trim())
      ? undefined
      : "Use a version like 3.12 or 3.13",
  });
  return custom?.trim();
}

async function askPipSection(localDir: string): Promise<string> {
  const reqPath = path.join(localDir, "requirements.txt");
  if (fs.existsSync(reqPath)) {
    const use = await vscode.window.showQuickPick(
      [
        { label: "$(check) Yes", description: "Install from requirements.txt", value: true },
        { label: "$(x) No", description: "Use default packages (torch, numpy, pandas)", value: false },
      ],
      { title: "Found requirements.txt — use it?" }
    );
    if (use && (use as any).value) {
      const escaped = reqPath.replace(/\\/g, "/");
      return `.pip_install_from_requirements("${escaped}")`;
    }
  }
  return '.pip_install(\n    "torch", "numpy", "pandas"\n)';
}

async function askExcludePatterns(defaults: string[]): Promise<string[] | undefined> {
  const input = await vscode.window.showInputBox({
    title: "Exclude patterns (comma-separated)",
    value: defaults.join(", "),
    prompt: "Glob patterns to exclude from upload to the container",
  });
  if (input === undefined) { return undefined; }
  return input.split(",").map((s) => s.trim()).filter(Boolean);
}

async function pickVllmModel(): Promise<string | undefined> {
  const models = [
    { label: "Qwen/Qwen2.5-1.5B-Instruct", description: "Tiny 1.5B — T4/L4 friendly, fast" },
    { label: "Qwen/Qwen2.5-7B-Instruct", description: "7B — A10/A100, good quality" },
    { label: "meta-llama/Llama-3.1-8B-Instruct", description: "Llama 8B — A10/A100" },
    { label: "google/gemma-2-9b-it", description: "Gemma 9B — A10/A100" },
    { label: "mistralai/Mistral-7B-Instruct-v0.3", description: "Mistral 7B — A10/A100" },
  ];
  const pick = await vscode.window.showQuickPick(models, {
    title: "Select model to serve",
    placeHolder: "Choose an LLM model",
  });
  return pick?.label;
}
