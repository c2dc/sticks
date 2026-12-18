import path from "node:path"
import { defineConfig, loadEnv } from "vite"
import react from "@vitejs/plugin-react"

// The repository-root .env is the single project-wide env file. The dev host
// ports live there (STICKS_FRONTEND_PORT / STICKS_BACKEND_PORT) so the whole
// project's port block is changed in one place; 63xx are the fallbacks.
const rootEnvDir = path.resolve(__dirname, "../..")
const DEFAULT_FRONTEND_PORT = 6300
const DEFAULT_BACKEND_PORT = 6310

function port(value: string | undefined, fallback: number): number {
  const n = Number.parseInt(value ?? "", 10)
  return Number.isInteger(n) && n > 0 && n < 65536 ? n : fallback
}

// https://vite.dev/config/
export default defineConfig(({ mode }) => {
  // Load every key (no VITE_ filter) so the non-public STICKS_* port vars are
  // visible to this config. They are used here only, never exposed to the client
  // (only VITE_*-prefixed keys reach import.meta.env).
  const env = loadEnv(mode, rootEnvDir, "")
  const frontendPort = port(env.STICKS_FRONTEND_PORT, DEFAULT_FRONTEND_PORT)
  const backendPort = port(env.STICKS_BACKEND_PORT, DEFAULT_BACKEND_PORT)

  return {
    // Read .env from the repository root (single project-wide env file) instead
    // of this package's own directory. Only VITE_*-prefixed variables are ever
    // exposed to client code via import.meta.env; every other variable in the
    // root .env (backend secrets included) stays invisible to the browser.
    envDir: rootEnvDir,
    plugins: [react()],
    resolve: {
      alias: {
        "@": path.resolve(__dirname, "./src"),
      },
    },
    server: {
      // Dev server port from the root .env (STICKS_FRONTEND_PORT), else 6300.
      port: frontendPort,
      proxy: {
        // Proxy REST + WebSocket to the FastAPI backend during dev.
        "/api": {
          target: `http://localhost:${backendPort}`,
          changeOrigin: true,
        },
        "/ws": {
          target: `ws://localhost:${backendPort}`,
          ws: true,
          changeOrigin: true,
        },
      },
    },
  }
})
