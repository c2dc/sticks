import { useTranslation } from "react-i18next"

import { percentOf } from "@/components/EmulabilityPanel"
import type { StixEmulabilityVersionRow } from "@/lib/stix"
import { cn } from "@/lib/utils"

/**
 * Comparison of the emulability across the persisted STIX versions: one row per
 * version, with the selected version highlighted. Every cell has two lines: all
 * active techniques of the version, then the subset used by campaigns. Rows without platform
 * data show an "unavailable" indicator instead of zeros.
 */
export function EmulabilityVersionsTable({
  loading,
  error,
  rows,
  selectedVersion,
}: {
  loading: boolean
  error: string | null
  rows: StixEmulabilityVersionRow[] | null
  selectedVersion?: string
}) {
  const { t } = useTranslation("pipeline")

  if (error) {
    return (
      <p className="text-xs text-team-red" role="alert" data-section="emulability-compare">
        {error}
      </p>
    )
  }
  if (loading || !rows) {
    return (
      <p className="text-xs text-muted-foreground" role="status" data-section="emulability-compare">
        {t("analysis.compare.loading")}
      </p>
    )
  }

  return (
    <section
      className="flex flex-col gap-2 rounded-md border bg-background p-4"
      data-section="emulability-compare"
      aria-label={t("analysis.compare.title")}
    >
      <h2 className="text-sm font-medium">{t("analysis.compare.title")}</h2>
      <p className="text-xs text-muted-foreground">{t("analysis.compare.scopeHint")}</p>
      {rows.length === 0 ? (
        <p className="text-xs text-muted-foreground">{t("analysis.compare.empty")}</p>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="text-muted-foreground">
              <tr className="border-b">
                <th scope="col" className="py-1.5 pr-3 font-medium">{t("analysis.compare.version")}</th>
                <th scope="col" className="py-1.5 pr-3 text-right font-medium">{t("analysis.compare.techniques")}</th>
                <th scope="col" className="py-1.5 pr-3 text-right font-medium">{t("analysis.compare.container")}</th>
                <th scope="col" className="py-1.5 pr-3 text-right font-medium">{t("analysis.compare.dispensable")}</th>
                <th scope="col" className="py-1.5 pr-3 text-right font-medium">{t("analysis.compare.vm")}</th>
                <th scope="col" className="py-1.5 pr-3 text-right font-medium">{t("analysis.compare.outOfScope")}</th>
                <th scope="col" className="py-1.5 text-right font-medium">{t("analysis.compare.containerShare")}</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => {
                const selected = row.version === selectedVersion
                return (
                  <tr
                    key={row.version}
                    className={cn("border-b", selected && "bg-muted font-medium")}
                    data-version={row.version}
                    aria-current={selected ? "true" : undefined}
                  >
                    <th scope="row" className="py-1.5 pr-3 font-medium">
                      v{row.version}
                      {selected ? (
                        <span className="ml-1.5 font-normal text-team-blue">
                          ({t("analysis.compare.selected")})
                        </span>
                      ) : null}
                    </th>
                    <td className="py-1.5 pr-3 text-right tabular-nums align-top">
                      <TwoLines
                        all={row.techniques_total}
                        used={row.campaign_used.techniques_total}
                        scopeAll={t("analysis.compare.scopeAll")}
                        scopeUsed={t("analysis.compare.scopeUsed")}
                      />
                      {row.techniques_revoked_or_deprecated > 0 ? (
                        <span className="block text-[11px] font-normal text-muted-foreground">
                          {t("analysis.compare.excluded", {
                            count: row.techniques_revoked_or_deprecated,
                          })}
                        </span>
                      ) : null}
                    </td>
                    {row.platform_data_available ? (
                      <>
                        {(
                          [
                            ["emulable_in_container", false],
                            ["dispensable", false],
                            ["vm_candidates", false],
                            ["out_of_scope_targets", false],
                            ["emulable_in_container", true],
                          ] as const
                        ).map(([key, share], index) => (
                          <td
                            key={`${key}-${index}`}
                            className={cn(
                              "py-1.5 text-right tabular-nums align-top",
                              !share && "pr-3",
                            )}
                          >
                            <TwoLines
                              all={
                                share
                                  ? percentOf(row.summary[key], row.techniques_total)
                                  : row.summary[key]
                              }
                              used={
                                share
                                  ? percentOf(
                                      row.campaign_used.summary[key],
                                      row.campaign_used.techniques_total,
                                    )
                                  : row.campaign_used.summary[key]
                              }
                              suffix={share ? "%" : ""}
                              scopeAll={t("analysis.compare.scopeAll")}
                              scopeUsed={t("analysis.compare.scopeUsed")}
                            />
                          </td>
                        ))}
                      </>
                    ) : (
                      <td
                        colSpan={5}
                        className="py-1.5 text-right text-muted-foreground"
                        data-unavailable="true"
                      >
                        {t("analysis.compare.unavailable")}
                      </td>
                    )}
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
    </section>
  )
}

/** Two stacked figures: all active techniques (first line) and campaign-used (second). */
function TwoLines({
  all,
  used,
  suffix = "",
  scopeAll,
  scopeUsed,
}: {
  all: number
  used: number
  suffix?: string
  scopeAll: string
  scopeUsed: string
}) {
  return (
    <>
      <span className="block" title={scopeAll}>
        {all}
        {suffix}
      </span>
      <span className="block text-muted-foreground" title={scopeUsed}>
        {used}
        {suffix}
      </span>
    </>
  )
}