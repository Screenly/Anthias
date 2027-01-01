// Logic tests for the theme switch. The browser behaviour (first paint,
// real prefers-color-scheme, persistence across loads) is covered by
// the Playwright tests in tests/test_theme_switch.py; these pin the
// rules with a fake MediaQueryList so each case is one line.

import { afterEach, beforeEach, describe, expect, test } from 'bun:test'

import {
  install,
  readChoice,
  resolveTheme,
  STORAGE_KEY,
} from './theme-core'

type Listener = () => void

function fakeMedia(initial: boolean) {
  const listeners = new Set<EventListenerOrEventListenerObject>()
  const notify = (fn: EventListenerOrEventListenerObject): void => {
    const event = new Event('change')
    if (typeof fn === 'function') fn(event)
    else fn.handleEvent(event)
  }
  const media: MediaQueryList & { set(value: boolean): void } = {
    matches: initial,
    media: '(prefers-color-scheme: dark)',
    onchange: null,
    addListener: () => undefined,
    removeListener: () => undefined,
    addEventListener: (_type: string, fn: EventListenerOrEventListenerObject) =>
      listeners.add(fn),
    removeEventListener: (_type: string, fn: EventListenerOrEventListenerObject) =>
      listeners.delete(fn),
    dispatchEvent: () => true,
    set(value: boolean) {
      Object.defineProperty(media, 'matches', { value, configurable: true })
      listeners.forEach(notify)
    },
  }
  return media
}

// Each test's install(), removed again afterwards so no listener from
// one test fires in the next.
let dispose: (() => void) | undefined

function mount(prefersDark: boolean) {
  const media = fakeMedia(prefersDark)
  const win = window as Window
  win.matchMedia = () => media
  document.body.innerHTML = `
    <div role="group" aria-label="Colour theme">
      <button data-theme-choice="light" aria-pressed="false"><i></i></button>
      <button data-theme-choice="dark" aria-pressed="false"><i></i></button>
      <button data-theme-choice="system" aria-pressed="false"><i></i></button>
    </div>`
  dispose = install(win)
  return media
}

const theme = () => document.documentElement.getAttribute('data-theme')
const pressed = () =>
  Array.from(document.querySelectorAll('[aria-pressed="true"]')).map(
    (el) => (el as HTMLElement).dataset.themeChoice,
  )
const click = (choice: string) =>
  document
    .querySelector<HTMLElement>(`[data-theme-choice="${choice}"] i`)
    ?.click()

afterEach(() => {
  dispose?.()
  dispose = undefined
})

beforeEach(() => {
  localStorage.clear()
  document.documentElement.removeAttribute('data-theme')
})

describe('rules', () => {
  test('system follows the OS, explicit choices do not', () => {
    expect(resolveTheme('system', true)).toBe('dark')
    expect(resolveTheme('system', false)).toBe('light')
    expect(resolveTheme('light', true)).toBe('light')
    expect(resolveTheme('dark', false)).toBe('dark')
  })

  test('nothing or junk stored means system', () => {
    expect(readChoice(localStorage)).toBe('system')
    localStorage.setItem(STORAGE_KEY, 'sepia')
    expect(readChoice(localStorage)).toBe('system')
    localStorage.setItem(STORAGE_KEY, 'dark')
    expect(readChoice(localStorage)).toBe('dark')
  })

  test('storage that throws falls back to system', () => {
    const broken: Storage = {
      length: 0,
      clear: () => undefined,
      getItem() {
        throw new Error('denied')
      },
      key: () => null,
      removeItem: () => undefined,
      setItem: () => undefined,
    }
    expect(readChoice(broken)).toBe('system')
  })
})

describe('install', () => {
  test('defaults to system and marks that toggle pressed', () => {
    mount(true)
    expect(theme()).toBe('dark')
    expect(pressed()).toEqual(['system'])
  })

  test('a click stores the choice and moves aria-pressed', () => {
    mount(true)
    click('light')
    expect(theme()).toBe('light')
    expect(localStorage.getItem(STORAGE_KEY)).toBe('light')
    expect(pressed()).toEqual(['light'])
  })

  test('follows OS changes live only while the choice is system', () => {
    const media = mount(false)
    expect(theme()).toBe('light')
    media.set(true)
    expect(theme()).toBe('dark')
    click('light')
    media.set(false)
    media.set(true)
    expect(theme()).toBe('light')
  })

  test('a stored choice wins over the OS', () => {
    localStorage.setItem(STORAGE_KEY, 'dark')
    mount(false)
    expect(theme()).toBe('dark')
    expect(pressed()).toEqual(['dark'])
  })

  test("reads and writes the given window's storage, not the global one", () => {
    const own = new Map<string, string>([[STORAGE_KEY, 'dark']])
    const ownStorage: Storage = {
      get length() {
        return own.size
      },
      clear: () => own.clear(),
      getItem: (key: string) => own.get(key) ?? null,
      key: (index: number) => Array.from(own.keys())[index] ?? null,
      removeItem: (key: string) => {
        own.delete(key)
      },
      setItem: (key: string, value: string) => {
        own.set(key, value)
      },
    }
    localStorage.setItem(STORAGE_KEY, 'light')
    const media = fakeMedia(false)
    window.matchMedia = () => media
    document.body.innerHTML =
      '<button data-theme-choice="system" aria-pressed="false"><i></i></button>'
    const other = new Proxy(window, {
      get(target, prop) {
        if (prop === 'localStorage') return ownStorage
        const value: Window[keyof Window] = Reflect.get(target, prop, target)
        return typeof value === 'function' ? value.bind(target) : value
      },
    })
    dispose = install(other)
    expect(theme()).toBe('dark')
    click('system')
    expect(own.get(STORAGE_KEY)).toBe('system')
    expect(localStorage.getItem(STORAGE_KEY)).toBe('light')
  })

  test('clicks elsewhere leave the choice alone', () => {
    localStorage.setItem(STORAGE_KEY, 'dark')
    mount(false)
    document.body.click()
    expect(localStorage.getItem(STORAGE_KEY)).toBe('dark')
    expect(theme()).toBe('dark')
  })

  test('another tab clearing storage resets to system', () => {
    localStorage.setItem(STORAGE_KEY, 'dark')
    mount(false)
    expect(theme()).toBe('dark')
    window.dispatchEvent(new StorageEvent('storage', { key: null, newValue: null }))
    expect(theme()).toBe('light')
    expect(pressed()).toEqual(['system'])
  })

  test('another tab choosing a theme applies here', () => {
    mount(false)
    window.dispatchEvent(
      new StorageEvent('storage', { key: STORAGE_KEY, newValue: 'dark' }),
    )
    expect(theme()).toBe('dark')
  })

  test('dispose removes every listener', () => {
    const media = mount(false)
    dispose?.()
    dispose = undefined
    click('dark')
    media.set(true)
    expect(theme()).toBe('light')
  })
})
