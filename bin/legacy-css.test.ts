// The legacy (layer-free) stylesheet transform. Run with
// `bun test bin/legacy-css.test.ts`.

import { describe, expect, test } from 'bun:test'

import { legacyCss, reorder, ruleBlocks, topLevel } from './legacy-css'

describe('topLevel', () => {
  test('splits rules and statements, ignoring braces in strings and comments', () => {
    const css = `@layer a, b;/* { */.x{content:"}"}@media (x){.y{a:b}}`
    expect(topLevel(css)).toEqual([
      '@layer a, b;',
      '.x{content:"}"}',
      '@media (x){.y{a:b}}',
    ])
  })
})

describe('reorder', () => {
  test('emits layers in declared order, then unlayered rules', () => {
    const css = [
      '@layer theme, components, utilities;',
      '@layer utilities{.u{color:red}}',
      '.plain{color:blue}',
      '@layer components{.c{color:green}}',
      '@layer theme{:root{--x:1}}',
      '@layer components{.c2{color:teal}}',
    ].join('')
    expect(reorder(css).split('\n')).toEqual([
      ':root{--x:1}',
      '.c{color:green}',
      '.c2{color:teal}',
      '.u{color:red}',
      '.plain{color:blue}',
    ])
  })

  test('a leading comment does not hide the first layer', () => {
    expect(reorder('/*! banner */\n@layer a{.a{b:c}}')).toBe('.a{b:c}')
  })

  test('unwraps nested layer blocks', () => {
    expect(reorder('@layer a{@layer b;@layer b{.x{y:z}}.w{v:u}}')).toBe(
      '.x{y:z}\n.w{v:u}',
    )
  })
})

describe('legacyCss', () => {
  const out = legacyCss(
    '@layer base, utilities;' +
      '@layer utilities{@media (width >= 40rem){.sm\\:flex{display:flex}}}' +
      '@layer base{[hidden]:where(:not([hidden=until-found])),[hidden]:not([hidden=until-found]){display:none!important}}',
  )

  test('keeps no cascade layers', () => {
    expect(out).not.toContain('@layer')
  })

  test('lowers range media queries for Chromium 87', () => {
    expect(out).toContain('@media (min-width:40rem)')
  })

  test('keeps a plain selector out of a list with :where()', () => {
    expect(out).toContain('[hidden]:not([hidden=until-found]){display:none!important}')
  })

  test('keeps the cascade order: base before utilities', () => {
    expect(out.indexOf('[hidden]')).toBeLessThan(out.indexOf('.sm\\:flex'))
  })
})

describe('layer statements', () => {
  test('only a well-formed `@layer a, b;` is a statement', () => {
    expect(reorder('@layerfoo;')).toBe('@layerfoo;')
    expect(reorder('@layer a,,b;')).toBe('@layer a,,b;')
    expect(reorder('@layer b, a;@layer a{.a{x:y}}@layer b{.b{x:y}}')).toBe('.b{x:y}\n.a{x:y}')
  })
})

describe('ruleBlocks', () => {
  test('counts rule blocks but not layer wrappers', () => {
    const css = '@layer a{.a{x:y}@media (x){.m{x:y}}}.p{x:y}'
    expect(ruleBlocks(css)).toBe(4)
    expect(ruleBlocks(reorder(css))).toBe(4)
  })
})
