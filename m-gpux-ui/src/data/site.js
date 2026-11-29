export const STATS = [
  { value: "TOML", suffix: "", label: "Project tasks", hint: "configure once, run from CLI or CI" },
  { value: "SSH", suffix: "", label: "Dev box access", hint: "terminal or VS Code Remote" },
  { value: "GPU", suffix: "", label: "Notebook kernels", hint: "Jupyter Lab or VS Code" },
  { value: 0, suffix: "", label: "Idle compute", hint: "pause, snapshot, scale down" },
];

export const FEATURES = [
  {
    icon: "Cpu",
    eyebrow: "launch",
    title: "A guided GPU Hub",
    body: "Pick compute, runtime and workload. m-gpux writes the Modal app, launches it, captures the URL and tracks the session.",
    metric: "14 GPU targets",
    visual: "hub",
    wide: true,
  },
  {
    icon: "Box",
    eyebrow: "develop",
    title: "Dev boxes that can sleep",
    body: "SSH or open VS Code Remote, snapshot the whole filesystem, stop compute billing and resume exactly where you left off.",
    metric: "pause → resume",
    visual: "lifecycle",
  },
  {
    icon: "PanelLeft",
    eyebrow: "editor",
    title: "VS Code, zero CLI setup",
    body: "The extension carries a matching CLI wheel and can install it into a private environment on first use.",
    metric: "managed CLI",
    visual: "managed",
  },
  {
    icon: "Activity",
    eyebrow: "run",
    title: "Repeatable project tasks",
    body: "Define commands, GPUs and dependencies in mgpux.toml. Run the same task from your machine or CI with output and cost recorded.",
    metric: "mgpux.toml",
    visual: "projects",
    wide: true,
  },
  {
    icon: "Sparkles",
    eyebrow: "serve",
    title: "Serve your models",
    body: "Deploy authenticated OpenAI-compatible endpoints with vLLM, streaming and metrics.",
    metric: "one persistent URL",
    visual: "serve",
  },
  {
    icon: "Gauge",
    eyebrow: "govern",
    title: "Profiles, budgets, visibility",
    body: "Pin every process to the right profile, aggregate billing, set monthly budgets and stop workloads without losing context.",
    metric: "multi-profile",
    visual: "billing",
  },
];

export const RUNTIMES = ["3.10", "3.11", "3.12", "3.13", "3.14", "custom"];

export const GPUS = ["T4", "L4", "A10", "L40S", "A100", "H100", "H200", "B200", "B300", "CPU"];
