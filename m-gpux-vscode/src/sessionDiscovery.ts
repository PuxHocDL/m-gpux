// Discover running Modal apps that the extension can adopt as sessions.
// Used at extension startup (to restore sessions after VS Code restart, even
// for ones the local persistence missed) and on demand via the
// `M-GPUX: Discover Modal Apps` command.
import * as vscode from "vscode";
import { listApps, isAliveAppState } from "./modalCli";
import { loadProfiles } from "./config";
import { sessionStore, Session, SessionKind, sessionLogPath } from "./sessionStore";
import { deriveWorkspaceVolumeName } from "./liveSync";

export interface DiscoveredApp {
  profile: string;
  appId: string;          // `ap-XXXXX` for run, app NAME for deploy
  name: string;           // human name from `modal app list`
  state: string;          // deployed / ephemeral / …
  tasks: number;          // running containers; 0 = deployed but scaled to zero
  kind: SessionKind;      // inferred from app name prefix
}

/** A remote app only deserves "ready" when a container is actually up. Deployed
 *  apps live in Modal indefinitely until stopped, so `state` alone would call a
 *  long-abandoned Jupyter that scaled to zero "ready". */
function statusFor(app: DiscoveredApp): "ready" | "idle" {
  return app.tasks > 0 ? "ready" : "idle";
}

/** Map app name → SessionKind. The CLI / extension templates name apps
 *  consistently (`m-gpux-jupyter`, `m-gpux-shell`, `m-gpux-host-asgi`…),
 *  so we can recover the session kind without persisted state. */
function inferKind(name: string): SessionKind {
  if (!name) { return "bash" as SessionKind; }
  if (name.includes("jupyter")) { return "jupyter"; }
  if (name.includes("runner")) { return "python"; }
  if (name.includes("shell") || name.includes("interactive")) { return "bash"; }
  if (name.includes("vllm") || name.includes("serve")) { return "vllm"; }
  // Recognize earlier host deployments so they can still be managed.
  if (name.includes("host-asgi"))   { return "host-asgi" as SessionKind; }
  if (name.includes("host-wsgi"))   { return "host-wsgi" as SessionKind; }
  if (name.includes("host-static")) { return "host-static" as SessionKind; }
  return "bash" as SessionKind;
}

/** Whether the app should be treated as an m-gpux session. We tag every
 *  app the extension/CLI deploys with the `m-gpux-` prefix, so the filter is
 *  prefix-based; anything else is left alone. */
function isMgpuxApp(name: string): boolean {
  return typeof name === "string" && name.startsWith("m-gpux-");
}

/** List running m-gpux apps across the given profiles. */
export async function discoverApps(profiles: string[]): Promise<DiscoveredApp[]> {
  const out: DiscoveredApp[] = [];
  for (const profile of profiles) {
    const apps = await listApps(profile);
    for (const a of apps) {
      if (!isAliveAppState(a.state || "")) { continue; }
      const state = (a.state || "").toLowerCase();
      if (!isMgpuxApp(a.name)) { continue; }
      out.push({
        profile,
        appId: a.appId,
        name: a.name,
        state,
        tasks: a.tasks,
        kind: inferKind(a.name),
      });
    }
  }
  return out;
}

/** Session/app identity is only unique WITHIN a profile — "m-gpux-jupyter"
 *  exists on every account the user has deployed from. */
function remoteKey(profile: string, idOrName: string): string {
  return `${profile}\u0000${idOrName}`;
}

/** Whether a discovered app matches an existing session in the store.
 *  We match on appId OR name to tolerate the run/deploy duality (run apps
 *  store `ap-XXXXX` as appId; deploys store the app name as appId), but always
 *  within the same profile. */
function matchSession(discovered: DiscoveredApp): Session | undefined {
  for (const s of sessionStore.list()) {
    if (!s.appId || s.profile !== discovered.profile) { continue; }
    if (s.appId === discovered.appId || s.appId === discovered.name) { return s; }
  }
  return undefined;
}

export interface DiscoveryResult {
  /** Sessions that were already in the store; their status was refreshed. */
  refreshed: number;
  /** Sessions that were in the store but no longer have a matching remote app. */
  markedStopped: number;
  /** New sessions added because a remote app was found that we didn't track. */
  adopted: number;
}

export interface RefreshOptions {
  /** Profiles to scan. Defaults to every configured profile. */
  profiles?: string[];
  /** Add sessions for remote apps we aren't tracking. Off by default.
   *
   *  The background tick must NOT adopt: users accumulate abandoned deployed
   *  apps across accounts (one real case: 7 stale m-gpux apps spread over 39
   *  profiles), and adopting them all made unrelated sessions keep appearing in
   *  the sidebar on their own. Adoption is now something the user asks for, via
   *  "M-GPUX: Discover Modal Apps". */
  adopt?: boolean;
}

/** Sync the session store with what Modal actually has running.
 *
 *  - Newest session for a live remote app → "ready" if a container is up,
 *    "idle" if the app is merely deployed with zero containers
 *  - Sessions whose remote is gone, or that a newer deploy superseded → "stopped"
 *  - Remote apps we don't track → adopted only when `adopt` is set
 */
export async function refreshFromModal(opts: RefreshOptions = {}): Promise<DiscoveryResult> {
  const allProfiles = opts.profiles ?? loadProfiles().map((p) => p.name);
  if (allProfiles.length === 0) {
    return { refreshed: 0, markedStopped: 0, adopted: 0 };
  }

  const remote = await discoverApps(allProfiles);
  const remoteByKey = new Map<string, DiscoveredApp>();
  for (const r of remote) {
    // Key by profile: the SAME app name (e.g. "m-gpux-jupyter") exists on many
    // profiles, so a global key would let a session on one account match a live
    // app on a different one.
    remoteByKey.set(remoteKey(r.profile, r.appId), r);
    if (r.name) { remoteByKey.set(remoteKey(r.profile, r.name), r); }
  }

  let refreshed = 0;
  let markedStopped = 0;
  let adopted = 0;

  // Pass 1: update existing sessions.
  //
  // Every deploy of a given kind reuses one App name (modal.App("m-gpux-jupyter")),
  // and `modal deploy` REPLACES the app of that name — so N launches leave N
  // local sessions all pointing at the SAME remote app. Only the newest can be
  // the live one; the others were superseded by the redeploy. Group by
  // (profile, appId) and let just the most recent session claim the remote,
  // otherwise every historical Jupyter session lights up "ready" as soon as one
  // is running.
  const groups = new Map<string, Session[]>();
  for (const s of sessionStore.list()) {
    if (!s.appId) { continue; }
    const key = remoteKey(s.profile, s.appId);
    const bucket = groups.get(key);
    if (bucket) { bucket.push(s); } else { groups.set(key, [s]); }
  }

  for (const [key, sessions] of groups) {
    const live = remoteByKey.get(key);
    // Newest first, so index 0 is the only one that may own the remote app.
    sessions.sort((a, b) => b.startedAt - a.startedAt);
    sessions.forEach((s, idx) => {
      const owns = live !== undefined && idx === 0;
      if (owns) {
        const status = statusFor(live!);
        if (s.status !== status && s.status !== "starting") {
          sessionStore.update(s.id, { status });
        }
        refreshed++;
      } else if (s.status === "ready" || s.status === "idle" || s.status === "stopping") {
        // Either Modal has no such app, or a newer session superseded this one.
        // We deliberately do NOT touch "starting" sessions: a just-launched
        // deploy can take a few seconds to appear in `modal app list`, and
        // killing it on the first discovery tick would be a race. Its own
        // `modal` process handler owns that transition.
        sessionStore.update(s.id, { status: "stopped" });
        markedStopped++;
      }
    });
  }

  // Pass 2: adopt unknown remote apps — only when explicitly asked.
  if (!opts.adopt) {
    return { refreshed, markedStopped, adopted };
  }
  for (const r of remote) {
    if (matchSession(r)) { continue; }
    const id = `discovered-${r.profile}-${r.appId}`;
    if (sessionStore.get(id)) { continue; }
    const output = vscode.window.createOutputChannel(
      `M-GPUX: ${r.kind} (${r.name}) [discovered]`,
      "log"
    );
    output.appendLine(`▸ Discovered from Modal: ${r.name} (${r.profile})`);
    output.appendLine(`  App ID: ${r.appId}`);
    output.appendLine(`  State:  ${r.state} (${r.tasks} container(s) running)`);
    output.appendLine(`\nThis session was found on Modal but was not launched in this VS Code window.`);
    if (r.tasks === 0) {
      output.appendLine(`It is deployed but scaled to zero — nothing is running right now.`);
    }
    output.appendLine(`Click Stop to terminate it remotely, or open the dashboard for live logs.`);

    // Jupyter / bash sessions mount a workspace Volume named after the local
    // folder they were launched from. We can't know that folder for an adopted
    // app, but the common case is that it's the folder currently open here —
    // so derive the volume from it. That lets the "Sync" button appear and
    // pull the remote work back; if the folder doesn't match, the pull simply
    // returns nothing and the user is told.
    const cwd = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath ?? "";
    const usesVolume = r.kind === "jupyter" || r.kind === "bash";
    const workspaceVolume = usesVolume && cwd ? deriveWorkspaceVolumeName(cwd) : undefined;

    sessionStore.add({
      id,
      kind: r.kind,
      gpu: r.kind === "vllm" ? "GPU" : "remote",
      profile: r.profile,
      status: statusFor(r),
      startedAt: Date.now(),
      appId: r.appId,
      output,
      cwd,
      detached: true,
      logPath: sessionLogPath(id),
      workspaceVolume,
      restored: true,
    });
    adopted++;
  }

  return { refreshed, markedStopped, adopted };
}
