/*
 * Flatten a layered Tailwind bundle for browsers without cascade layers,
 * and lower it for Chromium 87. See bin/build-legacy-css.ts for why.
 */

import { transform } from 'lightningcss'

// Chromium 87, the engine in QtWebEngine 5.15 (the Pi 1-3 webview).
export const CHROME_87 = 87 << 16

/** Split CSS into its top-level statements (rules and at-rules). */
export function topLevel(css: string): string[] {
  const parts: string[] = []
  let depth = 0
  let start = 0
  let quote = ''
  for (let i = 0; i < css.length; i++) {
    const ch = css[i]
    if (quote) {
      if (ch === '\\') i++
      else if (ch === quote) quote = ''
    } else if (ch === '"' || ch === "'") {
      quote = ch
    } else if (css.startsWith('/*', i)) {
      i = css.indexOf('*/', i + 2) + 1
      if (depth === 0) start = i + 1
    } else if (ch === '{') {
      depth++
    } else if (ch === '}' && --depth === 0) {
      parts.push(css.slice(start, i + 1).trim())
      start = i + 1
    } else if (ch === ';' && depth === 0) {
      parts.push(css.slice(start, i + 1).trim())
      start = i + 1
    }
  }
  return parts.filter(Boolean)
}

const LAYER_STATEMENT = /^@layer\s+([\w\s,.-]+);$/
const LAYER_BLOCK = /^@layer\s+([\w.-]+)\s*\{/

/** The body of `@layer x { ... }`, with any nested layer blocks unwrapped. */
function unwrap(block: string): string {
  const inner = block.slice(block.indexOf('{') + 1, block.lastIndexOf('}'))
  return topLevel(inner)
    .filter((part) => !LAYER_STATEMENT.test(part))
    .map((part) => (LAYER_BLOCK.test(part) ? unwrap(part) : part))
    .join('\n')
}

/** Reorder layer blocks into declared layer order, unlayered last. */
export function reorder(css: string): string {
  const order: string[] = []
  const layered = new Map<string, string[]>()
  const unlayered: string[] = []
  const declare = (name: string): void => {
    if (!order.includes(name)) order.push(name)
  }
  for (const part of topLevel(css)) {
    const statement = LAYER_STATEMENT.exec(part)
    const block = LAYER_BLOCK.exec(part)
    if (statement) {
      statement[1].split(',').forEach((name) => declare(name.trim()))
    } else if (block) {
      declare(block[1])
      layered.set(block[1], [...(layered.get(block[1]) ?? []), unwrap(part)])
    } else {
      unlayered.push(part)
    }
  }
  return [...order.flatMap((name) => layered.get(name) ?? []), ...unlayered].join('\n')
}

/**
 * The layered bundle as plain CSS: layers unwrapped in cascade order,
 * then lowered for Chromium 87.
 */
export function legacyCss(css: string, filename = 'tailwind.css'): string {
  const { code } = transform({
    filename,
    code: Buffer.from(reorder(css)),
    minify: true,
    targets: { chrome: CHROME_87 },
  })
  return code.toString()
}
