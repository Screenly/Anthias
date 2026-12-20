// Fails when Bootstrap comes back into the web UI.
//
// The UI is Tailwind v4 utilities plus the token-driven component
// classes in static/src/css/components/. A Bootstrap class name in a
// template styles to nothing, so it reads as working markup while the
// element renders unstyled; a data-bs-* attribute wires up a behaviour
// nothing implements. Neither shows up in a diff review, so this runs
// as `bun run lint:check` in the JavaScript lint workflow.
//
// Checked:
//   - class names in every template (class="", :class and x-bind:class
//     string literals) and in the TypeScript bundles (className,
//     classList calls, class="" inside string or template literals)
//   - Bootstrap's data attributes (data-bs-*, and Bootstrap 4's
//     data-toggle / data-dismiss / data-target / data-ride / data-spy)
//   - selectors in the component CSS, so a Bootstrap name cannot be
//     reimplemented under its old spelling
//   - Bootstrap JS imports and the package.json dependencies
//   - .scss files under static/, the old Bootstrap-era pipeline
//
// Names that Tailwind also defines (text-left, flex-row, collapse,
// table-auto, ...) are not listed: in this project they are utilities.
//
//   bun bin/check-no-bootstrap.ts

import { readdirSync, readFileSync, statSync } from 'node:fs'
import { join, relative } from 'node:path'

const ROOT = join(import.meta.dir, '..')
const SERVER = join(ROOT, 'src/anthias_server')
const STATIC = join(SERVER, 'app/static')

// Exact class names that are Bootstrap's and nothing else's here.
const EXACT = new Set([
  // components
  'accordion', 'alert', 'badge', 'breadcrumb', 'btn', 'btn-close',
  'btn-group', 'btn-toolbar', 'card', 'carousel', 'close', 'collapsing',
  'dropdown', 'dropend', 'dropstart', 'dropup', 'fade', 'jumbotron',
  'list-group', 'modal', 'modal-backdrop', 'modal-body', 'modal-content',
  'modal-dialog', 'modal-footer', 'modal-header', 'modal-title', 'nav',
  'navbar', 'offcanvas', 'page-item', 'page-link', 'pagination',
  'popover', 'progress-bar', 'show', 'spinner-border', 'spinner-grow',
  'toast', 'toast-body', 'toast-container', 'toast-header', 'tooltip',
  // forms
  'form-check', 'form-check-input', 'form-check-label', 'form-control',
  'form-floating', 'form-group', 'form-label', 'form-range', 'form-row',
  'form-select', 'form-switch', 'form-text', 'input-group',
  'is-invalid', 'is-valid', 'invalid-feedback', 'valid-feedback',
  'was-validated',
  // layout
  'col', 'container-fluid', 'row',
  // utilities whose Tailwind spelling differs
  'align-baseline', 'clearfix', 'flex-column', 'flex-column-reverse',
  'flex-fill', 'font-italic', 'hstack', 'img-fluid', 'img-thumbnail',
  'initialism', 'lead', 'list-inline', 'list-inline-item',
  'list-unstyled', 'mh-100', 'min-vh-100', 'mw-100', 'pe-none',
  'rounded-circle', 'rounded-pill', 'small', 'sr-only-focusable',
  'stretched-link', 'text-body', 'text-capitalize', 'text-lowercase',
  'text-muted', 'text-reset', 'text-truncate', 'text-uppercase',
  'translate-middle', 'vh-100', 'visually-hidden',
  'visually-hidden-focusable', 'vr', 'vstack', 'vw-100',
  // Bootstrap Icons, replaced by Tabler's .ti
  'bi',
])

// Families matched by pattern. Each is Bootstrap-only in this project:
// the colour names (primary, secondary, info, light, dark, ...) are not
// roles in our @theme, which assertNoThemeCollision() below enforces.
const BS_COLOURS = 'primary|secondary|info|light|dark|white|black|body'
const PATTERNS: RegExp[] = [
  /^(accordion|alert|badge|breadcrumb|btn|card|carousel|dropdown|list-group|nav|navbar|offcanvas|popover|progress|spinner|table|toast|tooltip)-/,
  // Not a blanket modal- prefix: .modal-card, .modal-overlay,
  // .modal-section and .modal-alert are ours.
  /^modal-(dialog|content|header|body|footer|title|backdrop|static|sm|lg|xl|fullscreen)(-|$)/,
  /^(form|input-group)-/,
  /^col-/,
  /^row-cols-/,
  /^container-(sm|md|lg|xl|xxl)$/,
  /^offset-/,
  /^g[xy]?-[0-5]$/,
  /^d-(none|inline|inline-block|block|grid|table|table-row|table-cell|flex|inline-flex)$/,
  /^d-(sm|md|lg|xl|xxl)-/,
  /^fw-/,
  /^fs-[1-6]$/,
  /^lh-(1|sm|base|lg)$/,
  /^[mp][se]-(auto|[0-5])$/,
  /^[mp][se]-(sm|md|lg|xl|xxl)-/,
  /^display-[1-6]$/,
  /^font-weight-/,
  /^float-(start|end|none)$/,
  /^(text-start|text-end)$/,
  /^text-(sm|md|lg|xl|xxl)-(start|end|center)$/,
  /^position-(static|relative|absolute|fixed|sticky)$/,
  /^(top|bottom)-50$/,
  /^translate-middle-/,
  /^align-(items|self|content)-/,
  /^justify-content-/,
  /^user-select-/,
  /^link-/,
  /^ratio(-|$)/,
  /^bi-/,
  new RegExp(`^(text|bg|border|link|btn|alert|badge|table|text-bg)-(${BS_COLOURS})(-|$)`),
  /^text-(black|white)-50$/,
  /^bg-(gradient|opacity-)/,
  /^border-(top|bottom|start|end)-0$/,
]

// Valid Tailwind classes, or ours, that a pattern above would catch.
const ALLOW = new Set([
  'table-auto', 'table-fixed', 'text-white', 'bg-white', 'text-black',
  'bg-black', 'progress-bar-stripes',
])

function isBootstrap(token: string): boolean {
  // Tailwind variants (lg:, hover:, dark:) and important markers are
  // not Bootstrap syntax; judge the bare utility.
  const bare = token.replace(/^!/, '').split(':').pop() ?? token
  if (ALLOW.has(bare)) return false
  // Bootstrap never names a class BEM-style; ours always do.
  if (bare.includes('__') || bare.includes('--')) return false
  if (EXACT.has(bare)) return true
  return PATTERNS.some(re => re.test(bare))
}

function walk(dir: string, ext: string[], out: string[] = []): string[] {
  for (const name of readdirSync(dir)) {
    if (name === 'node_modules' || name === 'dist') continue
    const path = join(dir, name)
    if (statSync(path).isDirectory()) walk(path, ext, out)
    else if (ext.some(e => name.endsWith(e))) out.push(path)
  }
  return out
}

function lineOf(text: string, index: number): number {
  return text.slice(0, index).split('\n').length
}

const problems: string[] = []
// A module specifier naming Bootstrap or Popper, and the keyword that
// must precede it (past whitespace, comments and a `(`) for an import:
// `from`, `import` (side-effect or dynamic) or `require`.
const BOOTSTRAP_SPECIFIER = /['"](?:bootstrap(?:\/[^'"]*)?|@popperjs\/core)['"]/g
const IMPORT_KEYWORD = /\b(?:from|import|require)$/

/** `text` with comments blanked out, so offsets and lines still match. */
function blankComments(text: string): string {
  return text.replace(/\/\*[\s\S]*?\*\/|\/\/[^\n]*/g, (m) => m.replace(/[^\n]/g, ' '))
}
const BOOTSTRAP_GLOBAL = /\bbootstrap\.(?:Modal|Tooltip|Dropdown|Collapse|Toast|Popover|Offcanvas)\b/g

const report = (path: string, line: number, what: string): void => {
  problems.push(`${relative(ROOT, path)}:${line}  ${what}`)
}

// Strip Django tags so a class list split by {% if %} surfaces both
// branches as separate tokens. A scan rather than a lazy regex, which
// backtracks badly on an unclosed tag.
const DJANGO_CLOSERS = new Map([
  ['{%', '%}'],
  ['{{', '}}'],
])
function stripDjangoTags(value: string): string {
  let out = ''
  let i = 0
  while (i < value.length) {
    const close = DJANGO_CLOSERS.get(value.slice(i, i + 2))
    const end = close ? value.indexOf(close, i + 2) : -1
    if (end === -1) {
      out += value[i]
      i++
    } else {
      out += ' '
      i = end + 2
    }
  }
  return out
}
const STRING_LITERAL = /'([^']*)'|`([^`]*)`|"([^"]*)"/g
const DATA_ATTR = /\bdata-(bs-[\w-]+|toggle|dismiss|target|ride|spy|slide|slide-to|parent)\s*=/g

function checkTokens(path: string, line: number, value: string): void {
  for (const token of stripDjangoTags(value).split(/\s+/)) {
    if (!token || /[{}$]/.test(token)) continue
    if (isBootstrap(token)) report(path, line, `Bootstrap class "${token}"`)
  }
}

function checkLiterals(path: string, line: number, expression: string): void {
  for (const lit of expression.matchAll(STRING_LITERAL)) {
    checkTokens(path, line, lit[1] ?? lit[2] ?? lit[3] ?? '')
  }
}

function checkDataAttributes(path: string, text: string): void {
  for (const m of text.matchAll(DATA_ATTR)) {
    report(path, lineOf(text, m.index ?? 0), `Bootstrap attribute "data-${m[1]}"`)
  }
}

const templates = [
  ...walk(join(SERVER, 'app/templates'), ['.html']),
  ...walk(join(SERVER, 'controller/templates'), ['.html']),
]
for (const path of templates) {
  const text = readFileSync(path, 'utf8')
  for (const m of text.matchAll(/(:|x-bind:)?class=(?:"([^"]*)"|'([^']*)')/g)) {
    const line = lineOf(text, m.index ?? 0)
    const value = m[2] ?? m[3] ?? ''
    if (m[1]) checkLiterals(path, line, value)
    else checkTokens(path, line, value)
  }
  checkDataAttributes(path, text)
}

const scripts = walk(join(STATIC, 'src'), ['.ts']).filter(
  p => !p.endsWith('.test.ts') && !p.endsWith('.d.ts'),
)
for (const path of scripts) {
  const text = readFileSync(path, 'utf8')
  // `literals`: the match is code, so check the string literals in it;
  // otherwise it is a class list already.
  const sites: { re: RegExp; literals: boolean }[] = [
    { re: /\bclassName\s*=\s*([^;\n]+)/g, literals: true },
    { re: /\bclassList\.(?:add|remove|toggle|replace|contains)\(([^)]*)\)/g, literals: true },
    { re: /\bclass=(?:"([^"]*)"|'([^']*)')/g, literals: false },
  ]
  for (const { re, literals } of sites) {
    for (const m of text.matchAll(re)) {
      const line = lineOf(text, m.index ?? 0)
      const value = m[1] ?? m[2] ?? ''
      if (literals) checkLiterals(path, line, value)
      else checkTokens(path, line, value)
    }
  }
  checkDataAttributes(path, text)
  // Static (`from '...'`), side-effect (`import '...'`), dynamic
  // (`import('...')`) and CommonJS (`require('...')`) imports, plus the
  // global namespace.
  const code = blankComments(text)
  for (const m of code.matchAll(BOOTSTRAP_SPECIFIER)) {
    const index = m.index ?? 0
    if (IMPORT_KEYWORD.test(code.slice(0, index).trimEnd().replace(/\($/, '').trimEnd().slice(-8))) {
      report(path, lineOf(text, index), `Bootstrap JS import "${m[0]}"`)
    }
  }
  for (const m of text.matchAll(BOOTSTRAP_GLOBAL)) {
    report(path, lineOf(text, m.index ?? 0), `Bootstrap JS "${m[0]}"`)
  }
}

/** Every selector or at-rule prelude: the text before each `{`. */
function preludes(css: string): { prelude: string; index: number }[] {
  const out: { prelude: string; index: number }[] = []
  let start = 0
  for (let i = 0; i < css.length; i++) {
    if (css[i] === '{') {
      out.push({ prelude: css.slice(start, i), index: start })
      start = i + 1
    } else if (css[i] === '}' || css[i] === ';') {
      start = i + 1
    }
  }
  return out
}

// A component file may not define a Bootstrap name, even one no
// template uses yet.
const sheets = walk(join(STATIC, 'src'), ['.css'])
for (const path of sheets) {
  const text = readFileSync(path, 'utf8').replace(/\/\*[\s\S]*?\*\//g, m =>
    m.replace(/[^\n]/g, ' '),
  )
  for (const { prelude, index } of preludes(text)) {
    if (prelude.trim().startsWith('@')) continue
    for (const cls of prelude.matchAll(/\.(-?[_a-zA-Z][\w-]*)/g)) {
      if (isBootstrap(cls[1])) {
        report(path, lineOf(text, index + (cls.index ?? 0)), `Bootstrap selector ".${cls[1]}"`)
      }
    }
  }
}

for (const path of walk(STATIC, ['.scss', '.sass'])) {
  report(path, 1, 'SCSS source; components are plain CSS in static/src/css/components/')
}

const pkg = JSON.parse(readFileSync(join(ROOT, 'package.json'), 'utf8')) as {
  dependencies?: Record<string, string>
  devDependencies?: Record<string, string>
}
for (const dep of Object.keys({ ...pkg.dependencies, ...pkg.devDependencies })) {
  if (/^(bootstrap|bootstrap-icons|@popperjs\/core|popper\.js|react-bootstrap|@ng-bootstrap\/.*)$/.test(dep)) {
    report(join(ROOT, 'package.json'), 1, `Bootstrap dependency "${dep}"`)
  }
}

// The colour patterns assume Bootstrap's colour names are not roles in
// our @theme. If one becomes a role, `bg-primary` turns into a valid
// utility and the pattern has to change with it.
const theme = readFileSync(join(STATIC, 'src/tailwind.css'), 'utf8')
for (const m of theme.matchAll(/--color-([a-z]+)(?:-[\w-]+)?\s*:/g)) {
  if (new RegExp(`^(${BS_COLOURS})$`).test(m[1])) {
    report(join(STATIC, 'src/tailwind.css'), lineOf(theme, m.index ?? 0),
      `--color-${m[1]} is a theme role; update BS_COLOURS in bin/check-no-bootstrap.ts`)
  }
}

if (problems.length) {
  console.error('Bootstrap residue found:\n')
  for (const p of problems) console.error(`  ${p}`)
  console.error(
    '\nUse Tailwind utilities or the token-driven classes in ' +
      'src/anthias_server/app/static/src/css/components/.',
  )
  process.exit(1)
}
console.log(
  `No Bootstrap residue in ${templates.length} templates, ` +
    `${scripts.length} scripts and ${sheets.length} stylesheets.`,
)
