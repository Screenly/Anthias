import { afterEach, describe, expect, test } from 'bun:test'

import {
  currentLanguage,
  gettext,
  interpolate,
  ngettext,
  npgettext,
  pgettext,
} from './i18n'

afterEach(() => {
  delete window.django
  document.documentElement.lang = ''
})

describe('without a catalog (window.django absent)', () => {
  test('gettext and pgettext return the source text', () => {
    expect(gettext('Save changes')).toBe('Save changes')
    expect(pgettext('verb', 'Open')).toBe('Open')
  })

  test('ngettext and npgettext pick English plural forms', () => {
    expect(ngettext('%(n)s asset', '%(n)s assets', 1)).toBe('%(n)s asset')
    expect(ngettext('%(n)s asset', '%(n)s assets', 0)).toBe('%(n)s assets')
    expect(ngettext('%(n)s asset', '%(n)s assets', 2)).toBe('%(n)s assets')
    expect(npgettext('ctx', 'file', 'files', 1)).toBe('file')
    expect(npgettext('ctx', 'file', 'files', 5)).toBe('files')
  })

  test('a partial catalog falls back per function', () => {
    window.django = { gettext: (m) => `[${m}]` }
    expect(gettext('Hello')).toBe('[Hello]')
    expect(pgettext('ctx', 'Hello')).toBe('Hello')
    expect(ngettext('one', 'many', 3)).toBe('many')
  })
})

describe('with a fake window.django catalog', () => {
  test('every helper reads from the catalog', () => {
    const calls: string[] = []
    window.django = {
      gettext: (m) => (m === 'Remove' ? 'Forigi' : m),
      pgettext: (ctx, m) => `${ctx}|${m}`,
      ngettext: (s, p, n) => {
        calls.push(`${s}/${p}/${n}`)
        return n === 1 ? 'unu dosiero' : 'dosieroj'
      },
      npgettext: (ctx, s, p, n) => `${ctx}:${n === 1 ? s : p}`,
    }
    expect(gettext('Remove')).toBe('Forigi')
    expect(gettext('Untranslated')).toBe('Untranslated')
    expect(pgettext('duration', '%(seconds)ss')).toBe('duration|%(seconds)ss')
    expect(ngettext('file', 'files', 1)).toBe('unu dosiero')
    expect(ngettext('file', 'files', 4)).toBe('dosieroj')
    expect(calls).toEqual(['file/files/1', 'file/files/4'])
    expect(npgettext('c', 'a', 'b', 2)).toBe('c:b')
  })
})

describe('interpolate', () => {
  test('fills named placeholders, in any order and repeated', () => {
    expect(
      interpolate('%(name)s moved to position %(position)s of %(total)s.', {
        name: 'Clock',
        position: 2,
        total: 5,
      }),
    ).toBe('Clock moved to position 2 of 5.')
    expect(interpolate('%(b)s %(a)s %(b)s', { a: 'x', b: 'y' })).toBe('y x y')
  })

  test('leaves unknown placeholders in place', () => {
    expect(interpolate('Uploaded %(nmae)s', { name: 'a.png' })).toBe(
      'Uploaded %(nmae)s',
    )
  })

  test('does not read inherited properties', () => {
    expect(interpolate('%(toString)s', {})).toBe('%(toString)s')
  })

  test('inserts values literally, without re-expanding them', () => {
    expect(interpolate('%(a)s', { a: '%(b)s', b: 'no' })).toBe('%(b)s')
  })
})

describe('currentLanguage', () => {
  test('reads <html lang>, defaulting to en', () => {
    expect(currentLanguage()).toBe('en')
    document.documentElement.lang = 'eo'
    expect(currentLanguage()).toBe('eo')
  })
})
