import { api } from "@/lib/api"

/** How the topology was checked: `verified` = Docker Engine read live. */
export type TopologyVerification = "verified" | "unverifiable" | "not_applicable"

/** One lab host (backend `HostView`): one address per network attachment. */
export interface TopologyHost {
  name: string
  container: string
  /** `attacker` or `target`. */
  role: string
  ips: string[]
  role_key?: string | null
  image?: string | null
  /** `live` (read from Docker) or `planned` (from the stored plan and leases). */
  source: "live" | "planned"
}

/** One internal-only lab network (backend `NetworkView`). */
export interface TopologyNetwork {
  name: string
  subnet: string
  internal: boolean
  hosts: string[]
}

/** The lab topology of the latest Run of a campaign (backend `TopologyResponse`). */
export interface Topology {
  campaign_id: string
  name: string
  isolated: boolean
  verification: TopologyVerification
  hosts: TopologyHost[]
  networks: TopologyNetwork[]
  /** Ready-to-render Mermaid source. */
  mermaid: string
  compose_file?: string | null
}

/** Lab topology (hosts, networks, verification, Mermaid) of the campaign's latest Run. */
export function getTopology(campaign: string): Promise<Topology> {
  return api.get<Topology>(`/campaigns/${encodeURIComponent(campaign)}/topology`)
}
