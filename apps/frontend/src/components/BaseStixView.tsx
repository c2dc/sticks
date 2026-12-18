import { useCallback, useEffect, useRef } from "react"
import { useTranslation } from "react-i18next"

import { StixBaseSelect } from "@/components/StixBaseSelect"
import { Button } from "@/components/ui/button"
import { getBases, type BaseStixInfo } from "@/lib/stix"
import { useAsyncData } from "@/lib/use-async-data"
import { cn } from "@/lib/utils"

export interface BaseStixViewProps {
  /**
   * STIX base version already selected in the flow. When absent, the compact
   * base picker is shown. When present, a one-line confirmation of the
   * selection is shown.
   */
  version?: string
  /**
   * Called when the Researcher picks a base. The wizard stores the selection
   * and passes it back via `version`, carrying it forward to campaign selection
   * (Req. 7.1, 7.4).
   */
  onVersionSelected?: (version: string) => void
  /**
   * Reported whenever the completion verdict is recomputed. `true` once the
   * selected version's bundle is on disk; the wizard uses this to unlock
   * campaign selection. A read failure keeps the step not completed (`false`).
   */
  onCompletionChange?: (completed: boolean) => void
}

/**
 * BaseStixView — the **STIX base selection** input step, now minimalist.
 *
 * - **No version selected** → {@link StixBaseSelect}: a compact dropdown of the
 *   known versions. Clicking a downloaded version selects it directly on the
 *   click (Req. 7.1); a version not yet on disk reveals an inline download
 *   kept as an explicit action (Req. 7.5). Selecting fires `onVersionSelected`.
 * - **Version selected** → a single-line confirmation with a "change base"
 *   action. The package overview and analytics live in the data analysis area.
 *
 * In parallel it reads `getBases()` (`GET /stix/bases`) to confirm the
 * selected base is persisted ({@link BaseStixInfo.completed})
 * and propagates that verdict via `onCompletionChange` so the wizard can unlock
 * campaign selection. The wizard's "advance" follows from this completion
 * verdict, not from any selection button.
 */
export function BaseStixView({
  version,
  onVersionSelected,
  onCompletionChange,
}: BaseStixViewProps) {
  const { t } = useTranslation("pipeline")

  // Confirm the selected base's bundle is on disk whenever the version changes.
  const selectedBase = useAsyncData<BaseStixInfo | null>(version || null, async () => {
    const bases = await getBases()
    return bases.find((base) => base.version === version) ?? null
  })
  const result = selectedBase.data
  const checking = selectedBase.loading
  const loadError = selectedBase.error ? t("baseStix.error") : null

  // Keep the last reported completion so we only notify the wizard on real
  // changes (avoids render loops when the callback is recreated each render).
  const lastCompletion = useRef<boolean | null>(null)
  const notifyCompletion = useCallback(
    (completed: boolean) => {
      if (lastCompletion.current === completed) return
      lastCompletion.current = completed
      onCompletionChange?.(completed)
    },
    [onCompletionChange],
  )

  // Report the completion verdict once the check settles: `true` when the bundle
  // is on disk, `false` without a version or on a read failure.
  useEffect(() => {
    if (!version) {
      notifyCompletion(false)
      return
    }
    if (checking) return
    notifyCompletion(result ? (result.completed ?? result.downloaded) : false)
  }, [version, checking, result, notifyCompletion])

  // Version selected: compact one-line confirmation.
  if (version) {
    return (
      <div className="flex flex-col gap-2" data-section="base-stix">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <p className="text-sm">{t("baseStix.selected", { version })}</p>
          {onVersionSelected ? (
            <Button
              variant="outline"
              size="sm"
              onClick={() => onVersionSelected("")}
            >
              {t("baseStix.changeBase")}
            </Button>
          ) : null}
        </div>
        <CompletionLine checking={checking} loadError={loadError} result={result} />
      </div>
    )
  }

  // No version selected: the compact picker.
  return (
    <div data-section="base-stix">
      <StixBaseSelect onSelectBase={(v) => onVersionSelected?.(v)} />
    </div>
  )
}

/** A single-line completion/verification/error note for the selected version. */
function CompletionLine({
  checking,
  loadError,
  result,
}: {
  checking: boolean
  loadError: string | null
  result: BaseStixInfo | null
}) {
  const { t } = useTranslation("pipeline")

  const error = loadError
  if (error) {
    return (
      <p className="text-xs text-team-red" role="alert" data-section="completion">
        {error}
      </p>
    )
  }
  if (checking) {
    return (
      <p className="text-xs text-muted-foreground" role="status" data-section="completion">
        {t("baseStix.verifying")}
      </p>
    )
  }
  const completed = result ? (result.completed ?? result.downloaded) : false
  return (
    <p
      className={cn("text-xs", completed ? "text-team-blue" : "text-muted-foreground")}
      role="status"
      data-section="completion"
      data-completed={completed}
    >
      {completed ? t("baseStix.ready") : t("baseStix.waiting")}
    </p>
  )
}

