/*
 * Build dist/css/tailwind.legacy.css (from the built dist/css/tailwind.css)
 * for the Qt5 webview (Pi 1-3).
 *
 * That webview is QtWebEngine 5.15, i.e. Chromium 87. It predates cascade
 * layers (Chrome 99), so it drops every `@layer` block of tailwind.css
 * whole: tokens, reset, components and utilities. The device renders two
 * of our pages itself, the splash page and the Wi-Fi hotspot page, and
 * both link this file instead.
 *
 * The transform (bin/legacy-css.ts) keeps the cascade the layered file
 * has:
 *   1. Every layer block is unwrapped, and the contents are emitted in
 *      the layer order the file declares (`@layer theme, base, ...;`),
 *      lowest first, then the unlayered rules. Unlayered CSS cascades by
 *      source order, so later layers still beat earlier ones. Order can't
 *      express that !important inverts between layers, which only
 *      matters where two layers both mark the same property important on
 *      one element; the bundle has no such pair.
 *   2. Lightning CSS lowers what Chromium 87 cannot parse, chiefly the
 *      `@media (width >= 40rem)` range syntax Tailwind emits, which would
 *      otherwise turn every responsive utility off, and it keeps rules
 *      with :where() apart so they can't take a plain selector down with
 *      them.
 *
 * The result renders the same in current browsers (checked pixel for
 * pixel), so the two pages use it unconditionally rather than sniffing
 * the user agent. bin/legacy-css.test.ts covers the transform.
 */

import { existsSync, readFileSync, watch, writeFileSync } from 'node:fs'
import { join, relative } from 'node:path'

import { legacyCss } from './legacy-css'

const ROOT = join(import.meta.dir, '..')
const CSS = join(ROOT, 'src/anthias_server/app/static/dist/css')
const input = join(CSS, 'tailwind.css')
const output = join(CSS, 'tailwind.legacy.css')
const name = relative(ROOT, output)

// Returns false instead of exiting, so watch mode survives a bad build.
const build = (): boolean => {
  const source = readFileSync(input, 'utf8')
  const css = legacyCss(source, input)
  if (css.includes('@layer')) {
    console.error(`${name}: @layer survived the flattening`)
    return false
  }
  writeFileSync(output, css)
  console.log(`${name}: ${css.length} bytes, no cascade layers`)
  return true
}

if (!process.argv.includes('--watch')) {
  if (!build()) process.exit(1)
} else {
  // `bun run dev`: follow the Tailwind watcher's output. Watch the
  // directory rather than the file, because the file may not exist yet
  // on a fresh checkout and is rewritten (not appended) on each change.
  let timer: ReturnType<typeof setTimeout> | undefined
  const rebuild = () => {
    clearTimeout(timer)
    timer = setTimeout(() => {
      if (!existsSync(input)) return
      try {
        build()
      } catch (error) {
        console.error(`${name}: ${String(error)}`)
      }
    }, 100)
  }
  rebuild()
  watch(CSS, (_event, file) => {
    if (file === 'tailwind.css') rebuild()
  })
}
