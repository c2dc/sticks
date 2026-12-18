// Cross-platform bootstrap runner for the Pipeline_UI.
//
// Prepares the native environment once (idempotent):
//   1) `uv sync --all-extras` in apps/backend: creates/updates apps/backend/.venv from
//      apps/backend/uv.lock (runtime + dev dependencies, backend installed editable).
//      This is the same venv path scripts/dev.mjs and scripts/migrate.mjs use;
//   2) `pnpm install` at the repository root (frontend dependencies).
//
// Requires uv (https://docs.astral.sh/uv/) and pnpm on PATH. The Python version comes
// from apps/backend/.python-version. Written in Node to run the same on Windows, Linux
// and macOS. Usage: pnpm bootstrap (`pnpm setup` is a reserved pnpm built-in).
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import path from "node:path";
const scriptDir = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(scriptDir, "..");
const backendDir = path.join(root, "apps", "backend");
const isWindows = process.platform === "win32";
function sh(cmd, args, opts = {}) {
  console.log(`[bootstrap] $ ${cmd} ${args.join(" ")}`);
  // On Windows a shell resolves the .cmd shims; pass one command string (no args array)
  // to avoid Node's DEP0190 warning. The arguments here are fixed literals.
  const r = isWindows
    ? spawnSync([cmd, ...args].join(" "), { stdio: "inherit", shell: true, ...opts })
    : spawnSync(cmd, args, { stdio: "inherit", ...opts });
  if (r.status !== 0) {
    console.error(`[bootstrap] failed: ${cmd} (code ${r.status})`);
    process.exit(r.status ?? 1);
  }
}
// uv must be installed: it replaces python -m venv + pip.
const uvCheck = spawnSync("uv", ["--version"], { stdio: "ignore" });
if (uvCheck.status !== 0) {
  console.error(
    "[bootstrap] uv not found on PATH. Install it first: https://docs.astral.sh/uv/getting-started/installation/"
  );
  process.exit(1);
}
// 1) backend venv (apps/backend/.venv) from uv.lock, with the dev extra.
sh("uv", ["sync", "--all-extras"], { cwd: backendDir });
// 2) frontend deps (pnpm workspace) at the root. sh() uses a shell on Windows, so the
// pnpm.cmd/pnpm.exe shim resolves like in a terminal; Unix runs pnpm directly.
sh("pnpm", ["install"], { cwd: root });
console.log("\n[bootstrap] done. Run: pnpm dev (starts Postgres, applies migrations, runs backend and frontend).");
