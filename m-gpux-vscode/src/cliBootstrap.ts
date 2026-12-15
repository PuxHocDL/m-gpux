import * as fs from "fs";
import * as os from "os";
import * as path from "path";
import { spawn } from "child_process";
import * as vscode from "vscode";
import { PythonInterpreter, resolveBootstrapPython, resolvePython, setManagedPythonPath } from "./pythonResolver";

interface CommandResult {
  stdout: string;
  stderr: string;
  exitCode: number;
}

let extensionContext: vscode.ExtensionContext | undefined;
let extensionVersion = "3.0.0";
let managedRoot = "";
let managedBin = "";
let managedPython = "";
let managedMgpux = "";
let bundledWheel: string | undefined;
let cachedMgpux: string | undefined;
let installPromise: Promise<boolean> | undefined;
let setupPromise: Promise<boolean> | undefined;
let output: vscode.OutputChannel | undefined;

function executableNames(root: string): { bin: string; python: string; mgpux: string } {
  if (os.platform() === "win32") {
    const bin = path.join(root, "Scripts");
    return {
      bin,
      python: path.join(bin, "python.exe"),
      mgpux: path.join(bin, "m-gpux.exe"),
    };
  }
  const bin = path.join(root, "bin");
  return {
    bin,
    python: path.join(bin, "python"),
    mgpux: path.join(bin, "m-gpux"),
  };
}

function pathKey(): string {
  return Object.keys(process.env).find((key) => key.toLowerCase() === "path")
    ?? (os.platform() === "win32" ? "Path" : "PATH");
}

function prependToProcessPath(directory: string): void {
  if (!directory) { return; }
  const key = pathKey();
  const current = process.env[key] ?? "";
  const entries = current.split(path.delimiter).filter(Boolean);
  const normalized = os.platform() === "win32" ? directory.toLowerCase() : directory;
  if (!entries.some((entry) => (os.platform() === "win32" ? entry.toLowerCase() : entry) === normalized)) {
    process.env[key] = [directory, ...entries].join(path.delimiter);
  }
}

/** VS Code started from the macOS Dock/Finder (or a Linux desktop launcher)
 *  can inherit a minimal PATH such as /usr/bin:/bin, which hides Homebrew,
 *  pyenv, python.org and `pip install --user` Pythons and their `modal` /
 *  `m-gpux` scripts. Append the usual locations that exist, after whatever the
 *  user already has, so their own ordering still wins. */
function appendWellKnownBinDirs(): void {
  const platform = os.platform();
  if (platform === "win32") { return; }
  const home = os.homedir();
  const dirs = [
    path.join(home, ".local", "bin"),
    path.join(home, ".pyenv", "shims"),
    "/usr/local/bin",
  ];
  if (platform === "darwin") {
    dirs.unshift("/opt/homebrew/bin");
    dirs.push("/Library/Frameworks/Python.framework/Versions/Current/bin");
    const userPythons = path.join(home, "Library", "Python");
    try {
      for (const version of fs.readdirSync(userPythons).sort().reverse()) {
        dirs.push(path.join(userPythons, version, "bin"));
      }
    } catch { /* no `pip install --user` Pythons */ }
  }
  const key = pathKey();
  const entries = (process.env[key] ?? "").split(path.delimiter).filter(Boolean);
  for (const dir of dirs) {
    if (!entries.includes(dir) && fs.existsSync(dir)) { entries.push(dir); }
  }
  process.env[key] = entries.join(path.delimiter);
}

function configureResolvedCommand(command: string): void {
  if (!path.isAbsolute(command)) {
    const name = os.platform() === "win32" && !path.extname(command) ? `${command}.exe` : command;
    const directory = (process.env[pathKey()] ?? "").split(path.delimiter)
      .filter(Boolean).find((entry) => {
        const candidate = path.join(entry, name);
        try {
          fs.accessSync(candidate, fs.constants.X_OK);
          return fs.statSync(candidate).isFile();
        } catch { return false; }
      });
    if (directory) { command = path.resolve(directory, name); }
  }
  cachedMgpux = command;
  if (path.isAbsolute(command)) {
    prependToProcessPath(path.dirname(command));
    const directory = path.dirname(fs.realpathSync(command));
    const pythonCandidates = [path.join(directory, os.platform() === "win32" ? "python.exe" : "python")];
    if (os.platform() === "win32" && path.basename(directory).toLowerCase() === "scripts") {
      pythonCandidates.push(path.join(path.dirname(directory), "python.exe"));
    }
    const python = pythonCandidates.find((candidate) => fs.existsSync(candidate));
    if (python) {
      setManagedPythonPath(python);
      return;
    }
  }
  if (managedPython && fs.existsSync(managedPython)) {
    setManagedPythonPath(managedPython);
  }
}

function execCommand(
  command: string,
  args: string[],
  timeoutMs: number,
  onData?: (text: string) => void,
  cwd?: string
): Promise<CommandResult> {
  return new Promise((resolve) => {
    let stdout = "";
    let stderr = "";
    let settled = false;
    let timedOut = false;
    const finish = (exitCode: number) => {
      if (settled) { return; }
      settled = true;
      clearTimeout(timer);
      resolve({ stdout, stderr: timedOut ? `${stderr}\nCommand timed out.`.trim() : stderr, exitCode });
    };
    const child = spawn(command, args, {
      shell: false,
      windowsHide: true,
      cwd,
      env: { ...process.env, PYTHONIOENCODING: "utf-8", PYTHONUTF8: "1" },
    });
    const timer = setTimeout(() => {
      timedOut = true;
      try { child.kill(); } catch { /* process already exited */ }
    }, timeoutMs);
    child.stdout.on("data", (chunk: Buffer) => {
      const text = chunk.toString();
      stdout += text;
      onData?.(text);
    });
    child.stderr.on("data", (chunk: Buffer) => {
      const text = chunk.toString();
      stderr += text;
      onData?.(text);
    });
    child.on("error", (error: Error) => {
      stderr += error.message;
      finish(1);
    });
    child.on("close", (code: number | null) => finish(timedOut ? 1 : (code ?? 1)));
  });
}

function parseVersion(text: string): number[] | undefined {
  const match = text.match(/(?:^|\s)(\d+)\.(\d+)\.(\d+)(?:[-+][0-9A-Za-z.-]+)?(?:\s|$)/);
  return match ? [Number(match[1]), Number(match[2]), Number(match[3])] : undefined;
}

function isCompatibleVersion(text: string): boolean {
  const actual = parseVersion(text);
  const required = parseVersion(extensionVersion);
  if (!actual || !required || actual[0] !== required[0]) { return false; }
  for (let i = 0; i < 3; i++) {
    if (actual[i] > required[i]) { return true; }
    if (actual[i] < required[i]) { return false; }
  }
  return true;
}

async function probeMgpux(command: string): Promise<boolean> {
  if (path.isAbsolute(command) && !fs.existsSync(command)) { return false; }
  const result = await execCommand(command, ["--version"], 5000);
  return result.exitCode === 0 && isCompatibleVersion(`${result.stdout}\n${result.stderr}`);
}

/** Configure the per-extension managed environment. Must run during activate(). */
export function initializeCliBootstrap(context: vscode.ExtensionContext): void {
  extensionContext = context;
  appendWellKnownBinDirs();
  extensionVersion = String(context.extension.packageJSON.version ?? extensionVersion);
  managedRoot = path.join(context.globalStorageUri.fsPath, "cli");
  const names = executableNames(managedRoot);
  managedBin = names.bin;
  managedPython = names.python;
  managedMgpux = names.mgpux;
  const wheelDir = context.asAbsolutePath(path.join("resources", "cli"));
  try {
    const prefix = `m_gpux-${extensionVersion}-`;
    const wheelName = fs.readdirSync(wheelDir).find((name) => name.startsWith(prefix) && name.endsWith(".whl"));
    bundledWheel = wheelName ? path.join(wheelDir, wheelName) : undefined;
  } catch {
    bundledWheel = undefined;
  }
  output = vscode.window.createOutputChannel("M-GPUX: CLI setup", "log");
  context.subscriptions.push(output);

  if (fs.existsSync(managedMgpux)) {
    prependToProcessPath(managedBin);
    setManagedPythonPath(fs.existsSync(managedPython) ? managedPython : undefined);
  }
  context.subscriptions.push(vscode.workspace.onDidChangeConfiguration((event) => {
    if (event.affectsConfiguration("mgpux.cliPath")) {
      cachedMgpux = undefined;
      setManagedPythonPath(fs.existsSync(managedPython) ? managedPython : undefined);
    }
  }));
}

/** Resolve a compatible CLI from user config, PATH, or extension storage. */
export async function resolveMgpuxCli(forceRefresh = false): Promise<string | undefined> {
  if (!forceRefresh && cachedMgpux && await probeMgpux(cachedMgpux)) { return cachedMgpux; }
  cachedMgpux = undefined;
  const configured = (vscode.workspace.getConfiguration("mgpux").get<string>("cliPath") ?? "").trim();
  const candidates = [configured, "m-gpux", managedMgpux].filter(Boolean);
  const seen = new Set<string>();
  for (const command of candidates) {
    const key = os.platform() === "win32" ? command.toLowerCase() : command;
    if (seen.has(key)) { continue; }
    seen.add(key);
    if (await probeMgpux(command)) {
      configureResolvedCommand(command);
      return cachedMgpux;
    }
  }
  return undefined;
}

export async function hasMgpuxCli(): Promise<boolean> {
  return Boolean(await resolveMgpuxCli());
}

/**
 * Environment for integrated terminals. A managed CLI's bin directory is
 * prepended so both `m-gpux` and its sibling `modal` executable are available.
 */
export function getCliTerminalEnvironment(): Record<string, string> {
  const key = pathKey();
  return { [key]: process.env[key] ?? "" };
}

/** The basename is safe in PowerShell/cmd/bash because its directory is on PATH. */
export function getMgpuxTerminalCommand(): string {
  return cachedMgpux && path.isAbsolute(cachedMgpux) ? path.basename(cachedMgpux) : (cachedMgpux ?? "m-gpux");
}

async function installManagedCli(): Promise<boolean> {
  if (!extensionContext) {
    vscode.window.showErrorMessage("M-GPUX CLI setup is unavailable before the extension finishes activating.");
    return false;
  }
  if (installPromise) { return installPromise; }

  const currentInstall = Promise.resolve(vscode.window.withProgress(
    { location: vscode.ProgressLocation.Notification, title: "M-GPUX: setting up private CLI...", cancellable: false },
    async (progress) => {
      output?.clear();
      output?.appendLine(`Installing a private m-gpux CLI for extension ${extensionVersion}`);
      const python = await resolveBootstrapPython();
      if (!python) {
        const choice = await vscode.window.showErrorMessage(
          "M-GPUX needs Python 3.10 or newer to create its private CLI environment.",
          "Download Python",
          "Open setup log"
        );
        if (choice === "Download Python") {
          await vscode.env.openExternal(vscode.Uri.parse("https://www.python.org/downloads/"));
        } else if (choice === "Open setup log") {
          output?.show(true);
        }
        return false;
      }

      fs.mkdirSync(path.dirname(managedRoot), { recursive: true });
      progress.report({ message: `Creating Python ${python.version} environment` });
      output?.appendLine(`Python: ${python.cmd} ${python.args.join(" ")} (${python.version})`);
      const stream = (text: string) => output?.append(text);
      if (!fs.existsSync(managedPython)) {
        const created = await execCommand(python.cmd, [...python.args, "-m", "venv", managedRoot], 120_000, stream);
        if (created.exitCode !== 0 || !fs.existsSync(managedPython)) {
          output?.appendLine("\nFailed to create the private virtual environment.");
          output?.show(true);
          vscode.window.showErrorMessage("Could not create the M-GPUX private CLI environment. See 'M-GPUX: CLI setup' output.");
          return false;
        }
      }

      const required = parseVersion(extensionVersion) ?? [3, 0, 0];
      const packageSpec = `m-gpux>=${required.join(".")},<${required[0] + 1}`;
      const installTarget = bundledWheel ?? packageSpec;
      progress.report({ message: bundledWheel ? "Installing bundled CLI" : `Installing ${packageSpec}` });
      output?.appendLine(`\nInstalling ${bundledWheel ? `bundled wheel ${path.basename(bundledWheel)}` : packageSpec}...`);
      let installed = await execCommand(
        managedPython,
        [
          "-m", "pip", "install", "--disable-pip-version-check", "--no-input", "--upgrade",
          installTarget,
        ],
        600_000,
        stream,
        path.dirname(managedRoot)
      );
      // Reinstall only the bundled project wheel so a repaired/dev VSIX with
      // the same semantic version refreshes its code without redownloading
      // every dependency. The first pass above guarantees dependencies exist.
      if (installed.exitCode === 0 && bundledWheel) {
        installed = await execCommand(
          managedPython,
          [
            "-m", "pip", "install", "--disable-pip-version-check", "--no-input",
            "--force-reinstall", "--no-deps", bundledWheel,
          ],
          120_000,
          stream,
          path.dirname(managedRoot)
        );
      }
      if (installed.exitCode !== 0 || !(await probeMgpux(managedMgpux))) {
        output?.appendLine("\nInstallation did not produce a compatible m-gpux executable.");
        output?.show(true);
        vscode.window.showErrorMessage("M-GPUX CLI installation failed. See 'M-GPUX: CLI setup' output.");
        return false;
      }

      configureResolvedCommand(managedMgpux);
      prependToProcessPath(managedBin);
      output?.appendLine("\nCLI setup complete.");
      vscode.window.showInformationMessage("M-GPUX CLI is ready. The extension will manage it automatically.");
      return true;
    }
  )).catch((error) => {
    output?.appendLine(`\nLocal tools setup failed: ${error instanceof Error ? error.message : String(error)}`);
    output?.show(true);
    vscode.window.showErrorMessage("M-GPUX local tools setup failed. See 'M-GPUX: CLI setup' output.");
    return false;
  });
  installPromise = currentInstall;

  try {
    return await currentInstall;
  } finally {
    installPromise = undefined;
  }
}

async function chooseExistingCli(): Promise<boolean> {
  const selected = await vscode.window.showOpenDialog({
    canSelectFiles: true,
    canSelectFolders: false,
    canSelectMany: false,
    openLabel: "Use this m-gpux executable",
    title: "Select m-gpux executable",
  });
  const command = selected?.[0]?.fsPath;
  if (!command) { return false; }
  if (!(await probeMgpux(command))) {
    vscode.window.showErrorMessage(`'${command}' is not a compatible m-gpux ${extensionVersion} CLI.`);
    return false;
  }
  await vscode.workspace.getConfiguration("mgpux").update("cliPath", command, vscode.ConfigurationTarget.Global);
  configureResolvedCommand(command);
  return true;
}

/** Explicit command used from the Command Palette. */
export async function setupMgpuxCli(): Promise<boolean> {
  const existing = await resolveMgpuxCli(true);
  if (existing) {
    const choice = await vscode.window.showInformationMessage(
      `M-GPUX CLI is ready: ${existing}`,
      "Update managed CLI",
      "Choose another executable"
    );
    if (choice === "Choose another executable") { return chooseExistingCli(); }
    if (choice !== "Update managed CLI") { return true; }
  }
  return installManagedCli();
}

/** Ensure CLI-only features can continue, with a one-click local bootstrap. */
export async function ensureMgpuxCli(featureName: string): Promise<boolean> {
  if (setupPromise) { return setupPromise; }
  if (installPromise) { return installPromise; }
  const pending = (async () => {
    if (await resolveMgpuxCli()) { return true; }
    // An existing private environment already has the user's setup consent.
    if (managedPython && fs.existsSync(managedPython)) { return installManagedCli(); }
    const choice = await vscode.window.showWarningMessage(
      `Set up local tools for ${featureName}? M-GPUX installs m-gpux and Modal together in a private environment.`,
      "Set up automatically",
      "Choose existing CLI",
      "Open docs"
    );
    if (choice === "Set up automatically") { return installManagedCli(); }
    if (choice === "Choose existing CLI") { return chooseExistingCli(); }
    if (choice === "Open docs") {
      await vscode.env.openExternal(vscode.Uri.parse("https://puxhocdl.github.io/m-gpux/"));
    }
    return false;
  })();
  setupPromise = pending;
  try {
    return await pending;
  } finally {
    setupPromise = undefined;
  }
}

/** User-initiated SDK actions share the same setup as CLI-backed features. */
export async function ensureModalPython(featureName: string): Promise<PythonInterpreter | undefined> {
  const existing = await resolvePython();
  if (existing?.hasModal) { return existing; }
  if (!(await ensureMgpuxCli(featureName))) { return undefined; }
  const python = await resolvePython(true);
  if (python?.hasModal) { return python; }
  vscode.window.showErrorMessage(
    "M-GPUX could not load Modal after local tools setup. Run 'M-GPUX: Set Up / Update CLI' to repair the environment."
  );
  return undefined;
}

/** Offer setup once per extension version without blocking activation. */
export async function offerCliSetupIfMissing(): Promise<boolean> {
  if (!extensionContext) { return false; }
  if (setupPromise) { return setupPromise; }
  if (installPromise) { return installPromise; }
  if (await resolveMgpuxCli()) { return true; }
  if (managedPython && fs.existsSync(managedPython)) { return ensureMgpuxCli("M-GPUX"); }
  const key = `mgpux.cliSetupOffered.${extensionVersion}`;
  if (extensionContext.globalState.get<boolean>(key)) { return false; }
  await extensionContext.globalState.update(key, true);
  return ensureMgpuxCli("M-GPUX");
}
