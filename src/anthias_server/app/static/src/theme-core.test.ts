// Logic tests for the theme switch. The browser behaviour (first paint,
// real prefers-color-scheme, persistence across loads) is covered by
// the Playwright tests in tests/test_theme_switch.py; these pin the
// rules with a fake MediaQueryList so each case is one line.

import { beforeEach, describe, expect, test } from 'bun:test'

import {
  install,
  readChoice,
  resolveTheme,
  STORAGE_KEY,
} from './theme-core'

type Listener = () => void

function fakeMedia(initial: boolean) {
  const listeners: Listener[] = []
  const media: MediaQueryList & { set(value: boolean): void } = {
    matches: initial,
    media: '(prefers-color-scheme: dark)',
    onchange: null,
    addListener: (fn) => fn && listeners.push(() => fn.call(media, {} as MediaQueryListEvent)),
    removeListener: () => undefined,
    addEventListener: (_type: string, fn: EventListenerOrEventListenerObject) =>
      listeners.push(() =>
        typeof fn === 'function' ? fn(new Event('change')) : fn.handleEvent(new Event('change')),
      ),
    removeEventListener: () => undefined,
    dispatchEvent: () => true,
    set(value: boolean) {
      Object.defineProperty(media, 'matches', { value, configurable: true })
      listeners.forEach((fn) => fn())
    },
  }
  return media
}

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
  install(win)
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

  test('clicks elsewhere leave the choice alone', () => {
    localStorage.setItem(STORAGE_KEY, 'dark')
    mount(false)
    document.body.click()
    expect(localStorage.getItem(STORAGE_KEY)).toBe('dark')
    expect(theme()).toBe('dark')
  })
})
