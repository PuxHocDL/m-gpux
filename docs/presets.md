# Workload Presets

Presets save your Jupyter Lab launch settings so you can reuse them across sessions.

```bash
m-gpux preset create
m-gpux preset run rl-a100
```

The Hub also offers to save a preset after you configure a Jupyter Lab session.

## What A Preset Stores

A preset can store:

- Modal profile
- compute configuration
- pip dependency setup
- upload exclude patterns

Presets are stored locally in:

```text
~/.m-gpux/presets.json
```

## Commands

```bash
m-gpux preset list
m-gpux preset show <name>
m-gpux preset run <name>
m-gpux preset delete <name>
```

## Example

Create a preset:

```bash
m-gpux preset create
```

Run it from any project folder:

```bash
m-gpux preset run rl-a100
```
