/*
 * Theme logic, kept free of side effects so it can be unit-tested.
 * theme.ts is the entry point that runs it; see there for the why.
 */

export const STORAGE_KEY = 'anthias.appearance'

export type Choice = 'light' | 'dark' | 'system'
export type Theme = 'light' | 'dark'

const CHOICES: readonly Choice[] = ['light', 'dark', 'system']

export function isChoice(value: string | null | undefined): value is Choice {
  return CHOICES.includes(value as Choice)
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

function storage(): Storage | null {
  try {
    return window.localStorage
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

export function install(win: Window): void {
  const doc = win.document
  const root = doc.documentElement
  const media = win.matchMedia('(prefers-color-scheme: dark)')
  let choice = readChoice(storage())

  const apply = (): void => {
    root.setAttribute('data-theme', resolveTheme(choice, media.matches))
    root.setAttribute('data-theme-preference', choice)
    syncToggles(doc, choice)
  }

  const choose = (next: Choice): void => {
    choice = next
    try {
      storage()?.setItem(STORAGE_KEY, next)
    } catch {
      // Not persisted, but still applied for this page.
    }
    apply()
  }

  apply()

  // Follow the OS while the choice is System.
  const onMediaChange = (): void => {
    if (choice === 'system') apply()
  }
  if (typeof media.addEventListener === 'function') {
    media.addEventListener('change', onMediaChange)
  } else {
    // Chromium < 45 / Safari < 14 (the Qt5 webview is newer, but cheap).
    media.addListener(onMediaChange)
  }

  // Another tab changed the choice.
  win.addEventListener('storage', (event) => {
    if (event.key !== STORAGE_KEY) return
    choice = isChoice(event.newValue) ? event.newValue : 'system'
    apply()
  })

  doc.addEventListener('click', (event) => {
    const target = event.target as Element | null
    const button = target?.closest<HTMLElement>('[data-theme-choice]')
    const next = button?.dataset.themeChoice
    if (isChoice(next)) choose(next)
  })

  // The toggles are parsed after this script runs; mark the current one.
  if (doc.readyState === 'loading') {
    doc.addEventListener('DOMContentLoaded', () => syncToggles(doc, choice))
  }
}
