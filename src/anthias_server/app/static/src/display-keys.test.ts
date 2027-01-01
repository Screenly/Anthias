// The Settings display-key buttons (volume, mute, input, channel) mark
// their group busy while a request is in flight, so a double click
// can't toggle mute twice. Run with
// `bun test src/anthias_server/app/static/src/display-keys.test.ts`.
//
// This drives the real htmx and Alpine against the markup the templates
// ship: the wrapper's opening tag is lifted from settings.html and each
// button from _display_key_button.html, so renaming an event or dropping
// a guard fails here. htmx 2 dispatches every event as both
// `htmx:beforeSend` and the kebab-case `htmx:before-send`; only the
// kebab-case form can be named in an HTML attribute, because attribute
// names are lowercased (`@htmx:beforeSend` would listen for
// `htmx:beforesend`, which is never dispatched).

import { beforeAll, beforeEach, describe, expect, test } from 'bun:test'

import Alpine from 'alpinejs'

declare global {
  interface Window {
    happyDOM?: { setURL(url: string): void }
  }
}

type Htmx = typeof import('htmx.org').default

interface InFlight {
  url: string
  respond(status: number, trigger?: string): void
}

const templates = `${import.meta.dir}/../../templates`

// Requests the fake XMLHttpRequest is holding open, oldest first.
let inFlight: InFlight[] = []

// An XMLHttpRequest that holds every request open until the test
// answers it, so the in-flight state can be inspected. Only the members
// htmx touches are implemented.
class FakeXhr {
  readyState = 0
  status = 0
  response = ''
  responseText = ''
  responseURL = ''
  timeout = 0
  withCredentials = false
  upload = { addEventListener(): void {} }
  onload: (() => void) | null = null
  onerror: (() => void) | null = null
  onabort: (() => void) | null = null
  ontimeout: (() => void) | null = null
  private readonly headers = new Map<string, string>()
  private url = ''

  open(_method: string, url: string): void {
    this.url = url
    this.responseURL = url
  }

  setRequestHeader(): void {}
  overrideMimeType(): void {}
  addEventListener(): void {}
  abort(): void {}

  getResponseHeader(name: string): string | null {
    return this.headers.get(name.toLowerCase()) ?? null
  }

  getAllResponseHeaders(): string {
    return [...this.headers].map(([k, v]) => `${k}: ${v}`).join('\r\n')
  }

  send(): void {
    inFlight.push({
      url: this.url,
      respond: (status: number, trigger?: string): void => {
        if (trigger) {
          this.headers.set('hx-trigger', trigger)
        }
        this.readyState = 4
        this.status = status
        this.onload?.()
      },
    })
  }
}

// happy-dom has no XPathEvaluator, which htmx uses only to find hx-on:*
// attributes. This markup has none, so an evaluator that finds nothing
// is exact.
class NoHxOnEvaluator {
  createExpression(): { evaluate(): { iterateNext(): null } } {
    return { evaluate: () => ({ iterateNext: () => null }) }
  }
}

function install(name: string, value: object): void {
  Object.defineProperty(globalThis, name, {
    value,
    configurable: true,
    writable: true,
  })
}

let htmx: Htmx
let markup = ''

async function loadMarkup(): Promise<string> {
  const settings = await Bun.file(`${templates}/settings.html`).text()
  const wrapper = settings.match(
    /<div\s+class="settings-section__actions"\s+id="display-keys"[\s\S]*?>/,
  )
  if (!wrapper) {
    throw new Error('settings.html has no #display-keys group')
  }
  const button = (
    await Bun.file(`${templates}/_display_key_button.html`).text()
  )
    .replace(/{% comment %}[\s\S]*?{% endcomment %}/g, '')
    .replace(
      '{% csrf_token %}',
      '<input type="hidden" name="csrfmiddlewaretoken" value="t">',
    )
  const one = (action: string, label: string): string =>
    button
      .replaceAll('{{ url }}', `/settings/display/volume/${action}/`)
      .replaceAll('{{ icon }}', 'ti-volume')
      .replaceAll('{{ label }}', label)
  return `${wrapper[0]}${one('up', 'Volume up')}${one('mute', 'Mute / unmute')}</div>`
}

const buttons = (): HTMLButtonElement[] => [
  ...document.querySelectorAll<HTMLButtonElement>('#display-keys button'),
]

const ariaDisabled = (): (string | null)[] =>
  buttons().map((b) => b.getAttribute('aria-disabled'))

// Resolves when htmx next dispatches `name` anywhere in the document.
const next = (name: string): Promise<void> =>
  new Promise((resolve) =>
    document.addEventListener(name, () => resolve(), { once: true }),
  )

// A click as a person makes it; false when a listener cancelled it.
const click = (button: HTMLButtonElement): boolean =>
  button.dispatchEvent(
    new MouseEvent('click', { bubbles: true, cancelable: true }),
  )

// Press a button and wait until its request is in flight and Alpine
// has rendered the busy state.
async function press(button: HTMLButtonElement): Promise<void> {
  const sent = next('htmx:beforeSend')
  click(button)
  await sent
  await Alpine.nextTick()
}

// Answer the oldest request and wait for Alpine to render the result.
async function answer(status: number, trigger?: string): Promise<void> {
  const done = next('htmx:afterRequest')
  inFlight[0].respond(status, trigger)
  await done
  await Alpine.nextTick()
}

describe('display key buttons', () => {
  beforeAll(async () => {
    install('XPathEvaluator', NoHxOnEvaluator)
    install('XMLHttpRequest', FakeXhr)
    // htmx only sends to the page's own origin, and happy-dom starts on
    // about:blank, which has none.
    window.happyDOM?.setURL('http://localhost/settings/')
    htmx = (await import('htmx.org')).default
    markup = await loadMarkup()
    Alpine.start()
  })

  beforeEach(async () => {
    inFlight = []
    document.body.innerHTML = markup
    Alpine.initTree(document.body)
    htmx.process(document.body)
    await Alpine.nextTick()
  })

  test('start idle', () => {
    expect(buttons()).toHaveLength(2)
    expect(ariaDisabled()).toEqual(['false', 'false'])
  })

  test('mark the whole group busy while a request is in flight', async () => {
    await press(buttons()[0])
    expect(inFlight.map((r) => r.url)).toEqual(['/settings/display/volume/up/'])
    // aria-disabled and the .disabled class come from the same busy
    // flag. happy-dom doesn't apply Alpine's :class bindings, so the
    // class is checked in a browser; aria-disabled proves the flag.
    expect(ariaDisabled()).toEqual(['true', 'true'])
  })

  test('cancel clicks while busy, so mute cannot toggle twice', async () => {
    await press(buttons()[0])
    const mute = buttons()[1]
    // Cancelled synchronously by the click guard: no form submission,
    // so no request, without waiting on any timer.
    expect(click(mute)).toBe(false)
    expect(click(mute)).toBe(false)
    expect(inFlight).toHaveLength(1)
  })

  test('clear the busy state when the reply arrives', async () => {
    await press(buttons()[0])
    await answer(
      204,
      JSON.stringify({ toast: { kind: 'success', message: 'Volume up' } }),
    )
    expect(ariaDisabled()).toEqual(['false', 'false'])
  })

  test('clear the busy state when the request fails', async () => {
    await press(buttons()[1])
    await answer(502)
    expect(ariaDisabled()).toEqual(['false', 'false'])
  })

  test('accept the next press once idle', async () => {
    await press(buttons()[0])
    await answer(204)
    await press(buttons()[1])
    expect(inFlight.map((r) => r.url)).toEqual([
      '/settings/display/volume/up/',
      '/settings/display/volume/mute/',
    ])
  })
})
