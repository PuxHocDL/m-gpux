# Getting Started

This guide gets you from zero to running GPU workloads on Modal in a few minutes.

## Prerequisites

| Requirement | Why |
|---|---|
| Python 3.10+ | Runtime for the CLI |
| Modal account | You need `token_id` and `token_secret` from [modal.com/settings](https://modal.com/settings) |
| `modal` CLI | Version 1.6.4 or newer, installed with `m-gpux` |

## Install

### From PyPI

```bash
pip install m-gpux
```

### From source

```bash
git clone https://github.com/PuxHocDL/m-gpux.git
cd m-gpux
pip install -e .
```

Verify the install:

```bash
m-gpux --help
```

## Step 1: Add your first profile

```bash
m-gpux account add
```

You will be prompted for:

| Field | Description | Where to find it |
|---|---|---|
| **Profile name** | A label like `personal` or `work` | You choose this |
| **Token ID** | Modal API token ID | [modal.com/settings](https://modal.com/settings) -> API Tokens |
| **Token Secret** | Modal API token secret | Same page -> API Tokens, shown once at creation |

Profiles are stored in `~/.modal.toml`. You can add as many as you need.

## Step 2: Verify your profiles

```bash
m-gpux account list
```

You will see a table of all configured profiles, with the active one marked.

## Step 3: Launch a GPU session

For a persistent remote devbox:

```bash
m-gpux dev
```

For the full wizard:

```bash
m-gpux hub
```

The interactive hub walks you through:

1. Select a profile
2. Pick a GPU
3. Pick an action: Jupyter Lab or vLLM inference
4. Review the generated `modal_runner.py`
5. Press Enter to launch, or edit the script first

!!! info "What happens under the hood"
    The hub generates a Modal deployment script (`modal_runner.py`) with your chosen GPU and action, then runs it with Modal. The script is fully editable, so you can add pip packages, change timeouts, or customize the container image before launch.

!!! tip "Tracked sessions"
    Detached dev and Hub sessions are tracked locally. Use `m-gpux sessions list` to find them, `m-gpux sessions pull <id>` to recover files, and `m-gpux sessions stop <id>` to release compute.

## Step 4. Run a project task

From a repository with a Python entry point, create `mgpux.toml` and run the task it declares:

```bash
m-gpux init
m-gpux up
m-gpux runs list
```

See [Projects & Run Anywhere](projects.md) for task settings, outputs, and CI setup.

## Step 5. Check your costs

```bash
m-gpux billing usage --days 30 --all
```

This aggregates usage across all your configured profiles for the last 30 days.

To open the Modal billing dashboard in your browser:

```bash
m-gpux billing open
```

## Step 6. Deploy an LLM API

Turn any HuggingFace model into a production OpenAI-compatible API with authentication.

### 1. Create an API key

```bash
m-gpux serve keys create --name my-key
```

This generates a `sk-mgpux-...` key and stores it in `~/.m-gpux/api_keys.json`.

### 2. Deploy with the interactive wizard

```bash
m-gpux serve deploy
```

The wizard guides you through model choice, GPU, context length, engine tuning, keep-warm behavior, and API key selection.

### 3. Test your endpoint

```bash
curl https://<workspace>--m-gpux-llm-api-serve.modal.run/health
```

### 4. Stop when done

```bash
m-gpux serve stop
m-gpux stop --all
```

## Typical daily workflow

```text
Morning
  m-gpux account switch work
  m-gpux hub
  ... train / experiment ...

Afternoon
  m-gpux up train
  m-gpux serve deploy

Evening
  m-gpux stop --all
  m-gpux billing usage --days 1 --all
```
