const assert = require("node:assert/strict");
const { test } = require("node:test");
const { loadSource } = require("./helpers");

test("background sync never prompts for setup when Modal is unavailable", async () => {
  const { runVolumeSync } = loadSource("volumeSync", {
    vscode: {},
    "./pythonResolver": { resolvePython: async () => undefined },
    "./cliBootstrap": { ensureModalPython: () => assert.fail("background work must not prompt") },
    child_process: { execFile: () => assert.fail("no subprocess without Modal") },
  });
  await assert.rejects(runVolumeSync({ mode: "pull" }), /Set Up \/ Update CLI/);
});

test("sync does not spawn Python when shared setup is cancelled", async () => {
  const { runVolumeSync } = loadSource("volumeSync", {
    vscode: {},
    "./pythonResolver": { resolvePython: async () => undefined },
    "./cliBootstrap": { ensureModalPython: async () => undefined },
    child_process: { execFile: () => assert.fail("no subprocess before setup") },
  });
  await assert.rejects(runVolumeSync({ mode: "pull", allowSetup: true }), /setup.*(?:cancelled|unavailable)/i);
});

test("sync uses the Python returned by shared setup and keeps transfer results", async () => {
  let command;
  let request;
  const { runVolumeSync } = loadSource("volumeSync", {
    vscode: {},
    "./pythonResolver": { resolvePython: async () => undefined },
    "./cliBootstrap": { ensureModalPython: async () => ({ cmd: "private-python", args: ["-u"], hasModal: true }) },
    child_process: {
      execFile(cmd, args, _opts, callback) {
        command = [cmd, ...args.slice(0, 2)];
        callback(null, JSON.stringify({ pushed: 1, bytes: 12 }), "");
        return { stdin: { on() {}, end: (input) => { request = JSON.parse(input); } } };
      },
    },
  });
  const result = await runVolumeSync({
    mode: "push", allowSetup: true, volumeName: "workspace", localDir: "project", tokenId: "fixture-id", tokenSecret: "fixture-secret",
    output: { appendLine() {} },
  });
  assert.deepEqual(command, ["private-python", "-u", "-c"]);
  assert.equal(request.volume, "workspace");
  assert.equal(result.pushed, 1);
  assert.equal(result.bytes, 12);
});
