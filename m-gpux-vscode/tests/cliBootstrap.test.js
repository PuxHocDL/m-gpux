const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { EventEmitter } = require("node:events");
const { test } = require("node:test");
const { loadSource } = require("./helpers");

function bootstrap(t, options = {}) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "mgpux-setup-"));
  const pathKey = Object.keys(process.env).find((key) => key.toLowerCase() === "path");
  const savedPath = process.env[pathKey];
  t.after(() => { process.env[pathKey] = savedPath; fs.rmSync(root, { recursive: true, force: true }); });
  const bin = path.join(root, "cli", process.platform === "win32" ? "Scripts" : "bin");
  const managedPython = path.join(bin, process.platform === "win32" ? "python.exe" : "python");
  const managedCli = path.join(bin, process.platform === "win32" ? "m-gpux.exe" : "m-gpux");
  const wheel = path.join(root, "resources", "cli", "m_gpux-4.1.1-py3-none-any.whl");
  const touch = (file) => {
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(file, "");
    fs.chmodSync(file, 0o755);
  };
  touch(wheel);
  const versions = new Map();
  if (options.managedVersion) {
    touch(managedPython); touch(managedCli);
    versions.set(managedCli, options.managedVersion);
  }
  const calls = [];
  const prompts = [];
  const errors = [];
  const pythonSelections = [];
  const refreshed = [];
  const nonExecutable = new Set();
  let selectedPython;
  let pipFails = options.pipFails;
  const cli = loadSource("cliBootstrap", {
    fs: { ...fs, accessSync: (file, mode) => {
      if (nonExecutable.has(file)) { throw new Error("EACCES"); }
      fs.accessSync(file, mode);
    } },
    vscode: {
      workspace: {
        getConfiguration: () => ({ get: (key) => key === "cliPath" ? options.cliPath : "" }),
        onDidChangeConfiguration: () => ({ dispose() {} }),
      },
      window: {
        createOutputChannel: () => ({ append() {}, appendLine() {}, clear() {}, show() {} }),
        withProgress: (_options, task) => task({ report() {} }),
        showWarningMessage: async (message, ...choices) => {
          prompts.push(message);
          await new Promise(setImmediate);
          return options.cancel ? undefined : choices[0];
        },
        showInformationMessage: async (message, ...choices) => {
          if (!choices.length) { return undefined; }
          prompts.push(message);
          await new Promise(setImmediate);
          return options.cancel ? undefined : choices[0];
        },
        showErrorMessage: async (message) => { errors.push(message); },
      },
      ProgressLocation: { Notification: 15 },
    },
    "./pythonResolver": {
      resolveBootstrapPython: async () => {
        if (options.bootstrapProbe) { return options.bootstrapProbe(); }
        if (options.bootstrapError) { throw new Error("Python probe failed"); }
        return { cmd: "system-python", args: [], version: "3.12.0" };
      },
      setManagedPythonPath: (value) => { selectedPython = value; pythonSelections.push(value); },
      resolvePython: async (force) => {
        refreshed.push(force);
        return selectedPython ? { cmd: selectedPython, args: [], version: "3.12.0", hasModal: true } : undefined;
      },
    },
    child_process: {
      spawn(cmd, args) {
        calls.push({ cmd, args });
        const child = new EventEmitter();
        child.stdout = new EventEmitter(); child.stderr = new EventEmitter(); child.kill = () => {};
        process.nextTick(() => {
          if (args[0] === "--version") {
            const version = versions.get(cmd);
            if (version) { child.stdout.emit("data", Buffer.from(`m-gpux ${version}\n`)); }
            child.emit("close", version ? 0 : 1);
          } else if (args.includes("venv")) {
            touch(managedPython);
            child.emit("close", 0);
          } else {
            if (!pipFails) { touch(managedCli); versions.set(managedCli, "4.1.1"); }
            child.emit("close", pipFails ? 1 : 0);
          }
        });
        return child;
      },
    },
  });
  const state = new Map();
  cli.initializeCliBootstrap({
    extension: { packageJSON: { version: "4.1.1" } }, globalStorageUri: { fsPath: root },
    asAbsolutePath: (relative) => path.join(root, relative), subscriptions: [],
    globalState: { get: (key) => state.get(key), update: async (key, value) => state.set(key, value) },
  });
  return { cli, root, managedPython, managedCli, versions, touch, calls, prompts, errors, pythonSelections, refreshed, nonExecutable,
    retry: () => { pipFails = false; } };
}

test("simultaneous features share a single setup prompt and install both tools", async (t) => {
  const b = bootstrap(t);
  assert.deepEqual(await Promise.all([b.cli.ensureMgpuxCli("Projects"), b.cli.ensureMgpuxCli("Dev box")]), [true, true]);
  assert.equal(b.prompts.length, 1);
  assert.equal(b.calls.filter((call) => call.args.includes("venv")).length, 1);
  assert.equal(await b.cli.resolveMgpuxCli(), b.managedCli);
  assert.equal(b.pythonSelections.at(-1), b.managedPython);
});

test("an existing private environment upgrades without another installation prompt", async (t) => {
  const b = bootstrap(t, { managedVersion: "4.1.0", cancel: true });
  assert.equal(await b.cli.ensureMgpuxCli("Projects"), true);
  assert.equal(b.prompts.length, 0);
  assert.equal(b.versions.get(b.managedCli), "4.1.1");
});

test("the startup offer reuses setup in progress for a feature", async (t) => {
  const b = bootstrap(t);
  await Promise.all([b.cli.ensureMgpuxCli("Projects"), b.cli.offerCliSetupIfMissing()]);
  assert.equal(b.prompts.length, 1);
});

test("cancelling setup starts no installer", async (t) => {
  const b = bootstrap(t, { cancel: true });
  assert.equal(await b.cli.ensureMgpuxCli("Projects"), false);
  assert.equal(b.calls.some((call) => call.args.includes("pip") || call.args.includes("venv")), false);
});

test("a failed install is reported and can be retried", async (t) => {
  const b = bootstrap(t, { pipFails: true });
  assert.equal(await b.cli.ensureMgpuxCli("Projects"), false);
  assert.equal(b.errors.length, 1);
  b.retry();
  assert.equal(await b.cli.ensureMgpuxCli("Projects"), true);
});

test("unexpected setup errors are reported without rejecting the user action", async (t) => {
  const b = bootstrap(t, { bootstrapError: true });
  assert.equal(await b.cli.ensureMgpuxCli("Projects"), false);
  assert.equal(b.errors.length, 1);
  assert.match(b.errors[0], /setup.*failed/i);
});

test("actions waiting on explicit setup receive the same handled failure", async (t) => {
  let rejectProbe;
  let signalStarted;
  const started = new Promise((resolve) => { signalStarted = resolve; });
  const b = bootstrap(t, { bootstrapProbe: () => {
    signalStarted();
    return new Promise((_resolve, reject) => { rejectProbe = reject; });
  } });
  const owner = b.cli.setupMgpuxCli();
  await started;
  const waiter = b.cli.ensureMgpuxCli("Projects");
  rejectProbe(new Error("Probe unavailable"));
  assert.deepEqual(await Promise.allSettled([owner, waiter]), [
    { status: "fulfilled", value: false }, { status: "fulfilled", value: false },
  ]);
  assert.equal(b.errors.length, 1);
});

test("a configured CLI selects its sibling Python instead of the private Python", async (t) => {
  const options = { managedVersion: "4.1.1" };
  const b = bootstrap(t, options);
  const externalBin = path.join(b.root, "external", "bin");
  const externalCli = path.join(externalBin, process.platform === "win32" ? "m-gpux.exe" : "m-gpux");
  const externalPython = path.join(externalBin, process.platform === "win32" ? "python.exe" : "python");
  b.touch(externalCli); b.touch(externalPython); b.versions.set(externalCli, "4.1.1");
  options.cliPath = externalCli;
  assert.equal(await b.cli.resolveMgpuxCli(), externalCli);
  assert.equal(b.pythonSelections.at(-1), externalPython);
});

test("a CLI found on PATH also selects the Python alongside it", async (t) => {
  const b = bootstrap(t);
  const externalBin = path.join(b.root, "external", "bin");
  const externalCli = path.join(externalBin, process.platform === "win32" ? "m-gpux.exe" : "m-gpux");
  const externalPython = path.join(externalBin, process.platform === "win32" ? "python.exe" : "python");
  b.touch(externalCli); b.touch(externalPython);
  b.versions.set("m-gpux", "4.1.1"); b.versions.set(externalCli, "4.1.1");
  const key = Object.keys(process.env).find((key) => key.toLowerCase() === "path");
  process.env[key] = externalBin;
  assert.equal(await b.cli.resolveMgpuxCli(), externalCli);
  assert.equal(b.pythonSelections.at(-1), externalPython);
});

test("PATH discovery skips files that cannot be executed", async (t) => {
  const b = bootstrap(t);
  const name = process.platform === "win32" ? "m-gpux.exe" : "m-gpux";
  const blocked = path.join(b.root, "blocked", name);
  const allowed = path.join(b.root, "allowed", name);
  b.touch(blocked); b.touch(allowed); b.nonExecutable.add(blocked);
  b.versions.set("m-gpux", "4.1.1"); b.versions.set(allowed, "4.1.1");
  const key = Object.keys(process.env).find((key) => key.toLowerCase() === "path");
  process.env[key] = [path.dirname(blocked), path.dirname(allowed)].join(path.delimiter);
  assert.equal(await b.cli.resolveMgpuxCli(), allowed);
});

test("a global Windows CLI in Scripts selects Python from its parent directory", { skip: process.platform !== "win32" }, async (t) => {
  const options = { managedVersion: "4.1.1" };
  const b = bootstrap(t, options);
  const externalPython = path.join(b.root, "Python312", "python.exe");
  const externalCli = path.join(b.root, "Python312", "Scripts", "m-gpux.exe");
  b.touch(externalCli); b.touch(externalPython); b.versions.set(externalCli, "4.1.1");
  options.cliPath = externalCli;
  assert.equal(await b.cli.resolveMgpuxCli(), externalCli);
  assert.equal(b.pythonSelections.at(-1), externalPython);
});

test("Modal setup installs the shared tools and refreshes Python discovery", async (t) => {
  const b = bootstrap(t);
  const py = await b.cli.ensureModalPython("Workspace sync");
  assert.equal(py.cmd, b.managedPython);
  assert.equal(py.hasModal, true);
  assert.equal(b.prompts.length, 1);
  assert.equal(b.refreshed.at(-1), true);
});
