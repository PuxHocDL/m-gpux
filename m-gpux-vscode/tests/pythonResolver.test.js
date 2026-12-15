const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const Module = require("node:module");
const { execFileSync } = require("node:child_process");
const { test } = require("node:test");
const ts = require("typescript");

function loadSource(name, overrides) {
  const filename = path.resolve(__dirname, "../src", `${name}.ts`);
  const loaded = new Module(filename, module);
  loaded.filename = filename;
  loaded.paths = module.paths;
  loaded.require = (id) => Object.hasOwn(overrides, id) ? overrides[id] : require(id);
  loaded._compile(ts.transpileModule(fs.readFileSync(filename, "utf8"), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2021 },
  }).outputText, filename);
  return loaded.exports;
}

function resolver(configured, interpreters) {
  return loadSource("pythonResolver", {
    vscode: { workspace: { getConfiguration: () => ({ get: () => configured }) } },
    child_process: {
      execFile(cmd, _args, _opts, callback) {
        const modal = interpreters[cmd];
        callback(modal === undefined ? new Error("ENOENT") : null,
          JSON.stringify({ v: "3.12.0", modal: modal ? "1.6.4" : null }));
      },
    },
  });
}

test("a configured Python without Modal does not hide the managed interpreter", async () => {
  const py = resolver("project-python", { "project-python": false, "managed-python": true });
  py.setManagedPythonPath("managed-python");
  assert.equal((await py.resolvePython()).cmd, "managed-python");
});

test("a configured Python with Modal keeps priority", async () => {
  const py = resolver("project-python", { "project-python": true, "managed-python": true });
  py.setManagedPythonPath("managed-python");
  assert.equal((await py.resolvePython()).cmd, "project-python");
});

test("discovery continues to PATH when the configured Python lacks Modal", async () => {
  const py = resolver("project-python", { "project-python": false, python: true });
  assert.equal((await py.resolvePython()).cmd, "python");
});

test("a usable configured Python is retained when no interpreter has Modal", async () => {
  const py = resolver("project-python", { "project-python": false, python: false });
  const found = await py.resolvePython();
  assert.equal(found.cmd, "project-python");
  assert.equal(found.hasModal, false);
});

test("probing ignores workspace modules that shadow installed packages", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "mgpux-probe-"));
  try {
    const installed = path.join(root, "installed");
    fs.mkdirSync(installed);
    fs.writeFileSync(path.join(installed, "modal.py"), '__version__ = "1.6.4"\n');
    fs.writeFileSync(path.join(root, "modal.py"), 'raise RuntimeError("workspace shadow")\n');
    const py = loadSource("pythonResolver", {
      vscode: { workspace: { getConfiguration: () => ({ get: () => "fixture-python" }) } },
      child_process: {
        execFile(cmd, args, _opts, callback) {
          if (cmd !== "fixture-python") { callback(new Error("ENOENT"), ""); return; }
          try {
            callback(null, execFileSync("python", args, {
              cwd: root, encoding: "utf8", env: { ...process.env, PYTHONPATH: installed },
            }));
          } catch (error) { callback(error, ""); }
        },
      },
    });
    assert.equal((await py.resolvePython()).hasModal, true);
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test("launch stops before creating a session when CLI setup is cancelled or incomplete", async (t) => {
  for (const installed of [false, true]) {
    await t.test(`setup returned ${installed}`, async () => {
      let setupCalls = 0;
      const errors = [];
      const { launchModalScript } = loadSource("sessionLauncher", {
        vscode: { window: { showErrorMessage: (message) => errors.push(message) } },
        fs: { writeFileSync: () => assert.fail("must not write a runner without Modal") },
        "./sessionStore": {},
        "./modalCli": {},
        "./liveSync": {},
        "./config": {},
        "./pythonResolver": { resolvePython: async () => ({ hasModal: false }) },
        "./cliBootstrap": { ensureMgpuxCli: async () => { setupCalls++; return installed; } },
      });
      await launchModalScript({ cwd: "missing-workspace", scriptContent: "", preview: false });
      assert.equal(setupCalls, 1);
      assert.equal(errors.length, installed ? 1 : 0);
      if (installed) { assert.match(errors[0], /Modal.*mgpux\.pythonPath/); }
    });
  }
});

test("launch refreshes Python discovery after setup before continuing to preview", async () => {
  let written = "";
  let setupDone = false;
  const { launchModalScript } = loadSource("sessionLauncher", {
    vscode: {
      workspace: { openTextDocument: async () => ({}) },
      window: { showTextDocument: async () => {}, showInformationMessage: async () => "Cancel" },
    },
    fs: { writeFileSync: (_file, content) => { written = content; } },
    "./sessionStore": {},
    "./modalCli": {},
    "./liveSync": {},
    "./config": {},
    "./pythonResolver": { resolvePython: async (force) => ({ hasModal: setupDone && force === true }) },
    "./cliBootstrap": { ensureMgpuxCli: async () => { setupDone = true; return true; } },
  });
  await launchModalScript({ cwd: "workspace", scriptContent: "# runner", kind: "jupyter", computeLabel: "CPU" });
  assert.equal(written, "# runner");
});
