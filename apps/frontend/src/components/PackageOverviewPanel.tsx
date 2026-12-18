import { useTranslation } from "react-i18next"

import type { StixPackageOverview } from "@/lib/stix"

/**
 * A compact package-overview panel for the selected version (Req. 6.4, 7.2):
 * the base identity, the UTC sync timestamp, the headline totals (campaigns,
 * actors, techniques, tactics, malware, relationships) and a curated/total
 * share, all read from the database via {@link getPackageOverview} (the
 * curated count comes from the analytics load). On a load failure it shows a
 * descriptive note and renders no partial data.
 */
export function PackageOverviewPanel({
  loading,
  error,
  overview,
}: {
  loading: boolean
  error: string | null
  overview: StixPackageOverview | null
}) {
  const { t } = useTranslation("pipeline")

  if (error) {
    return (
      <p className="text-xs text-team-red" role="alert" data-section="overview">
        {error}
      </p>
    )
  }
  if (loading || !overview) {
    return (
      <p
        className="text-xs text-muted-foreground"
        role="status"
        data-section="overview"
      >
        {t("baseStix.overview.loading")}
      </p>
    )
  }

  const totals: { key: string; label: string; value: number }[] = [
    { key: "campaigns", label: t("baseStix.overview.campaigns"), value: overview.campaigns_total },
    { key: "actors", label: t("baseStix.overview.actors"), value: overview.actors_total },
    { key: "techniques", label: t("baseStix.overview.techniques"), value: overview.techniques_total },
    { key: "tactics", label: t("baseStix.overview.tactics"), value: overview.tactics_total },
    { key: "malware", label: t("baseStix.overview.malware"), value: overview.malware_total },
    { key: "relationships", label: t("baseStix.overview.relationships"), value: overview.relationships_total },
  ]

  return (
    <details
      className="group flex flex-col gap-2 rounded-md border bg-background p-3"
      data-section="overview"
      open
    >
      <summary className="flex cursor-pointer list-none items-center justify-between text-sm font-medium">
        <span>{t("baseStix.overview.title")}</span>
        <span className="text-xs text-muted-foreground transition-transform group-open:rotate-180" aria-hidden>
          ▾
        </span>
      </summary>
      <p className="text-xs text-muted-foreground">
        {overview.name} — v{overview.version}
      </p>
      {overview.downloaded_at ? (
        <p className="text-xs text-muted-foreground" data-field="synced-at">
          {t("baseStix.overview.syncedAt", {
            datetime: formatUtc(overview.downloaded_at),
          })}
        </p>
      ) : null}

      {/* Headline totals (Req. 6.4). */}
      <dl className="grid grid-cols-2 gap-2 sm:grid-cols-3">
        {totals.map((total) => (
          <div
            key={total.key}
            className="flex flex-col rounded border px-2 py-1.5"
            data-total={total.key}
          >
            <dt className="text-xs text-muted-foreground">{total.label}</dt>
            <dd className="text-base font-semibold tabular-nums text-team-purple">
              {total.value}
            </dd>
          </div>
        ))}
      </dl>
    </details>
  )
}

/**
 * Format an ISO-8601 timestamp as a readable UTC string, always in UTC so the
 * value is never shifted by the viewer's local timezone. The backend marks the
 * value with a `Z` (Zulu/UTC) designator; we render day/month/year with the
 * `UTC` suffix to make the zone explicit to the Researcher.
 */
function formatUtc(iso: string): string {
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  const formatted = new Intl.DateTimeFormat("en-GB", {
    day: "2-digit",
    month: "2-digit",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    timeZone: "UTC",
    hour12: false,
  }).format(date)
  return `${formatted} UTC`
}
