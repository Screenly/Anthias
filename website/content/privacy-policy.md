---
title: "Privacy Policy"
description: "What Anthias, Anthias for Android and Anthias Web store, what they send, and how to turn it off."
layout: legal
---

**Effective date:** November 30, 2026\
**Last updated:** November 30, 2026

> **Draft.** Text marked **[OWNER TO CONFIRM: …]** is a placeholder for a
> fact the source code can't settle. Every placeholder must be filled in or
> removed before this page is published.

## Introduction

This Privacy Policy explains how the Anthias family of digital signage players
handles information. It covers:

- **Anthias**, the player for Raspberry Pi and x86 PCs, including installs
  through balena;
- **Anthias for Android**, the Android app;
- **Anthias Web**, the browser-based player, and its optional kiosk
  extension for Chrome.

In this policy, "the apps" means these three players, and "we", "us" and
"our" mean Screenly, Inc., which develops them.

The apps don't need an account with Screenly or any other cloud service.
Anthias and Anthias for Android send us usage statistics and crash reports by
default, and both let you turn them off. They're tied to an identifier for
each installation, not to your name, but they aren't anonymous. Anthias Web
has no analytics or crash reporting.

This policy covers the apps only. The anthias.screenly.io website has its own
analytics, described in [This website](#this-website).

## At a glance

| | Anthias | Anthias for Android | Anthias Web |
|---|---|---|---|
| Account with a cloud service | Not needed | Not needed | Not needed |
| Where your content and settings live | On the device | On the device, and in Android backups if enabled | In the browser's storage for the player's site |
| Daily usage statistics | Google Analytics, on by default | Google Analytics, on by default | None |
| Crash reports | Sentry, on by default | Sentry, on by default | None |
| How to turn them off | See [Turning it off](#turning-it-off) | Settings → Privacy | Nothing to turn off |

## Information stored on your devices

Content you add to a player is stored by that player, and Screenly doesn't
receive a copy. That includes uploaded images and videos, the URLs of web
pages and streams, asset names, playlists, schedules, player names and
settings.

- **Sign-in.** Anthias and Anthias for Android can be protected with a
  username and password that you set on the device. The device stores the
  username and a hash of the password, and keeps you signed in with a session
  cookie in your browser. These stay on the device and are not sent to us.
- **Anthias for Android** stores its data in the app's private storage. The
  app allows Android backup, so if the device backs up apps (for example to a
  Google account), that backup can include the app's data, under the backup
  provider's privacy policy.
- **Anthias Web** stores media, playlists, settings and a debug log in the
  browser's origin-private storage for the site the player runs on. It also
  caches the player itself with a service worker so it works offline. All of
  this stays until you delete it in the player or clear the browser's data for
  the site. You can also export it as a backup file yourself.

### Multi-screen management

An Anthias device can act as a controller that manages other screens running
Anthias or Anthias for Android. When you join a screen to a controller, the
controller sends it content and settings, and the screen sends the controller
its status and health, such as storage, memory and playback errors. This
traffic goes directly between your devices over your own network. It doesn't
pass through Screenly.

## Anthias (Raspberry Pi and PC)

### Usage statistics

Anthias sends one usage event to Google Analytics over HTTPS. After a
successful send, it waits at least 24 hours before sending another. The event
contains:

- **An installation identifier:** a random 15-character value generated on
  the device and kept for as long as Anthias's data is kept. It isn't derived
  from any hardware serial number or network address, but it does let events
  from the same installation be linked over time.
- **Software:** the Anthias version, and the branch and commit the device runs.
- **Hardware:** the board type (for example `pi5` or `x86`), the hardware model
  name, and whether the device was installed through balena.
- **Configuration:** the display resolution, the audio output, and whether
  HTTPS is enabled.
- **Content statistics:** the *number* of enabled assets, in total and by type
  (images, videos, web pages). Never the assets' names, URLs or files.
- **Multi-screen:** whether the device is a controller and whether a
  controller manages it.

A controller also sends counts describing the screens it manages: how many
there are, how many are online, offline or otherwise unreachable, how many
published content successfully or failed to, and how many report low disk
space, storage problems, low memory or under-voltage. It doesn't send the
screens' names, addresses or versions.

### Crash reports

When Anthias hits an unexpected error, it sends a crash report to Sentry over
HTTPS. A report contains the error and stack trace, the Anthias version and
build, the board type, kernel and similar technical details, and recent log
lines. Anthias filters out some known, harmless errors before sending, but it
doesn't remove personal data from what it sends.

Unless you turn off usage statistics, a crash that happens while the web
interface or API is handling a request can also include that request's
details. Those can include the IP address of the computer that made the
request, its request headers and cookies, and the signed-in username.

### Turning it off

- **Usage statistics:** set `analytics_opt_out = True` in the `[main]`
  section of `~/.anthias/anthias.conf` and restart Anthias. This stops usage
  statistics. It also stops request details, IP addresses, headers, cookies
  and usernames from being added to crash reports, **but crash reports are
  still sent.**
- **Crash reports:** set the `SENTRY_DSN` environment variable to an empty
  value for the Anthias containers and restart them. With balena you can set
  it as a device or fleet variable. On other installs it needs to be added to
  the containers' environment yourself.

## Anthias for Android

### Usage statistics

Anthias for Android sends one usage event to Google Analytics over HTTPS.
After a successful send, it waits at least 24 hours before sending another.
The event contains:

- **A device identifier:** the Android ID that Android provides to the app or,
  if that isn't available, a random identifier generated on the device. It
  lets events from the same device be linked over time.
- **App:** the app's version name and version code.
- **Device:** the manufacturer, model, Android version and Android SDK level.
- **Configuration:** the screen rotation setting and whether shuffle is on.
- **Content statistics:** the *number* of enabled assets, in total and by type
  (images, videos, web pages). Never the assets' names, URLs or files.

### Crash reports

The app sends crashes, "app not responding" events and errors to Sentry over
HTTPS. A report contains the stack trace and error type, the app version and
build type, the Android version and device model, and a short trail of app
activity and connectivity changes. Each installation has a random
crash-reporting identifier, which is sent with every report so affected
devices can be counted.

The app is set up to keep personal data out of these reports. It doesn't
attach screenshots, the screen layout, the device's name or request data.
Before a report leaves the device, the app replaces URLs, file paths, host
names, IP addresses and email addresses in its messages, error text and
activity trail. These safeguards reduce what a report can contain, but we
can't guarantee that no report ever includes something that identifies you.

### Turning it off

Turn off **Settings → Privacy → Send usage statistics and crash reports** in
the app's management interface. This stops both usage statistics and crash
reports, immediately and on every later start.

### Permissions

Anthias for Android declares these permissions:

- **Internet:** to serve its management interface and API on your network,
  download the content you add, check for updates, and send usage statistics
  and crash reports.
- **Foreground services and notifications:** to keep the player and its
  server running, with the notification Android requires for that.
- **Run at startup:** to start the player after the device reboots.
- **Display over other apps:** to bring the player back to the front if
  another app covers it.

If you set the app up as the device owner, which is optional, it uses that
role to stay on screen in kiosk mode and, when you ask through the API, to
restart the device.

The app doesn't request access to the camera, microphone, contacts or
location.

## Anthias Web

Anthias Web contains no analytics, usage statistics or crash reporting.

It needs these browser features:

- **Persistent storage,** so the browser doesn't clear the player's content
  to free up space.
- **Screen wake lock,** to keep the display from going to sleep while
  content plays.

### The kiosk extension

The Anthias Web Kiosk extension for Chrome is optional. It:

- opens the player full screen when the browser starts, and brings it back if
  its window is closed or navigates away;
- reloads or restarts the player if it stops responding;
- lets web pages that refuse to be shown inside another page display inside
  the player. It removes those pages' framing restrictions only for requests
  made by the player's own site.

To do this, it asks for access to tabs, storage, alarms and network request
rules on all sites, and optionally for display information. It stores the
player's address, its own settings, and a history of the times it had to
restart the player, all in the browser. It doesn't send these to Screenly.

## Network requests the apps make

Besides usage statistics and crash reports, the apps make the requests below
to provide their features. Every request lets the receiving service see the
device's IP address and the usual technical details a request carries. Each
service handles them under its own privacy policy.

- **Update checks.** Anthias and Anthias for Android ask GitHub for the
  latest release.
- **Signage apps.** When you browse signage apps, the apps download the
  catalog from signage-apps.com. When you add one, the player loads it from
  its provider with the settings you entered. Some signage apps are built by
  Screenly. Anthias Web downloads the catalog without cookies.
- **Your content.** Players fetch the web pages, streams and media URLs you
  add from the services that host them. Web pages you show can set their own
  cookies and storage and load their own trackers, as they would in any
  browser. That is under the control of those websites, not Anthias.
- **Map tiles.** When you open the location picker in Anthias, your browser
  loads map tiles from OpenStreetMap.
- **Imports and migrations.** If you import content from another signage
  platform, or migrate to Screenly, Anthias connects to that service with the
  details you give it.
- **Loading Anthias Web.** Your browser loads the player from the site that
  hosts it, which receives a normal web request.
- **Downloads.** Downloading or updating an app, for example from Google
  Play, Docker Hub, balena or GitHub, is handled by that service under its
  own privacy policy.

## Service providers

| Provider | What it receives | Apps | Where it processes data |
|---|---|---|---|
| Google Analytics | Usage statistics and the sending device's IP address | Anthias, Anthias for Android | **[OWNER TO CONFIRM: Google Analytics data location and any settings applied, such as IP or data-retention settings]** |
| Sentry | Crash reports and the sending device's IP address | Anthias, Anthias for Android | Reports are sent to Sentry's US endpoint. **[OWNER TO CONFIRM: where Sentry stores this data]** |

See [Google's Privacy Policy](https://policies.google.com/privacy) and
[Sentry's Privacy Policy](https://sentry.io/privacy/).

We don't sell information from the apps, and the apps contain no advertising.

## How we use this information

We use usage statistics to see which versions, devices and features are in
use, so we know what to support, test and improve. We use crash reports to
find and fix bugs.

**[OWNER TO CONFIRM: the legal basis for this processing under GDPR, for
example legitimate interests, and whether usage statistics or crash reports
are ever combined with other data Screenly holds]**

## Retention

- **Usage statistics in Google Analytics:** **[OWNER TO CONFIRM: retention
  period]**
- **Crash reports in Sentry:** **[OWNER TO CONFIRM: retention period]**

## Children's privacy

The apps are tools for running digital signage and aren't directed at
children. We don't knowingly collect personal information from children
under 13, or the equivalent minimum age where you live.

## Data security

Usage statistics and crash reports are sent over HTTPS. Content and settings
stored on your devices are protected by those devices. Securing them, for
example by turning on sign-in for the management interface, is your
responsibility.

## Your privacy rights

Depending on where you live, laws such as the EU General Data Protection
Regulation (GDPR) or the California Consumer Privacy Act (CCPA) may give you
rights over personal data about you, including the rights to access, correct
or delete it, and to object to its use.

You can stop usage statistics and crash reports at any time, as described
above, or by uninstalling the app. To exercise your rights, contact us as
described below.

**[OWNER TO CONFIRM: how access and deletion requests are handled, for
example what an installation identifier a requester needs to provide, and
how quickly requests are answered]**

## International users

The apps can be used anywhere. Usage statistics and crash reports are
processed by the providers listed above, which may process them outside the
country you live in.

**[OWNER TO CONFIRM: the transfer mechanism relied on for transfers out of
the EEA and UK, for example Standard Contractual Clauses or the EU-US Data
Privacy Framework]**

## This website

This policy doesn't cover anthias.screenly.io. The website uses Google
Analytics to measure visits, separately from the apps. The app settings
described above don't affect it. The website is covered by
[Screenly's Privacy Policy](https://www.screenly.io/privacy-policy/).

## Source code

You can check what the apps do in their source code:

- Anthias: [github.com/Screenly/Anthias](https://github.com/Screenly/Anthias)
- Anthias Web: [github.com/Screenly-Labs/Anthias-Web](https://github.com/Screenly-Labs/Anthias-Web)
- Anthias for Android: **[OWNER TO CONFIRM: the Android source repository
  isn't public; link it here if it is published, or remove this item]**

## Changes to this policy

We may update this policy, for example when an app gains a feature that
changes what it sends. When we do, we'll change the "Last updated" date at
the top. The history of this page is public in the
[Anthias repository](https://github.com/Screenly/Anthias/commits/master/website/content/privacy-policy.md).

## Contact

Screenly, Inc.\
**[OWNER TO CONFIRM: postal address and privacy contact email. Screenly's
main Privacy Policy uses legal@screenly.io.]**\
Website: [screenly.io](https://www.screenly.io)
