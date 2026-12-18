// Stale-process cleanup for the dev stack (pnpm dev / pnpm dev:stop).
//
// Finds and kills leftovers of THIS repository only:
//   * processes LISTENing on the dev ports (frontend/backend, from the root .env) whose
//     executable/command line is inside this repo, or that descend from such a process;
//   * their ancestors when those are python/node processes of this repo
//     (the `node scripts/dev.mjs` runner, the uvicorn reloader);
//   * orphaned uvicorn workers (`multiprocessing.spawn ... parent_pid=<dead pid>`) that
//     hold a dev port or run a python.exe from this repo.
// Anything else that owns a dev port is "foreign": it is reported and never killed.
//
// Everything here is synchronous so it can also run from process.on("exit").
// Usage: node scripts/dev-cleanup.mjs   (also: pnpm dev:stop)

import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import path from "node:path";
import { devPorts } from "./load-env.mjs";

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
export const root = path.resolve(scriptDir, "..");
export const isWindows = process.platform === "win32";
// Dev host ports come from the repository-root .env (STICKS_FRONTEND_PORT /
// STICKS_BACKEND_PORT), with the project's 63xx defaults as fallback. Change
// the block in one place: the root .env.
const _ports = devPorts();
export const DEV_PORTS = { frontend: _ports.frontend, backend: _ports.backend };

const normalize = (value) => (value ?? "").replace(/\\/g, "/").toLowerCase();
const rootNorm = normalize(root);

export function sleepSync(ms) {
  Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms);
}

/** Returns Map<pid, number[]> of processes LISTENing on any of `ports`. */
export function listListeners(ports) {
  const result = new Map();
  const add = (pid, port) => {
    if (!pid || pid === 0) return;
    result.set(pid, [...(result.get(pid) ?? []), port]);
  };
  if (isWindows) {
    const out = spawnSync("netstat", ["-ano", "-p", "TCP"], { encoding: "utf8" }).stdout ?? "";
    for (const line of out.split(/\r?\n/)) {
      const m = line.match(/^\s*TCP\s+\S+:(\d+)\s+\S+\s+LISTENING\s+(\d+)\s*$/i);
      if (m && ports.includes(Number(m[1]))) add(Number(m[2]), Number(m[1]));
    }
  } else {
    for (const port of ports) {
      const out =
        spawnSync("lsof", ["-ti", `tcp:${port}`, "-sTCP:LISTEN"], { encoding: "utf8" }).stdout ?? "";
      for (const pid of out.split(/\s+/).filter(Boolean)) add(Number(pid), port);
    }
  }
  return result;
}

/** Snapshot of all processes: Map<pid, {pid, ppid, name, exe, cmd}>. */
function snapshotProcesses() {
  const map = new Map();
  if (isWindows) {
    const script =
      "[Console]::OutputEncoding=[Text.Encoding]::UTF8;" +
      "Get-CimInstance Win32_Process | ForEach-Object { [pscustomobject]@{pid=$_.ProcessId;" +
      "ppid=$_.ParentProcessId;name=$_.Name;exe=$_.ExecutablePath;cmd=$_.CommandLine} } | ConvertTo-Json -Compress";
    const encoded = Buffer.from(script, "utf16le").toString("base64");
    const out = spawnSync(
      "powershell.exe",
      ["-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
      { encoding: "utf8", maxBuffer: 64 * 1024 * 1024, windowsHide: true }
    ).stdout;
    let rows = [];
    try {
      rows = JSON.parse(out || "[]");
    } catch {
      rows = [];
    }
    for (const r of Array.isArray(rows) ? rows : [rows]) {
      map.set(r.pid, { pid: r.pid, ppid: r.ppid, name: r.name ?? "", exe: r.exe ?? "", cmd: r.cmd ?? "" });
    }
  } else {
    const out = spawnSync("ps", ["-eo", "pid=,ppid=,comm=,args="], { encoding: "utf8" }).stdout ?? "";
    for (const line of out.split("\n")) {
      const m = line.match(/^\s*(\d+)\s+(\d+)\s+(\S+)\s+(.*)$/);
      if (m) map.set(Number(m[1]), { pid: Number(m[1]), ppid: Number(m[2]), name: m[3], exe: "", cmd: m[4] });
    }
  }
  return map;
}

const inRepo = (p) => normalize(`${p.exe} ${p.cmd}`).includes(rootNorm);
const isPythonOrNode = (p) => /^(python|node)/i.test(p.name);
const isDevRunner = (p) => /scripts[\\/]dev\.mjs/.test(p.cmd);
const describe = (p) => `${p.name} (pid ${p.pid}): ${p.cmd.slice(0, 140)}`;

function ancestorsOf(p, procs) {
  const chain = [];
  let cur = p;
  for (let i = 0; i < 20; i++) {
    const parent = procs.get(cur.ppid);
    if (!parent || parent.pid === cur.pid) break;
    chain.push(parent);
    cur = parent;
  }
  return chain;
}

/** Decides what to kill. Pure inspection, kills nothing. */
export function findStale(ports) {
  const procs = snapshotProcesses();
  const listeners = listListeners(ports);
  const protectedPids = new Set([process.pid, ...ancestorsOf(procs.get(process.pid) ?? { ppid: 0 }, procs).map((a) => a.pid)]);
  const kill = new Map();
  const foreign = [];

  const addWithAncestors = (p) => {
    kill.set(p.pid, p);
    for (const anc of ancestorsOf(p, procs)) {
      if (protectedPids.has(anc.pid)) break;
      if (isPythonOrNode(anc) && (inRepo(anc) || isDevRunner(anc))) kill.set(anc.pid, anc);
      else break;
    }
  };

  const orphanWorker = (p) => {
    const m = p.cmd.match(/multiprocessing\.spawn.*parent_pid=(\d+)/);
    return m && !procs.has(Number(m[1])) ? Number(m[1]) : null;
  };

  for (const [pid, listenPorts] of listeners) {
    const p = procs.get(pid);
    if (!p) continue;
    if (protectedPids.has(pid)) continue;
    const ours =
      inRepo(p) ||
      ancestorsOf(p, procs).some(inRepo) ||
      // Orphaned uvicorn worker (its reloader is dead) holding a dev port.
      (/^python/i.test(p.name) && orphanWorker(p) !== null);
    if (ours) addWithAncestors(p);
    else foreign.push({ pid, ports: listenPorts, description: describe(p) });
  }

  // Orphaned workers that run a python.exe of this repo, even if not listening yet.
  for (const p of procs.values()) {
    if (!/^python/i.test(p.name) || protectedPids.has(p.pid)) continue;
    if (orphanWorker(p) !== null && normalize(p.exe).includes(rootNorm)) kill.set(p.pid, p);
  }

  return { kill: [...kill.values()], foreign };
}

export function killTree(pid) {
  if (isWindows) {
    spawnSync("taskkill", ["/pid", String(pid), "/t", "/f"], { stdio: "ignore", windowsHide: true });
  } else {
    try {
      process.kill(-pid, "SIGKILL");
    } catch {
      try {
        process.kill(pid, "SIGKILL");
      } catch {
        /* already gone */
      }
    }
  }
}

/**
 * Kills leftovers of this repo. Returns { killed, foreign }.
 * Foreign listeners on the dev ports are reported, never killed.
 */
export function cleanupStale(ports, log = console.log) {
  const { kill, foreign } = findStale(ports);
  for (const p of kill) {
    log(`[dev] cleaning leftover ${describe(p)}`);
    killTree(p.pid);
  }
  return { killed: kill.map((p) => p.pid), foreign };
}

export function reportForeign(foreign, log = console.error) {
  for (const f of foreign) {
    log(
      `[dev] port ${f.ports.join(",")} is in use by a process that is NOT from this repo:\n` +
        `[dev]   ${f.description}\n[dev]   Stop it manually (pid ${f.pid}) and try again.`
    );
  }
}

// CLI: node scripts/dev-cleanup.mjs
if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const ports = Object.values(DEV_PORTS);
  const { killed, foreign } = cleanupStale(ports);
  if (killed.length === 0) console.log("[dev] nothing to clean.");
  else sleepSync(500);
  if (foreign.length > 0) {
    reportForeign(foreign);
    process.exit(1);
  }
  const busy = [...listListeners(ports).keys()];
  if (busy.length > 0) {
    console.error(`[dev] ports still in use by pid(s): ${busy.join(", ")}`);
    process.exit(1);
  }
  console.log(`[dev] ports ${DEV_PORTS.frontend} and ${DEV_PORTS.backend} are free.`);
}
