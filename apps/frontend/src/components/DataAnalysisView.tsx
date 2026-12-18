import { useState } from "react"
import { useTranslation } from "react-i18next"
import { ArrowLeft } from "lucide-react"

import { EmulabilityPanel } from "@/components/EmulabilityPanel"
import { EmulabilityVersionsTable } from "@/components/EmulabilityVersionsTable"
import { PackageAnalyticsPanel } from "@/components/PackageAnalyticsPanel"
import { PackageOverviewPanel } from "@/components/PackageOverviewPanel"
import { StixBaseSelect } from "@/components/StixBaseSelect"
import { Button } from "@/components/ui/button"
import {
  getEmulabilityVersions,
  getPackageAnalytics,
  getPackageEmulability,
  getPackageOverview,
} from "@/lib/stix"
import { useAsyncData } from "@/lib/use-async-data"

/**
 * Data analysis area: pick a downloaded STIX version and see its package
 * overview, the analytics rankings and the emulability intelligence, plus a
 * comparison of the emulability across all persisted versions. Every request
 * has its own loading and error state, so one failure never hides the others.
 */
export function DataAnalysisView({ onBack }: { onBack: () => void }) {
  const { t } = useTranslation("pipeline")
  const [version, setVersion] = useState<string>("")
  const key = version || null

  const overviewState = useAsyncData(key, () => getPackageOverview(version))
  const analyticsState = useAsyncData(key, () => getPackageAnalytics(version))
  const emulabilityState = useAsyncData(key, () => getPackageEmulability(version))
  const versionsState = useAsyncData("emulability-versions", getEmulabilityVersions)

  return (
    <div className="flex w-full flex-col gap-4" data-section="data-analysis">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-col">
          <h1 className="text-lg font-bold tracking-tight">{t("analysis.title")}</h1>
          <p className="text-sm text-muted-foreground">{t("analysis.subtitle")}</p>
        </div>
        <Button variant="outline" size="sm" onClick={onBack}>
          <ArrowLeft className="size-4" aria-hidden />
          {t("analysis.back")}
        </Button>
      </div>

      <div className="flex flex-col gap-2 rounded-md border bg-background p-4" data-section="analysis-version">
        <h2 className="text-sm font-medium">{t("analysis.versionTitle")}</h2>
        <StixBaseSelect onSelectBase={setVersion} />
        <p className="text-xs text-muted-foreground">
          {version ? t("analysis.selectedVersion", { version }) : t("analysis.selectPrompt")}
        </p>
      </div>

      {version ? (
        <>
          <PackageOverviewPanel
            loading={overviewState.loading}
            error={overviewState.error ? t("baseStix.overview.error") : null}
            overview={overviewState.data}
          />
          <PackageAnalyticsPanel
            loading={analyticsState.loading}
            error={analyticsState.error ? t("baseStix.analytics.error") : null}
            analytics={analyticsState.data}
          />
          <EmulabilityPanel
            loading={emulabilityState.loading}
            error={emulabilityState.error ? t("analysis.emulability.error") : null}
            emulability={emulabilityState.data}
          />
        </>
      ) : null}

      <EmulabilityVersionsTable
        loading={versionsState.loading}
        error={versionsState.error ? t("analysis.compare.error") : null}
        rows={versionsState.data}
        selectedVersion={version || undefined}
      />
    </div>
  )
}
