import { useEffect, useState } from "react"

import { AppLayout } from "@/components/AppLayout"
import { DataAnalysisView } from "@/components/DataAnalysisView"
import { ExecutionWizard } from "@/components/ExecutionWizard"
import { Landing } from "@/components/Landing"
import { ThemeProvider, type Theme } from "@/components/theme-provider"
import { applyLanguage } from "@/i18n"
import { useAppFlow } from "@/lib/flow"
import { getPreferences, putPreferences } from "@/lib/preferences"
import {
  readStoredTheme,
  resolveInitialTheme,
  writeStoredTheme,
} from "@/lib/theme-storage"

function App() {
  // Guided flow view state. The reducer in `lib/flow.ts` holds only the current
  // screen: Landing, the ExecutionWizard or the data analysis area. "Start
  // campaign" goes straight into the wizard at the input phase — base and
  // campaign selection happen inside the wizard, not standalone screens. "Data
  // analysis" opens the analysis area.
  const { state, dispatch } = useAppFlow()

  // Theme preference. Local storage is the source of truth so the choice
  // survives a reload instantly; on first visit it follows the OS preference.
  // Light is the last-resort default. The backend is secondary, cross-machine
  // persistence.
  const [theme, setTheme] = useState<Theme>(resolveInitialTheme)

  useEffect(() => {
    let active = true
    getPreferences()
      .then((prefs) => {
        if (!active) return
        // The backend is cross-machine persistence. Only let it drive the theme
        // when the user hasn't made a local choice on this device yet, so a
        // stored local preference (or the OS default) is never clobbered by a
        // slower network read.
        if (prefs?.theme && readStoredTheme() === null) setTheme(prefs.theme)
        // Restore the persisted language and apply it in place; no preference
        // defaults to pt-BR, and an invalid persisted value normalizes to pt-BR.
        void applyLanguage(prefs?.language)
      })
      .catch(() => {
        // Restore is best-effort: on failure we keep the local/OS theme and the
        // pt-BR language default so the UI stays usable.
      })
    return () => {
      active = false
    }
  }, [])

  // Persist the chosen theme. The user's explicit choice is written locally
  // (instant, survives reload, wins over the OS from now on) and forwarded to
  // the backend for cross-machine persistence. Runs only on an actual user
  // change, forwarded by the ThemeProvider.
  const handleThemeChange = (next: Theme) => {
    setTheme(next)
    writeStoredTheme(next)
    void putPreferences({ theme: next }).catch(() => {
      // Backend persistence is best-effort; the switch already applied
      // instantly and is remembered locally, so the user is not blocked on the
      // network.
    })
  }

  return (
    <ThemeProvider theme={theme} onThemeChange={handleThemeChange}>
      <AppLayout>{renderView()}</AppLayout>
    </ThemeProvider>
  )

  function renderView() {
    switch (state.view) {
      case "landing":
        return (
          <Landing
            onStart={() => dispatch({ type: "START" })}
            onAnalyze={() => dispatch({ type: "ANALYZE" })}
          />
        )

      case "analysis":
        // Data analysis area: package overview, analytics and emulability
        // intelligence per STIX version. "Back" returns to the Landing.
        return <DataAnalysisView onBack={() => dispatch({ type: "BACK" })} />

      case "wizard":
        // The wizard conducts all six phases, one screen per phase. It resolves
        // the base and the campaign internally (input phase); the chosen
        // campaign id then drives the flow through execution phases. "Back" from the input phase returns to
        // the Landing.
        return <ExecutionWizard onExitToStart={() => dispatch({ type: "BACK" })} />

      default:
        return null
    }
  }
}

export default App
