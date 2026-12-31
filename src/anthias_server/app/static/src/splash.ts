// Splash-page client bundle. Standalone — does NOT pull vendor.js
// (htmx/Alpine/flatpickr) since the splash is a static page rendered
// by the device's webview while no asset is scheduled. Keeping the
// bundle small matters: the splash is the first paint after boot on
// constrained devices (Pi 1 / Qt5 webview).

import QRCode from 'qrcode'

import { gettext } from './i18n'
import { setupUnavailableHint, type WifiSetupUnavailable } from './splash/setup-hint'

interface IpResponse {
  ip_addresses?: string[]
  // Set when wifi-connect has reported that this device cannot host the
  // WiFi setup network at all (e.g. an adapter without access-point
  // mode). The "setup instructions will appear" hint would then be a
  // promise nobody keeps, so the page says why instead.
  wifi_setup_unavailable?: WifiSetupUnavailable | null
}

interface SplashGlobal {
  __splashIpsUrl?: string
}

const g = globalThis as unknown as SplashGlobal

const detecting = document.getElementById('splash-status-detecting')
const detectingText = document.getElementById('splash-status-detecting-text')
const noNetworkHint = document.getElementById('splash-no-network-hint')
const ready = document.getElementById('splash-status-ready')
const prompt = document.getElementById('splash-prompt')
const list = document.getElementById('splash-ip-list')
const qrSlot = document.getElementById('splash-qr')
const qrCard = document.getElementById('splash-qr-card')

// 120s hard cap — see splash-page.html for the rationale.
const startedAt = Date.now()
const maxPollMs = 120 * 1000
let attempts = 0
let lastSig = ''

// How long "Detecting network…" may pulse on its own before the page
// says what is going on. A wired or already-configured device has an
// address well inside this; a device still without one is probably on
// its first boot, waiting for the WiFi setup network to come up.
const stillLookingAfterMs = 15 * 1000
let stillLooking = false
// Why setup cannot happen here, in the interface language, while
// wifi-connect says so (splash/setup-hint.ts).
let unavailableHint = ''
const defaultHint = noNetworkHint?.textContent ?? ''
const defaultDetecting = detectingText?.textContent ?? ''

function svgFor(url: string): Promise<string> {
  // Browser build of `qrcode` only emits SVG from `toString`. Margin 1
  // (default is 4) keeps the symbol tight against the card; level 'M'
  // is enough for a short LAN URL and stays low-density so the symbol
  // remains scannable on a 720p TV from across a room.
  return QRCode.toString(url, {
    errorCorrectionLevel: 'M',
    margin: 1,
    type: 'svg',
  })
}

function showStillLooking(): void {
  if (detectingText) detectingText.textContent = gettext('Still looking for a network…')
  if (noNetworkHint) noNetworkHint.hidden = false
}

// No waiting period here: the device has already told us WiFi setup is
// not coming, and the person in front of it should hear that now
// rather than after a pulse that suggests otherwise.
function showSetupUnavailable(): void {
  if (detectingText) detectingText.textContent = gettext('No network')
  if (noNetworkHint) {
    noNetworkHint.textContent = unavailableHint
    noNetworkHint.hidden = false
  }
}

function showEmpty(): void {
  if (detecting) detecting.hidden = false
  if (detectingText) detectingText.textContent = defaultDetecting
  if (noNetworkHint) noNetworkHint.textContent = defaultHint
  if (unavailableHint) showSetupUnavailable()
  else if (stillLooking) showStillLooking()
  if (ready) ready.hidden = true
  if (prompt) prompt.hidden = true
  if (list) list.innerHTML = ''
  if (qrCard) qrCard.hidden = true
  if (qrSlot) qrSlot.innerHTML = ''
}

function showStatusReady(): void {
  if (detecting) detecting.hidden = true
  if (noNetworkHint) noNetworkHint.hidden = true
  if (ready) ready.hidden = false
  if (prompt) prompt.hidden = false
}

function paintIpPills(ips: string[]): void {
  if (!list) return
  list.innerHTML = ''
  for (const ip of ips) {
    const a = document.createElement('a')
    a.href = ip
    a.textContent = ip
    a.className = 'app-badge app-badge--on-dark app-badge--lg splash-ip-pill'
    list.appendChild(a)
  }
}

async function paintQr(url: string): Promise<void> {
  if (!qrSlot || !qrCard) return
  try {
    qrSlot.innerHTML = await svgFor(url)
    qrCard.hidden = false
  } catch {
    qrSlot.innerHTML = ''
    qrCard.hidden = true
  }
}

async function render(ips: string[], hint: string): Promise<void> {
  const sig = `${ips.join('|')}#${hint}`
  if (sig === lastSig) return
  lastSig = sig
  unavailableHint = hint

  if (!ips.length) {
    showEmpty()
    return
  }

  showStatusReady()
  paintIpPills(ips)
  await paintQr(ips[0])
}

function poll(): void {
  const url = g.__splashIpsUrl
  if (!url) return
  fetch(url, { cache: 'no-store' })
    // A non-OK response is a failed poll, not an answer: rendering it
    // as "no addresses, no hint" would flip the page back to the
    // "setup instructions will appear" promise on one transient 5xx.
    .then((r) => (r.ok ? (r.json() as Promise<IpResponse>) : null))
    .then((data) => {
      if (!data) return
      return render(
        data.ip_addresses || [],
        setupUnavailableHint(data.wifi_setup_unavailable),
      )
    })
    .catch(() => {
      /* keep polling on transient errors */
    })
    .finally(() => {
      attempts++
      if (Date.now() - startedAt >= maxPollMs) return
      // 2s for the first ~30s, then back off to 5s. Host bus usually
      // answers well before 30s; the slow tier is for long-tail
      // recoveries during the rest of the splash's ~60s window.
      globalThis.setTimeout(poll, attempts < 15 ? 2000 : 5000)
    })
}

globalThis.setTimeout(() => {
  stillLooking = true
  if (!lastSig.split('#')[0] && !unavailableHint) showStillLooking()
}, stillLookingAfterMs)

poll()
