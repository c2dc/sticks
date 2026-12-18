import { useTranslation } from "react-i18next"

import { MermaidDiagram } from "@/components/MermaidDiagram"
import { getTopology, type Topology, type TopologyVerification } from "@/lib/topology"
import { useAsyncData } from "@/lib/use-async-data"

const VERIFICATION_STYLES: Record<TopologyVerification, string> = {
  verified: "border-green-500/50 bg-green-500/10 text-green-700 dark:text-green-300",
  unverifiable: "border-amber-500/50 bg-amber-500/10 text-amber-700 dark:text-amber-300",
  not_applicable: "border-muted-foreground/40 bg-muted/30 text-muted-foreground",
}

/**
 * TopologyPanel — the lab of the campaign's latest Run: the verification badge
 * (`verified`, `unverifiable`, `not_applicable`), one row per host (any number of
 * targets) with its address on each network, the networks and the Mermaid diagram.
 */
export function TopologyPanel({ campaign }: { campaign: string }) {
  const { t } = useTranslation("pipeline")
  const request = useAsyncData<Topology>(campaign, () => getTopology(campaign))

  if (request.loading) {
    return (
      <p className="text-sm text-muted-foreground" data-section="topology-loading" role="status">
        {t("aiRun.environment.topology.loading")}
      </p>
    )
  }
  const topology = request.data
  if (request.error !== null || !topology) {
    return (
      <p className="text-sm text-destructive" data-section="topology-error" role="alert">
        {t("aiRun.environment.topology.error")}
      </p>
    )
  }

  return (
    <div
      className="flex flex-col gap-2 rounded-md border bg-muted/20 p-2"
      data-section="topology-panel"
      data-verification={topology.verification}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
          {t("aiRun.environment.topology.title")}
        </span>
        <span
          className={`rounded-full border px-2 py-0.5 text-xs font-medium ${VERIFICATION_STYLES[topology.verification] ?? ""}`}
          data-part="verification-badge"
          title={t(`aiRun.environment.topology.verificationHint.${topology.verification}`, {
            defaultValue: topology.verification,
          })}
        >
          {t(`aiRun.environment.topology.verification.${topology.verification}`, {
            defaultValue: topology.verification,
          })}
        </span>
      </div>

      {topology.hosts.length === 0 ? (
        <p className="text-xs text-muted-foreground" data-part="hosts-empty">
          {t("aiRun.environment.topology.noHosts")}
        </p>
      ) : (
        <ul className="flex flex-col gap-1" data-part="hosts">
          {topology.hosts.map((host) => (
            <li
              key={host.container}
              className="flex flex-wrap items-center gap-2 rounded border border-dashed p-1.5 text-xs"
              data-part="host"
              data-role={host.role}
            >
              <span className="font-medium">{host.name}</span>
              <span className="text-muted-foreground">
                {t(`aiRun.environment.topology.role.${host.role}`, { defaultValue: host.role })}
                {host.role_key ? ` · ${host.role_key}` : ""}
              </span>
              {host.image ? <span className="text-muted-foreground">{host.image}</span> : null}
              <span className="font-mono text-muted-foreground">{host.ips.join(", ")}</span>
              <span className="text-muted-foreground">
                {t(`aiRun.environment.topology.source.${host.source}`, {
                  defaultValue: host.source,
                })}
              </span>
            </li>
          ))}
        </ul>
      )}

      {topology.networks.length > 0 ? (
        <ul className="flex flex-col gap-1" data-part="networks">
          {topology.networks.map((network) => (
            <li key={network.name} className="text-xs text-muted-foreground" data-part="network">
              <span className="font-medium">{network.name}</span>{" "}
              <span className="font-mono">{network.subnet}</span>
              {network.hosts.length > 0 ? ` · ${network.hosts.join(", ")}` : ""}
            </li>
          ))}
        </ul>
      ) : null}

      {topology.mermaid ? (
        <div className="overflow-auto rounded-md border p-2" data-part="diagram">
          <MermaidDiagram definition={topology.mermaid} />
        </div>
      ) : null}
    </div>
  )
}
