# Pipeline_UI — Frontend (React + TypeScript + Vite)
#
# Minimal, Docker Desktop friendly image. Application-layer service ONLY:
# it never joins the internal attack networks. It talks to the backend over
# the application-layer bridge network (service name: backend).
#
# BUILD CONTEXT = REPOSITORY ROOT (see ops/docker/docker-compose.yml). The pnpm
# workspace keeps its single lockfile (pnpm-lock.yaml) and pnpm-workspace.yaml at
# the repo root, so the image is built with:
#   docker build -f apps/frontend/Dockerfile .
# pnpm is provided by corepack, pinned by the "packageManager" field of the root
# package.json.
#
# Multi-stage build:  (sweep-allow: Docker term)
#   1. `build`   — installs ALL dependencies (including devDependencies) so the
#                  `tsc -b && vite build` step can resolve types and plugins.
#   2. runtime   — installs the dependencies needed to run `vite preview` and
#                  serves the pre-built `dist/` bundle.
#
# NODE_ENV is deliberately NOT set to "production" during `pnpm install`, because
# that would make pnpm skip devDependencies (typescript, vite, @vitejs/plugin-react,
# @types/*), which the build and `vite preview` require.

# ---------------------------------------------------------------------------
# Builder image: full toolchain, produces dist/
# ---------------------------------------------------------------------------
FROM node:24-slim AS build
WORKDIR /app

# Enable pnpm through corepack (version pinned by "packageManager" in package.json).
# A recent corepack is installed first: the one bundled with node:24 predates the
# current npm registry signing keys and cannot download new pnpm releases.
RUN npm install -g corepack@latest && corepack enable

# Vite inlines VITE_* env vars at BUILD time (not runtime). The browser loads
# the SPA from the frontend's own origin (:8080) and must call the backend at the
# host-published port (:8010) — `vite preview` does NOT proxy /api like the
# dev server does. So these must be baked into the bundle here, as build args,
# otherwise the client falls back to the relative `/api` and gets index.html.
ARG VITE_API_BASE_URL=http://localhost:8010/api
ARG VITE_WS_BASE_URL=ws://localhost:8010
ENV VITE_API_BASE_URL=$VITE_API_BASE_URL \
    VITE_WS_BASE_URL=$VITE_WS_BASE_URL

# Install dependencies first for better layer caching: only the workspace manifests
# and the lockfile are copied. Only the frontend package (and its deps) is installed.
COPY package.json pnpm-lock.yaml pnpm-workspace.yaml ./
COPY apps/frontend/package.json ./apps/frontend/package.json
RUN pnpm install --frozen-lockfile --filter ./apps/frontend...

# Copy the frontend source and build the production bundle (dist/).
COPY apps/frontend ./apps/frontend
RUN pnpm --filter ./apps/frontend run build

# ---------------------------------------------------------------------------
# Runtime image: lean image that serves the built bundle via vite preview
# ---------------------------------------------------------------------------
FROM node:24-slim
WORKDIR /app
RUN npm install -g corepack@latest && corepack enable

# Install dependencies needed to run `vite preview`. Dev dependencies are
# included (NODE_ENV is not "production") so `vite` is available.
COPY package.json pnpm-lock.yaml pnpm-workspace.yaml ./
COPY apps/frontend/package.json ./apps/frontend/package.json
RUN pnpm install --frozen-lockfile --filter ./apps/frontend...

# Bring in only the built artifacts from the builder image.
COPY --from=build /app/apps/frontend/dist ./apps/frontend/dist

# vite preview serves the built bundle. --host makes it reachable from outside
# the container; the backend is proxied by the browser via VITE_API_BASE_URL.
EXPOSE 4173
CMD ["pnpm", "--filter", "./apps/frontend", "run", "preview", "--host", "0.0.0.0", "--port", "4173"]
