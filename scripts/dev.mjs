// Multiplataforma dev runner para a Pipeline_UI.
//
// ONE command (`pnpm dev`) brings up everything: the Postgres container (docker compose
// up -d --wait postgres, waits for its healthcheck), Alembic migrations, the backend
// (FastAPI/uvicorn --reload) and the frontend (Vite). The dev host ports come
// from the repository-root .env (STICKS_BACKEND_PORT / STICKS_FRONTEND_PORT,
// 63xx defaults). Only the
// postgres service is started; it keeps running after Ctrl+C. `--frontend-only` skips the
// database step and the migrations. `pnpm db:up` still starts only the database. Written
// in Node (no shell syntax) to run the same on Windows, Linux and macOS:
//   * detects the venv in .venv/Scripts (Windows) or .venv/bin (Unix);
//   * invokes Python tools via `python -m <tool>` (robust across shells);
//   * spawns backend and frontend directly (no shell, no arg splitting);
//   * the DB URL comes from the environment / the backend .env (not hardcoded here).
//
// Startup: leftovers of THIS repo (listeners on 8000/8010, orphaned uvicorn workers,
// stale runners) are killed first (scripts/dev-cleanup.mjs). A process from another
// project that owns a dev port is never killed: it is reported and the run aborts.
//
// Backend on Windows: the uvicorn reloader sends CTRL_C_EVENT to every process on its
// console, which used to take Vite down. So the backend runs detached (own console
// group) through scripts/run_backend.py, which allocates and HIDES a console before
// starting uvicorn. Without it the reloader's worker would open a visible console window.
//
// Shutdown: Ctrl+C (SIGINT, raw-mode Ctrl+C on a TTY), SIGTERM, SIGHUP, SIGBREAK
// (console window closed) and normal exit run a single stopAll(): it kills the backend
// and frontend process trees (taskkill /t /f on Windows), waits, then verifies that
// ports 8000/8010 are free (killing leftovers of this repo if needed). A second Ctrl+C
// forces an immediate exit. A plain backend crash does NOT stop the frontend.
//
// If the terminal is killed abruptly (orphans left behind), the next `pnpm dev`
// cleans them at startup, or run `pnpm dev:stop`.
//
// Usage: pnpm dev | pnpm dev:backend | pnpm dev:frontend | pnpm dev:stop
// (see package.json).

import { spawn, spawnSync } from "node:child_process";
import { existsSync } from "node:fs";
import path from "node:path";
import {
  DEV_PORTS,
  cleanupStale,
  isWindows,
  killTree,
  listListeners,
  reportForeign,
  root,
  sleepSync,
} from "./dev-cleanup.mjs";
import { envWithRootDotenv } from "./load-env.mjs";

const backendDir = path.join(root, "apps", "backend");

// Path of the venv python: Scripts on Windows, bin elsewhere. We invoke the
// backend tools as `python -m <tool>` so we never depend on the alembic/uvicorn
// console-script shims (which can exit 1 spuriously on some Windows shells).
const venvBin = path.join(backendDir, ".venv", isWindows ? "Scripts" : "bin");
const venvPython = path.join(venvBin, isWindows ? "python.exe" : "python");

if (!existsSync(venvPython)) {
  console.error(
    `\n[dev] backend venv python not found at ${venvPython}.\n` +
      `[dev] Run first:  pnpm bootstrap\n`
  );
  process.exit(1);
}

const only = process.argv.includes("--backend-only")
  ? "backend"
  : process.argv.includes("--frontend-only")
    ? "frontend"
    : null;

const ports = [];
if (only !== "frontend") ports.push(DEV_PORTS.backend);
if (only !== "backend") ports.push(DEV_PORTS.frontend);

// ---- Shutdown state -------------------------------------------------------------
const children = []; // every spawned child (migration, backend, frontend)
let stopping = false;
let stopped = false;

function portsBusy() {
  return [...listListeners(ports).keys()];
}

/** Kills every child tree, waits, and verifies the dev ports are free. Synchronous. */
function stopAll() {
  if (stopped) return;
  stopping = true;
  for (const child of children) {
    if (!child.pid) continue;
    killTree(child.pid);
  }
  // Verify the ports are free (poll up to ~5 s); sweep leftovers of this repo once.
  let swept = false;
  const deadline = Date.now() + 5000;
  while (portsBusy().length > 0 && Date.now() < deadline) {
    if (!swept && Date.now() > deadline - 3500) {
      swept = true;
      cleanupStale(ports, (msg) => console.log(msg));
    }
    sleepSync(250);
  }
  const busy = portsBusy();
  if (busy.length > 0) {
    console.error(`[dev] warning: ports ${ports.join("/")} still in use by pid(s) ${busy.join(", ")}.`);
  }
  stopped = true;
}

let forcing = false;
function shutdown(reason) {
  if (stopping) {
    // Second Ctrl+C while cleaning up: leave right away (children were already killed).
    if (!forcing) {
      forcing = true;
      console.log("[dev] forcing exit.");
      process.exit(1);
    }
    return;
  }
  console.log(`\n[dev] ${reason}: stopping backend and frontend...`);
  stopAll();
  console.log("[dev] stopped.");
  process.exit(0);
}

for (const signal of ["SIGINT", "SIGTERM", "SIGHUP", "SIGBREAK"]) {
  try {
    process.on(signal, () => shutdown(signal));
  } catch {
    // Signal not supported on this platform.
  }
}

// Fallback: with a TTY in raw mode Ctrl+C arrives as a character instead of a signal.
if (process.stdin.isTTY) {
  process.stdin.setRawMode(true);
  process.stdin.resume();
  process.stdin.on("data", (chunk) => {
    if (chunk.toString().includes("\u0003")) shutdown("Ctrl+C");
  });
}

// Best effort when the process exits for any other reason.
process.on("exit", () => {
  if (!stopped && children.length > 0) stopAll();
  if (process.stdin.isTTY) {
    try {
      process.stdin.setRawMode(false);
    } catch {
      /* ignore */
    }
  }
});

// ---- Startup ------------------------------------------------------------------------
const { killed, foreign } = cleanupStale(ports, (msg) => console.log(msg));
if (foreign.length > 0) {
  reportForeign(foreign);
  process.exit(1);
}
if (killed.length > 0) {
  // Give the OS a moment to release the sockets.
  const deadline = Date.now() + 3000;
  while (portsBusy().length > 0 && Date.now() < deadline) sleepSync(200);
  const busy = portsBusy();
  if (busy.length > 0) {
    console.error(`[dev] ports still in use by pid(s) ${busy.join(", ")}; aborting.`);
    process.exit(1);
  }
}

// The DB URL comes from the environment; if unset, the backend uses the default
// from .env/Settings.
// Load the repo-root .env so Alembic and the backend get STICKS_DATABASE_URL
// (cwd is apps/backend, which has no .env); an already-set env var still wins.
const backendEnv = envWithRootDotenv();

// 0) Database: start only the postgres service and wait until it is healthy.
if (only !== "frontend") {
  const composeFile = path.join(root, "ops", "docker", "docker-compose.yml");
  console.log("[dev] starting Postgres (docker compose up -d --wait postgres)...");
  // docker is a real executable on every platform: no shell needed.
  const db = spawnSync("docker", ["compose", "-f", composeFile, "up", "-d", "--wait", "postgres"], {
    stdio: "inherit",
    cwd: root,
  });
  if (db.status !== 0) {
    console.error(
      "\n[dev] could not start the Postgres container.\n" +
        "[dev] Make sure Docker is installed and running (Docker Desktop on Windows/macOS,\n" +
        "[dev] the docker daemon on Linux), then run `pnpm dev` again.\n" +
        "[dev] To start only the database: pnpm db:up\n"
    );
    process.exit(1);
  }
}

// 2) Backend and frontend, once the schema is in place.
function startServices() {
  const pipeWithPrefix = (stream, name, out) => {
    let pending = "";
    stream.on("data", (chunk) => {
      const lines = (pending + chunk.toString()).split(/\r?\n/);
      pending = lines.pop() ?? "";
      for (const line of lines) out.write(`[${name}] ${line}\n`);
    });
  };

  const start = (name, command, args, options) => {
    const child = spawn(command, args, { ...options, stdio: ["ignore", "pipe", "pipe"] });
    children.push(child);
    pipeWithPrefix(child.stdout, name, process.stdout);
    pipeWithPrefix(child.stderr, name, process.stderr);
    child.on("exit", (exitCode, signal) => {
      if (stopping) return;
      console.log(`[dev] ${name} exited with code ${exitCode ?? signal}`);
      // Everything is gone: nothing left to supervise.
      if (children.every((c) => c.exitCode !== null || c.signalCode !== null)) {
        stopAll();
        process.exit(exitCode ?? 1);
      }
    });
    return child;
  };

  if (only !== "frontend") {
    // detached: own console/process group on Windows, so the reloader's CTRL_C_EVENT
    // stays inside the backend. run_backend.py hides the console it allocates.
    start("backend", venvPython, [path.join(root, "scripts", "run_backend.py")], {
      cwd: backendDir,
      env: backendEnv,
      detached: true,
      windowsHide: true,
    });
  }

  if (only !== "backend") {
    // Run Vite with node directly: no pnpm.cmd/cmd.exe wrapper to prompt "Terminate batch job".
    // pnpm links vite into apps/frontend/node_modules (not the root one). Vite's "exports"
    // map hides bin/vite.js from require.resolve, so use the linked path directly.
    const frontendDir = path.join(root, "apps", "frontend");
    const vite = path.join(frontendDir, "node_modules", "vite", "bin", "vite.js");
    start("frontend", process.execPath, [vite], {
      cwd: frontendDir,
      env: process.env,
    });
  }
}

// 1) Migrations before serving (schema always present). The frontend alone needs no DB.
if (only === "frontend") {
  startServices();
} else {
  console.log("[dev] applying Alembic migrations...");
  const migrate = spawn(venvPython, ["-m", "alembic", "upgrade", "head"], {
    stdio: "inherit",
    cwd: backendDir,
    env: backendEnv,
  });
  children.push(migrate);

  migrate.on("exit", (code) => {
    if (stopping) return;
    if (code !== 0) {
      console.error(`[dev] alembic upgrade failed (code ${code}).`);
      process.exit(code ?? 1);
    }
    startServices();
  });
}
