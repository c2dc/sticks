import { useEffect, useState, type ReactNode } from "react"
import { useTranslation } from "react-i18next"
import { BarChart3, Rocket } from "lucide-react"

import { useTheme } from "@/components/theme-provider"
import { cn } from "@/lib/utils"

/**
 * STICKS Landing screen — entry point of the guided flow (Req. 1.1–1.5).
 *
 * Shows the STICKS brand and two option cards: "Start campaign" fires `onStart`
 * and "Data analysis" fires `onAnalyze`, which `App.tsx` wires to the flow
 * state-machine's `START` and `ANALYZE` events — the Landing itself does not
 * know the reducer.
 *
 * The entrance animations are capped at {@link LANDING_TRANSITION_MS}
 * (≤ 600 ms, Req. 1.4) and are fully disabled when the user has the system's
 * reduced-motion preference enabled (Req. 1.5), via
 * {@link usePrefersReducedMotion}.
 */

/**
 * Single duration cap for every Landing animation/transition, in milliseconds.
 * Kept ≤ 600 ms (Req. 1.4) and used both for the Tailwind utility class and the
 * inline `style.animationDuration`, so there is a single source of truth.
 */
export const LANDING_TRANSITION_MS = 600

/**
 * Hook that reports whether the user prefers reduced motion at the OS level,
 * observing `prefers-reduced-motion: reduce` via `matchMedia`.
 *
 * It is safe under SSR / environments without `window` (returns `false`) and
 * reacts to preference changes while the screen is mounted.
 */
export function usePrefersReducedMotion(): boolean {
  const [reduced, setReduced] = useState<boolean>(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") {
      return false
    }
    return window.matchMedia("(prefers-reduced-motion: reduce)").matches
  })

  useEffect(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") {
      return
    }
    const media = window.matchMedia("(prefers-reduced-motion: reduce)")
    const update = () => setReduced(media.matches)
    update()
    media.addEventListener("change", update)
    return () => media.removeEventListener("change", update)
  }, [])

  return reduced
}

export interface LandingProps {
  /** Fires the flow start (`App.tsx` wires it to the `START` event). */
  onStart: () => void
  /** Opens the data analysis area (`App.tsx` wires it to the `ANALYZE` event). */
  onAnalyze: () => void
}

export function Landing({ onStart, onAnalyze }: LandingProps) {
  const { t } = useTranslation("stix")
  const prefersReducedMotion = usePrefersReducedMotion()

  // With reduced motion we apply no animation class; the content is rendered
  // statically (Req. 1.5).
  const anim = (classes: string) => (prefersReducedMotion ? "" : classes)
  const duration = prefersReducedMotion
    ? undefined
    : { animationDuration: `${LANDING_TRANSITION_MS}ms` }

  return (
    <main className="flex min-h-[70vh] flex-col items-center justify-center px-4 text-center">
      <div
        className={cn(
          "flex max-w-2xl flex-col items-center gap-6",
          anim("animate-in fade-in slide-in-from-bottom-4 fill-mode-both"),
        )}
        style={duration}
      >
        <LandingWordmark />

        <h1 className="text-balance text-4xl font-bold tracking-tight text-foreground sm:text-5xl">
          {t("landing.title")}
        </h1>

        <p className="text-balance text-lg text-muted-foreground sm:text-xl">
          {t("landing.subtitle")}
        </p>

        {/* Two entry points: the campaign wizard and the data analysis area.
            Native buttons keep keyboard access (Tab, Enter, Space). */}
        <div
          className={cn(
            "mt-2 grid w-full gap-4 sm:grid-cols-2",
            anim("animate-in fade-in fill-mode-both"),
          )}
          style={duration}
          data-section="landing-options"
        >
          <LandingCard
            icon={<Rocket className="size-6" aria-hidden />}
            title={t("landing.start.title")}
            description={t("landing.start.description")}
            onClick={onStart}
            reducedMotion={prefersReducedMotion}
            section="start-campaign"
          />
          <LandingCard
            icon={<BarChart3 className="size-6" aria-hidden />}
            title={t("landing.analysis.title")}
            description={t("landing.analysis.description")}
            onClick={onAnalyze}
            reducedMotion={prefersReducedMotion}
            section="data-analysis"
          />
        </div>
      </div>
    </main>
  )
}

/**
 * One of the two Landing option cards. A native `<button>` so it is reachable
 * and activatable by keyboard; hover/press motion is dropped when the user
 * prefers reduced motion.
 */
function LandingCard({
  icon,
  title,
  description,
  onClick,
  reducedMotion,
  section,
}: {
  icon: ReactNode
  title: string
  description: string
  onClick: () => void
  reducedMotion: boolean
  section: string
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      data-section={section}
      className={cn(
        "flex flex-col items-center gap-3 rounded-xl border bg-card p-6 text-center text-card-foreground shadow",
        "outline-none hover:border-team-blue focus-visible:ring-2 focus-visible:ring-team-blue",
        !reducedMotion && "transition-all hover:-translate-y-0.5 hover:shadow-md",
      )}
    >
      <span className="flex size-12 items-center justify-center rounded-full bg-muted text-team-blue">
        {icon}
      </span>
      <span className="text-lg font-semibold">{title}</span>
      <span className="text-sm text-muted-foreground">{description}</span>
    </button>
  )
}

/**
 * The Landing wordmark, adapted to the theme (light × dark background) following
 * the same pattern as `NavBar`: it picks the artwork per theme and, if the image
 * fails to load, falls back to the textual "STICKS" mark (large), so the
 * identity never disappears.
 */
function LandingWordmark() {
  const { theme } = useTheme()
  const [imgOk, setImgOk] = useState(true)

  const wordmarkSrc =
    theme === "escuro"
      ? "/sticks-logomarca-modo-escuro.png"
      : "/sticks-logomarca-modo-claro.png"

  if (!imgOk) {
    return (
      <span className="text-6xl font-black tracking-tight text-foreground sm:text-7xl">
        STICKS
      </span>
    )
  }

  return (
    <img
      src={wordmarkSrc}
      alt="STICKS"
      className="h-20 w-auto sm:h-24"
      onError={() => setImgOk(false)}
    />
  )
}
