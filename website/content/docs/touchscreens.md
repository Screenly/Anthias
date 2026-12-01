---
title: "Touchscreens and Interactive Pages"
description: "Let people use a web page on a touchscreen, with the playlist pausing while they do and the page starting over when they leave."
slug: "touchscreens"
---

A web page asset can be marked **interactive**. On a screen with a
touchscreen, people can then tap, scroll and use the page like a kiosk:
a menu, a wayfinding map, a sign-up form. Everything else in the
playlist stays untouchable.

## How it behaves

1. **Nobody touching it:** the page plays like any other asset and the
   playlist moves on when its duration is up.
2. **Someone starts using it:** the playlist waits on this page for as
   long as they keep using it, even past its duration. Auto-refresh is
   held off too, so the page doesn't reload under their finger.
3. **They walk away:** once nobody has touched the screen for the
   page's idle time (60 seconds unless you change it), the page starts
   over. Its cookies, cache and stored data are wiped, so the next
   person doesn't see what the last one did, and the page goes back to
   its own address. If the asset's duration is already up, the playlist
   then moves on.

Touch is only ever accepted on an interactive page. Images, videos and
ordinary web pages ignore every tap, click and key press.

To keep a passer-by from wandering off to the rest of the internet, an
interactive page can only follow links within its own site (same scheme,
host and port). If the asset's address redirects somewhere else when it
loads (for example from `http://` to `https://`), the site it lands on
counts as its own too. Links to other sites do nothing, and neither does
a link that redirects to another site, unless you list that site under
**Allowed sites** (see below). Pinch-zoom, the
right-click / long-press menu and file pickers are turned off.

## Setting it up

In the asset's **Edit** dialog, open the advanced section of a web page
asset, switch on **Interactive (touch)**, and set **Reset after idle
(seconds)** (5 to 3600).

### Allowed sites

If the kiosk needs to open pages on other sites (a booking page on
another domain, a sign-in or payment step), list them under **Allowed
sites**, one per line. Each line can be:

* a host, such as `booking.example.com` (any scheme or port);
* `*.example.com`, for `example.com` and all its subdomains;
* a full origin, such as `https://pay.example.com:8443`, to allow only
  that scheme and port.

The page's own site is always allowed, so most kiosks leave this empty.
Up to 50 entries; the edit dialog drops lines it can't read, and the API
rejects them.

### Over the API

The same settings are fields on `/api/v2/assets`:

| Field | Type | Default | Effect |
| ----- | ---- | ------- | ------ |
| `interactive` | boolean | `false` | Accept touch on this web page asset |
| `idle_timeout_s` | integer, 5-3600 | `60` | Seconds without a touch before the page starts over |
| `allowed_sites` | list of strings | `[]` | Extra sites the page may open (see above) |

```bash
curl -sk -X PATCH -H "Authorization: Bearer ${TOKEN}" \
    -H "Content-Type: application/json" \
    -d '{"interactive": true, "idle_timeout_s": 90, "allowed_sites": ["booking.example.com"]}' \
    "https://<device-ip>/api/v2/assets/<asset-id>"
```

## Usage statistics

If you haven't opted out of anonymous usage statistics, Anthias reports
once a day whether the screen has a touchscreen and how many
interactive pages are enabled. On a day when people used one, it also
reports how many visits there were, their total length, and how many
lasted under 10 seconds, 10 to 60 seconds, 1 to 5 minutes, and longer.
A visit runs from the first touch to the last one before the page goes
idle or leaves the screen. No addresses, page content, tap positions or
anything typed are sent. Opting out turns this off together with the
rest of the usage statistics, and the screen stops counting.

## Requirements and limits

* **Boards:** Raspberry Pi 3 (64-bit), Pi 4, Pi 5, x86 and other 64-bit
  boards. The 32-bit Raspberry Pi OS builds (Pi 1, 2 and 3) don't
  support touch.
* **Install type:** Raspberry Pi OS / Debian installs. Balena
  deployments don't support touch yet.
* **Touchscreens and keyboards only.** A mouse isn't passed through to
  the screen, so no pointer appears on your signage.
* **Connect the touchscreen before the screen starts.** A touchscreen
  plugged in later isn't picked up until the viewer restarts (a reboot,
  or `docker restart anthias-anthias-viewer-1`).
* **Rotated screens:** touch turns with the screen's rotation setting.
  Changing the rotation on a screen with a touchscreen restarts the
  viewer (a few seconds of black) so touch is recalibrated for the new
  angle. If your touchscreen needs its own calibration, a
  `LIBINPUT_CALIBRATION_MATRIX` udev rule on the host is kept as is.
* An interactive page runs in its own private browser session, kept in
  memory. The reset throws that session away and starts a new one, so
  everything a visitor left behind goes with it: cookies, cache, local
  and session storage, IndexedDB and service workers, on every site
  they reached (including allowed sites). Because of this, an
  interactive page doesn't stay logged in to anything between visitors
  or across restarts; ordinary web pages keep their logins as before.
