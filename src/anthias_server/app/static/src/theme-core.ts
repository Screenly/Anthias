/*
 * Theme logic, kept free of side effects so it can be unit-tested.
 * theme.ts is the entry point that runs it; see there for the why.
 */

export const STORAGE_KEY = 'anthias.appearance'

export type Choice = 'light' | 'dark' | 'system'
export type Theme = 'light' | 'dark'

const CHOICES: ReadonlySet<string> = new Set<Choice>(['light', 'dark', 'system'])

export function isChoice(value: string | null | undefined): value is Choice {
  return value != null && CHOICES.has(value)
}

export function readChoice(storage: Storage | null): Choice {
  try {
    const stored = storage?.getItem(STORAGE_KEY)
    return isChoice(stored) ? stored : 'system'
  } catch {
    // Storage can throw (disabled cookies, some private modes).
    return 'system'
  }
}

export function resolveTheme(choice: Choice, prefersDark: boolean): Theme {
  if (choice === 'system') return prefersDark ? 'dark' : 'light'
  return choice
}

// The window's own storage, not the global one: install() can be handed
// another window (an iframe, a test double).
function storage(win: Window): Storage | null {
  try {
    return win.localStorage
  } catch {
    return null
  }
}

function syncToggles(doc: Document, choice: Choice): void {
  doc.querySelectorAll<HTMLElement>('[data-theme-choice]').forEach((el) => {
    const pressed = el.dataset.themeChoice === choice
    el.setAttribute('aria-pressed', pressed ? 'true' : 'false')
  })
}

/**
 * Wire the theme switch into a window. Returns a function that removes
 * every listener it added (the tests mount it repeatedly).
 */
export function install(win: Window): () => void {
  const doc = win.document
  const root = doc.documentElement
  const media = win.matchMedia('(prefers-color-scheme: dark)')
  let choice = readChoice(storage(win))

  const apply = (): void => {
    root.dataset.theme = resolveTheme(choice, media.matches)
    root.dataset.themePreference = choice
    syncToggles(doc, choice)
  }

  const choose = (next: Choice): void => {
    choice = next
    try {
      storage(win)?.setItem(STORAGE_KEY, next)
    } catch {
      // Not persisted, but still applied for this page.
    }
    apply()
  }

  // Follow the OS while the choice is System. MediaQueryList is an
  // EventTarget from Chromium 45, so the Pi 1-3 webview (87) has it.
  const onMediaChange = (): void => {
    if (choice === 'system') apply()
  }

  // Another tab changed the choice. `key` is null when another tab
  // cleared storage altogether, which resets this one to System too.
  const onStorage = (event: StorageEvent): void => {
    if (event.key !== null && event.key !== STORAGE_KEY) return
    choice = isChoice(event.newValue) ? event.newValue : 'system'
    apply()
  }

  const onClick = (event: Event): void => {
    const target = event.target as Element | null
    const button = target?.closest<HTMLElement>('[data-theme-choice]')
    const next = button?.dataset.themeChoice
    if (isChoice(next)) choose(next)
  }

  // The toggles are parsed after this script runs; mark the current one.
  const onReady = (): void => syncToggles(doc, choice)

  apply()
  media.addEventListener('change', onMediaChange)
  win.addEventListener('storage', onStorage)
  doc.addEventListener('click', onClick)
  if (doc.readyState === 'loading') {
    doc.addEventListener('DOMContentLoaded', onReady)
  }

  return () => {
    media.removeEventListener('change', onMediaChange)
    win.removeEventListener('storage', onStorage)
    doc.removeEventListener('click', onClick)
    doc.removeEventListener('DOMContentLoaded', onReady)
  }
}
