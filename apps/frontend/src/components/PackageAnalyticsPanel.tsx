import { useTranslation } from "react-i18next"

import type { StixPackageAnalytics } from "@/lib/stix"

/**
 * A compact analytic dashboard for the selected version: two complementary
 * rankings read from the database via {@link getPackageAnalytics}.
 *
 * - **Techniques per campaign** — each campaign ranked by the number of ATT&CK
 *   techniques it uses (name + technique count with a proportional bar).
 * - **Campaigns per technique** — the inverse view: each ATT&CK technique
 *   ranked by the number of distinct campaigns that use it (technique id/name +
 *   campaign count with a proportional bar).
 *
 * The panel is fully isolated from `PackageOverviewPanel`: on a load
 * failure it shows a descriptive note and renders no partial data, while the
 * overview panel keeps rendering unaffected.
 */
export function PackageAnalyticsPanel({
  loading,
  error,
  analytics,
}: {
  loading: boolean
  error: string | null
  analytics: StixPackageAnalytics | null
}) {
  const { t } = useTranslation("pipeline")

  if (error) {
    return (
      <p className="text-xs text-team-red" role="alert" data-section="analytics">
        {error}
      </p>
    )
  }
  if (loading || !analytics) {
    return (
      <p
        className="text-xs text-muted-foreground"
        role="status"
        data-section="analytics"
      >
        {t("baseStix.analytics.loading")}
      </p>
    )
  }

  // Proportional bar widths are scaled to the largest value in each ranking so
  // the leader fills the track and the rest scale relative to it.
  const maxCampaign = analytics.top_campaigns.reduce(
    (max, campaign) => Math.max(max, campaign.techniques_total),
    0,
  )
  const maxTechnique = analytics.top_techniques.reduce(
    (max, technique) => Math.max(max, technique.campaigns_total),
    0,
  )

  const barWidth = (value: number, max: number): string =>
    max > 0 ? `${Math.round((value / max) * 100)}%` : "0%"

  return (
    <details
      className="group flex flex-col gap-3 rounded-md border bg-background p-3"
      data-section="analytics"
    >
      <summary className="flex cursor-pointer list-none items-center justify-between text-sm font-medium">
        <span>{t("baseStix.analytics.title")}</span>
        <span className="text-xs text-muted-foreground transition-transform group-open:rotate-180" aria-hidden>
          ▾
        </span>
      </summary>

      {/* Techniques per campaign: each campaign ranked by how many ATT&CK
          techniques it uses, with a proportional bar. */}
      <div className="flex flex-col gap-1.5" data-section="analytics-campaigns">
        <p className="text-xs font-medium text-muted-foreground">
          {t("baseStix.analytics.techniquesPerCampaign")}
        </p>
        {analytics.top_campaigns.length > 0 ? (
          <ul className="flex flex-col gap-1.5">
            {analytics.top_campaigns.map((campaign) => (
              <li
                key={campaign.campaign_key}
                className="flex flex-col gap-0.5"
                data-campaign={campaign.campaign_key}
              >
                <div className="flex items-center justify-between gap-2 text-xs">
                  <span className="flex min-w-0 items-center gap-1.5">
                    <span className="truncate">{campaign.name}</span>
                  </span>
                  <span className="shrink-0 tabular-nums text-muted-foreground">
                    {campaign.techniques_total} {t("baseStix.analytics.techniquesUnit")}
                  </span>
                </div>
                <div className="h-1.5 w-full rounded-full bg-muted">
                  <div
                    className="h-1.5 rounded-full bg-team-purple"
                    style={{
                      width: barWidth(campaign.techniques_total, maxCampaign),
                    }}
                    data-bar="campaign"
                  />
                </div>
              </li>
            ))}
          </ul>
        ) : (
          <p className="text-xs text-muted-foreground">
            {t("baseStix.analytics.techniquesPerCampaignEmpty")}
          </p>
        )}
      </div>

      {/* Campaigns per technique: the inverse view — each ATT&CK technique
          ranked by how many distinct campaigns use it, with a proportional bar. */}
      <div className="flex flex-col gap-1.5" data-section="analytics-techniques">
        <p className="text-xs font-medium text-muted-foreground">
          {t("baseStix.analytics.campaignsPerTechnique")}
        </p>
        {analytics.top_techniques.length > 0 ? (
          <ul className="flex flex-col gap-1.5">
            {analytics.top_techniques.map((technique) => (
              <li
                key={technique.technique_id}
                className="flex flex-col gap-0.5"
                data-technique={technique.technique_id}
              >
                <div className="flex items-center justify-between gap-2 text-xs">
                  <span className="flex min-w-0 items-baseline gap-1.5">
                    <span className="font-medium">{technique.technique_id}</span>
                    {technique.technique_name ? (
                      <span className="truncate text-muted-foreground">
                        {technique.technique_name}
                      </span>
                    ) : null}
                  </span>
                  <span className="shrink-0 tabular-nums text-muted-foreground">
                    {technique.campaigns_total} {t("baseStix.analytics.campaignsUnit")}
                  </span>
                </div>
                <div className="h-1.5 w-full rounded-full bg-muted">
                  <div
                    className="h-1.5 rounded-full bg-team-blue"
                    style={{
                      width: barWidth(technique.campaigns_total, maxTechnique),
                    }}
                    data-bar="technique"
                  />
                </div>
              </li>
            ))}
          </ul>
        ) : (
          <p className="text-xs text-muted-foreground">
            {t("baseStix.analytics.campaignsPerTechniqueEmpty")}
          </p>
        )}
      </div>
    </details>
  )
}
