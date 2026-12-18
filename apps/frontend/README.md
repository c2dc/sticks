# Pipeline UI — Frontend

React + TypeScript SPA (Vite) for the project's **Pipeline UI** (`sticks`).
Stack: React 19, TypeScript, Vite, Tailwind CSS (dark mode via the `dark` class),
shadcn/ui (New York), and i18next (pt-BR default, pt-BR fallback).

## Scripts

```powershell
pnpm install      # install dependencies (run at the repository root or here)
pnpm run dev      # dev server at http://localhost:8000 (proxy /api -> :8010); use the root `pnpm dev` to run backend + frontend together
pnpm run build    # type-check + production build in dist/
pnpm run preview  # serve the production build
pnpm run lint     # type-check without emitting
```

## Structure

- `src/i18n/` — i18next configuration with namespaces (`common`, `pipeline`,
  `preferences`) and empty resources for `pt-BR` and `en`.
- `src/lib/api.ts` — typed HTTP client for the FastAPI backend.
- `src/lib/ws.ts` — WebSocket utility (real-time channels).
- `src/components/theme-provider.tsx` — light/dark theme (`dark` class).
- `src/components/AppLayout.tsx` — base layout.
- `src/components/PipelineOverview.tsx` — real-time view of the pipeline phases.
- `src/components/PreferencesPanel.tsx` — persisted theme and language.
- `src/components/ui/` — shadcn/ui components.

The phase screens, the campaign selector, and the emulation confirmation are
already implemented. How the system works is in `../../docs/pipeline.md`.
