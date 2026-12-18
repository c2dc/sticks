/**
 * The provisioning steps of the environment phase, in execution order. The `step` is
 * the name the backend emits; `key` is the English i18n identifier under
 * `aiRun.environment.steps.items.`.
 */
export const PROVISIONING_STEPS = [
  { step: "subir_conteineres", key: "start_containers" },
  { step: "plan_targets", key: "plan_targets" },
  { step: "resolve_image", key: "resolve_image" },
  { step: "inspect_image", key: "inspect_image" },
  { step: "decide_preparation", key: "decide_preparation" },
  { step: "prepare_target", key: "prepare_target" },
  { step: "plan_networks", key: "plan_networks" },
  { step: "allocate_networks", key: "allocate_networks" },
  { step: "create_networks", key: "create_networks" },
  { step: "allocate_addresses", key: "allocate_addresses" },
  { step: "create_targets", key: "create_targets" },
  { step: "bind_addresses", key: "bind_addresses" },
  { step: "aguardar_saude", key: "wait_health" },
  { step: "carregar_abilities", key: "load_abilities" },
  { step: "verificar_isolamento", key: "verify_isolation" },
  { step: "build_online", key: "build_online" },
  { step: "encerrar_egresso", key: "close_egress" },
  { step: "reisolar", key: "reisolate" },
  { step: "verificar_egresso", key: "verify_egress" },
  { step: "setup_offline", key: "setup_offline" },
] as const
