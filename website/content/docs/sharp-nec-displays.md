---
title: "Sharp/NEC Raspberry Pi Compute Module Setup Guide"
description: "Install Anthias on a Sharp/NEC display with a Raspberry Pi Compute Module 3, 3+, or 4. Flash eMMC, enable monitor control, and check display health."
slug: "sharp-nec-displays"
---

Set up Anthias digital signage on a compatible Sharp/NEC display with a Raspberry Pi Compute Module 3 (CM3), 3+ (CM3+), or 4 (CM4). Start by flashing Raspberry Pi OS to the module's onboard storage, then install Anthias and enable the display's internal serial connection. If Anthias is already installed, jump to [Enable Sharp/NEC monitor control](#enable-sharpnec-monitor-control).

- **Native power control.** Use the power buttons and schedule in **Settings** to switch the display between on and standby.
- **Volume and mute.** Turn the display's volume up or down, or mute it, from **Settings** or the API, just as you would over HDMI-CEC.
- **Display health.** The display reports its temperatures, fans, self-diagnosis results, operating hours, model, serial number and firmware. You'll find them on the **System Info** page and through the API.
- **Display clock.** Anthias [keeps the display's own clock](#keep-the-displays-clock-in-step) set to the right time, for the display's schedules and timers.

The same commands work over a display's RS-232C port or its LAN control port, so you can also point Anthias at a Sharp/NEC display it isn't plugged into.

## Supported displays

[Find your display model and required interface board](/get-started/#sharp-nec-displays) in Supported hardware. The list includes firmware requirements for specific features.

Check the Requirements section of the [CM3 manual][cm3] (page 9) or [CM4 manual][cm4] (pages 10–11) for hardware and firmware details. The built-in slot requires a matching interface board and a module with eMMC. Sharp/NEC excludes CM4 Lite from this slot. If the board and module are separate, use the manufacturer's installation instructions for your display before continuing.

Check eMMC capacity before flashing, especially on older 4 GB CM3 modules. Allow space for Raspberry Pi OS, Anthias's container images, and the media you plan to store locally.

## Prepare a fresh installation

You need a computer with [Raspberry Pi Imager][imager] and [Raspberry Pi's USB boot utility][usbboot], a direct USB data cable, and a network connection for the module. Back up the module and any existing Anthias data. Writing a new OS image erases the selected drive.

### Put a CM3 or CM3+ into USB boot mode

1. Connect the host computer to the display's **USB2** port with a USB Type-B data cable. Select the **Compute Module** input on the display.
2. In the display menu, open **Compute Module → Power** and switch **Power Supply** off.
3. Open **Compute Module → Service Menu**. Unlock settings if prompted. The factory passcode is `0000`. Enable **USB Boot Mode**.
4. Return to **Power** and turn **Power Supply** on. If the module power cycles before imaging, check USB Boot Mode again.

![CM3 programming controls with USB2 on the display and USB Boot Mode in the Service Menu](/docs/images/sharp-nec-cm3-usb-boot.svg)

See the [CM3 manual][cm3] (pages 22 and 26–29) for the port and full on-screen menus.

### Put a CM4 into USB programming mode

1. Switch off the display's AC power. Connect the host to the interface board's **USB Micro-B** port using a data cable.
2. Move the board's **Boot Mode** switch toward the Micro-B port. The board reads the switch when power is applied.
3. Switch the display back on. In the display menu, check **Slot → Compute Module → Power Control → Power Supply** is on.

![CM4 programming switch moves toward the Micro-B port for programming and away for normal boot](/docs/images/sharp-nec-cm4-boot-switch.svg)

See the [CM4 manual][cm4] (figures 4.1-1 and 4.1-2) for the physical switch and port locations.

### Flash the eMMC and install Anthias

1. Follow the [Raspberry Pi USB boot instructions][usbboot] for your host to expose the module's eMMC as a drive. If the host offers to format it, dismiss that prompt.
2. In Raspberry Pi Imager, choose **Raspberry Pi OS Lite (64-bit)** for your module. Select the exposed eMMC by its size, confirm the target, and let Imager finish writing and verifying it. Use Imager's OS customization settings to configure an account and SSH if you will install Anthias remotely.
3. Eject the eMMC. On **CM3/CM3+**, disconnect the USB cable, disable **USB Boot Mode** if it is still enabled, then turn the module off and on from **Power Supply**. On **CM4**, switch the display's AC power off, disconnect the cable, move the switch away from Micro-B to normal boot, then restore power.
4. Select the **Compute Module** input, boot Raspberry Pi OS, and follow the [Anthias scripted install guide](/docs/install/#advanced-scripted-install-on-raspberry-pi-os-lite-or-debian). For native display control, use an Anthias version that includes Sharp/NEC support.

## Enable Sharp/NEC monitor control

Anthias finds the display by itself once the link between the display and the Compute Module is switched on. That takes two steps, one on each side.

### 1. On the display

Turn on **Monitor Control** in the display's on-screen menu:

- **Compute Module 4 displays:** **SLOT → COMPUTE MODULE → ADVANCED SETTINGS → MONITOR CONTROL → ENABLE**.
- **Compute Module 3 displays:** select the **COMPUTE MODULE** input, then **COMPUTE MODULE → SERVICE MENU**. Set **SETTING LOCK** to **OFF** (the default passcode is 0000), then set **MONITOR CONTROL** to **ENABLE**.

Also check **Power Setting → Auto Shutdown** in the Compute Module menu. If it's set to turn the Compute Module off with the display, Anthias can't switch the display back on in the morning, because it won't be running. Leave the Compute Module powered while the display is in standby.

### 2. On the Compute Module

The Anthias installer sets up the boot configuration for you on a Compute Module. It also redoes it on every rerun, including upgrades:

- **Compute Module 4:** `enable_uart=1` in `config.txt`.
- **Compute Module 3:** `enable_uart=1`, `dtoverlay=uart1` and `core_freq=250` in `config.txt`, plus `vc4.force_hotplug=1` in `cmdline.txt`. Without that last setting, the module doesn't notice that the display's HDMI input is connected, so nothing appears on screen.
- **Both:** no `console=serial0,115200` in `cmdline.txt`, so boot messages stay off the display's control line.

If Anthias was installed by an older installer, rerun it, or make these edits yourself in `/boot/firmware/config.txt` and `/boot/firmware/cmdline.txt` (`/boot/…` on older systems). Keep `cmdline.txt` on one line. If boot messages go to the display, the menu can flicker or settings can change on their own.

Reboot, then open **Settings → Display control** and select **Save and test connection**. With **Automatic** chosen and the Sharp/NEC connection left on **Detect (Compute Module)**, the test should say that the Sharp/NEC display answered.

This boot configuration is part of the operating system, so it is the one step that can't be done in the Anthias web interface. On balena, set it through the device configuration in the balenaCloud dashboard.

## Verify setup and troubleshoot

- **The computer cannot see the eMMC.** Check for a direct USB data connection and confirm the module is powered. On CM4, check the switch before applying power. On CM3/CM3+, recheck **USB Boot Mode**.
- **The display stays blank after flashing.** Select the **Compute Module** input, confirm normal boot mode, and check module power in the display menu.
- **Anthias shows HDMI-CEC or no display health.** Verify that **Monitor Control** is enabled, the UART options match your module, and the boot console is off that UART. Reboot, then select **Save and test connection** in **Settings → Display control**.
- **The schedule turns the display off but it never comes back on.** Check the display's **Auto Shutdown** setting and keep the Compute Module powered in standby.

## Choose the display and its connection

A display with the Compute Module inside needs no settings. For a Sharp/NEC display connected by RS-232C or over the network, use the web interface:

1. Open **Settings** and find **Display control**.
2. Under **Control the display with**, choose **Sharp/NEC**.
3. Under **Connection**, pick a detected serial port, or choose **Network, or another port…** and enter the display's address, such as `192.0.2.10`. Port 7142 is used unless you add another.
4. Enter the display's **Monitor ID**: 1-100, `all`, or a group letter A-J.
5. Select **Save and test connection**. The result shows the control in use, the power status and, if something went wrong, what to do about it.

{{< screenshot directory="images/sharp-nec" name="display-control"
    alt="Display control in Settings with Sharp/NEC selected, network address 192.0.2.10 and Monitor ID 1."
    caption="For a network connection, enter the display’s address and monitor ID, then save and test the connection. The switch below keeps the display’s clock in step." >}}

Changes apply right away, without a restart.

{{< screenshot directory="images/sharp-nec" name="display-volume"
    alt="The Volume section in Settings under Sharp/NEC control, with Volume down, Volume up and Mute / unmute buttons."
    caption="Under Sharp/NEC control, Settings has volume and mute buttons. A message shows whether each one worked." >}}

With **Automatic**, the default, Anthias checks for a Sharp/NEC display first and uses it if it answers. Otherwise it tries any [Samsung or LG display](/docs/samsung-lg-displays/) you've set up, then HDMI-CEC. With the connection on **Detect**, Anthias looks for the internal link only on a Raspberry Pi Compute Module. On other hardware, choose a serial port or enter an address.

## Display health

The **System Info** page shows a **Display health** card. The report refreshes every five minutes. A reading that needs attention is labeled **Warning** or **Failure**:

- **Temperature:** a sensor at 60 °C or above is a warning, and at 70 °C or above it is a failure. If the display reports an over-temperature fault in its own self-diagnosis, that is shown even when the readings look normal.
- **Fans:** a fan the display reports as failed, or a fan fault in its self-diagnosis, is a failure.
- **Self-diagnosis:** any other fault the display reports, such as a power supply problem, is a failure.

If the display doesn't report temperature at all, the card says so.

{{< screenshot directory="images/sharp-nec" name="display-health"
    alt="Display health showing a fan fault, three temperature readings, brightness controlled by Room Light Sensing and volume at 40%."
    caption="System Info shows the display’s settings alongside simulated health readings." >}}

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

A reading the display doesn't support shows up as `{"error": "..."}` instead of a value. Older firmware lacks some of them. On a device using CEC, `data` is `null`.

## Keep the display's clock in step

The display has its own clock, which its schedules, timers and holiday settings use. Anthias doesn't use it, but nothing else sets it either, so it can be hours off after a long power cut or if it was never set. Anthias keeps it in step for you:

- It sets the display to the player's time in the time zone chosen in **Settings**, summer time included.
- It checks when the player starts and then every hour, so it also follows the change to and from summer time within the hour.
- It changes the display's clock only when it is more than a minute off, so a display in step isn't written to.
- It waits until the player has the time from the network. A Raspberry Pi has no clock of its own that keeps running while it is off, so until then its time can be wrong.

This is on by default. To turn it off, open **Settings → Display control** and turn off **Keep the display's clock in step** under **Sharp/NEC display**, then save. If you use the display's own daylight saving setting, turn that off in the display's menu, since Anthias already applies summer time.

{{< screenshot directory="images/sharp-nec" name="display-clock"
    alt="The Display clock and Clock sync rows of Display health: the clock reads 2026-12-23 07:20, and clock sync says in step, checked 25 minutes ago, last set 34 minutes ago."
    caption="System Info shows the display’s clock and when Anthias last checked or set it." >}}

The **Display health** card on **System Info** shows the last check under **Clock sync**: when the clock was last checked and set, and by how much it was off. A display that doesn't support setting its clock is shown as **Not supported by this display**. Each change is also written to the viewer's log.

## Optional: API, configuration file and command line

You don't need any of this to set up a display.

**API.** `PATCH /api/v2/device_settings` accepts the settings below and applies them right away.

**Configuration file.** On installs where you can edit files (not balena), the same settings are in `~/.anthias/anthias.conf`, under `[main]`. Restart the viewer after editing the file by hand.

| Setting | Default | Meaning |
| ------- | ------- | ------- |
| `display_control` | `auto` | `auto`, `cec` or `nec` (`samsung` and `lg` select [Samsung and LG control](/docs/samsung-lg-displays/)) |
| `nec_display_target` | empty | Leave empty to detect the internal UART on a Compute Module, or specify a serial device such as `/dev/ttyUSB0`, or a LAN address such as `tcp://192.0.2.10` (port 7142 is the default) |
| `nec_monitor_id` | `1` | The display's Monitor ID: 1-100, `all`, or a group letter A-J |
| `nec_clock_sync` | `on` | Keep the display's clock set to the player's time (`on` or `off`) |

**Command line.** With shell access, you can also query the display inside the viewer container, with the same settings the viewer uses:

```bash
$ docker exec -it anthias-anthias-viewer-1 \
    /venv/bin/python -m anthias_server.lib.necpd detect
$ docker exec -it anthias-anthias-viewer-1 \
    /venv/bin/python -m anthias_server.lib.necpd diagnostics
```

`status`, `on` and `off` work too. For every other command NEC's protocol offers (inputs, picture and audio settings, schedules, the real-time clock, the watchdog timer, proof of play, tile matrix, remote control keys), see the [necpd command-line tool](https://github.com/Screenly-Labs/necpd).

[cm3]: https://business.sharpusa.com/portals/0/downloads/Monitor-Software/raspberry-pi/Raspberry_Pi_Compute_Module_3_Setup_Guide.pdf
[cm4]: https://business.sharpusa.com/portals/0/downloads/Monitor-Software/raspberry-pi/Raspberry_Pi_Compute_Module_4_Setup_Guide.pdf
[imager]: https://www.raspberrypi.com/documentation/computers/imager.html
[usbboot]: https://www.raspberrypi.com/documentation/computers/compute-module.html#set-up-the-host-device
