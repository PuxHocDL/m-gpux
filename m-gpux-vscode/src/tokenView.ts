import * as vscode from "vscode";
import type { ModalProfile } from "./config";

/** Show a saved Modal token. The secret stays masked until the user chooses Reveal. */
export async function showProfileToken(profile: ModalProfile): Promise<void> {
  const { name, token_id: tokenId, token_secret: secret } = profile;
  if (!tokenId || !secret) {
    await vscode.window.showWarningMessage(`Profile '${name}' has no token stored.`);
    return;
  }

  const copyable: Record<string, string> = {
    "Copy Command": `modal token set --token-id ${tokenId} --token-secret ${secret} --profile=${name}`,
    "Copy Token ID": tokenId,
    "Copy Secret": secret,
  };

  let revealed = false;
  for (;;) {
    const shown = revealed ? secret : `${secret.slice(0, 3)}********${secret.slice(-4)}`;
    const choice = await vscode.window.showInformationMessage(
      `Modal token: ${name}`,
      { modal: true, detail: `Token ID: ${tokenId}\nToken secret: ${shown}` },
      ...Object.keys(copyable),
      ...(revealed ? [] : ["Reveal"])
    );
    if (choice === "Reveal") {
      revealed = true;
      continue;
    }
    if (choice) {
      await vscode.env.clipboard.writeText(copyable[choice]);
      vscode.window.showInformationMessage(`${choice.replace("Copy ", "")} of '${name}' copied to the clipboard.`);
    }
    return;
  }
}
