/**
 * In-memory view state machine for the guided STICKS flow.
 *
 * The flow is intentionally minimal: the Landing screen, the `ExecutionWizard`
 * and the data analysis area. The Landing offers two cards. "Start campaign"
 * (`START`) goes straight into the wizard at the input phase — base selection
 * and campaign selection happen INSIDE the wizard, one screen per phase.
 * "Data analysis" (`ANALYZE`) opens the analysis area (package overview,
 * analytics and emulability intelligence per STIX version).
 *
 * The reducer is pure and deterministic — exported on its own so the navigation
 * invariants can be checked by property tests without mounting the DOM.
 *
 * Terminology: a STIX `campaign` (the adversary campaign being reproduced) is
 * chosen in the input phase of the wizard. The chosen campaign's curated slug becomes
 * the `campaignId` that drives the flow through execution — that selection lives in the wizard,
 * not here, so this machine carries no campaign state.
 *
 * State diagram:
 *   landing  --START-->    wizard
 *   landing  --ANALYZE-->  analysis
 *   wizard   --BACK-->     landing
 *   analysis --BACK-->     landing
 *   landing  --BACK-->     landing   (no-op, floor)
 *
 * Any event that is not valid for the current view is a no-op: the reducer
 * returns the same state object unchanged.
 */
import { useReducer } from "react"

/** The screens of the flow. */
export type View = "landing" | "wizard" | "analysis"

/** Navigation state. The wizard owns base/campaign selection internally. */
export interface FlowState {
  view: View
}

/** All events the flow accepts. */
export type FlowEvent = { type: "START" } | { type: "ANALYZE" } | { type: "BACK" }

/** Initial state: the Landing screen. */
export const initialState: FlowState = { view: "landing" }

/**
 * Pure, deterministic reducer implementing exactly the state diagram above.
 *
 * `START` enters the wizard from the Landing; `ANALYZE` opens the data analysis
 * area from the Landing; `BACK` returns to the Landing from the wizard or the
 * analysis area and is a no-op on the Landing (the floor). Events not valid for
 * the current view are no-ops (the same state object is returned).
 */
export function flowReducer(state: FlowState, event: FlowEvent): FlowState {
  switch (event.type) {
    case "START":
      return state.view === "landing" ? { view: "wizard" } : state

    case "ANALYZE":
      return state.view === "landing" ? { view: "analysis" } : state

    case "BACK":
      return state.view === "wizard" || state.view === "analysis"
        ? { view: "landing" }
        : state

    default:
      return state
  }
}

/**
 * Hook wrapping `useReducer(flowReducer, initialState)`. Returns the current
 * `state` and `dispatch` (the dispatch function) for the view layer.
 */
export function useAppFlow(): {
  state: FlowState
  dispatch: (event: FlowEvent) => void
} {
  const [state, dispatch] = useReducer(flowReducer, initialState)
  return { state, dispatch }
}
