---
title: "Privacy Policy"
description: "What Anthias, Anthias for Android and Anthias Web store, what they send, and how to turn it off."
layout: legal
---

**Last updated:** December 18, 2026

All three Anthias players are open source, so you don't have to take this page's word for anything. **The code is the source of truth.** This page explains what it does in plain language and links to the files that do the sending, so you can check for yourself. If the page and the code ever disagree, the code is right and this page has a bug. Please [open an issue](#contact).

This page describes the default builds. Your version and configuration may differ. The code shows what a player sends, but not how the services that receive it are configured, so for those we link the providers' own documentation.

This page covers three players, all maintained by Screenly:

- **Anthias**, for Raspberry Pi and x86 PCs, including installs through balena
- **Anthias for Android**
- **Anthias Web**, the browser player, and its optional Chrome kiosk extension

## The short version

- **No account.** None of the players needs an account with Screenly or any other cloud service.
- **Your content stays on your devices.** Your assets, playlists, schedules and settings are stored on your own devices, not uploaded to a Screenly service. Crash reports can contain request and app details, as described below.
- **Anthias and Anthias for Android send usage statistics and crash reports by default.** Usage statistics go to Google Analytics once a day. Anthias sends crash reports to our own Sentry server, and Anthias for Android sends them to Sentry. Usage statistics use a persistent installation or device ID: Anthias generates a random value, while Android uses `ANDROID_ID` when available and a random fallback otherwise. Android crash reports use a separate random installation ID; Anthias crash reports can include request and user details as described below. These reports aren't anonymous: the services that receive them also receive the device's IP address. You can turn both off, as described below.
- **Anthias Web also sends usage statistics to Google Analytics and crash reports to Sentry.** The details and how to turn them off are documented in [its source](https://github.com/Screenly-Labs/Anthias-Web).

| | Anthias | Anthias for Android | Anthias Web |
|---|---|---|---|
| Usage statistics | Google Analytics, daily, on by default | Google Analytics, daily, on by default | Google Analytics |
| Crash reports | Sentry, on by default | Sentry, on by default | Sentry |
| How to turn them off | [`analytics_opt_out`](#turning-it-off) stops both by default; check explicit Sentry overrides | Settings → Privacy | See [the Anthias-Web source](https://github.com/Screenly-Labs/Anthias-Web) |

## Anthias (Raspberry Pi and PC)

### Usage statistics

Source: [`lib/telemetry.py`](https://github.com/Screenly/Anthias/blob/master/src/anthias_server/lib/telemetry.py) and [`controller/health.py`](https://github.com/Screenly/Anthias/blob/master/src/anthias_server/controller/health.py)

Anthias sends a request to Google Analytics over HTTPS, then waits at least 24 hours after a successful send before sending another. A request contains a `device_active` event and can include separate controller-health, touch-activity and display-control events. The `device_active` event contains:

- **An installation ID:** a random 15-character value generated on the device and kept with Anthias's data. It isn't derived from a serial number or network address, but it does link one installation's events over time.
- **Software:** the Anthias version, and the branch and commit it runs.
- **Hardware:** the board type (for example `pi5` or `x86`), the hardware model name, and whether it was installed through balena.
- **Configuration:** the display resolution, the audio output, and whether HTTPS is on.
- **Content counts:** the *number* of enabled assets, in total and by type (images, videos, web pages). Never their names, URLs or files.
- **Multi-screen role:** whether the device is a controller, and whether a controller manages it.
- **Touch setup:** the number of enabled interactive web assets (`asset_interactive_count`), whether a touchscreen is attached (`touchscreen_attached`), and whether a touch home page is set (`touch_home_set`).

A controller also sends counts describing the screens it manages: how many there are; how many are online, offline or otherwise unreachable; how many published content successfully or failed to; and how many report low disk space, storage problems, low memory or under-voltage. It never sends the screens' names, addresses or versions.

When touch activity has been recorded, a separate `touch_activity` event reports session counts, total session duration in seconds, session-length buckets (under 10 seconds, 10–60 seconds, 1–5 minutes and over 5 minutes), touches that start the touch home page, and ignored taps. These are counts and durations, not touch coordinates, content URLs or what a visitor typed. Source: [`anthias_common/touch_stats.py`](https://github.com/Screenly/Anthias/blob/master/src/anthias_common/touch_stats.py).

Once Anthias has chosen how to control the display, a separate `display_control` event describes that choice and how it has been working. The event includes:

- **The choice:** the method (`display_backend`: HDMI-CEC, Sharp/NEC, Samsung, LG or none), whether it was chosen automatically or set in the settings (`display_mode`), the Raspberry Pi Compute Module generation (`cm_generation`), whether a Sharp/NEC display is reached over its internal serial port or the network (`display_transport`), what automatic detection found (`display_detection`), and the version of the Sharp/NEC control library (`necpd_version`).
- **The display:** for a Sharp/NEC display, the model name (`nec_model`) and first firmware version (`nec_firmware`), with anything other than letters, digits, dots, dashes and underscores removed.
- **Counts since the last report:** health checks that completed, failed, were interrupted by a power command, or stopped early because the display stopped answering (`snap_ok`, `snap_failed`, `snap_preempted` and `snap_deadline`); power commands that worked or failed (`power_ok` and `power_failed`); and errors by type (`err_transport`, `err_protocol`, `err_unsupported` and `err_busy`).
- **Health:** the worst temperature and fan state seen since the last report, sent only as `ok`, `warn` or `fail` (`temp_status` and `fan_status`), never as readings.

It never includes the display's serial number, IP or MAC address, network host name, serial device path or monitor ID. The counts restart after each successful report. Source: [`anthias_common/display_stats.py`](https://github.com/Screenly/Anthias/blob/master/src/anthias_common/display_stats.py).

### Crash reports

Source: the `sentry_sdk.init` call in [`django_project/settings.py`](https://github.com/Screenly/Anthias/blob/master/src/anthias_server/django_project/settings.py)

When Anthias hits an unexpected error, it sends a report over HTTPS to our own Sentry server at `sentry.srly.io`, which is hosted in the EU. A report has the error and stack trace, the Anthias version and build, the board type, kernel and similar technical details, and recent log lines. Anthias drops some known, harmless errors before sending, but it doesn't scrub personal data from what it does send.

A crash that happens while the web interface or API is handling a request can include details of that request, such as its URL, headers and body. While usage statistics are on, Sentry also adds the IP address of the computer making the request, its cookies and the signed-in username.

### Turning it off

- **Usage statistics and default crash reporting:** set `analytics_opt_out = True` in the `[main]` section of `~/.anthias/anthias.conf`, then restart Anthias. This stops Google Analytics requests and makes the default Sentry DSN empty, so default crash reporting stops too.
- **Explicit Sentry overrides:** a non-empty `SENTRY_DSN` environment variable overrides the default and can keep crash reporting enabled even after opting out. Remove that override or set it to an empty value in the reporting containers, then restart them. If you deliberately keep an override, Sentry's default personal-data enrichment is disabled by the opt-out, but reports can still include URLs, headers, request bodies and other diagnostic details. On balena, change device or fleet variables; on other installs, update the containers' environment.
- **Wi-Fi setup portal:** the installer/upgrade script reads the same opt-out and writes `WIFI_CONNECT_NO_SENTRY` into the generated Docker Compose configuration. Regenerate that configuration through the installer/upgrade script and recreate the portal container to apply a changed setting there. Source: [`bin/analytics_opt_out.sh`](https://github.com/Screenly/Anthias/blob/master/bin/analytics_opt_out.sh).

## Anthias for Android

Source: [Screenly-Labs/Anthias-Android](https://github.com/Screenly-Labs/Anthias-Android)

### Usage statistics

Source: [`TelemetryService.kt`](https://github.com/Screenly-Labs/Anthias-Android/blob/master/app/src/main/kotlin/io/screenly/labs/anthias/backend/services/TelemetryService.kt)

The app sends a request to Google Analytics over HTTPS, then waits at least 24 hours after a successful send before sending another. It contains a `device_active` event and, when touch activity has been recorded, a separate `touch_activity` event. The `device_active` event contains:

- **A device ID:** the Android ID that Android gives the app or, if that isn't available, a random ID generated on the device. It links one device's events over time.
- **App:** the version name and version code.
- **Device:** the manufacturer, model, Android version and SDK level.
- **Configuration:** the screen rotation and whether shuffle is on.
- **Content counts:** the *number* of enabled assets, in total and by type (images, videos, web pages). Never their names, URLs or files.
- **Touch setup:** the number of enabled interactive web assets (`asset_interactive_count`), whether a touchscreen is attached (`touchscreen_attached`), and whether a touch home page is set (`touch_home_set`).

The `touch_activity` event reports the same session counts, durations, session-length buckets, touch-home starts and ignored taps described for Anthias above. It does not report touch coordinates, content URLs or what a visitor typed. Source: [`TouchStats.kt`](https://github.com/Screenly-Labs/Anthias-Android/blob/master/app/src/main/kotlin/io/screenly/labs/anthias/backend/services/TouchStats.kt).

### Crash reports

Source: [`CrashReporting.kt`](https://github.com/Screenly-Labs/Anthias-Android/blob/master/app/src/main/kotlin/io/screenly/labs/anthias/crash/CrashReporting.kt) and [`SentryScrubber.kt`](https://github.com/Screenly-Labs/Anthias-Android/blob/master/app/src/main/kotlin/io/screenly/labs/anthias/crash/SentryScrubber.kt)

The app sends crashes, "app not responding" events and errors to Sentry over HTTPS. A report has the stack trace and error type, the app version and build type, the Android version and device model, and a short trail of recent app activity and connectivity changes. Each installation has a random crash-reporting ID, sent with every report so affected devices can be counted.

The app tries hard to keep personal data out of these reports. It doesn't attach screenshots, the screen layout, the device name or request data. Before a report leaves the device, it replaces URLs, file paths, host names, IP addresses and email addresses in messages, error text and the activity trail. That cuts down what a report can contain, but it can't guarantee that nothing identifying ever slips through.

### Turning it off

Turn off **Settings → Privacy → Send usage statistics and crash reports** in the app's management interface. This stops both, immediately and on every later start.

### Permissions

Source: [`AndroidManifest.xml`](https://github.com/Screenly-Labs/Anthias-Android/blob/master/app/src/main/AndroidManifest.xml)

The app asks for:

- **Internet:** to serve its management interface and API on your network, download your content, check for updates, and send usage statistics and crash reports.
- **Foreground services and notifications:** to keep the player and its server running, with the notification Android requires for that.
- **Run at startup:** to start the player after a reboot.
- **Display over other apps:** to bring the player back to the front if another app covers it.

If you choose to make the app the device owner, it uses that role to stay on screen in kiosk mode and, when you ask through the API, to restart the device.

It doesn't ask for the camera, microphone, contacts or location.

## Anthias Web

Source: [Screenly-Labs/Anthias-Web](https://github.com/Screenly-Labs/Anthias-Web)

### Usage statistics and crash reports

Anthias Web sends usage statistics to Google Analytics and crash reports to Sentry. As with the other two players, usage statistics are tied to an ID for each installation and include details such as the Anthias Web version and the device and browser it runs on. Crash reports include details of the error. The services that receive them also receive the device's IP address.

Exactly what's sent, and how to turn it off, is documented in the [Anthias-Web source](https://github.com/Screenly-Labs/Anthias-Web).

### Browser features

Anthias Web uses two browser features:

- **Persistent storage,** so the browser doesn't clear the player's content to free up space.
- **Screen wake lock,** so the display doesn't go to sleep while content plays.

### The kiosk extension

Source: [`extension/`](https://github.com/Screenly-Labs/Anthias-Web/tree/master/extension)

The Anthias Web Kiosk extension for Chrome is optional. It:

- opens the player full screen when the browser starts, and brings it back if its window is closed or navigates away;
- reloads or restarts the player if it stops responding;
- lets web pages that refuse to be embedded show inside the player, by removing their framing restrictions, only for requests the player's own site makes.

For that, it asks for access to tabs, storage, alarms and network request rules on all sites, and optionally for display information. It keeps the player's address, its own settings and a history of the times it had to restart the player, all in the browser. It doesn't send any of it anywhere.

## What's stored on your devices

- **Content and settings.** Uploaded images and videos, web page and stream URLs, asset names, playlists, schedules, player names and settings are stored by the player.
- **Sign-in.** If you turn on sign-in for Anthias or Anthias for Android, the device stores the username and a hash of the password, and your browser keeps a session cookie. On Anthias, the username can appear in crash reports, as described above.
- **Anthias for Android** keeps its data in the app's private storage. The app allows Android backup, so if your device backs up apps (for example to a Google account), the backup can include the app's data.
- **Anthias Web** keeps media, playlists, settings and a debug log in the browser's private storage for the player's site, and caches the player itself so it works offline. It all stays there until you delete it in the player or clear the site's data in the browser. You can also export it as a backup file.

### Multi-screen management

An Anthias controller can manage screens running Anthias or Anthias for Android. Once you join a screen to a controller, the controller sends it content and settings, and the screen reports back its status and health, such as storage, memory and playback errors. That traffic goes directly between your devices on your own network, not through Screenly.

## Other network requests

Apart from usage statistics and crash reports, the players make these requests to do their job. With each one, the service on the other end receives the device's IP address and the usual details a request carries, under that service's own privacy policy.

- **Update checks:** Anthias and Anthias for Android ask GitHub for the latest release.
- **Signage apps:** browsing signage apps downloads the catalog from signage-apps.com. A signage app you add loads from its provider, with the settings you entered. Some signage apps are made by Screenly. Anthias Web fetches the catalog without cookies.
- **Your content:** players load the web pages, streams and media URLs you add from wherever they're hosted. Web pages can set their own cookies, use their own storage and load their own trackers, just as in any browser. That's up to those sites, not Anthias.
- **Map tiles:** opening the location picker in Anthias loads map tiles from OpenStreetMap.
- **Imports and migrations:** importing content from another signage platform, or migrating to Screenly, connects to that service with the details you give it.
- **Loading Anthias Web:** your browser loads the player from whichever site hosts it.
- **Downloads:** getting or updating a player from Google Play, Docker Hub, balena or GitHub goes through that service.

## Where usage statistics and crash reports go

| Service | What it receives | Retention and location |
|---|---|---|
| [Google Analytics](https://policies.google.com/privacy) | Usage statistics from Anthias, Anthias for Android and Anthias Web, and the device's IP address | Anthias uses Google Analytics' default data retention; see Google's [data retention](https://support.google.com/analytics/answer/7667196) documentation. For how Google handles the data, see its [data safeguarding](https://support.google.com/analytics/answer/6004245) documentation. |
| Our own Sentry server (`sentry.srly.io`) | Crash reports from Anthias, and the device's IP address | Hosted by Hetzner in the EU and run by us. Sentry, the company, doesn't receive these reports. Crash reports are kept for 90 days. |
| [Hetzner Online GmbH](https://www.hetzner.com/legal/privacy-policy/) | Hosting for our Sentry server, including the Anthias crash reports and IP addresses stored on it | Hosts our Sentry server in the EU. See Hetzner's [privacy policy](https://www.hetzner.com/legal/privacy-policy/) and [data processing agreement](https://www.hetzner.com/AV/DPA_en.pdf). |
| [Sentry](https://sentry.io/privacy/) | Crash reports from Anthias for Android and Anthias Web, and the device's IP address | Anthias for Android and Anthias Web send reports to Sentry's US ingestion endpoint. See Sentry's [data storage location](https://docs.sentry.io/organization/data-storage-location/) and [privacy policy](https://sentry.io/privacy/). |

Receiving an IP address isn't the same as storing it. How each provider handles it is described in its own documentation.

We use usage statistics to see which versions, hardware and features are in use, so we know what to support and test. We use crash reports to find and fix bugs. We don't sell any of this, and the players contain no ads.

## Your choices

- Turn usage statistics and crash reports off, as described for each player above (for Anthias Web, in its source), or uninstall the player. On Anthias, `analytics_opt_out` stops both default reporting streams; also remove or empty any explicit `SENTRY_DSN` override and apply the setting to the Wi-Fi portal as described above.
- Questions, or a request to see or delete data tied to your installation: email us (see [Contact](#contact)). For a deletion request, include the installation ID if you can, since that's what the data is tied to.

## This website

This page is about the players. The anthias.screenly.io website itself uses Google Analytics to count visits. That's separate from the players, and the settings above don't affect it. The website is covered by [Screenly's Privacy Policy](https://www.screenly.io/privacy-policy/).

## Changes

When a player changes what it sends, this page should change in the same pull request. You can see every change to it in the [page's history](https://github.com/Screenly/Anthias/commits/master/website/content/privacy-policy.md).

## Contact

- **Privacy and deletion requests:** email [legal@screenly.io](mailto:legal@screenly.io).
- **Questions about this page or the code:** [open an issue](https://github.com/Screenly/Anthias/issues) or start a [discussion](https://github.com/Screenly/Anthias/discussions) on GitHub. These are public, so don't post installation IDs, logs or other personal information there. Email them instead.
