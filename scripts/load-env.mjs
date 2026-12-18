// Loads the repository-root .env and returns a child-process env object.
//
// Why this exists: Alembic and the backend read the database URL (and other
// STICKS_/LLM_ settings) from the repository-root .env. The dev/migrate runners
// invoke them with cwd=apps/backend, where no .env lives, so without this the
// Alembic connection falls back to its localhost:5432 default and hangs. We load
// the root .env here and merge it UNDER the current process env (an already-set
// variable always wins), so nothing the caller exported is overridden.
//
// It also owns the dev host ports (frontend/backend/Postgres), so the whole
// project's port block is changed in one place: the repository-root .env
// (STICKS_FRONTEND_PORT / STICKS_BACKEND_PORT / STICKS_POSTGRES_HOST_PORT).
//
// Minimal parser (no dependency): KEY=VALUE per line, `#` comments, optional
// surrounding single/double quotes. Lines without `=` are ignored. This module
// computes its own repo root so it has no dependency on the other scripts.

import { existsSync, readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import path from "node:path";

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
export const repoRoot = path.resolve(scriptDir, "..");

// Defaults when the root .env does not set them. This project owns the 63xx
// block; move it by editing the root .env, not these fallbacks.
export const DEFAULT_FRONTEND_PORT = 6300;
export const DEFAULT_BACKEND_PORT = 6310;
export const DEFAULT_POSTGRES_HOST_PORT = 6332;

/** Parse .env text into a plain object. Does not touch process.env. */
export function parseEnv(text) {
  const out = {};
  for (const raw of text.split(/\r?\n/)) {
    const line = raw.trim();
    if (!line || line.startsWith("#")) continue;
    const eq = line.indexOf("=");
    if (eq <= 0) continue;
    const key = line.slice(0, eq).trim();
    let value = line.slice(eq + 1).trim();
    if (
      (value.startsWith('"') && value.endsWith('"')) ||
      (value.startsWith("'") && value.endsWith("'"))
    ) {
      value = value.slice(1, -1);
    }
    out[key] = value;
  }
  return out;
}

/** Values of the root .env as a plain object (empty when the file is absent). */
export function rootDotenv(file = path.join(repoRoot, ".env")) {
  if (!existsSync(file)) return {};
  return parseEnv(readFileSync(file, "utf8"));
}

/**
 * Return process.env extended with the root .env values. An existing process
 * variable always wins, so `STICKS_DATABASE_URL=... pnpm dev` still overrides
 * the file. Missing .env is not an error (returns a copy of process.env).
 */
export function envWithRootDotenv(file = path.join(repoRoot, ".env")) {
  const merged = { ...process.env };
  const parsed = rootDotenv(file);
  for (const [key, value] of Object.entries(parsed)) {
    if (merged[key] === undefined) merged[key] = value;
  }
  return merged;
}

/** A positive integer port from the merged env, else the fallback. */
function portFrom(env, key, fallback) {
  const raw = env[key];
  const n = Number.parseInt(raw ?? "", 10);
  return Number.isInteger(n) && n > 0 && n < 65536 ? n : fallback;
}

/**
 * The dev host ports, resolved from process.env then the root .env, with the
 * 63xx defaults as the final fallback. One source of truth for every runner.
 */
export function devPorts() {
  const env = envWithRootDotenv();
  return {
    frontend: portFrom(env, "STICKS_FRONTEND_PORT", DEFAULT_FRONTEND_PORT),
    backend: portFrom(env, "STICKS_BACKEND_PORT", DEFAULT_BACKEND_PORT),
    postgresHost: portFrom(env, "STICKS_POSTGRES_HOST_PORT", DEFAULT_POSTGRES_HOST_PORT),
  };
}
