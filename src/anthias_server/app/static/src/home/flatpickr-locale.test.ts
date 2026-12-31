import { afterEach, describe, expect, test } from 'bun:test'
import { German } from 'flatpickr/dist/l10n/de'
import { Esperanto } from 'flatpickr/dist/l10n/eo'
import { Spanish } from 'flatpickr/dist/l10n/es'
import { French } from 'flatpickr/dist/l10n/fr'
import { Portuguese } from 'flatpickr/dist/l10n/pt'

import { flatpickrLocale } from './flatpickr-locale'

afterEach(() => {
  document.documentElement.lang = ''
})

describe('flatpickrLocale', () => {
  test('English uses Flatpickr’s built-in default', () => {
    expect(flatpickrLocale()).toBeUndefined()
    document.documentElement.lang = 'en'
    expect(flatpickrLocale()).toBeUndefined()
  })

  test.each([
    ['de', German],
    ['eo', Esperanto],
    ['es', Spanish],
    ['fr', French],
    ['pt-br', Portuguese],
  ])('%s gets its own month and weekday names', (lang, locale) => {
    document.documentElement.lang = lang
    expect(flatpickrLocale()).toBe(locale)
  })

  test('a region tag falls back to its base language', () => {
    document.documentElement.lang = 'de-DE'
    expect(flatpickrLocale()).toBe(German)
  })

  test('a language without a Flatpickr locale stays English', () => {
    document.documentElement.lang = 'xx'
    expect(flatpickrLocale()).toBeUndefined()
  })
})
