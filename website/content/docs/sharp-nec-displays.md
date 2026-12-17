---
title: "Sharp/NEC Displays"
description: "Turn a Sharp/NEC display on and off directly and read its health (temperatures, fans, self-diagnosis, operating hours) when Anthias runs on the Compute Module inside it."
slug: "sharp-nec-displays"
---

Many Sharp/NEC large-format displays have a slot for a Raspberry Pi
Compute Module. When Anthias runs on that Compute Module, it can talk to
the display directly over the internal link between the two, instead of
relying on HDMI-CEC. That gives you two things CEC can't:

- **Reliable on/off.** The display schedule and the **Turn display
  on/off** buttons switch the display itself, not just the picture.
- **Display health.** The display reports its temperatures, fans,
  self-diagnosis results, operating hours, model, serial number and
  firmware. You'll find them on the **System Info** page and through the
  API.

The same commands work over a display's RS-232C port or its LAN control
port, so you can also point Anthias at a Sharp/NEC display it isn't
plugged into.

## Supported displays

| Compute Module | Displays |
| -------------- | -------- |
| Compute Module 4 | M431, M491, M551, M651, MA431, MA491, MA551, ME431, ME501, ME551, ME651, P435, P495, P555 |
| Compute Module 3 / 3+ | P404, P484, P554, P654Q, P754Q, V404, V404-T, V484, V484-T, V554, V554-T, V554Q, V654Q, V754Q, V864Q, V984Q |

These are the models in Sharp/NEC's Compute Module setup guides. Other
Sharp/NEC displays that support NEC's external control commands work
over their RS-232C or LAN port.

## Setting it up

Anthias finds the display by itself once the link between the display and
the Compute Module is switched on. That takes two steps, one on each side.

### 1. On the display

Turn on **Monitor Control** in the display's on-screen menu:

- **Compute Module 4 displays:** **SLOT → COMPUTE MODULE → ADVANCED
  SETTINGS → MONITOR CONTROL → ENABLE**.
- **Compute Module 3 displays:** select the **COMPUTE MODULE** input,
  then **COMPUTE MODULE → SERVICE MENU**. Set **SETTING LOCK** to
  **OFF** (the default passcode is 0000), then set **MONITOR CONTROL**
  to **ENABLE**.

Also check **Power Setting → Auto Shutdown** in the Compute Module menu.
If it's set to turn the Compute Module off with the display, Anthias
can't switch the display back on in the morning, because it won't be
running. Leave the Compute Module powered while the display is in
standby.

### 2. On the Compute Module

Edit the boot configuration (`/boot/firmware/config.txt`, or
`/boot/config.txt` on older systems):

- **Compute Module 4:** add `enable_uart=1`.
- **Compute Module 3:** add `enable_uart=1`, `dtoverlay=uart1` and
  `core_freq=250`.

Then remove `console=serial0,115200` (or `console=ttyS0,…` /
`console=ttyAMA0,…`) from `cmdline.txt`. If boot messages go to the
display, it can behave erratically: the menu can flicker or settings
can change on their own.

Reboot. Anthias logs a warning in the `anthias-viewer` log if it finds a
Compute Module but no usable link, or if the boot console is still on
it.

## How Anthias picks CEC or Sharp/NEC

When the viewer starts, it picks one way of controlling the display:

1. If a Sharp/NEC display answers, Anthias uses it. It only looks on a
   Compute Module, so a regular Raspberry Pi never has its serial port
   touched.
2. Otherwise, Anthias uses HDMI-CEC, as before.

You can override this in `~/.anthias/anthias.conf`, under `[main]`:

| Setting | Default | Meaning |
| ------- | ------- | ------- |
| `display_control` | `auto` | `auto`, `cec` or `nec` |
| `nec_display_target` | empty | Empty finds the Compute Module's link. Otherwise a serial device, such as `/dev/ttyUSB0`, or a LAN address, such as `tcp://192.0.2.10` (port 7142 is the default) |
| `nec_monitor_id` | `1` | The display's Monitor ID: 1-100, `all`, or a group letter A-J |

Restart the viewer after changing these.

## Display health

The **System Info** page shows a **Display health** card. The report
refreshes every five minutes. Anything the display flags (a failed fan,
an over-temperature warning, a power supply fault) is marked with a
warning sign.

The same report is available from the API:

```bash
$ curl -sk -H "Authorization: Bearer ${TOKEN}" \
    "https://<device-ip>/api/v2/display-diagnostics"
```

```json
{
  "backend": "nec",
  "updated_at": "2026-12-17T12:00:00+00:00",
  "data": {
    "power": "on",
    "model": "MA551",
    "serial_number": "1Y012345",
    "firmware": ["R2.000"],
    "self_diagnosis": [{"code": 0, "text": "Normal", "ok": true}],
    "temperatures": [{"sensor": 1, "celsius": 35.0}],
    "fans": [{"fan": 1, "status": "On", "ok": true}],
    "power_on_hours": 1234.5,
    "total_operating_hours": 2345.0,
    "timing": "H Frequency: 67.50 kHz, V Frequency: 60.00 Hz, ...",
    "clock": "2026-12-17 12:00",
    "lan_mac": "00-11-22-33-44-aa",
    "lan_ip": "192.0.2.10",
    "settings": {"input": {"value": 136, "max": 255, "text": "Compute Module"}},
    "compute_module": {"auto_shutdown": {"value": 0, "max": 1}}
  }
}
```

A reading the display doesn't support shows up as `{"error": "..."}`
instead of a value. Older firmware lacks some of them. On a device using
CEC, `data` is `null`.

## Checking a display by hand

Inside the viewer container, with the same settings the viewer uses:

```bash
$ docker exec -it anthias-anthias-viewer-1 \
    /venv/bin/python -m anthias_server.lib.necpd detect
$ docker exec -it anthias-anthias-viewer-1 \
    /venv/bin/python -m anthias_server.lib.necpd diagnostics
```

`status`, `on` and `off` work too. For every other command NEC's protocol
offers (inputs, picture and audio settings, schedules, the real-time
clock, the watchdog timer, proof of play, tile matrix, remote control
keys), the Rust crate `rust/anthias_necpd` has a `necpd` command-line
tool. See its source for the full list.
