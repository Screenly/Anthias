// The Settings display-key buttons (volume, mute, input, channel) mark
// their group busy while a request is in flight, so a double click
// can't toggle mute twice. Run with
// `bun test src/anthias_server/app/static/src/display-keys.test.ts`.
//
// This drives the real htmx and Alpine against the markup the templates
// ship: the wrapper's opening tag is lifted from settings.html and each
// button from _display_key_button.html, so renaming an event (htmx 2
// dispatches every event as both `htmx:beforeSend` and the kebab-case
// `htmx:before-send`, which is the only form an HTML attribute can
// name) or dropping a guard fails here.

import { afterAll, beforeAll, describe, expect, test } from 'bun:test'

import Alpine from 'alpinejs'

type Htmx = typeof import('htmx.org').default
let htmx: Htmx

const templates = `${import.meta.dir}/../../templates`

interface PendingXhr {
  url: string
  respond(status: number, trigger?: string): void
}

const realXhr = globalThis.XMLHttpRequest
const pending: PendingXhr[] = []

// An XMLHttpRequest that holds every request open until the test
// answers it, so the in-flight state can be inspected.
function stubXhr(): void {
  ;(globalThis as unknown as { XMLHttpRequest: unknown }).XMLHttpRequest =
    function XMLHttpRequestStub(this: Record<string, unknown>) {
      const headers: Record<string, string> = {}
      const xhr = this
      let url = ''
      xhr.upload = { addEventListener() {} }
      xhr.readyState = 0
      xhr.status = 0
      xhr.response = ''
      xhr.responseText = ''
      xhr.open = (_method: string, target: string) => {
        url = target
        xhr.responseURL = target
      }
      xhr.setRequestHeader = () => {}
      xhr.overrideMimeType = () => {}
      xhr.addEventListener = () => {}
      xhr.getResponseHeader = (name: string) =>
        headers[name.toLowerCase()] ?? null
      xhr.getAllResponseHeaders = () =>
        Object.entries(headers)
          .map(([k, v]) => `${k}: ${v}`)
          .join('\r\n')
      xhr.abort = () => {}
      xhr.send = () => {
        pending.push({
          url,
          respond(status: number, trigger?: string) {
            if (trigger) {
              headers['hx-trigger'] = trigger
            }
            xhr.readyState = 4
            xhr.status = status
            ;(xhr.onload as () => void)()
          },
        })
      }
    }
}

async function markup(): Promise<string> {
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

const settle = (): Promise<void> => new Promise((r) => setTimeout(r, 20))

describe('display key buttons', () => {
  beforeAll(async () => {
    // happy-dom has no XPathEvaluator, which htmx uses only to find
    // hx-on:* attributes. This markup has none, so an evaluator that
    // finds nothing is exact. It must exist before htmx loads.
    const scope = globalThis as unknown as Record<string, unknown>
    scope.XPathEvaluator ??= class {
      createExpression(): { evaluate(): { iterateNext(): null } } {
        return { evaluate: () => ({ iterateNext: () => null }) }
      }
    }
    // htmx only sends to the page's own origin, and happy-dom starts
    // on about:blank, which has none.
    ;(
      window as unknown as { happyDOM: { setURL(url: string): void } }
    ).happyDOM.setURL('http://localhost/settings/')
    htmx = (await import('htmx.org')).default
    stubXhr()
    document.body.innerHTML = await markup()
    ;(window as unknown as { htmx: Htmx }).htmx = htmx
    Alpine.start()
    htmx.process(document.body)
    await settle()
  })

  afterAll(() => {
    ;(globalThis as unknown as { XMLHttpRequest: unknown }).XMLHttpRequest =
      realXhr
  })

  test('start idle', () => {
    expect(buttons()).toHaveLength(2)
    for (const b of buttons()) {
      expect(b.getAttribute('aria-disabled')).toBe('false')
    }
  })

  test('mark the whole group busy while a request is in flight', async () => {
    buttons()[0].click()
    await settle()
    expect(pending.map((p) => p.url)).toEqual(['/settings/display/volume/up/'])
    // aria-disabled and the .disabled class come from the same busy
    // flag. happy-dom doesn't apply Alpine's :class bindings, so the
    // class is left to the browser check in the PR; aria-disabled
    // proves the flag flipped.
    for (const b of buttons()) {
      expect(b.getAttribute('aria-disabled')).toBe('true')
    }
  })

  test('send nothing more while busy, so mute cannot toggle twice', async () => {
    buttons()[1].click()
    buttons()[1].click()
    await settle()
    expect(pending).toHaveLength(1)
  })

  test('clear the busy state when the reply arrives', async () => {
    pending[0].respond(
      204,
      JSON.stringify({ toast: { kind: 'success', message: 'Volume up' } }),
    )
    await settle()
    for (const b of buttons()) {
      expect(b.getAttribute('aria-disabled')).toBe('false')
    }
  })

  test('accept the next press once idle', async () => {
    buttons()[1].click()
    await settle()
    expect(pending.map((p) => p.url)).toEqual([
      '/settings/display/volume/up/',
      '/settings/display/volume/mute/',
    ])
    pending[1].respond(204)
    await settle()
    expect(buttons()[1].getAttribute('aria-disabled')).toBe('false')
  })
})
