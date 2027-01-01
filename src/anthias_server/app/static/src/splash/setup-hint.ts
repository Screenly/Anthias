// The splash page's "WiFi setup is not available" sentence, in the
// interface language.
//
// The ips endpoint reports wifi-connect's verdict as `code`, `interface`
// and `driver`, plus a ready-made English `hint` (lib/wifi_connect.py).
// That hint is part of the REST API and stays English, so the page
// builds its own sentence from the code. The sentences mirror
// `_UNAVAILABLE_HINTS` there; keep the two in step. A code this bundle
// doesn't know yet falls back to the API's hint, which is still better
// than a generic sentence.

import { gettext, interpolate } from '../i18n'

export interface WifiSetupUnavailable {
  code?: string
  interface?: string | null
  driver?: string | null
  hint?: string
}

// " (wlan0, driver rtl8xxxu)", or nothing when neither is known.
function adapterDetails(info: WifiSetupUnavailable): string {
  const parts: string[] = []
  if (info.interface) parts.push(info.interface)
  if (info.driver) {
    parts.push(
      // Translators: names the kernel driver of the WiFi adapter.
      interpolate(gettext('driver %(name)s'), { name: info.driver }),
    )
  }
  return parts.length ? ` (${parts.join(', ')})` : ''
}

export function setupUnavailableHint(
  info: WifiSetupUnavailable | null | undefined,
): string {
  if (!info) return ''
  const adapter = adapterDetails(info)
  switch (info.code) {
    case 'ap-unsupported':
      return interpolate(
        // Translators: %(adapter)s is empty or " (wlan0, driver x)".
        gettext(
          "This screen's WiFi adapter%(adapter)s can't create a setup network, so WiFi setup is not available. Connect an Ethernet cable, or use a WiFi adapter that supports access-point mode.",
        ),
        { adapter },
      )
    case 'no-wifi-device':
      return gettext(
        'No WiFi adapter was found, so WiFi setup is not available. Connect an Ethernet cable, or plug in a supported WiFi adapter.',
      )
    case 'radio-blocked':
      return gettext(
        'WiFi is switched off on this device (rfkill or a hardware switch), so WiFi setup is not available. Unblock it, or connect an Ethernet cable.',
      )
    case 'unmanaged':
      return interpolate(
        // Translators: %(adapter)s is empty or " (wlan0, driver x)".
        gettext(
          'The WiFi adapter%(adapter)s is not managed by NetworkManager, so WiFi setup is not available. Connect an Ethernet cable.',
        ),
        { adapter },
      )
    default:
      return info.hint || ''
  }
}
