import { ref, watch } from 'vue'

export type ThemeMode = 'light' | 'dark' | 'system'

const STORAGE_KEY = 'cdt_switcher_theme'

function loadInitialTheme(): ThemeMode {
  try {
    const saved = localStorage.getItem(STORAGE_KEY)
    if (saved === 'light' || saved === 'dark' || saved === 'system') {
      return saved
    }
  } catch {
    // ignore storage failures
  }
  return 'system'
}

const theme = ref<ThemeMode>(loadInitialTheme())
const isDark = ref(false)
let initialized = false

function applyTheme(mode: ThemeMode) {
  const prefersDark =
    typeof window !== 'undefined' &&
    window.matchMedia &&
    window.matchMedia('(prefers-color-scheme: dark)').matches
  const dark = mode === 'dark' || (mode === 'system' && prefersDark)
  isDark.value = dark
  if (typeof document !== 'undefined') {
    document.documentElement.classList.toggle('dark', dark)
  }
}

export function useTheme() {
  if (!initialized && typeof window !== 'undefined') {
    initialized = true
    applyTheme(theme.value)

    const mq = window.matchMedia('(prefers-color-scheme: dark)')
    mq.addEventListener?.('change', () => {
      if (theme.value === 'system') {
        applyTheme('system')
      }
    })

    watch(theme, (val) => {
      try {
        localStorage.setItem(STORAGE_KEY, val)
      } catch {
        // ignore
      }
      applyTheme(val)
    })
  }

  function setTheme(next: ThemeMode) {
    theme.value = next
  }

  function cycleTheme() {
    const order: ThemeMode[] = ['light', 'dark', 'system']
    const idx = order.indexOf(theme.value)
    theme.value = order[(idx + 1) % order.length]
  }

  return {
    theme,
    isDark,
    setTheme,
    cycleTheme,
  }
}
