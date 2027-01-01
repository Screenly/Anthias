import { afterEach, describe, expect, test } from 'bun:test'

import { setupUnavailableHint } from './setup-hint'

afterEach(() => {
  delete window.django
})

describe('setupUnavailableHint', () => {
  test('nothing to say without a verdict', () => {
    expect(setupUnavailableHint(null)).toBe('')
    expect(setupUnavailableHint(undefined)).toBe('')
  })

  test('matches the English hint the API builds', () => {
    // Same text lib/wifi_connect.py renders for this input.
    expect(
      setupUnavailableHint({
        code: 'ap-unsupported',
        interface: 'wlan0',
        driver: 'rtl8xxxu',
      }),
    ).toBe(
      "This screen's WiFi adapter (wlan0, driver rtl8xxxu) can't create a setup network, so WiFi setup is not available. Connect an Ethernet cable, or use a WiFi adapter that supports access-point mode.",
    )
    expect(setupUnavailableHint({ code: 'unmanaged' })).toBe(
      'The WiFi adapter is not managed by NetworkManager, so WiFi setup is not available. Connect an Ethernet cable.',
    )
  })

  test('uses the catalog for known codes, not the API hint', () => {
    window.django = {
      gettext: (msgid: string) =>
        msgid.startsWith('No WiFi adapter') ? 'Neniu WiFi-adaptilo.' : msgid,
    }
    expect(
      setupUnavailableHint({ code: 'no-wifi-device', hint: 'English hint' }),
    ).toBe('Neniu WiFi-adaptilo.')
  })

  test('falls back to the API hint for an unknown code', () => {
    expect(
      setupUnavailableHint({ code: 'something-new', hint: 'From the API.' }),
    ).toBe('From the API.')
  })
})
