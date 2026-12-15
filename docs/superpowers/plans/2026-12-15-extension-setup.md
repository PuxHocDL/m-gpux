# Extension Local Tools Setup Implementation Plan

> **For agentic workers:** Use executing-plans inline; verify each change before proceeding.

**Goal:** Set up m-gpux and Modal together and reuse their Python across extension actions.
**Architecture:** Keep installation in cliBootstrap.ts; add ensureModalPython(featureName) for user actions. Background reads remain noninteractive. Resolve the Python adjacent to the selected CLI and reuse the existing managed environment on upgrades.
**Tech Stack:** TypeScript, VS Code API, Node built-in test runner, existing Python venv/pip bootstrap.
**Spec:** User feedback in this conversation: manually installing m-gpux and Modal for the extension is inconvenient.

## Global Constraints

- Keep Python as the only local prerequisite; install both packages into extension storage.
- Preserve explicit CLI/Python settings and never install into the system interpreter.
- Do not trigger setup prompts from periodic background queries.
- Keep the original workspace and released 4.1.1 commit intact; release the follow-up as 4.1.2.

## Review Focus

- Concurrent actions share one setup prompt and installation.
- A selected external CLI uses its own Python, even with an existing managed environment.
- An outdated managed CLI upgrades without asking the user to install again.
- Cancelled or failed setup stops actions before processes or cloud requests start.
- Successful setup refreshes account/billing views and interpreter caches.

## Task 1: Bootstrap consistency

- [x] Add failing cliBootstrap tests for shared setup, upgrades, cancellation/retry, and sibling Python selection.
- [x] Fix cliBootstrap.ts; add ensureModalPython(featureName): Promise<PythonInterpreter | undefined>.
- [x] Run npm test and npm run typecheck.

## Task 2: User actions

- [x] Add failing tests for deployment and sync using the shared setup guard.
- [x] Use the guard for deploy, sync, account switching, Volume browsing, explicit refresh/discovery, stopping, and Python diagnostics.
- [x] Refresh views after setup and replace manual pip instructions with the shared setup action.
- [x] Update README to describe the single setup flow and Python prerequisite.

## Task 3: Verification

- [x] Run extension tests/typecheck and the Python suite.
- [x] Exercise actual managed installation in an isolated local fixture and run both CLI version commands.
- [x] Package and inspect the VSIX; review the full diff and report any verification limits.

Ruling: Use the existing isolated release worktree. The user authorized Marketplace publication of this follow-up as 4.1.2.

Verification: 22 extension tests and typecheck passed. Python suite: 116 tests, 2 skipped (NO_COLOR removed for terminal color assertions). Real clean venv installed m-gpux 4.1.1 and Modal 1.7.0 with PATH empty. VSIX built and inspected. Independent review findings were reproduced with failing tests and fixed; follow-up review found no important regression. VS Code dialog rendering was checked through API fixtures, not an interactive extension host.
