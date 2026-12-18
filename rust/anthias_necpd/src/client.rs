//! [`Monitor`]: one display, and the commands every other module builds
//! on (`command_get_parameter`, `command_set_parameter`, power, identity).

use std::time::{Duration, Instant};

use crate::protocol::{
    self, DEFAULT_DESTINATION, Error, Payload, Reader, Result, message_type, unexpected,
};
use crate::transport::{DEFAULT_REPLY_TIMEOUT, Target, Transport};

/// Reply to a get or set parameter (`PDOpCodeGetSetTuple`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct OpcodeValue {
    /// 0 when the opcode is supported, 1 when it is not.
    pub result: u8,
    pub opcode: u16,
    /// 0 = set parameter, 1 = momentary.
    pub kind: u8,
    pub max_value: u16,
    pub current_value: u16,
}

impl OpcodeValue {
    #[must_use]
    pub fn supported(&self) -> bool {
        self.result == 0
    }
}

/// Display power states (`PD_POWER_STATES`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PowerState {
    Error,
    On,
    Standby,
    Suspend,
    Off,
    /// A value the reference does not define.
    Other(u16),
}

impl PowerState {
    #[must_use]
    pub fn from_value(value: u16) -> Self {
        match value {
            0 => PowerState::Error,
            1 => PowerState::On,
            2 => PowerState::Standby,
            3 => PowerState::Suspend,
            4 => PowerState::Off,
            other => PowerState::Other(other),
        }
    }

    #[must_use]
    pub fn value(self) -> u16 {
        match self {
            PowerState::Error => 0,
            PowerState::On => 1,
            PowerState::Standby => 2,
            PowerState::Suspend => 3,
            PowerState::Off => 4,
            PowerState::Other(v) => v,
        }
    }

    #[must_use]
    pub fn name(self) -> &'static str {
        match self {
            PowerState::Error => "error",
            PowerState::On => "on",
            PowerState::Standby => "standby",
            PowerState::Suspend => "suspend",
            PowerState::Off => "off",
            PowerState::Other(_) => "unknown",
        }
    }
}

/// Timing report for the current input (`command_get_timing_report`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct TimingReport {
    pub status: u8,
    /// Horizontal frequency in units of 0.01 kHz.
    pub h_freq: u16,
    /// Vertical frequency in units of 0.01 Hz.
    pub v_freq: u16,
}

impl TimingReport {
    /// Bit 7: sync frequency out of range.
    #[must_use]
    pub fn out_of_range(&self) -> bool {
        self.status & 0x80 != 0
    }
    /// Bit 6: unstable count.
    #[must_use]
    pub fn unstable(&self) -> bool {
        self.status & 0x40 != 0
    }
}

/// One display, reached over `T`.
pub struct Monitor<T: Transport> {
    transport: T,
    destination: u8,
    retry_delay: Duration,
    deadline: Option<Instant>,
}

impl Monitor<Box<dyn Transport>> {
    /// Open `target` (see [`Target::parse`]) with the SDK's reply timeout.
    pub fn open(target: &str) -> Result<Self> {
        Self::open_with_timeout(target, DEFAULT_REPLY_TIMEOUT)
    }

    pub fn open_with_timeout(target: &str, timeout: Duration) -> Result<Self> {
        Ok(Monitor::new(Target::parse(target).open(timeout)?))
    }

    /// Validate the monitor ID before opening its serial or LAN transport.
    pub fn open_for_monitor(target: &str, timeout: Duration, monitor_id: &str) -> Result<Self> {
        let destination = protocol::parse_monitor_id(monitor_id)?;
        let mut monitor = Self::open_with_timeout(target, timeout)?;
        monitor.destination = destination;
        Ok(monitor)
    }
}

impl<T: Transport> Monitor<T> {
    /// Talk to monitor ID 1 over `transport`.
    pub fn new(transport: T) -> Self {
        Self {
            transport,
            destination: DEFAULT_DESTINATION,
            retry_delay: Duration::from_secs(1),
            deadline: None,
        }
    }

    /// Raw destination address (`set_destination_address`).
    pub fn set_destination_address(&mut self, address: u8) -> Result<()> {
        if !protocol::valid_destination(address) {
            return Err(Error::InvalidArgument(format!(
                "destination address {address:#04x}"
            )));
        }
        self.destination = address;
        Ok(())
    }

    /// Monitor ID 1-100, `"all"` or a group `A`-`J`
    /// (`helper_set_destination_monitor_id`).
    pub fn set_destination_monitor_id(&mut self, monitor_id: &str) -> Result<()> {
        self.destination = protocol::parse_monitor_id(monitor_id)?;
        Ok(())
    }

    #[must_use]
    pub fn destination_address(&self) -> u8 {
        self.destination
    }

    /// How long to wait before the one retry after a protocol error.
    pub fn set_retry_delay(&mut self, delay: Duration) {
        self.retry_delay = delay;
    }

    /// Give the transport back (`close` is dropping it).
    pub fn into_transport(self) -> T {
        self.transport
    }

    pub(crate) fn within<R>(
        &mut self,
        timeout: Duration,
        op: impl FnOnce(&mut Self) -> Result<R>,
    ) -> Result<R> {
        let deadline = Instant::now() + timeout;
        let previous = self.deadline.replace(
            self.deadline
                .map_or(deadline, |current| current.min(deadline)),
        );
        let result = op(self);
        self.deadline = previous;
        result
    }

    fn time_left(&self) -> Result<Duration> {
        self.deadline.map_or(Ok(Duration::MAX), |deadline| {
            deadline
                .checked_duration_since(Instant::now())
                .filter(|remaining| !remaining.is_zero())
                .ok_or(Error::Timeout)
        })
    }

    fn transport_io<R>(&mut self, op: impl FnOnce(&mut T) -> Result<R>) -> Result<R> {
        let previous = self.transport.timeout();
        let timeout = previous.min(self.time_left()?);
        if timeout == previous {
            return op(&mut self.transport);
        }
        self.transport.set_timeout(timeout);
        let result = op(&mut self.transport);
        self.transport.set_timeout(previous);
        result
    }

    /// Wait up to `timeout` for a frame the display sends on its own
    /// (e.g. when Auto ID finishes), without sending anything.
    pub fn receive(&mut self, timeout: Duration) -> Result<protocol::Frame> {
        let previous = self.transport.timeout();
        self.transport.set_timeout(timeout);
        let frame = self.within(timeout, protocol::read_frame);
        self.transport.set_timeout(previous);
        frame
    }

    /// Send one frame and read the reply, without retrying.
    pub fn transact(&mut self, message_type: u8, payload: &[u8]) -> Result<protocol::Frame> {
        let frame = protocol::encode(self.destination, message_type, payload)?;
        self.transport_io(|transport| transport.send(&frame))?;
        let reply = protocol::read_raw_frame(self)?;
        // Group and broadcast commands are answered by individual monitor IDs.
        if reply.destination != protocol::CONTROLLER
            || !protocol::is_monitor_address(reply.source)
            || (protocol::is_monitor_address(self.destination) && reply.source != self.destination)
        {
            return Err(unexpected(format!(
                "reply addresses source {:#04x}, destination {:#04x} for request to {:#04x}",
                reply.source, reply.destination, self.destination
            )));
        }
        protocol::checked_payload(reply)
    }

    /// Run `op`, retrying once after a protocol error the way the SDK's
    /// `@retry` does: wait, reopen the port, try again. A NULL message
    /// on the retry means the display does not support the command.
    pub fn with_retry<R>(&mut self, mut op: impl FnMut(&mut Self) -> Result<R>) -> Result<R> {
        match op(self) {
            Err(Error::UnexpectedReply(_) | Error::NullMessage | Error::Timeout) => {
                if self.retry_delay >= self.time_left()? {
                    return Err(Error::Timeout);
                }
                if !self.retry_delay.is_zero() {
                    std::thread::sleep(self.retry_delay);
                }
                self.transport_io(Transport::reopen)?;
                match op(self) {
                    Err(Error::NullMessage) => Err(Error::NotSupported),
                    other => other,
                }
            }
            other => other,
        }
    }

    /// Send a payload with `message_type` and return the reply payload
    /// after checking its message type. Retries like the SDK.
    pub fn request(
        &mut self,
        message_type: u8,
        payload: &Payload,
        reply_type: u8,
    ) -> Result<Vec<u8>> {
        self.with_retry(|m| m.request_once(message_type, payload, reply_type))
    }

    fn request_once(
        &mut self,
        message_type: u8,
        payload: &Payload,
        reply_type: u8,
    ) -> Result<Vec<u8>> {
        let frame = self.transact(message_type, payload.as_bytes())?;
        if frame.message_type != reply_type {
            return Err(unexpected(format!(
                "message type {:?}, expected {:?}",
                char::from(frame.message_type),
                char::from(reply_type)
            )));
        }
        Ok(frame.payload)
    }

    /// A type-'A' command whose reply is parsed by `parse`. The whole
    /// exchange, parsing included, is retried like the SDK does.
    pub fn command<R>(
        &mut self,
        payload: &Payload,
        mut parse: impl FnMut(&mut Reader<'_>) -> Result<R>,
    ) -> Result<R> {
        self.with_retry(|m| {
            let reply =
                m.request_once(message_type::COMMAND, payload, message_type::COMMAND_REPLY)?;
            parse(&mut Reader::new(&reply))
        })
    }

    fn parse_opcode_value(reply: &[u8], expected_opcode: u16) -> Result<OpcodeValue> {
        if reply.len() != 16 {
            return Err(unexpected(format!(
                "reply length {} (expected 16)",
                reply.len()
            )));
        }
        let mut r = Reader::new(reply);
        let result = r.byte()?;
        let opcode = r.word()?;
        if opcode != expected_opcode {
            return Err(unexpected(format!(
                "opcode {opcode:#06x}, expected {expected_opcode:#06x}"
            )));
        }
        Ok(OpcodeValue {
            result,
            opcode,
            kind: r.byte()?,
            max_value: r.word()?,
            current_value: r.word()?,
        })
    }

    /// `command_get_parameter`.
    pub fn get_parameter(&mut self, opcode: u16) -> Result<OpcodeValue> {
        let payload = Payload::new().word(opcode);
        self.with_retry(|m| {
            let reply = m.request_once(
                message_type::GET_PARAMETER,
                &payload,
                message_type::GET_PARAMETER_REPLY,
            )?;
            Self::parse_opcode_value(&reply, opcode)
        })
    }

    /// `command_set_parameter`.
    pub fn set_parameter(&mut self, opcode: u16, value: u16) -> Result<OpcodeValue> {
        let payload = Payload::new().word(opcode).word(value);
        self.with_retry(|m| {
            let reply = m.request_once(
                message_type::SET_PARAMETER,
                &payload,
                message_type::SET_PARAMETER_REPLY,
            )?;
            Self::parse_opcode_value(&reply, opcode)
        })
    }

    /// `helper_set_parameter_as_percentage`: scale `percent` (0-100) to
    /// the opcode's maximum and set it.
    pub fn set_parameter_as_percentage(&mut self, opcode: u16, percent: u8) -> Result<OpcodeValue> {
        if percent > 100 {
            return Err(Error::InvalidArgument(format!("{percent}% > 100%")));
        }
        let current = self.get_parameter(opcode)?;
        if !current.supported() {
            return Err(Error::NotSupported);
        }
        let value = u32::from(current.max_value) * u32::from(percent) / 100;
        let value = u16::try_from(value)
            .map_err(|_| Error::InvalidArgument(format!("{percent}% of {}", current.max_value)))?;
        self.set_parameter(opcode, value)
    }

    /// `command_power_status_read`.
    pub fn power_status_read(&mut self) -> Result<PowerState> {
        let payload = Payload::new().word(0x01D6);
        self.command(&payload, |r| {
            if r.remaining() != 16 {
                return Err(unexpected(format!(
                    "reply length {} (expected 16)",
                    r.remaining()
                )));
            }
            r.expect(&Payload::new().word(0x0200))?;
            r.expect(&Payload::new().word(0xD600))?;
            r.raw(4)?;
            Ok(PowerState::from_value(r.word()?))
        })
    }

    /// `command_power_status_set`: `state` must be on, standby, suspend
    /// or off. Returns the state the display echoed.
    pub fn power_status_set(&mut self, state: PowerState) -> Result<PowerState> {
        let value = state.value();
        if !(1..=4).contains(&value) {
            return Err(Error::InvalidArgument(format!("power state {value}")));
        }
        let payload = Payload::new().byte(0xC2).word(0x03D6).word(value);
        self.command(&payload, |r| {
            if r.remaining() != 12 {
                return Err(unexpected(format!(
                    "reply length {} (expected 12)",
                    r.remaining()
                )));
            }
            r.expect(&Payload::new().word(0x00C2))?;
            r.expect(&Payload::new().word(0x03D6))?;
            Ok(PowerState::from_value(r.word()?))
        })
    }

    fn read_hex_string(&mut self, command: u16, reply: u16) -> Result<String> {
        let payload = Payload::new().word(command);
        self.command(&payload, |r| {
            if r.remaining() < 4 {
                return Err(unexpected("reply too short"));
            }
            r.expect(&Payload::new().word(reply))?;
            let mut out = String::new();
            while r.remaining() >= 2 {
                let c = r.byte()?;
                if c == 0 {
                    break;
                }
                out.push(char::from(c));
            }
            Ok(out)
        })
    }

    /// `command_serial_number_read`.
    pub fn serial_number_read(&mut self) -> Result<String> {
        self.read_hex_string(0xC216, 0xC316)
    }

    /// `command_model_name_read`.
    pub fn model_name_read(&mut self) -> Result<String> {
        self.read_hex_string(0xC217, 0xC317)
    }

    /// `command_self_diagnosis_status_read`: the raw result codes; see
    /// [`crate::opcodes::DIAGNOSTIC_ERROR_CODES`].
    pub fn self_diagnosis_status_read(&mut self) -> Result<Vec<u8>> {
        let payload = Payload::new().byte(0xB1);
        self.command(&payload, |r| {
            if r.remaining() < 4 {
                return Err(unexpected("reply too short"));
            }
            r.expect(&Payload::new().byte(0xA1))?;
            let mut codes = Vec::new();
            while r.remaining() >= 2 {
                codes.push(r.byte()?);
            }
            Ok(codes)
        })
    }

    /// `helper_self_diagnosis_status_text`: each code decoded.
    pub fn self_diagnosis_status_text(&mut self) -> Result<Vec<String>> {
        Ok(self
            .self_diagnosis_status_read()?
            .into_iter()
            .map(describe_diagnostic_code)
            .collect())
    }

    /// `command_firmware_version_read`: `fw_type` 0-4.
    pub fn firmware_version_read(&mut self, fw_type: u8) -> Result<String> {
        if fw_type > 4 {
            return Err(Error::InvalidArgument(format!("firmware type {fw_type}")));
        }
        let payload = Payload::new().word(0xCA02).byte(fw_type);
        self.command(&payload, |r| {
            if r.remaining() < 8 {
                return Err(unexpected("reply too short"));
            }
            r.expect(&Payload::new().word(0xCB02))?;
            r.raw(2)?;
            r.expect(&Payload::new().byte(fw_type))?;
            // The version itself is plain ASCII, not hex.
            let text = r.rest();
            let end = text.iter().position(|&c| c == 0).unwrap_or(text.len());
            Ok(String::from_utf8_lossy(&text[..end]).into_owned())
        })
    }

    /// `command_save_current_settings`.
    pub fn save_current_settings(&mut self) -> Result<()> {
        let payload = Payload::new().byte(0x0C);
        self.command(&payload, |r| {
            if r.remaining() != 4 {
                return Err(unexpected(format!(
                    "reply length {} (expected 4)",
                    r.remaining()
                )));
            }
            r.expect(&Payload::new().word(0x000C))
        })
    }

    /// `command_get_timing_report`.
    pub fn get_timing_report(&mut self) -> Result<TimingReport> {
        let payload = Payload::new().byte(0x07);
        self.command(&payload, |r| {
            if r.remaining() != 12 {
                return Err(unexpected(format!(
                    "reply length {} (expected 12)",
                    r.remaining()
                )));
            }
            r.expect(&Payload::new().byte(0x4E))?;
            Ok(TimingReport {
                status: r.byte()?,
                h_freq: r.word()?,
                v_freq: r.word()?,
            })
        })
    }
}

impl<T: Transport> protocol::ReadExact for Monitor<T> {
    fn read_exact_timeout(&mut self, buf: &mut [u8]) -> Result<()> {
        self.transport_io(|transport| transport.read_exact_timeout(buf))
    }
}

/// Text for a self-diagnosis code.
#[must_use]
pub fn describe_diagnostic_code(code: u8) -> String {
    crate::opcodes::lookup(crate::opcodes::DIAGNOSTIC_ERROR_CODES, code)
        .map_or_else(|| format!("Unknown error code - {code:#x}"), str::to_string)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testing::{Fake, monitor};

    #[test]
    fn rejects_replies_addressed_to_another_controller_or_from_another_monitor() {
        for (destination, source) in [(b'A', b'A'), (b'0', b'B'), (b'0', b'1')] {
            let mut m = monitor(
                Fake::new()
                    .reply_addresses(destination, source)
                    .command(b"01D6", b"0200D60000040001")
                    // Even a NULL message must match the request addresses.
                    .command(b"01D6", b"BE"),
            );
            assert!(
                matches!(m.power_status_read(), Err(Error::UnexpectedReply(reason))
                if reason.contains("reply addresses"))
            );
        }
    }

    #[test]
    fn group_and_broadcast_commands_accept_individual_monitor_replies() {
        for destination in ["all", "J"] {
            let mut m = monitor(
                Fake::new()
                    .reply_addresses(b'0', b'C')
                    .command(b"01D6", b"0200D60000040001"),
            );
            m.set_destination_monitor_id(destination).unwrap();
            assert_eq!(m.power_status_read().unwrap(), PowerState::On);
        }
    }

    #[test]
    fn get_and_set_reject_a_reply_for_the_wrong_opcode() {
        let mut m = monitor(
            Fake::new()
                .get(b"0060", b"0000610000FF0001")
                .get(b"0060", b"0000600000FF0002")
                .set(b"00600003", b"0000610000FF0003")
                .set(b"00600003", b"0000610000FF0003"),
        );
        assert_eq!(m.get_parameter(0x0060).unwrap().current_value, 2);
        assert!(
            matches!(m.set_parameter(0x0060, 3), Err(Error::UnexpectedReply(reason))
            if reason.contains("opcode"))
        );
    }

    #[test]
    fn reads_power_state() {
        let mut m = monitor(Fake::new().command(b"01D6", b"0200D60000040001"));
        assert_eq!(m.power_status_read().unwrap(), PowerState::On);
    }

    #[test]
    fn sets_power_state() {
        let mut m = monitor(Fake::new().command(b"C203D60004", b"00C203D60004"));
        assert_eq!(
            m.power_status_set(PowerState::Off).unwrap(),
            PowerState::Off
        );
        assert!(m.power_status_set(PowerState::Error).is_err());
    }

    #[test]
    fn gets_and_sets_parameters() {
        let mut m = monitor(
            Fake::new()
                .get(b"0010", b"0000100000640032")
                .set(b"00100040", b"0000100000640040"),
        );
        let v = m.get_parameter(0x0010).unwrap();
        assert_eq!((v.max_value, v.current_value), (100, 50));
        assert_eq!(m.set_parameter(0x0010, 0x40).unwrap().current_value, 0x40);
    }

    #[test]
    fn percentage_scales_to_the_maximum() {
        let mut m = monitor(
            Fake::new()
                .get(b"0010", b"0000100000C80032")
                .set(b"00100064", b"0000100000C80064"),
        );
        assert_eq!(
            m.set_parameter_as_percentage(0x0010, 50)
                .unwrap()
                .current_value,
            100
        );
    }

    #[test]
    fn reads_identity_strings() {
        let mut m = monitor(
            Fake::new()
                .command(b"C217", b"C3174D34333100")
                .command(b"C216", b"C316313233343500"),
        );
        assert_eq!(m.model_name_read().unwrap(), "M431");
        assert_eq!(m.serial_number_read().unwrap(), "12345");
    }

    #[test]
    fn reads_firmware_versions_as_plain_ascii() {
        let mut m = monitor(Fake::new().command(b"CA0201", b"CB020001R1.300\0"));
        assert_eq!(m.firmware_version_read(1).unwrap(), "R1.300");
    }

    #[test]
    fn decodes_self_diagnosis() {
        let mut m = monitor(Fake::new().command(b"B1", b"A18070"));
        assert_eq!(
            m.self_diagnosis_status_text().unwrap(),
            [
                "Cooling fan-1 abnormality",
                "Standby-power +3.3V abnormality"
            ]
        );
    }

    #[test]
    fn retries_once_then_reports_not_supported() {
        let mut m = monitor(Fake::new().command(b"B1", b"BE").command(b"B1", b"BE"));
        assert!(matches!(
            m.self_diagnosis_status_read(),
            Err(Error::NotSupported)
        ));
    }

    #[test]
    fn retry_recovers_from_one_bad_reply() {
        let mut m = monitor(
            Fake::new()
                .command(b"01D6", b"junk")
                .command(b"01D6", b"0200D60000040002"),
        );
        assert_eq!(m.power_status_read().unwrap(), PowerState::Standby);
    }

    #[test]
    fn timing_report() {
        let mut m = monitor(Fake::new().command(b"07", b"4E0018A41770"));
        let t = m.get_timing_report().unwrap();
        assert_eq!((t.h_freq, t.v_freq), (0x18A4, 0x1770));
        assert!(!t.out_of_range());
    }

    #[test]
    fn save_settings() {
        let mut m = monitor(Fake::new().command(b"0C", b"000C"));
        m.save_current_settings().unwrap();
    }
}
