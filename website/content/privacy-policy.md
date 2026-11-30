---
title: "Privacy Policy"
description: "What Anthias, Anthias for Android and Anthias Web store, what they send, and how to turn it off."
layout: legal
---

**Last updated:** November 30, 2026

Anthias is open source, so you don't have to take this page's word for
anything. **The code is the source of truth.** This page explains what it
does in plain language and links to the files that do the sending, so you can
check for yourself. If the page and the code ever disagree, the code is right
and this page has a bug. Please [open an issue](#contact).

This page covers three players, all maintained by Screenly:

- **Anthias**, for Raspberry Pi and x86 PCs, including installs through balena
- **Anthias for Android**
- **Anthias Web**, the browser player, and its optional Chrome kiosk extension

## The short version

- **No account.** None of the players needs an account with Screenly or any
  other cloud service.
- **Your content stays with you.** Your assets, playlists, schedules and
  settings live on your own devices. We never get a copy.
- **Anthias and Anthias for Android send usage statistics and crash reports
  by default.** Usage statistics go to Google Analytics once a day, and crash
  reports go to Sentry. Both are tied to a random ID for each installation,
  not to your name, but they aren't anonymous: the services that receive them
  also see the device's IP address. You can turn both off, as described below.
- **Anthias Web sends nothing.** It has no analytics or crash reporting.

| | Anthias | Anthias for Android | Anthias Web |
|---|---|---|---|
| Daily usage statistics | Google Analytics, on by default | Google Analytics, on by default | None |
| Crash reports | Sentry, on by default | Sentry, on by default | None |
| How to turn them off | [Two settings](#turning-it-off) | Settings → Privacy | Nothing to turn off |

## Anthias (Raspberry Pi and PC)

### Usage statistics

Source:
[`lib/telemetry.py`](https://github.com/Screenly/Anthias/blob/master/src/anthias_server/lib/telemetry.py)
and
[`controller/health.py`](https://github.com/Screenly/Anthias/blob/master/src/anthias_server/controller/health.py)

Anthias sends one event to Google Analytics over HTTPS, then waits at least
24 hours after a successful send before sending another. The event contains:

- **An installation ID:** a random 15-character value generated on the device
  and kept with Anthias's data. It isn't derived from a serial number or
  network address, but it does link one installation's events over time.
- **Software:** the Anthias version, and the branch and commit it runs.
- **Hardware:** the board type (for example `pi5` or `x86`), the hardware
  model name, and whether it was installed through balena.
- **Configuration:** the display resolution, the audio output, and whether
  HTTPS is on.
- **Content counts:** the *number* of enabled assets, in total and by type
  (images, videos, web pages). Never their names, URLs or files.
- **Multi-screen role:** whether the device is a controller, and whether a
  controller manages it.

A controller also sends counts describing the screens it manages: how many
there are; how many are online, offline or otherwise unreachable; how many
published content successfully or failed to; and how many report low disk
space, storage problems, low memory or under-voltage. It never sends the
screens' names, addresses or versions.

### Crash reports

Source: the `sentry_sdk.init` call in
[`django_project/settings.py`](https://github.com/Screenly/Anthias/blob/master/src/anthias_server/django_project/settings.py)

When Anthias hits an unexpected error, it sends a report to Sentry over
HTTPS. A report has the error and stack trace, the Anthias version and build,
the board type, kernel and similar technical details, and recent log lines.
Anthias drops some known, harmless errors before sending, but it doesn't
scrub personal data from what it does send.

While usage statistics are on, a crash that happens during a request to the
web interface or API also includes that request's details. These can include
the IP address of the computer making the request, its headers and cookies,
and the signed-in username.

### Turning it off

- **Usage statistics:** set `analytics_opt_out = True` in the `[main]`
  section of `~/.anthias/anthias.conf`, then restart Anthias. This stops
  usage statistics and removes request details (IP addresses, headers,
  cookies, usernames) from crash reports. **Crash reports are still sent.**
- **Crash reports:** set the `SENTRY_DSN` environment variable to an empty
  value for the Anthias containers, then restart them. On balena, set it as a
  device or fleet variable. On other installs, add it to the containers'
  environment yourself.

## Anthias for Android

The Android app's source isn't public yet, so the details below come from
our own review of it.

### Usage statistics

The app sends one event to Google Analytics over HTTPS, then waits at least
24 hours after a successful send before sending another. The event contains:

- **A device ID:** the Android ID that Android gives the app or, if that isn't
  available, a random ID generated on the device. It links one device's events
  over time.
- **App:** the version name and version code.
- **Device:** the manufacturer, model, Android version and SDK level.
- **Configuration:** the screen rotation and whether shuffle is on.
- **Content counts:** the *number* of enabled assets, in total and by type
  (images, videos, web pages). Never their names, URLs or files.

### Crash reports

The app sends crashes, "app not responding" events and errors to Sentry over
HTTPS. A report has the stack trace and error type, the app version and build
type, the Android version and device model, and a short trail of recent app
activity and connectivity changes. Each installation has a random
crash-reporting ID, sent with every report so affected devices can be
counted.

The app tries hard to keep personal data out of these reports. It doesn't
attach screenshots, the screen layout, the device name or request data. Before
a report leaves the device, it replaces URLs, file paths, host names, IP
addresses and email addresses in messages, error text and the activity trail.
That cuts down what a report can contain, but it can't guarantee that nothing
identifying ever slips through.

### Turning it off

Turn off **Settings → Privacy → Send usage statistics and crash reports** in
the app's management interface. This stops both, immediately and on every
later start.

### Permissions

The app asks for:

- **Internet:** to serve its management interface and API on your network,
  download your content, check for updates, and send usage statistics and
  crash reports.
- **Foreground services and notifications:** to keep the player and its
  server running, with the notification Android requires for that.
- **Run at startup:** to start the player after a reboot.
- **Display over other apps:** to bring the player back to the front if
  another app covers it.

If you choose to make the app the device owner, it uses that role to stay on
screen in kiosk mode and, when you ask through the API, to restart the device.

It doesn't ask for the camera, microphone, contacts or location.

## Anthias Web

Source: [Screenly-Labs/Anthias-Web](https://github.com/Screenly-Labs/Anthias-Web)

Anthias Web has no analytics, usage statistics or crash reporting. It uses
two browser features:

- **Persistent storage,** so the browser doesn't clear the player's content to
  free up space.
- **Screen wake lock,** so the display doesn't go to sleep while content
  plays.

### The kiosk extension

Source:
[`extension/`](https://github.com/Screenly-Labs/Anthias-Web/tree/master/extension)

The Anthias Web Kiosk extension for Chrome is optional. It:

- opens the player full screen when the browser starts, and brings it back if
  its window is closed or navigates away;
- reloads or restarts the player if it stops responding;
- lets web pages that refuse to be embedded show inside the player, by
  removing their framing restrictions, only for requests the player's own site
  makes.

For that, it asks for access to tabs, storage, alarms and network request
rules on all sites, and optionally for display information. It keeps the
player's address, its own settings and a history of the times it had to
restart the player, all in the browser. It doesn't send any of it anywhere.

## What's stored on your devices

- **Content and settings.** Uploaded images and videos, web page and stream
  URLs, asset names, playlists, schedules, player names and settings are
  stored by the player.
- **Sign-in.** If you turn on sign-in for Anthias or Anthias for Android, the
  device stores the username and a hash of the password, and your browser
  keeps a session cookie.
- **Anthias for Android** keeps its data in the app's private storage. The app
  allows Android backup, so if your device backs up apps (for example to a
  Google account), the backup can include the app's data.
- **Anthias Web** keeps media, playlists, settings and a debug log in the
  browser's private storage for the player's site, and caches the player
  itself so it works offline. It all stays there until you delete it in the
  player or clear the site's data in the browser. You can also export it as a
  backup file.

### Multi-screen management

An Anthias controller can manage screens running Anthias or Anthias for
Android. Once you join a screen to a controller, the controller sends it
content and settings, and the screen reports back its status and health, such
as storage, memory and playback errors. That traffic goes directly between
your devices on your own network, not through Screenly.

## Other network requests

Apart from usage statistics and crash reports, the players make these
requests to do their job. Each one lets the service on the other end see the
device's IP address and the usual details a request carries, under that
service's own privacy policy.

- **Update checks:** Anthias and Anthias for Android ask GitHub for the latest
  release.
- **Signage apps:** browsing signage apps downloads the catalog from
  signage-apps.com. A signage app you add loads from its provider, with the
  settings you entered. Some signage apps are made by Screenly. Anthias Web
  fetches the catalog without cookies.
- **Your content:** players load the web pages, streams and media URLs you
  add from wherever they're hosted. Web pages can set their own cookies, use
  their own storage and load their own trackers, just as in any browser.
  That's up to those sites, not Anthias.
- **Map tiles:** opening the location picker in Anthias loads map tiles from
  OpenStreetMap.
- **Imports and migrations:** importing content from another signage
  platform, or migrating to Screenly, connects to that service with the
  details you give it.
- **Loading Anthias Web:** your browser loads the player from whichever site
  hosts it.
- **Downloads:** getting or updating a player from Google Play, Docker Hub,
  balena or GitHub goes through that service.

## Where usage statistics and crash reports go

| Service | What it gets | How long it's kept, and where |
|---|---|---|
| [Google Analytics](https://policies.google.com/privacy) | Usage statistics, and the device's IP address | **[OWNER TO CONFIRM: the retention period set on the Anthias Google Analytics property.]** Location: see [how Google Analytics handles data](https://support.google.com/analytics/answer/6004245). |
| [Sentry](https://sentry.io/privacy/) | Crash reports, and the device's IP address | **[OWNER TO CONFIRM: the retention period for the Anthias Sentry projects.]** Location: reports go to Sentry's US region; see [Sentry's data storage location](https://docs.sentry.io/organization/data-storage-location/). |

We use usage statistics to see which versions, hardware and features are in
use, so we know what to support and test. We use crash reports to find and
fix bugs. We don't sell any of this, and the players contain no ads.

## Your choices

- Turn usage statistics and crash reports off, as described for each player
  above, or uninstall the player.
- Questions, or a request to see or delete data tied to your installation:
  see [Contact](#contact). For a deletion request, include the installation
  ID if you can, since that's the only thing the data is tied to.

## This website

This page is about the players. The anthias.screenly.io website itself uses
Google Analytics to count visits. That's separate from the players, and the
settings above don't affect it. The website is covered by
[Screenly's Privacy Policy](https://www.screenly.io/privacy-policy/).

## Changes

When a player changes what it sends, this page should change in the same
pull request. You can see every change to it in the
[page's history](https://github.com/Screenly/Anthias/commits/master/website/content/privacy-policy.md).

## Contact

- **In public:** [open an issue](https://github.com/Screenly/Anthias/issues)
  or start a
  [discussion](https://github.com/Screenly/Anthias/discussions) on GitHub.
- **In private:** **[OWNER TO CONFIRM: one email address for privacy
  questions.]**
