---
title: "Privacy Policy"
description: "What Anthias, Anthias for Android and Anthias Web collect, what they send, and how to turn it off."
layout: legal
---

**Effective date:** November 30, 2026\
**Last updated:** November 30, 2026

## Introduction

This Privacy Policy explains how the Anthias family of digital signage players
handles information. It covers:

- **Anthias**, the player for Raspberry Pi and x86 PCs, including installs
  through balena;
- **Anthias for Android**, the Android app;
- **Anthias Web**, the browser-based player, and its optional kiosk
  extension for Chrome.

In this policy, "Anthias", "the apps", "we", "us" and "our" refer to these
players and to Screenly, Inc., which develops them. This website,
anthias.screenly.io, is covered by
[Screenly's Privacy Policy](https://www.screenly.io/privacy-policy/), not by
this one.

None of the apps needs an account with us. The assets, playlists, schedules
and settings you create stay on your own devices. Anthias and Anthias for
Android send a small amount of technical information to help us find bugs and
understand how the apps are used, and both let you turn that off. Anthias Web
sends us nothing.

## At a glance

| | Anthias | Anthias for Android | Anthias Web |
|---|---|---|---|
| Account with us | No | No | No |
| Your content and settings | On the device | On the device | In the browser's storage |
| Daily usage statistics | Yes, Google Analytics | Yes, Google Analytics | No |
| Crash reports | Yes, Sentry | Yes, Sentry | No |
| How to turn it off | `analytics_opt_out` in `anthias.conf` (see below) | Settings → Privacy | Nothing to turn off |

## Information that stays on your devices

Everything you put into a player stays on that player, or, for Anthias Web,
in the browser's storage for the player's site. That includes uploaded images
and videos, the URLs of web pages and streams, asset names, playlists,
schedules, player names, sign-in credentials, and settings. We do not receive
a copy, and we cannot see, recover or delete it for you.

When you use the multi-screen feature, a controller and the screens it manages
talk to each other directly over your own network. That traffic does not pass
through us.

## Anthias (Raspberry Pi and PC)

### Usage statistics

At most once every 24 hours, Anthias sends one usage event to Google
Analytics over HTTPS. It contains:

- **A device identifier:** a random 15-character value generated on the device
  the first time statistics are sent. It is used only to count active devices.
  It is not derived from any hardware serial number or address.
- **Software:** the Anthias version, and the branch and commit the device runs.
- **Hardware:** the board type (for example `pi5` or `x86`), the hardware model
  name, and whether the device was installed through balena.
- **Configuration:** the display resolution, the audio output, and whether
  HTTPS is enabled.
- **Content statistics:** the *number* of enabled assets, in total and by type
  (images, videos, web pages). Never the assets' names, URLs or contents.
- **Multi-screen:** whether the device is a controller and whether it is
  managed by one. A controller also sends *counts* of the screens it manages,
  by health state. Never their names, addresses or versions.

### Crash reports

When Anthias hits an unexpected error, it sends a crash report to Sentry over
HTTPS. A report contains the error and stack trace, the Anthias version and
build, the board type, kernel and similar technical details needed to
reproduce the problem, and recent log lines.

While usage statistics are on, a crash report that happens during a request to
the web interface or API can also include the request's details: the IP
address of the computer making the request, its request headers and cookies,
and the username of the signed-in operator.

### Turning it off

Set `analytics_opt_out = True` in the `[main]` section of
`~/.anthias/anthias.conf` and restart Anthias. This stops usage statistics
completely. Crash reports are still sent, but without request details, IP
addresses, headers, cookies or usernames.

## Anthias for Android

### Usage statistics

At most once every 24 hours, Anthias for Android sends one usage event to
Google Analytics over HTTPS. It contains:

- **A device identifier:** the Android ID that Android provides to the app or,
  if that is unavailable, a random identifier generated on the device. It is
  used only to count active devices.
- **App:** the app's version name and version code.
- **Device:** the manufacturer, model, Android version and Android SDK level.
- **Configuration:** the screen rotation setting and whether shuffle is on.
- **Content statistics:** the *number* of assets, in total and by type (images,
  videos, web pages). Never the assets' names, URLs or contents.

### Crash reports

The app sends crashes, "app not responding" events and errors to Sentry over
HTTPS. A report contains the stack trace and error type, the app version and
build type, the Android version and device model, and a short trail of app
lifecycle and connectivity changes. URLs, file paths, host names and IP
addresses are removed from messages before a report leaves the device, and no
asset content, player name, request data or user details are sent. Each
install has a random crash-reporting identifier, used to count affected
devices.

### Turning it off

Turn off **Settings → Privacy → Send usage statistics and crash reports** in
the app's management interface. This stops both usage statistics and crash
reports immediately and on every later start.

### Permissions

Anthias for Android asks for these permissions, and uses them only to run the
player:

- **Internet:** to serve its management interface and API on your network,
  download the content you add, and send the statistics and crash reports
  described above.
- **Run at startup, foreground service and notifications:** to start the
  player after a reboot and keep it running.
- **Display over other apps:** to bring the player back to the front if
  something else covers the screen.

If you make the app the device owner, it also uses that role to keep itself on
screen and, when you ask it to through the API, to restart the device.

## Anthias Web

Anthias Web sends no usage statistics, crash reports or other analytics to us
or anyone else. Your playlist, media files and settings are kept in the
browser's storage for the site the player runs on, and stay there until you
remove them or clear the browser's site data.

Anthias Web does make these network requests:

- **Loading the player:** your browser loads the player from the site that
  hosts it. That host receives the usual technical information any website
  does, such as your IP address and browser type.
- **Signage apps:** when you browse or install signage apps, the player
  downloads the app catalog from signage-apps.com, without cookies.
- **Your content:** the player fetches the web pages, streams and media URLs
  you add.

### The kiosk extension

The optional Anthias Web Kiosk extension for Chrome launches the player,
restarts it if it stops responding, and lets web pages that normally refuse to
be framed show inside the player. To do this it asks for access to tabs,
storage, alarms and network request rules on all sites. It acts only on the
player's own site and the pages it shows. The extension stores the player's
address and a log of its restarts in the browser, and sends nothing to us or
anyone else.

## Third-party services

- **Google Analytics** receives the usage statistics from Anthias and
  Anthias for Android. As with any network request, Google also receives the
  device's IP address. See
  [Google's Privacy Policy](https://policies.google.com/privacy).
- **Sentry** receives the crash reports from Anthias and Anthias for Android,
  and stores them in the United States. See
  [Sentry's Privacy Policy](https://sentry.io/privacy/).
- **App stores and download services.** When you download or update an app,
  for example from Google Play, Docker Hub, balena or GitHub, that service may
  collect information under its own privacy policy, independently of us.
- **Content and signage apps you choose to show.** Web pages, streams, media
  URLs and signage apps are loaded from the services that host them, which
  then receive the player's IP address and whatever else a browser normally
  sends. Those services, including signage apps built by Screenly, are covered
  by their own privacy policies.

We do not sell any information, and none of the apps contains advertising or
advertising trackers.

## How we use this information

We use usage statistics to understand which versions, devices and features
are in use, so we know what to support, test and improve. We use crash
reports to find and fix bugs. We do not use either to identify you, and we do
not combine them with other information about you.

## Retention

Usage statistics and crash reports are kept by Google Analytics and Sentry
for the retention periods set in those services, and are then deleted.

## Children's privacy

The apps are tools for operating digital signage and are not directed at
children. We do not knowingly collect personal information from children
under 13, or the equivalent minimum age where you live.

## Data security

Usage statistics and crash reports are sent over HTTPS. Content and settings
stored on your devices are protected by those devices. Securing them, for
example by turning on sign-in for the management interface, is your
responsibility.

## Your privacy rights

Depending on where you live, laws such as the EU General Data Protection
Regulation (GDPR) or the California Consumer Privacy Act (CCPA) may give you
rights to access, correct or delete personal data about you, and to object to
its use.

Usage statistics and most crash reports are tied only to a random device
identifier, so we generally cannot find the records that belong to you. You
can always stop further data from being sent by turning it off as described
above, or by uninstalling the app. To make a request, or if you have a
question, contact us at the address below.

## International users

The apps can be used anywhere. Google and Sentry may process the data they
receive in the United States and other countries. By using the apps, you
acknowledge that this technical data may be processed outside the country you
live in.

## Open source

Anthias and Anthias Web are open source, so anyone can check what they send:

- Anthias: [github.com/Screenly/Anthias](https://github.com/Screenly/Anthias)
- Anthias Web: [github.com/Screenly-Labs/Anthias-Web](https://github.com/Screenly-Labs/Anthias-Web)

## Changes to this policy

We may update this policy, for example when an app gains a feature that
changes what it sends. When we do, we will change the "Last updated" date at
the top. The history of this page is public in the
[Anthias repository](https://github.com/Screenly/Anthias/commits/master/website/content/privacy-policy.md).

## Contact

Screenly, Inc.\
Email: [legal@screenly.io](mailto:legal@screenly.io)\
Website: [screenly.io](https://www.screenly.io)
