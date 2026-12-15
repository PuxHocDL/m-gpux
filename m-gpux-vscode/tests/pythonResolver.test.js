const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { execFileSync } = require("node:child_process");
const { test } = require("node:test");
const { loadSource } = require("./helpers");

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

test("launch stops before creating a session when shared setup is cancelled or incomplete", async () => {
  let setupCalls = 0;
  const { launchModalScript } = loadSource("sessionLauncher", {
    vscode: {},
    fs: { writeFileSync: () => assert.fail("must not write a runner without Modal") },
    "./sessionStore": {},
    "./modalCli": {},
    "./liveSync": {},
    "./config": {},
    "./cliBootstrap": { ensureModalPython: async () => { setupCalls++; return undefined; } },
  });
  await launchModalScript({ cwd: "missing-workspace", scriptContent: "", preview: false });
  assert.equal(setupCalls, 1);
});

test("launch continues to preview after shared setup succeeds", async () => {
  let written = "";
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
    "./cliBootstrap": { ensureModalPython: async () => ({ hasModal: true }) },
  });
  await launchModalScript({ cwd: "workspace", scriptContent: "# runner", kind: "jupyter", computeLabel: "CPU" });
  assert.equal(written, "# runner");
});
