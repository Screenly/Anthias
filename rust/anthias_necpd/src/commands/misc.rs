//! LAN, power-save timers, TV tuner, Auto ID / Auto Tile Matrix, asset
//! data, IR remote emulation, input names, security, capabilities, and
//! the SDK's helpers for operating hours, temperatures and fans.
//!
//! Every command fails the same way, with a [`crate::protocol::Error`],
//! so the methods do not repeat an `# Errors` section each.

use std::time::Duration;

use crate::client::Monitor;
use crate::opcodes;
use crate::protocol::{Error, Frame, Payload, Reader, Result, message_type, unexpected};
use crate::transport::Transport;

/// The display's LAN MAC address (`command_lan_mac_address_read`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct MacAddress {
    /// `"-"`-separated, two lower-case hex digits per byte.
    pub mac: String,
    /// IP version field from the reply.
    pub ipv: u8,
}

/// The display's LAN IP address (`command_ip_address_read`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct IpAddress {
    /// Dotted decimal.
    pub ip: String,
    pub ipv: u8,
}

/// Auto Tile Matrix settings (`PDAutoTileMatrixTuple`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct AutoTileMatrix {
    pub h_monitors: u8,
    pub v_monitors: u8,
    pub pattern_id: u8,
    pub current_input_select: u8,
    pub tile_matrix_mem: u8,
}

/// Reply to `command_security_lock_control`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SecurityLockStatus {
    pub status: u8,
    pub mode: u8,
}

/// One fan's state (`helper_get_fan_statuses`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FanStatus {
    /// 1-based fan number.
    pub fan: u16,
    /// Raw status value: 0 off, 1 on, 2 error.
    pub value: u16,
    /// `"Off"`, `"On"`, `"Error"` or `"Unknown"`.
    pub text: &'static str,
}

impl FanStatus {
    #[must_use]
    pub fn is_error(&self) -> bool {
        self.value == 2
    }
}

/// One temperature sensor (`helper_get_temperature_sensor_values`).
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct TemperatureReading {
    /// 1-based sensor number.
    pub sensor: u16,
    pub celsius: f64,
}

fn check_len(r: &Reader<'_>, expected: usize) -> Result<()> {
    if r.remaining() == expected {
        Ok(())
    } else {
        Err(unexpected(format!(
            "reply length {} (expected {expected})",
            r.remaining()
        )))
    }
}

fn check_min_len(r: &Reader<'_>, min: usize) -> Result<()> {
    if r.remaining() >= min {
        Ok(())
    } else {
        Err(unexpected(format!(
            "reply length {} (expected >= {min})",
            r.remaining()
        )))
    }
}

/// Fail with [`Error::CommandStatus`] unless `status` is 0.
fn check_status(status: u8) -> Result<()> {
    if status == 0 {
        Ok(())
    } else {
        Err(Error::CommandStatus(status))
    }
}

/// The 8-character replies of the `CAxx`/`CBxx` sub-command family:
/// reply command, sub-command, one value byte.
fn sub_reply(r: &mut Reader<'_>, reply: u16, sub: u8) -> Result<u8> {
    check_len(r, 8)?;
    r.expect(&Payload::new().word(reply))?;
    r.expect(&Payload::new().byte(sub))?;
    r.byte()
}

/// Hex-encoded NUL-terminated string at the reader's position.
fn hex_string(r: &mut Reader<'_>) -> Result<String> {
    let mut out = String::new();
    while r.remaining() >= 2 {
        let c = r.byte()?;
        if c == 0 {
            break;
        }
        out.push(char::from(c));
    }
    Ok(out)
}

/// Raw (not hex) NUL-terminated string: what follows the header.
fn raw_string(r: &mut Reader<'_>) -> String {
    let rest = r.rest();
    let end = rest.iter().position(|&c| c == 0).unwrap_or(rest.len());
    String::from_utf8_lossy(&rest[..end]).into_owned()
}

fn ascii_name(name: &str, max: usize) -> Result<&[u8]> {
    if !name.is_ascii() || name.len() > max {
        return Err(Error::InvalidArgument(format!(
            "name {name:?} must be at most {max} ASCII characters"
        )));
    }
    Ok(name.as_bytes())
}

fn password_digits(password: &str) -> Result<[u8; 4]> {
    let bytes = password.as_bytes();
    if bytes.len() != 4 || !bytes.iter().all(u8::is_ascii_digit) {
        return Err(Error::InvalidArgument(
            "password must be 4 digits".to_string(),
        ));
    }
    Ok([bytes[0], bytes[1], bytes[2], bytes[3]])
}

fn check_complete_frame(frame: &Frame, reply: u16) -> Result<u8> {
    if frame.message_type != message_type::COMMAND_REPLY {
        return Err(unexpected("message type"));
    }
    let mut r = Reader::new(&frame.payload);
    sub_reply(&mut r, reply, 0x02)
}

/// Parse the unsolicited reply the display sends when Auto ID finishes
/// (`command_auto_id_complete_notify`). The SDK reads it with a 30 s
/// timeout, without sending anything. The SDK expects the reply command
/// `CA0A` here, not `CB0A`, and so does this.
pub fn parse_auto_id_complete(frame: &Frame) -> Result<u8> {
    check_complete_frame(frame, 0xCA0A)
}

/// Parse the unsolicited reply the display sends when Auto Tile Matrix
/// finishes (`command_auto_tile_matrix_complete`).
pub fn parse_auto_tile_matrix_complete(frame: &Frame) -> Result<u8> {
    check_complete_frame(frame, 0xCB03)
}

impl<T: Transport> Monitor<T> {
    /// LAN MAC (sub 0x02) and IP (sub 0x45) reads share one reply format.
    fn lan_read(&mut self, sub: u8) -> Result<(Vec<u8>, u8)> {
        let payload = Payload::new().word(0xC22A).byte(sub);
        self.command(&payload, |r| {
            check_min_len(r, 10)?;
            r.expect(&Payload::new().word(0xC32A))?;
            check_status(r.byte()?)?;
            r.expect(&Payload::new().byte(sub))?;
            let ipv = r.byte()?;
            let mut bytes = Vec::new();
            while r.remaining() >= 2 {
                bytes.push(r.byte()?);
            }
            Ok((bytes, ipv))
        })
    }

    /// `command_lan_mac_address_read`. The SDK formats each byte with
    /// `format(x, "x")`, which drops leading zeros (`0a` becomes `a`);
    /// this keeps two digits per byte.
    pub fn lan_mac_address_read(&mut self) -> Result<MacAddress> {
        let (bytes, ipv) = self.lan_read(0x02)?;
        let mac = bytes
            .iter()
            .map(|b| format!("{b:02x}"))
            .collect::<Vec<_>>()
            .join("-");
        Ok(MacAddress { mac, ipv })
    }

    /// `command_ip_address_read`.
    pub fn ip_address_read(&mut self) -> Result<IpAddress> {
        let (bytes, ipv) = self.lan_read(0x45)?;
        let ip = bytes
            .iter()
            .map(u8::to_string)
            .collect::<Vec<_>>()
            .join(".");
        Ok(IpAddress { ip, ipv })
    }

    fn power_save_read(&mut self, sub: u8) -> Result<u8> {
        let payload = Payload::new().word(0xCA0B).byte(sub);
        self.command(&payload, |r| sub_reply(r, 0xCB0B, sub))
    }

    fn power_save_write(&mut self, sub: u8, value: u8) -> Result<()> {
        let payload = Payload::new().word(0xCA0B).byte(sub).byte(value);
        self.command(&payload, |r| check_status(sub_reply(r, 0xCB0B, sub)?))
    }

    /// `command_power_save_mode_read`.
    pub fn power_save_mode_read(&mut self) -> Result<u8> {
        self.power_save_read(0x00)
    }

    /// `command_power_save_mode_write`: mode 0-2.
    pub fn power_save_mode_write(&mut self, mode: u8) -> Result<()> {
        if mode > 2 {
            return Err(Error::InvalidArgument(format!("power save mode {mode}")));
        }
        self.power_save_write(0x01, mode)
    }

    /// `command_auto_power_save_time_read`, in units of 5 seconds.
    pub fn auto_power_save_time_read(&mut self) -> Result<u8> {
        self.power_save_read(0x02)
    }

    /// `command_auto_power_save_time_write`: 0-120, units of 5 seconds.
    pub fn auto_power_save_time_write(&mut self, value: u8) -> Result<()> {
        if value > 120 {
            return Err(Error::InvalidArgument(format!(
                "auto power save time {value}"
            )));
        }
        self.power_save_write(0x03, value)
    }

    /// `command_auto_standby_time_read`, in units of 5 seconds.
    pub fn auto_standby_time_read(&mut self) -> Result<u8> {
        self.power_save_read(0x04)
    }

    /// `command_auto_standby_time_write`: 0-120, units of 5 seconds.
    pub fn auto_standby_time_write(&mut self, value: u8) -> Result<()> {
        if value > 120 {
            return Err(Error::InvalidArgument(format!("auto standby time {value}")));
        }
        self.power_save_write(0x05, value)
    }

    /// `command_direct_tv_channel_read`: `(major, minor)`. A display
    /// without the tuner option echoes the command; that is
    /// [`Error::NotSupported`].
    pub fn direct_tv_channel_read(&mut self) -> Result<(u32, u16)> {
        let payload = Payload::new().word(0xC22C);
        self.command(&payload, |r| match r.remaining() {
            16 => {
                r.expect(&Payload::new().word(0xC32C))?;
                let major = (u32::from(r.word()?) << 16) | u32::from(r.word()?);
                Ok((major, r.word()?))
            }
            4 => {
                r.expect(&Payload::new().word(0xC22C))?;
                Err(Error::NotSupported)
            }
            n => Err(unexpected(format!("reply length {n}"))),
        })
    }

    /// `command_direct_tv_channel_write`.
    pub fn direct_tv_channel_write(&mut self, major: u32, minor: u16) -> Result<(u32, u16)> {
        let [b0, b1, b2, b3] = major.to_be_bytes();
        let payload = Payload::new()
            .word(0xC22D)
            .word(u16::from_be_bytes([b0, b1]))
            .word(u16::from_be_bytes([b2, b3]))
            .word(minor);
        self.command(&payload, |r| match r.remaining() {
            16 => {
                r.expect(&Payload::new().word(0xC32D))?;
                let got_major = (u32::from(r.word()?) << 16) | u32::from(r.word()?);
                let got_minor = r.word()?;
                if (got_major, got_minor) != (major, minor) {
                    return Err(unexpected("channel echo does not match"));
                }
                Ok((got_major, got_minor))
            }
            4 => {
                r.expect(&Payload::new().word(0xC22D))?;
                Err(Error::NotSupported)
            }
            n => Err(unexpected(format!("reply length {n}"))),
        })
    }

    fn status_command(&mut self, command: u16, reply: u16, sub: u8) -> Result<()> {
        let payload = Payload::new().word(command).byte(sub);
        self.command(&payload, |r| check_status(sub_reply(r, reply, sub)?))
    }

    /// `command_auto_id_execute`. Completion arrives later as an
    /// unsolicited reply; see [`parse_auto_id_complete`].
    pub fn auto_id_execute(&mut self) -> Result<()> {
        self.status_command(0xCA0A, 0xCB0A, 0x01)
    }

    /// `command_auto_id_complete_notify`: wait for the display to report
    /// that Auto ID finished (the SDK waits 30 s). Returns its status.
    pub fn auto_id_complete_notify(&mut self, timeout: Duration) -> Result<u8> {
        parse_auto_id_complete(&self.receive(timeout)?)
    }

    /// `command_auto_tile_matrix_complete`: wait for the display to
    /// report that Auto Tile Matrix finished. Returns its status.
    pub fn auto_tile_matrix_complete(&mut self, timeout: Duration) -> Result<u8> {
        parse_auto_tile_matrix_complete(&self.receive(timeout)?)
    }

    /// `command_auto_id_reset`.
    pub fn auto_id_reset(&mut self) -> Result<()> {
        self.status_command(0xCA0A, 0xCB0A, 0x03)
    }

    /// `command_auto_tile_matrix_execute`. Completion arrives later; see
    /// [`parse_auto_tile_matrix_complete`].
    pub fn auto_tile_matrix_execute(&mut self, settings: &AutoTileMatrix) -> Result<()> {
        if !(1..=10).contains(&settings.h_monitors)
            || !(1..=10).contains(&settings.v_monitors)
            || settings.pattern_id != 1
            || settings.current_input_select == 0
            || settings.tile_matrix_mem > 1
        {
            return Err(Error::InvalidArgument(format!("{settings:?}")));
        }
        let payload = Payload::new()
            .word(0xCA03)
            .byte(0x01)
            .byte(settings.h_monitors)
            .byte(settings.v_monitors)
            .byte(settings.pattern_id)
            .byte(settings.current_input_select)
            .byte(settings.tile_matrix_mem);
        self.command(&payload, |r| check_status(sub_reply(r, 0xCB03, 0x01)?))
    }

    /// `command_auto_tile_matrix_read`: `(h_monitors, v_monitors)`.
    pub fn auto_tile_matrix_read(&mut self) -> Result<(u8, u8)> {
        let payload = Payload::new().word(0xCA03).byte(0x04);
        self.command(&payload, |r| {
            check_len(r, 12)?;
            r.expect(&Payload::new().word(0xCB03))?;
            r.expect(&Payload::new().byte(0x04))?;
            check_status(r.byte()?)?;
            Ok((r.byte()?, r.byte()?))
        })
    }

    /// `command_auto_tile_matrix_write`. The SDK ignores the status byte
    /// of this reply; so does this.
    pub fn auto_tile_matrix_write(&mut self, h_monitors: u8, v_monitors: u8) -> Result<()> {
        if !(1..=10).contains(&h_monitors) || !(1..=10).contains(&v_monitors) {
            return Err(Error::InvalidArgument(format!(
                "tile matrix {h_monitors}x{v_monitors}"
            )));
        }
        let payload = Payload::new()
            .word(0xCA03)
            .byte(0x05)
            .byte(h_monitors)
            .byte(v_monitors);
        self.command(&payload, |r| sub_reply(r, 0xCB03, 0x05).map(|_| ()))
    }

    /// `command_auto_tile_matrix_reset`.
    pub fn auto_tile_matrix_reset(&mut self) -> Result<()> {
        self.status_command(0xCA03, 0xCB03, 0x06)
    }

    /// `command_asset_data_read`: one 32-character chunk at `offset`
    /// (0-64). The data comes back as plain ASCII, not hex.
    pub fn asset_data_read(&mut self, offset: u8) -> Result<String> {
        if offset > 64 {
            return Err(Error::InvalidArgument(format!(
                "asset data offset {offset}"
            )));
        }
        let payload = Payload::new().word(0xC00B).byte(offset).byte(32);
        self.command(&payload, |r| {
            check_min_len(r, 4)?;
            r.expect(&Payload::new().word(0xC10B))?;
            Ok(raw_string(r))
        })
    }

    /// `command_asset_data_write`: up to 32 characters at `offset`,
    /// sent as plain ASCII padded with NULs. Returns the echoed string.
    pub fn asset_data_write(&mut self, offset: u8, data: &str) -> Result<String> {
        let bytes = ascii_name(data, 32)?;
        if offset > 64 || usize::from(offset) + bytes.len() > 64 {
            return Err(Error::InvalidArgument(format!(
                "asset data of {} at offset {offset}",
                bytes.len()
            )));
        }
        let mut padded = [0u8; 32];
        padded[..bytes.len()].copy_from_slice(bytes);
        let payload = Payload::new().word(0xC00E).byte(offset).raw(&padded);
        self.command(&payload, |r| {
            check_min_len(r, 8)?;
            check_status(r.byte()?)?;
            r.expect(&Payload::new().word(0xC00E))?;
            r.expect(&Payload::new().byte(offset))?;
            Ok(raw_string(r))
        })
    }

    /// `helper_asset_data_read`: the whole 64-character asset string.
    pub fn asset_data_read_all(&mut self) -> Result<String> {
        let mut out = self.asset_data_read(0)?;
        out.push_str(&self.asset_data_read(32)?);
        Ok(out)
    }

    /// `helper_asset_data_write`: write up to 64 characters in two
    /// chunks.
    pub fn asset_data_write_all(&mut self, data: &str) -> Result<()> {
        let bytes = ascii_name(data, 64)?;
        let (first, second) = bytes.split_at(bytes.len().min(32));
        let text = |b: &[u8]| String::from_utf8_lossy(b).into_owned();
        self.asset_data_write(0, &text(first))?;
        self.asset_data_write(32, &text(second))?;
        Ok(())
    }

    /// `command_send_ir_remote_control_code`: press one remote key.
    pub fn send_ir_remote_control_code(&mut self, code: u16) -> Result<()> {
        let payload = Payload::new().word(0xC210).word(code).byte(0x03);
        self.command(&payload, |r| match r.remaining() {
            8 => {
                r.expect(&Payload::new().word(0xC310))?;
                r.expect(&Payload::new().word(code))
            }
            // Older models reply with a status byte first.
            12 => {
                r.raw(2)?;
                r.expect(&Payload::new().word(0xC210))?;
                r.expect(&Payload::new().word(code))
            }
            n => Err(unexpected(format!("reply length {n}"))),
        })
    }

    /// `helper_send_ir_remote_control_codes`: press keys by name (see
    /// [`opcodes::IR_COMMAND_CODES`]). Unknown names fail before anything
    /// is sent.
    pub fn send_ir_remote_control_codes(&mut self, names: &[&str]) -> Result<()> {
        let codes = names
            .iter()
            .map(|name| {
                opcodes::ir_code(name)
                    .ok_or_else(|| Error::InvalidArgument(format!("IR key {name:?}")))
            })
            .collect::<Result<Vec<_>>>()?;
        for code in codes {
            self.send_ir_remote_control_code(u16::from(code))?;
        }
        Ok(())
    }

    /// `command_input_name_read`: OSD name of the current input.
    pub fn input_name_read(&mut self) -> Result<String> {
        let payload = Payload::new().word(0xCA04).byte(0x00);
        self.command(&payload, |r| {
            check_min_len(r, 8)?;
            r.expect(&Payload::new().word(0xCB04))?;
            r.expect(&Payload::new().byte(0x00))?;
            hex_string(r)
        })
    }

    fn input_name_status(r: &mut Reader<'_>, sub: u8) -> Result<()> {
        check_status(sub_reply(r, 0xCB04, sub)?)
    }

    /// `command_input_name_write`: up to 8 ASCII characters.
    pub fn input_name_write(&mut self, name: &str) -> Result<()> {
        let mut payload = Payload::new().word(0xCA04).byte(0x01);
        for &c in ascii_name(name, 8)? {
            payload = payload.byte(c);
        }
        self.command(&payload, |r| Self::input_name_status(r, 0x01))
    }

    /// `command_input_name_reset`.
    pub fn input_name_reset(&mut self) -> Result<()> {
        let payload = Payload::new().word(0xCA04).byte(0x02);
        self.command(&payload, |r| Self::input_name_status(r, 0x02))
    }

    /// `command_input_name_of_designated_terminal_read`.
    pub fn input_name_of_designated_terminal_read(&mut self, video_input: u8) -> Result<String> {
        let payload = Payload::new().word(0xCA04).byte(0x03).byte(video_input);
        self.command(&payload, |r| {
            check_min_len(r, 10)?;
            r.expect(&Payload::new().word(0xCB04))?;
            r.expect(&Payload::new().byte(0x03))?;
            check_status(r.byte()?)?;
            r.expect(&Payload::new().byte(video_input))?;
            hex_string(r)
        })
    }

    /// `command_input_name_of_designated_terminal_write`.
    pub fn input_name_of_designated_terminal_write(
        &mut self,
        video_input: u8,
        name: &str,
    ) -> Result<()> {
        let mut payload = Payload::new().word(0xCA04).byte(0x04).byte(video_input);
        for &c in ascii_name(name, 8)? {
            payload = payload.byte(c);
        }
        self.command(&payload, |r| Self::input_name_status(r, 0x04))
    }

    /// `command_input_name_of_designated_terminal_reset`.
    pub fn input_name_of_designated_terminal_reset(&mut self, video_input: u8) -> Result<()> {
        let payload = Payload::new().word(0xCA04).byte(0x05).byte(video_input);
        self.command(&payload, |r| Self::input_name_status(r, 0x05))
    }

    /// `command_security_enable_read`: the secure mode.
    pub fn security_enable_read(&mut self) -> Result<u8> {
        let payload = Payload::new().word(0xCA0C).byte(0x02);
        self.command(&payload, |r| sub_reply(r, 0xCB0C, 0x02))
    }

    /// `command_security_enable_write`: `secure_mode` 0-3, a 4-digit
    /// password. Each digit is sent as `"333"` followed by the digit
    /// character, exactly as the SDK does.
    pub fn security_enable_write(&mut self, secure_mode: u8, password: &str) -> Result<u8> {
        if secure_mode > 3 {
            return Err(Error::InvalidArgument(format!("secure mode {secure_mode}")));
        }
        let digits = password_digits(password)?;
        let mut payload = Payload::new()
            .word(0xCA0C)
            .byte(0x01)
            .byte(secure_mode)
            .byte(0x00);
        for d in digits {
            payload = payload.raw(&[b'3', b'3', b'3', d]);
        }
        self.command(&payload, |r| check_status(sub_reply(r, 0xCB0C, 0x01)?))?;
        Ok(secure_mode)
    }

    /// `command_security_lock_control`.
    pub fn security_lock_control(
        &mut self,
        secure_mode: u8,
        password: &str,
    ) -> Result<SecurityLockStatus> {
        if secure_mode > 3 {
            return Err(Error::InvalidArgument(format!("secure mode {secure_mode}")));
        }
        let mut payload = Payload::new().word(0xC21D).byte(secure_mode);
        for d in password_digits(password)? {
            payload = payload.byte(d - b'0');
        }
        self.command(&payload, |r| {
            check_len(r, 8)?;
            r.expect(&Payload::new().word(0xC31D))?;
            Ok(SecurityLockStatus {
                status: r.byte()?,
                mode: r.byte()?,
            })
        })
    }

    /// `command_capabilities_request`: one chunk of the capability string
    /// at `offset` (multiples of 32). The text is plain ASCII.
    pub fn capabilities_request(&mut self, offset: u16) -> Result<String> {
        let [hi, lo] = offset.to_be_bytes();
        let payload = Payload::new().byte(0xF3).byte(hi).byte(lo);
        self.command(&payload, |r| {
            check_min_len(r, 6)?;
            r.expect(&Payload::new().byte(0xE3))?;
            let got = u16::from_be_bytes([r.byte()?, r.byte()?]);
            if got != offset {
                return Err(unexpected(format!("offset {got}, expected {offset}")));
            }
            Ok(raw_string(r))
        })
    }

    /// `helper_capabilities_request`: the whole capability string.
    pub fn capabilities(&mut self) -> Result<String> {
        let mut out = String::new();
        let mut offset: u16 = 0;
        loop {
            let chunk = self.capabilities_request(offset)?;
            out.push_str(&chunk);
            if chunk.len() != 32 {
                return Ok(out);
            }
            offset = offset
                .checked_add(32)
                .ok_or_else(|| unexpected("capability string too long"))?;
        }
    }

    /// `helper_firmware_versions_list`: firmware types 0-3. Displays
    /// without the firmware command report `mpu_ver(...)` from the
    /// capability string instead.
    pub fn firmware_versions_list(&mut self) -> Result<Vec<String>> {
        let mut out = Vec::new();
        for fw_type in 0..4 {
            match self.firmware_version_read(fw_type) {
                Ok(v) => out.push(v.trim_end().to_string()),
                Err(Error::NotSupported | Error::NullMessage) => {
                    let caps = self.capabilities()?;
                    let version = mpu_version(&caps).ok_or(Error::NotSupported)?;
                    out.push(version.to_string());
                    return Ok(out);
                }
                Err(e) => return Err(e),
            }
        }
        Ok(out)
    }

    fn long_minutes(&mut self, upper: u16, lower: u16) -> Result<Option<f64>> {
        let hi = self.get_parameter(upper)?;
        if !hi.supported() {
            return Ok(None);
        }
        let lo = self.get_parameter(lower)?;
        if !lo.supported() {
            return Ok(None);
        }
        let minutes = (u32::from(hi.current_value) << 16) | u32::from(lo.current_value);
        Ok(Some(f64::from(minutes) / 60.0))
    }

    /// `helper_get_long_power_on_hours`: from the 32-bit minute counters;
    /// `None` when the display lacks them.
    pub fn get_long_power_on_hours(&mut self) -> Result<Option<f64>> {
        self.long_minutes(
            opcodes::OPERATING_TIME_ON__UPPER___MINUTES___READ_ONLY,
            opcodes::OPERATING_TIME_ON__LOWER___MINUTES___READ_ONLY,
        )
    }

    /// `helper_get_long_total_operating_hours`.
    pub fn get_long_total_operating_hours(&mut self) -> Result<Option<f64>> {
        self.long_minutes(
            opcodes::TOTAL_OPERATING_TIME__UPPER___MINUTES___READ_ONLY,
            opcodes::TOTAL_OPERATING_TIME__LOWER___MINUTES___READ_ONLY,
        )
    }

    /// `helper_get_power_on_hours`: the minute counters, else the
    /// half-hour counter.
    pub fn get_power_on_hours(&mut self) -> Result<f64> {
        if let Some(hours) = self.get_long_power_on_hours()? {
            return Ok(hours);
        }
        let v = self.get_parameter(opcodes::OPERATING_TIME_ON_30_MIN_READ_ONLY)?;
        if !v.supported() {
            return Err(Error::NotSupported);
        }
        Ok(f64::from(v.current_value) / 2.0)
    }

    /// `helper_get_total_operating_hours`.
    pub fn get_total_operating_hours(&mut self) -> Result<f64> {
        if let Some(hours) = self.get_long_total_operating_hours()? {
            return Ok(hours);
        }
        let v = self.get_parameter(opcodes::TOTAL_OPERATING_TIME_30_MIN_READ_ONLY)?;
        if !v.supported() {
            return Err(Error::NotSupported);
        }
        Ok(f64::from(v.current_value) / 2.0)
    }

    /// `helper_get_temperature_sensor_values`: every sensor, in °C.
    /// `None` when the display has no sensor selector. This selects each
    /// sensor in turn, so it changes the display's selected sensor.
    pub fn get_temperature_sensor_values(&mut self) -> Result<Option<Vec<TemperatureReading>>> {
        let select = self.get_parameter(opcodes::SELECT_TEMPERATURE_SENSOR)?;
        if !select.supported() {
            return Ok(None);
        }
        // controls.txt defines three individual temperature sensor selectors.
        if !(1..=3).contains(&select.max_value) {
            return Err(unexpected(format!(
                "invalid temperature selector maximum {}",
                select.max_value
            )));
        }
        let mut out = Vec::new();
        for sensor in 1..=select.max_value {
            if !self
                .set_parameter(opcodes::SELECT_TEMPERATURE_SENSOR, sensor)?
                .supported()
            {
                return Err(Error::NotSupported);
            }
            let v = self.get_parameter(opcodes::READ_TEMPERATURE_SENSOR_READ_ONLY)?;
            if !v.supported() {
                return Err(Error::NotSupported);
            }
            // Units of 0.5 °C. The SDK reads the value unsigned; it is
            // treated as two's complement here so a reading below 0 °C
            // is not reported as ~32700 °C.
            let raw = i16::from_be_bytes(v.current_value.to_be_bytes());
            out.push(TemperatureReading {
                sensor,
                celsius: f64::from(raw) / 2.0,
            });
        }
        Ok(Some(out))
    }

    /// `helper_get_fan_statuses`: every fan. `None` when the display has
    /// no fan selector. Selects each fan in turn.
    pub fn get_fan_statuses(&mut self) -> Result<Option<Vec<FanStatus>>> {
        let select = self.get_parameter(opcodes::FAN__FAN_SELECT)?;
        if !select.supported() {
            return Ok(None);
        }
        // controls.txt defines 1–3 as individual fans and 4–5 as combinations.
        if !(1..=5).contains(&select.max_value) {
            return Err(unexpected(format!(
                "invalid fan selector maximum {}",
                select.max_value
            )));
        }
        let mut out = Vec::new();
        for fan in 1..=select.max_value.min(3) {
            if !self
                .set_parameter(opcodes::FAN__FAN_SELECT, fan)?
                .supported()
            {
                return Err(Error::NotSupported);
            }
            let status = self.get_parameter(opcodes::FAN__FAN_STATUS_READ_ONLY)?;
            if !status.supported() {
                return Err(Error::NotSupported);
            }
            let value = status.current_value;
            let text = u8::try_from(value)
                .ok()
                .and_then(|v| opcodes::lookup(opcodes::FAN_STATUS, v))
                .unwrap_or("Unknown");
            out.push(FanStatus { fan, value, text });
        }
        Ok(Some(out))
    }

    /// `helper_timing_report_text`. Frequencies are printed with two
    /// decimals (the SDK prints Python's float repr, e.g. `60.0`).
    pub fn timing_report_text(&mut self) -> Result<String> {
        let t = self.get_timing_report()?;
        let mut text = format!(
            "H Frequency: {:.2} kHz, V Frequency: {:.2} Hz, ",
            f64::from(t.h_freq) / 100.0,
            f64::from(t.v_freq) / 100.0
        );
        if t.out_of_range() {
            text.push_str("Out of range, ");
        }
        if t.unstable() {
            text.push_str("Unstable, ");
        }
        text.push_str(if t.status & 0x02 != 0 {
            "+H Sync, "
        } else {
            "-H Sync, "
        });
        text.push_str(if t.status & 0x01 != 0 {
            "+V Sync"
        } else {
            "-V Sync"
        });
        Ok(text)
    }
}

/// The `mpu_ver(...)` value of a capability string.
#[must_use]
pub fn mpu_version(capabilities: &str) -> Option<&str> {
    let start = capabilities.find("mpu_ver(")? + "mpu_ver(".len();
    let len = capabilities[start..].find(')')?;
    Some(&capabilities[start..start + len])
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testing::{Fake, monitor};

    #[test]
    fn mac_keeps_leading_zeros() {
        let mut m = monitor(Fake::new().command(b"C22A02", b"C32A00020400A0C80A0B0C"));
        let mac = m.lan_mac_address_read().unwrap();
        assert_eq!(mac.mac, "00-a0-c8-0a-0b-0c");
        assert_eq!(mac.ipv, 4);
    }

    #[test]
    fn ip_address() {
        let mut m = monitor(Fake::new().command(b"C22A45", b"C32A004504C0A8010A"));
        assert_eq!(m.ip_address_read().unwrap().ip, "192.168.1.10");
    }

    #[test]
    fn lan_status_error() {
        let mut m = monitor(Fake::new().command(b"C22A45", b"C32A014504C0A8010A"));
        assert!(matches!(m.ip_address_read(), Err(Error::CommandStatus(1))));
    }

    #[test]
    fn power_save_timers() {
        let mut m = monitor(
            Fake::new()
                .command(b"CA0B00", b"CB0B0001")
                .command(b"CA0B0102", b"CB0B0100")
                .command(b"CA0B04", b"CB0B040C")
                .command(b"CA0B0578", b"CB0B0501")
                .command(b"CA0B0578", b"CB0B0501"),
        );
        assert_eq!(m.power_save_mode_read().unwrap(), 1);
        m.power_save_mode_write(2).unwrap();
        assert_eq!(m.auto_standby_time_read().unwrap(), 12);
        assert!(matches!(
            m.auto_standby_time_write(120),
            Err(Error::CommandStatus(1))
        ));
        assert!(m.auto_power_save_time_write(121).is_err());
        assert!(m.power_save_mode_write(3).is_err());
    }

    #[test]
    fn tv_channel() {
        // A 17-character reply is malformed; the retry gets a good one.
        let mut m = monitor(
            Fake::new()
                .command(b"C22C", b"C32C0001000200030")
                .command(b"C22C", b"C32C000100020003"),
        );
        assert_eq!(m.direct_tv_channel_read().unwrap(), (0x0001_0002, 3));
        let mut m = monitor(
            Fake::new()
                .command(b"C22D000100020003", b"C32D000100020003")
                .command(b"C22D000100020003", b"C22D"),
        );
        assert_eq!(
            m.direct_tv_channel_write(0x0001_0002, 3).unwrap(),
            (0x0001_0002, 3)
        );
        assert!(matches!(
            m.direct_tv_channel_write(0x0001_0002, 3),
            Err(Error::NotSupported)
        ));
    }

    #[test]
    fn auto_tile_matrix() {
        let mut m = monitor(
            Fake::new()
                .command(b"CA03010202010100", b"CB030100")
                .command(b"CA0304", b"CB0304000302")
                .command(b"CA03050302", b"CB030500")
                .command(b"CA0306", b"CB030600"),
        );
        m.auto_tile_matrix_execute(&AutoTileMatrix {
            h_monitors: 2,
            v_monitors: 2,
            pattern_id: 1,
            current_input_select: 1,
            tile_matrix_mem: 0,
        })
        .unwrap();
        assert_eq!(m.auto_tile_matrix_read().unwrap(), (3, 2));
        m.auto_tile_matrix_write(3, 2).unwrap();
        m.auto_tile_matrix_reset().unwrap();
        assert!(m.auto_tile_matrix_write(11, 1).is_err());
    }

    #[test]
    fn auto_id() {
        let mut m = monitor(
            Fake::new()
                .command(b"CA0A01", b"CB0A0100")
                .command(b"CA0A03", b"CB0A0302"),
        );
        m.auto_id_execute().unwrap();
        assert!(matches!(m.auto_id_reset(), Err(Error::CommandStatus(2))));
        let frame = Frame {
            destination: b'0',
            source: b'A',
            message_type: b'B',
            payload: b"CA0A0205".to_vec(),
        };
        assert_eq!(parse_auto_id_complete(&frame).unwrap(), 5);
        let mut m = monitor(Fake::new().unsolicited(b'B', b"CA0A0200"));
        assert_eq!(
            m.auto_id_complete_notify(Duration::from_secs(30)).unwrap(),
            0
        );
        assert!(matches!(
            m.auto_tile_matrix_complete(Duration::from_millis(1)),
            Err(Error::Timeout)
        ));
        let frame = Frame {
            payload: b"CB030201".to_vec(),
            ..frame
        };
        assert_eq!(parse_auto_tile_matrix_complete(&frame).unwrap(), 1);
    }

    #[test]
    fn asset_data() {
        let mut write_req = b"C00E00".to_vec();
        write_req.extend_from_slice(b"hello");
        write_req.extend_from_slice(&[0u8; 27]);
        let mut m = monitor(
            Fake::new()
                .command(b"C00B0020", b"C10Bhello\0\0")
                .command(b"C00B2020", b"C10B")
                .command(&write_req, b"00C00E00hello"),
        );
        assert_eq!(m.asset_data_read_all().unwrap(), "hello");
        assert_eq!(m.asset_data_write(0, "hello").unwrap(), "hello");
        assert!(m.asset_data_write(40, &"x".repeat(30)).is_err());
        assert!(m.asset_data_read(65).is_err());
    }

    #[test]
    fn ir_codes() {
        let mut m = monitor(
            Fake::new()
                .command(b"C210000303", b"C3100003")
                .command(b"C210006403", b"00C210006400"),
        );
        m.send_ir_remote_control_codes(&["power", "HDMI1"]).unwrap();
        assert!(m.send_ir_remote_control_codes(&["nope"]).is_err());
    }

    #[test]
    fn input_names() {
        let mut m = monitor(
            Fake::new()
                .command(b"CA0400", b"CB04004844")
                .command(b"CA04014142", b"CB040100")
                .command(b"CA0402", b"CB040201")
                .command(b"CA040311", b"CB0403001148444D4900")
                .command(b"CA04041141", b"CB040400")
                .command(b"CA040511", b"CB040500"),
        );
        assert_eq!(m.input_name_read().unwrap(), "HD");
        m.input_name_write("AB").unwrap();
        assert!(matches!(m.input_name_reset(), Err(Error::CommandStatus(1))));
        assert_eq!(
            m.input_name_of_designated_terminal_read(0x11).unwrap(),
            "HDMI"
        );
        m.input_name_of_designated_terminal_write(0x11, "A")
            .unwrap();
        m.input_name_of_designated_terminal_reset(0x11).unwrap();
        assert!(m.input_name_write("123456789").is_err());
    }

    #[test]
    fn security() {
        let mut m = monitor(
            Fake::new()
                .command(b"CA0C02", b"CB0C0201")
                .command(b"CA0C0101003331333233333334", b"CB0C0100")
                .command(b"C21D0101020304", b"C31D0001"),
        );
        assert_eq!(m.security_enable_read().unwrap(), 1);
        assert_eq!(m.security_enable_write(1, "1234").unwrap(), 1);
        let s = m.security_lock_control(1, "1234").unwrap();
        assert_eq!((s.status, s.mode), (0, 1));
        assert!(m.security_enable_write(1, "12a4").is_err());
        assert!(m.security_lock_control(4, "1234").is_err());
    }

    #[test]
    fn capabilities_and_firmware_fallback() {
        let chunk = "x".repeat(32);
        let mut first = b"E30000".to_vec();
        first.extend_from_slice(chunk.as_bytes());
        let mut m = monitor(
            Fake::new()
                .command(b"CA0200", b"BE")
                .command(b"CA0200", b"BE")
                .command(b"F30000", &first)
                .command(b"F30020", b"E30020mpu_ver(R1.2)"),
        );
        assert_eq!(m.firmware_versions_list().unwrap(), ["R1.2"]);
        assert_eq!(mpu_version("a mpu_ver(R3) b"), Some("R3"));
        assert_eq!(mpu_version("none"), None);
    }

    #[test]
    fn operating_hours_long_and_fallback() {
        let mut m = monitor(
            Fake::new()
                .get(b"11FE", b"0011FE00FFFF0001")
                .get(b"11FF", b"0011FF00FFFF0000")
                .get(b"11FA", b"0111FA0000000000")
                .get(b"00FA", b"0000FA00FFFF0064"),
        );
        assert!((m.get_power_on_hours().unwrap() - 65536.0 / 60.0).abs() < 1e-9);
        assert!((m.get_total_operating_hours().unwrap() - 50.0).abs() < 1e-9);
    }

    #[test]
    fn temperatures_are_signed_half_degrees() {
        let mut m = monitor(
            Fake::new()
                .get(b"0278", b"0002780000020001")
                .set(b"02780001", b"0002780000020001")
                .get(b"0279", b"0002790000000050")
                .set(b"02780002", b"0002780000020002")
                .get(b"0279", b"000279000000FFFC"),
        );
        let t = m.get_temperature_sensor_values().unwrap().unwrap();
        assert_eq!(t.len(), 2);
        assert!((t[0].celsius - 40.0).abs() < 1e-9);
        assert!((t[1].celsius + 2.0).abs() < 1e-9);
    }

    #[test]
    fn temperatures_unsupported() {
        let mut m = monitor(Fake::new().get(b"0278", b"0102780000000000"));
        assert!(m.get_temperature_sensor_values().unwrap().is_none());
    }

    #[test]
    fn fans() {
        let mut m = monitor(
            Fake::new()
                .get(b"027A", b"00027A0000020001")
                .set(b"027A0001", b"00027A0000020001")
                .get(b"027B", b"00027B0000020001")
                .set(b"027A0002", b"00027A0000020002")
                .get(b"027B", b"00027B0000020002"),
        );
        let f = m.get_fan_statuses().unwrap().unwrap();
        assert_eq!((f[0].text, f[1].text), ("On", "Error"));
        assert!(f[1].is_error());
    }

    #[test]
    fn invalid_selector_limits_never_write_to_the_display() {
        let mut m = monitor(Fake::new().get(b"0278", b"00027800FFFF0001"));
        assert!(matches!(
            m.get_temperature_sensor_values(),
            Err(Error::UnexpectedReply(_))
        ));
        assert_eq!(m.into_transport().sent.len(), 1);

        let mut m = monitor(Fake::new().get(b"027A", b"00027A0000060001"));
        assert!(matches!(
            m.get_fan_statuses(),
            Err(Error::UnexpectedReply(_))
        ));
        assert_eq!(m.into_transport().sent.len(), 1);
    }

    #[test]
    fn fan_combinations_are_not_counted_as_individual_fans() {
        let mut m = monitor(
            Fake::new()
                .get(b"027A", b"00027A0000050001")
                .set(b"027A0001", b"00027A0000050001")
                .get(b"027B", b"00027B0000020001")
                .set(b"027A0002", b"00027A0000050002")
                .get(b"027B", b"00027B0000020001")
                .set(b"027A0003", b"00027A0000050003")
                .get(b"027B", b"00027B0000020001"),
        );
        assert_eq!(m.get_fan_statuses().unwrap().unwrap().len(), 3);
        assert_eq!(m.into_transport().sent.len(), 7);
    }

    #[test]
    fn unsupported_health_opcodes_are_not_readings() {
        let mut m = monitor(
            Fake::new()
                .get(b"11FE", b"0111FE0000000000")
                .get(b"00FF", b"0100FF0000000000")
                .get(b"11FA", b"0111FA0000000000")
                .get(b"00FA", b"0100FA0000000000")
                .get(b"0278", b"0002780000010001")
                .set(b"02780001", b"0002780000010001")
                .get(b"0279", b"0102790000000000")
                .get(b"027A", b"00027A0000010001")
                .set(b"027A0001", b"00027A0000010001")
                .get(b"027B", b"01027B0000000000"),
        );
        assert!(matches!(m.get_power_on_hours(), Err(Error::NotSupported)));
        assert!(matches!(
            m.get_total_operating_hours(),
            Err(Error::NotSupported)
        ));
        assert!(matches!(
            m.get_temperature_sensor_values(),
            Err(Error::NotSupported)
        ));
        assert!(matches!(m.get_fan_statuses(), Err(Error::NotSupported)));
    }

    #[test]
    fn timing_text() {
        let mut m = monitor(Fake::new().command(b"07", b"4E831A4C1770"));
        assert_eq!(
            m.timing_report_text().unwrap(),
            "H Frequency: 67.32 kHz, V Frequency: 60.00 Hz, Out of range, +H Sync, +V Sync"
        );
    }
}
