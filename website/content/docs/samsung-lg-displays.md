---
title: "Samsung and LG Display Control"
description: "Power Samsung and LG displays on and off from Anthias over RS-232C or the LAN, using Samsung MDC and LG's external control protocol."
slug: "samsung-lg-displays"
---

Anthias can switch Samsung and LG displays on and off through their control ports instead of HDMI-CEC. That gives you the power buttons in **Settings** and the [display schedule](/docs/display-schedule/) on displays where CEC is missing, unreliable or turned off, which is common on commercial panels.

- **Samsung:** commercial and signage displays that support MDC (Multiple Display Control), over the display's `RS232C IN` port or its LAN port.
- **LG:** TVs, monitors and signage displays with an RS-232C control port (the "External Control Device Setup" section of the owner's manual), over a serial cable.

Anthias controls power only. Display health (temperatures, fans, self-diagnosis) on the **System Info** page is still limited to [Sharp/NEC displays](/docs/sharp-nec-displays/).

These protocols are implemented from Samsung's and LG's documentation by the [samsung-rs](https://github.com/Screenly-Labs/samsung-rs) and [lg-rs](https://github.com/Screenly-Labs/lg-rs) libraries. Check your model's manual for which control port it has and which commands it supports.

## Connect the display

### Samsung

- **Serial:** connect a USB-to-RS-232 adapter to the display's `RS232C IN` port (a 3.5 mm stereo jack or a DE-9, depending on the model). In the display's menu, set the MDC connection to **RS232C**.
- **LAN:** connect the display to the network and set the MDC connection to **RJ45**. Anthias connects to TCP port 1515.
- Note the display's **ID** in its menu. Most displays ship with ID 0 or 1.
- Recent models turn on **Secured Protocol** by default, which requires TLS with the display's MDC PIN. Anthias doesn't support that yet, so turn Secured Protocol off in the display's menu or use the serial port.

### LG

- Connect a USB-to-RS-232 adapter to the display's RS-232C port with the crossed cable or phone-jack adapter that the manual specifies. On models that only offer USB, use the PL2303-based converter LG recommends.
- Note the display's **Set ID** in its menu (1 by default).
- LG doesn't document a general LAN control protocol for these displays, so LG control is serial only.
- Over a USB converter, some LG TVs stop answering while in standby, so they can be turned off but not back on. Use the display's RS-232C port where it has one, and test turning the display on from standby before relying on the schedule.

## Set up display control

Everything is done in the web interface, on every kind of install, including balena:

1. Open **Settings** and find **Display control**.
2. Under **Control the display with**, choose **Samsung** or **LG**. **Automatic** also works; see [How Anthias picks a backend](#how-anthias-picks-a-backend).
3. Under **Connection**, pick the serial port. Anthias lists the ports it detects, with USB adapters first. For a Samsung display on the network, choose **Network, or another port…** and enter its address, such as `192.0.2.10`. Add the port if it isn't 1515.
4. Enter the **display ID** (Samsung, 0-253) or **Set ID** (LG, 1-99) from the display's menu.
5. Select **Save and test connection**.

The test shows which control is in use, the display's power status, and, if something went wrong, what the problem is and what to do about it. Changes apply right away, so there is nothing to restart. If you plug in a serial adapter while Anthias is running, wait a few seconds and reload the page to see it in the list.

If the screen is managed by a [multi-screen controller](/docs/multi-screen/), its own Settings page is locked. Set up display control before the screen joins.

### How Anthias picks a backend

With **Samsung** or **LG** chosen, Anthias uses that backend whether or not the display answers.

With **Automatic**, the default, Anthias tries each option when it starts, when you save a change and when you test the connection. It uses the first that answers:

1. A [Sharp/NEC display](/docs/sharp-nec-displays/).
2. A Samsung display, if you've set its connection.
3. An LG display, if you've set its connection.
4. HDMI-CEC.

Anthias never sends Samsung or LG commands to a port you haven't configured, because a USB serial adapter could be connected to something else.

## Check the connection

**System Info → Display Power** shows the state Anthias last read from the display. With Samsung or LG control in use, a display that doesn't answer shows `No Samsung display detected` or `No LG display detected`, and a failed query shows `Samsung error` or `LG error`. The reason appears below the state and in **Settings → Display power**.

To check again at any time, select **Save and test connection** in **Settings → Display control**.

The API reports the backend in use as `backend` in `GET /api/v2/display-diagnostics`: `cec`, `nec`, `samsung`, `lg` or `none`. More values may be added as Anthias supports more displays, so API clients should accept values they don't know. Samsung and LG displays have no health report, so `data` is `null`.

## Troubleshooting

Start with **Save and test connection** in **Settings → Display control**, which says what went wrong and what to try. The most common causes:

- **The adapter isn't in the list, or Anthias can't find it.** Unplug it, plug it back in, and reload the page after a few seconds. You can also type its path after choosing **Network, or another port…** (Samsung) or **Another port…** (LG).
- **The display didn't reply.** Check that the cable is a crossed (null-modem) cable where the manual asks for one, that the ID matches the display's menu, and on Samsung that the MDC connection is set to the port you're using.
- **The Samsung display has Secured Protocol turned on.** Turn off Secured Protocol in the display's menu and leave the PIN out of the address, or use the serial port.
- **An LG TV turns off but not back on.** See the USB converter note in [LG](#lg) above.

## Optional: API, configuration file and command line

You don't need any of this to set up a display.

**API.** `PATCH /api/v2/device_settings` accepts the settings below and applies them right away. Invalid values are rejected with a `400` that names each field.

**Configuration file.** On installs where you can edit files (not balena), the same settings are in `~/.anthias/anthias.conf`, under `[main]`. Restart the viewer after editing the file by hand.

| Setting | Default | Meaning |
| ------- | ------- | ------- |
| `display_control` | `auto` | `auto`, `cec`, `nec`, `samsung` or `lg` |
| `samsung_display_target` | empty | A serial device such as `/dev/ttyUSB0`, or a LAN address such as `tcp://192.0.2.10` (port 1515 is the default) |
| `samsung_display_id` | `0` | The display's ID, 0-253 |
| `lg_display_target` | empty | A serial device such as `/dev/ttyUSB0` |
| `lg_set_id` | `1` | The display's Set ID, 1-99 |

**Command line.** With shell access, you can also query the display from the viewer container:

```bash
$ docker exec -it anthias-anthias-viewer-1 \
    python -m anthias_server.lib.samsung status
"on"
$ docker exec -it anthias-anthias-viewer-1 \
    python -m anthias_server.lib.lg diagnostics
```

Each module takes `status`, `on`, `off` or `diagnostics`. `diagnostics` prints what the display reports about itself, such as its model, serial number and firmware.
