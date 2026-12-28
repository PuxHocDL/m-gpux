const test = require("node:test");
const assert = require("node:assert/strict");
const { loadSource } = require("./helpers");

const profile = { name: "work", token_id: "ak-workid", token_secret: "as-workSECRETvalue1234", active: true };

/** Load tokenView with a fake VS Code that answers the dialog with `choices` in order. */
function setup(choices) {
  const dialogs = [];
  const copied = [];
  const { showProfileToken } = loadSource("tokenView", {
    vscode: {
      window: {
        showInformationMessage: async (message, options) => {
          if (!options?.modal) { return undefined; }
          dialogs.push(`${message}\n${options.detail}`);
          return choices.shift();
        },
        showWarningMessage: async () => undefined,
      },
      env: { clipboard: { writeText: async (text) => { copied.push(text); } } },
    },
  });
  return { showProfileToken, dialogs, copied };
}

test("the secret is masked until Reveal is chosen", async () => {
  const { showProfileToken, dialogs, copied } = setup(["Reveal", undefined]);
  await showProfileToken(profile);
  assert.match(dialogs[0], /ak-workid/);
  assert.doesNotMatch(dialogs[0], /SECRET/);
  assert.match(dialogs[1], /as-workSECRETvalue1234/);
  assert.deepEqual(copied, []);
});

test("Copy Command copies a modal token set command with the real secret", async () => {
  const { showProfileToken, copied } = setup(["Copy Command"]);
  await showProfileToken(profile);
  assert.deepEqual(copied, ["modal token set --token-id ak-workid --token-secret as-workSECRETvalue1234 --profile=work"]);
});

test("Copy Token ID and Copy Secret copy just that value", async () => {
  for (const [choice, value] of [["Copy Token ID", profile.token_id], ["Copy Secret", profile.token_secret]]) {
    const { showProfileToken, copied } = setup([choice]);
    await showProfileToken(profile);
    assert.deepEqual(copied, [value]);
  }
});

test("a profile without a token opens no dialog", async () => {
  const { showProfileToken, dialogs, copied } = setup([]);
  await showProfileToken({ ...profile, token_secret: "" });
  assert.deepEqual(dialogs, []);
  assert.deepEqual(copied, []);
});
