---
title: "Raspberry Pi Touchscreen Kiosk"
description: "Turn a Raspberry Pi and a touchscreen into an interactive kiosk with Anthias: a wayfinding map, a building directory or a menu between your signage, with idle reset and no lock-down scripts. Free and open source."
---

Anthias turns a Raspberry Pi and a touchscreen into an **interactive kiosk** that is also a digital sign. Between visitors the screen plays your normal playlist of images, video and web pages. When someone touches it, they get a web page they can use: a wayfinding map, a building directory, a menu, a sign-up form. When they walk away, the page wipes itself clean and the playlist carries on.

It is free, open source and self-hosted. There is no kiosk browser to configure, no autostart script to write and no window manager to lock down.

## Why not just run Chromium in kiosk mode?

The usual Raspberry Pi kiosk recipe is a desktop, Chromium with `--kiosk`, an autostart entry and some scripts to hide the cursor and stop the screen blanking. It works until a visitor finds a way out of it. Then the next person sees the last one's half-filled form, a page from somewhere else on the internet, or a browser error.

Anthias handles the parts a public touchscreen needs:

- **A fresh start for every visitor.** After a set idle time with no touch, the page throws away its cookies, cache, local storage and every other trace of the last visit, and goes back to its own address.
- **Visitors stay on your site.** An interactive page only follows links within its own site. Sites it genuinely needs, such as a booking or payment page, can be listed as allowed. Everything else does nothing when tapped.
- **No ways out.** Pinch-zoom, the long-press menu and file pickers are turned off.
- **Touch only where you want it.** Images, videos and ordinary web pages ignore every tap, so a passer-by can't interrupt your signage.
- **It comes back by itself.** The device boots straight into the playlist after a power cut, with no desktop and no login.

## Signage and kiosk on one screen

A dedicated kiosk is a blank menu until someone walks up to it. With Anthias the screen earns its place the rest of the time:

1. **Nobody touching it:** the screen plays your playlist as normal, including the interactive page, which simply takes its turn.
2. **Someone touches it:** with **Start here on touch** switched on for your kiosk page, a tap on any other asset jumps straight to that page, usually within a second, as long as the page is enabled and inside its schedule and the screen is on. The first tap only wakes the screen, so it doesn't press whatever happens to be under the visitor's finger.
3. **While they use it:** the playlist waits for as long as they need, even past the page's normal duration, and auto-refresh holds off so the page doesn't reload under their finger.
4. **They leave:** after the idle time (60 seconds unless you change it) the page resets. If its normal duration is already up, the playlist carries on straight away; otherwise the fresh page stays on screen until it is. The playlist then continues with the asset after the one that was interrupted. An interrupted video plays from the start next time.

## What people build with it

Any web page that works with a finger works on the screen. The usual ones:

| Use | What's on the page |
| --- | --- |
| Wayfinding kiosk | An interactive floor plan or campus map, from a wayfinding service or your own site |
| Digital building directory | A lobby directory of tenants, departments or rooms |
| Visitor check-in | A sign-in or registration form at reception |
| Restaurant or café menu | A browsable menu between promotional slides |
| Museum and exhibition | An interactive exhibit or a catalog of the collection |
| Retail | A product finder or lookbook between advertising |
| Feedback | A short survey at the exit |

If the page lives on a web service, it plays from that service's URL. Wayfinding and directory products that offer a web or "kiosk" link drop straight in.

## Setting up a Raspberry Pi touchscreen kiosk

1. **Install Anthias** on a Raspberry Pi 4 or Pi 5 from the pre-built image or the one-line installer. See [Get Started](/get-started/).
2. **Connect the touchscreen** before the screen starts. USB touch panels and touch monitors appear as standard touch devices, with no drivers to install.
3. **Add your kiosk page** as a web page asset.
4. **Make it interactive.** In the asset's edit dialog, switch on **Interactive (touch)** and set **Reset after idle** to suit the page: shorter for a menu, longer for a form.
5. **Optionally switch on Start here on touch**, so a tap on any other asset in the playlist brings the visitor to the kiosk page, as long as the page is enabled and inside its schedule and the screen is on.

The full reference, including allowed sites and the API fields, is in the [touchscreens documentation](/docs/touchscreens/).

## Hardware

- **Board:** a Raspberry Pi 4 or Pi 5 is the recommendation. The 64-bit Pi 3 and x86 mini PCs work too, so an old desktop with a touch monitor is a fine kiosk. The 32-bit builds for Pi 1, 2 and 3 don't support touch.
- **Touchscreen:** a USB HID touch panel or touch monitor. Most need no drivers.
- **Portrait screens:** set **Screen rotation** in the Settings page and touch turns with the picture. Tall screens are common for wayfinding and directories.
- **Install type:** Raspberry Pi OS and Debian installs. Balena fleet deployments don't support touch yet.

## Many kiosks from one place

With [multi-screen management](/docs/multi-screen/), one device acts as the controller and publishes the playlist, including the interactive settings, to every screen on the same network. Each screen handles touch on its own, so a kiosk keeps working if the controller goes offline, and screens without a touchscreen simply play the page like any other.

## Good to know

- **Typing.** Anthias doesn't show an on-screen keyboard yet, so a page that needs text input should bring its own. Most kiosk-oriented forms and directory searches already do.
- **The page needs a connection.** Interactive pages are live web pages, and each visitor starts a fresh session, so plan for a reliable network. Your images and videos still play from local storage when the network is down.
- **No logins between visitors.** Every reset throws the session away, so an interactive page never stays signed in to anything. That's the point for a public screen, but it means the page should work without an account.

## Getting started

[Get Started](/get-started/) walks through installing Anthias. Then see the [touchscreens documentation](/docs/touchscreens/) to make your first page interactive. For everything else the Pi can do on a wall, see [Raspberry Pi digital signage](/raspberry-pi-digital-signage/).

## Frequently asked questions

### Can a Raspberry Pi run a touchscreen kiosk?

Yes. A Raspberry Pi 4 or Pi 5 with a touchscreen and Anthias makes a complete kiosk: it boots straight into the content, accepts touch only on the pages you choose, and resets each page for the next visitor.

### Is it free?

Yes. Anthias is open source and free to run on any number of screens. You only pay for the hardware.

### Do I need to set up Chromium kiosk mode?

No. Anthias runs its own full-screen browser with no desktop, address bar or cursor. You don't configure a browser, a window manager or an autostart script.

### Can I use it for a wayfinding kiosk or a building directory?

Yes. Add the map or directory as a web page asset and mark it interactive. Visitors can tap, scroll and pan around it, and it resets when they leave.

### What happens when someone walks away?

After the page's idle time with no touch, the page wipes its cookies and stored data and reloads its own address. If the page's normal duration is already up, the playlist moves on straight away; otherwise the fresh page stays on screen until it is, then the playlist continues with the next asset.

### Can visitors browse to other websites?

No. An interactive page only follows links within its own site and any sites you list as allowed. Pinch-zoom, the long-press menu and file pickers are disabled.

### Does it work on an x86 PC with a touch monitor?

Yes. Touch works on x86 PCs as well as on 64-bit Raspberry Pi boards.

### Does the touchscreen work in portrait?

Yes. Set the screen rotation in Settings and touch follows the rotated picture.
