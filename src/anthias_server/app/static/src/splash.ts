// Splash-page client bundle. Standalone — does NOT pull vendor.js
// (htmx/Alpine/flatpickr) since the splash is a static page rendered
// by the device's webview while no asset is scheduled. Keeping the
// bundle small matters: the splash is the first paint after boot on
// constrained devices (Pi 1 / Qt5 webview).

import QRCode from 'qrcode'

interface IpResponse {
  ip_addresses?: string[]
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
  if (detectingText) detectingText.textContent = 'Still looking for a network…'
  if (noNetworkHint) noNetworkHint.hidden = false
}

function showEmpty(): void {
  if (detecting) detecting.hidden = false
  if (stillLooking) showStillLooking()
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

async function render(ips: string[]): Promise<void> {
  const sig = ips.join('|')
  if (sig === lastSig) return
  lastSig = sig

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
    .then((r) => (r.ok ? r.json() : ({ ip_addresses: [] } as IpResponse)))
    .then((data: IpResponse) => render(data.ip_addresses || []))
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
  if (!lastSig) showStillLooking()
}, stillLookingAfterMs)

poll()
