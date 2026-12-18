import { useState } from "react"
import { useTranslation } from "react-i18next"
import { Boxes, MonitorCog, Network, UserRoundX } from "lucide-react"
import type { ReactNode } from "react"

import type { StixPackageEmulability } from "@/lib/stix"
import { cn } from "@/lib/utils"

/** Percent of `total` as an integer; 0 when there is nothing to divide by. */
export function percentOf(value: number, total: number): number {
  return total > 0 ? Math.round((value / total) * 100) : 0
}

type EmulabilityScope = "all" | "used"

/**
 * Emulability intelligence of one STIX version: headline answers, a breakdown
 * by target category, a table by reason with the blocking technique ids, and a
 * note about the scope. A segmented control switches the scope between all the
 * active techniques of the version and the subset used by campaigns. When the
 * version has no platform data the figures are replaced by a notice (zeros are
 * never rendered as if they were real).
 */
export function EmulabilityPanel({
  loading,
  error,
  emulability,
}: {
  loading: boolean
  error: string | null
  emulability: StixPackageEmulability | null
}) {
  const { t } = useTranslation("pipeline")
  const [scope, setScope] = useState<EmulabilityScope>("all")

  if (error) {
    return (
      <p className="text-xs text-team-red" role="alert" data-section="emulability">
        {error}
      </p>
    )
  }
  if (loading || !emulability) {
    return (
      <p className="text-xs text-muted-foreground" role="status" data-section="emulability">
        {t("analysis.emulability.loading")}
      </p>
    )
  }

  const used = emulability.campaign_used
  const isUsed = scope === "used"
  const total = isUsed ? used.techniques_total : emulability.techniques_total_active
  const summary = isUsed ? used.summary : emulability.summary
  const categories = isUsed ? used.by_target_category : emulability.by_target_category
  const reasons = isUsed ? used.by_reason : emulability.by_reason
  const combinations = isUsed ? used.other_combinations : emulability.other_combinations
  // Blocking technique ids are listed for the whole version only.
  const blockingByReason: Record<string, string[]> = isUsed
    ? {}
    : emulability.blocking_techniques_by_reason
  const headline: { id: string; value: number; icon: ReactNode; tone: string }[] = [
    {
      id: "container",
      value: summary.emulable_in_container,
      icon: <Boxes className="size-4" aria-hidden />,
      tone: "text-team-blue",
    },
    {
      id: "dispensable",
      value: summary.dispensable,
      icon: <UserRoundX className="size-4" aria-hidden />,
      tone: "text-team-purple",
    },
    {
      id: "vm",
      value: summary.vm_candidates,
      icon: <MonitorCog className="size-4" aria-hidden />,
      tone: "text-team-red",
    },
    {
      id: "outOfScope",
      value: summary.out_of_scope_targets,
      icon: <Network className="size-4" aria-hidden />,
      tone: "text-muted-foreground",
    },
  ]

  const maxCategory = categories.reduce(
    (max, item) => Math.max(max, item.count),
    0,
  )
  const barWidth = (value: number, max: number): string =>
    max > 0 ? `${Math.round((value / max) * 100)}%` : "0%"

  return (
    <section
      className="flex flex-col gap-4 rounded-md border bg-background p-4"
      data-section="emulability"
      aria-label={t("analysis.emulability.title")}
    >
      <h2 className="text-sm font-medium">{t("analysis.emulability.title")}</h2>

      <div
        role="group"
        aria-label={t("analysis.emulability.scope.label")}
        className="inline-flex w-fit rounded-md border bg-muted p-0.5 text-xs"
        data-section="emulability-scope-toggle"
      >
        {(["all", "used"] as const).map((option) => (
          <button
            key={option}
            type="button"
            aria-pressed={scope === option}
            onClick={() => setScope(option)}
            className={cn(
              "rounded px-3 py-1 font-medium transition-colors",
              scope === option
                ? "bg-background text-foreground shadow-sm"
                : "text-muted-foreground hover:text-foreground",
            )}
            data-scope={option}
          >
            {t(`analysis.emulability.scope.${option}`)}
          </button>
        ))}
      </div>

      <div className="flex flex-col gap-1 text-xs text-muted-foreground" data-section="emulability-scope">
        <p>
          {isUsed
            ? t("analysis.emulability.scopeNoteUsed", {
                total,
                all: emulability.techniques_total_active,
                excluded: emulability.techniques_revoked_or_deprecated,
              })
            : t("analysis.emulability.scopeNote", {
                total,
                used: used.techniques_total,
                excluded: emulability.techniques_revoked_or_deprecated,
              })}
        </p>
        <p>{t("analysis.emulability.firmwareNote")}</p>
      </div>

      {!emulability.platform_data_available ? (
        <div
          className="rounded-md border border-team-red/40 bg-muted p-3 text-sm"
          role="status"
          data-section="emulability-unavailable"
        >
          <p className="font-medium">{t("analysis.emulability.unavailableTitle")}</p>
          <p className="text-muted-foreground">{t("analysis.emulability.unavailableBody")}</p>
        </div>
      ) : (
        <>
          {/* Headline answers. */}
          <dl className="grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-4" data-section="emulability-headline">
            {headline.map((card) => (
              <div
                key={card.id}
                className="flex flex-col gap-1 rounded border px-3 py-2"
                data-card={card.id}
              >
                <dt className="flex items-center gap-1.5 text-xs text-muted-foreground">
                  <span className={card.tone}>{card.icon}</span>
                  {t(`analysis.emulability.headline.${card.id}.label`)}
                </dt>
                <dd className="flex items-baseline gap-2">
                  <span className={cn("text-2xl font-semibold tabular-nums", card.tone)}>
                    {card.value}
                  </span>
                  <span className="text-xs tabular-nums text-muted-foreground">
                    {t("analysis.emulability.shareOfTotal", {
                      percent: percentOf(card.value, total),
                    })}
                  </span>
                </dd>
                <dd className="text-xs text-muted-foreground">
                  {t(`analysis.emulability.headline.${card.id}.hint`)}
                </dd>
              </div>
            ))}
          </dl>

          {/* Breakdown by target category, as proportional bars. */}
          <div className="flex flex-col gap-1.5" data-section="emulability-categories">
            <p className="text-xs font-medium text-muted-foreground">
              {t("analysis.emulability.categories.title")}
            </p>
            <ul className="flex flex-col gap-1.5">
              {categories.map((item) => (
                <li key={item.category} className="flex flex-col gap-0.5" data-category={item.category}>
                  <div className="flex items-center justify-between gap-2 text-xs">
                    <span className="truncate">
                      {t(`analysis.emulability.categories.${item.category}`, {
                        defaultValue: item.category,
                      })}
                    </span>
                    <span className="shrink-0 tabular-nums text-muted-foreground">
                      {item.count} ({percentOf(item.count, total)}%)
                    </span>
                  </div>
                  <div className="h-1.5 w-full rounded-full bg-muted">
                    <div
                      className="h-1.5 rounded-full bg-team-blue"
                      style={{ width: barWidth(item.count, maxCategory) }}
                      data-bar="category"
                    />
                  </div>
                  {item.category === "other_mixed" && item.count > 0 ? (
                    <details className="text-xs" data-section="other-combinations">
                      <summary className="cursor-pointer text-team-blue">
                        {t("analysis.emulability.categories.otherCombinationsToggle", {
                          count: combinations.length,
                        })}
                      </summary>
                      <p className="mt-1 text-muted-foreground">
                        {t("analysis.emulability.categories.otherCombinationsNote")}
                      </p>
                      {combinations.length > 0 ? (
                        <ul className="mt-1 flex flex-col gap-0.5">
                          {combinations.map((combo) => (
                            <li
                              key={combo.platforms.join("+")}
                              className="flex justify-between gap-2 tabular-nums"
                            >
                              <span>{combo.platforms.join(" + ")}</span>
                              <span className="text-muted-foreground">{combo.count}</span>
                            </li>
                          ))}
                        </ul>
                      ) : (
                        <p className="mt-1 text-muted-foreground">
                          {t("analysis.emulability.categories.otherCombinationsEmpty")}
                        </p>
                      )}
                    </details>
                  ) : null}
                </li>
              ))}
            </ul>
          </div>

          {/* Table by reason code with the blocking technique ids. */}
          <div className="flex flex-col gap-1.5" data-section="emulability-reasons">
            <p className="text-xs font-medium text-muted-foreground">
              {t("analysis.emulability.reasons.title")}
            </p>
            {reasons.length > 0 ? (
              <div className="overflow-x-auto">
                <table className="w-full text-left text-xs">
                  <thead className="text-muted-foreground">
                    <tr className="border-b">
                      <th scope="col" className="py-1.5 pr-3 font-medium">
                        {t("analysis.emulability.reasons.reasonColumn")}
                      </th>
                      <th scope="col" className="py-1.5 pr-3 font-medium">
                        {t("analysis.emulability.reasons.kindColumn")}
                      </th>
                      <th scope="col" className="py-1.5 text-right font-medium">
                        {t("analysis.emulability.reasons.countColumn")}
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    {reasons.map((row) => {
                      const blocking = blockingByReason[row.reason_code] ?? []
                      return (
                        <tr key={row.reason_code} className="border-b align-top" data-reason={row.reason_code}>
                          <td className="py-1.5 pr-3">
                            <p>
                              {t(`analysis.emulability.reasons.${row.reason_code}`, {
                                defaultValue: row.reason_code,
                              })}
                            </p>
                            {blocking.length > 0 ? (
                              <details className="mt-1" data-section="blocking-techniques">
                                <summary className="cursor-pointer text-team-blue">
                                  {t("analysis.emulability.reasons.blockingToggle", {
                                    count: blocking.length,
                                  })}
                                </summary>
                                <ul className="mt-1 flex flex-wrap gap-1">
                                  {blocking.map((id) => (
                                    <li key={id} className="rounded border px-1.5 py-0.5 tabular-nums">
                                      {id}
                                    </li>
                                  ))}
                                </ul>
                              </details>
                            ) : null}
                          </td>
                          <td className="py-1.5 pr-3">
                            {t(`analysis.emulability.kinds.${row.kind}`, { defaultValue: row.kind })}
                          </td>
                          <td className="py-1.5 text-right tabular-nums">{row.count}</td>
                        </tr>
                      )
                    })}
                  </tbody>
                </table>
              </div>
            ) : (
              <p className="text-xs text-muted-foreground">{t("analysis.emulability.reasons.empty")}</p>
            )}
          </div>
        </>
      )}
    </section>
  )
}
