/*
 * Flatten a layered Tailwind bundle for browsers without cascade layers,
 * and lower it for Chromium 87. See bin/build-legacy-css.ts for why.
 */

import { transform } from 'lightningcss'

// Chromium 87, the engine in QtWebEngine 5.15 (the Pi 1-3 webview).
export const CHROME_87 = 87 << 16

/** Index just past the string that opens at `i`. */
function stringEnd(css: string, i: number): number {
  const quote = css[i]
  let j = i + 1
  while (j < css.length && css[j] !== quote) j += css[j] === '\\' ? 2 : 1
  return j + 1
}

/** Index just past the comment that opens at `i`. */
function commentEnd(css: string, i: number): number {
  const end = css.indexOf('*/', i + 2)
  return end === -1 ? css.length : end + 2
}

/** Split CSS into its top-level statements (rules and at-rules). */
export function topLevel(css: string): string[] {
  const parts: string[] = []
  let depth = 0
  let start = 0
  let i = 0
  while (i < css.length) {
    const ch = css[i]
    let next = i + 1
    if (ch === '"' || ch === "'") {
      next = stringEnd(css, i)
    } else if (css.startsWith('/*', i)) {
      next = commentEnd(css, i)
      if (depth === 0) start = next
    } else if (ch === '{') {
      depth++
    } else if (ch === '}') {
      depth--
    }
    const ends = (ch === '}' || ch === ';') && depth === 0
    if (ends) {
      parts.push(css.slice(start, next).trim())
      start = next
    }
    i = next
  }
  return parts.filter(Boolean)
}

const LAYER_NAME = /^[\w.-]+$/

/** The names in `@layer a, b;`, or null for anything else. */
function layerStatement(part: string): string[] | null {
  if (!/^@layer\s/.test(part) || !part.endsWith(';')) return null
  const names = part.slice('@layer'.length, -1).split(',').map((name) => name.trim())
  return names.every((name) => LAYER_NAME.test(name)) ? names : null
}

const LAYER_BLOCK = /^@layer\s+([\w.-]+)\s*\{/

/** The body of `@layer x { ... }`, with any nested layer blocks unwrapped. */
function unwrap(block: string): string {
  const inner = block.slice(block.indexOf('{') + 1, block.lastIndexOf('}'))
  return topLevel(inner)
    .filter((part) => !layerStatement(part))
    .map((part) => (LAYER_BLOCK.test(part) ? unwrap(part) : part))
    .join('\n')
}

/** Reorder layer blocks into declared layer order, unlayered last. */
export function reorder(css: string): string {
  const order: string[] = []
  const layered = new Map<string, string[]>()
  const unlayered: string[] = []
  // Not named `declare`: bun 1.3's TS transpiler reads a `declare(x)`
  // call statement as the `declare` keyword and drops the code.
  const addName = (name: string): void => {
    if (!order.includes(name)) order.push(name)
  }
  const addLayered = (name: string, body: string): void => {
    addName(name)
    layered.set(name, (layered.get(name) ?? []).concat(body))
  }
  for (const part of topLevel(css)) {
    const names = layerStatement(part)
    const block = LAYER_BLOCK.exec(part)
    if (names) {
      names.forEach(addName)
    } else if (block) {
      addLayered(block[1], unwrap(part))
    } else {
      unlayered.push(part)
    }
  }
  return [...order.flatMap((name) => layered.get(name) ?? []), ...unlayered].join('\n')
}

/** Rule blocks in `css` that are not `@layer` wrappers. */
export function ruleBlocks(css: string): number {
  const opens = css.split('{').length - 1
  return opens - (css.match(/@layer\s+[\w.-]+\s*\{/g) ?? []).length
}

/**
 * The layered bundle as plain CSS: layers unwrapped in cascade order,
 * then lowered for Chromium 87.
 */
export function legacyCss(css: string, filename = 'tailwind.css'): string {
  const flat = reorder(css)
  // Unwrapping drops only the layer wrappers, so every other block must
  // survive. (A bun 1.3 transpiler bug once lost whole layers here.)
  if (ruleBlocks(flat) !== ruleBlocks(css)) {
    throw new Error(`${filename}: ${ruleBlocks(css)} rule blocks became ${ruleBlocks(flat)}`)
  }
  const { code } = transform({
    filename,
    code: Buffer.from(flat),
    minify: true,
    targets: { chrome: CHROME_87 },
  })
  return code.toString()
}
