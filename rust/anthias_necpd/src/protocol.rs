//! Framing of NEC's external control protocol (RS-232C and LAN port 7142).
//!
//! A frame is:
//!
//! ```text
//! SOH '0' <destination> <source> <type> <len hi> <len lo> STX <payload> ETX <BCC> CR
//! ```
//!
//! `len` is the payload length plus STX and ETX, as two upper-case hex
//! digits. `BCC` is the XOR of every byte after SOH up to and including
//! ETX. The payload itself is ASCII hex: every byte of a command or a
//! value is sent as two hex digits, so the "data" of a get-parameter
//! request for opcode `0x0060` is the four bytes `b"0060"`.
//!
//! This mirrors `nec_pd_sdk/protocol.py` (`write_command`,
//! `read_command_reply`), with stricter hex decoding: the SDK turns a
//! non-hex digit into 0, this module reports a malformed reply.

use std::fmt;
use std::io;

pub const SOH: u8 = 0x01;
pub const STX: u8 = 0x02;
pub const ETX: u8 = 0x03;
pub const CR: u8 = 0x0D;
/// The reserved byte after SOH, and the address of the controller.
pub const CONTROLLER: u8 = b'0';

/// Monitor ID 1, the factory default and the SDK's default destination.
pub const DEFAULT_DESTINATION: u8 = 0x41;
/// Broadcast to every monitor (`"ALL"` in the SDK).
pub const ALL_MONITORS: u8 = 0x2A;

/// The longest payload whose length still fits the two hex digits.
pub const MAX_PAYLOAD: usize = 0xFF - 2;

/// Message types.
pub mod message_type {
    pub const COMMAND: u8 = b'A';
    pub const COMMAND_REPLY: u8 = b'B';
    pub const GET_PARAMETER: u8 = b'C';
    pub const GET_PARAMETER_REPLY: u8 = b'D';
    pub const SET_PARAMETER: u8 = b'E';
    pub const SET_PARAMETER_REPLY: u8 = b'F';
}

/// Everything that can go wrong talking to a display.
#[derive(Debug)]
pub enum Error {
    /// The port or socket could not be opened, read or written.
    Io(io::Error),
    /// Nothing (or not enough) arrived within the reply timeout.
    Timeout,
    /// A reply arrived but is not the one the command expects.
    UnexpectedReply(String),
    /// The display answered with the NULL message: busy, or it does not
    /// know the command.
    NullMessage,
    /// The command failed twice, the second time with a NULL message,
    /// so the display is taken not to support it (the SDK's rule).
    NotSupported,
    /// The reply carried a non-zero status/result code.
    CommandStatus(u8),
    /// The caller passed a value the protocol cannot carry.
    InvalidArgument(String),
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Error::Io(err) => write!(f, "I/O error: {err}"),
            Error::Timeout => f.write_str("no reply within the timeout"),
            Error::UnexpectedReply(what) => write!(f, "unexpected reply: {what}"),
            Error::NullMessage => {
                f.write_str("NULL message reply (display busy or unknown command)")
            }
            Error::NotSupported => f.write_str("command not supported by this display"),
            Error::CommandStatus(code) => write!(f, "display returned status {code:#04x}"),
            Error::InvalidArgument(what) => write!(f, "invalid argument: {what}"),
        }
    }
}

impl std::error::Error for Error {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match self {
            Error::Io(err) => Some(err),
            _ => None,
        }
    }
}

impl From<io::Error> for Error {
    fn from(err: io::Error) -> Self {
        match err.kind() {
            io::ErrorKind::TimedOut | io::ErrorKind::WouldBlock => Error::Timeout,
            _ => Error::Io(err),
        }
    }
}

pub type Result<T> = std::result::Result<T, Error>;

pub(crate) fn unexpected(what: impl Into<String>) -> Error {
    Error::UnexpectedReply(what.into())
}

const HEX: &[u8; 16] = b"0123456789ABCDEF";

/// Builds an ASCII-hex payload.
#[derive(Debug, Default, Clone)]
pub struct Payload(Vec<u8>);

impl Payload {
    #[must_use]
    pub fn new() -> Self {
        Self::default()
    }

    /// One byte as two hex digits (`ascii_encode_value_2_bytes`).
    #[must_use]
    pub fn byte(mut self, value: u8) -> Self {
        self.0.push(HEX[usize::from(value >> 4)]);
        self.0.push(HEX[usize::from(value & 0x0F)]);
        self
    }

    /// A 16-bit value as four hex digits (`ascii_encode_value_4_bytes`).
    #[must_use]
    pub fn word(self, value: u16) -> Self {
        let [hi, lo] = value.to_be_bytes();
        self.byte(hi).byte(lo)
    }

    /// Bytes sent as they are, not hex encoded.
    #[must_use]
    pub fn raw(mut self, data: &[u8]) -> Self {
        self.0.extend_from_slice(data);
        self
    }

    #[must_use]
    pub fn as_bytes(&self) -> &[u8] {
        &self.0
    }

    #[must_use]
    pub fn into_bytes(self) -> Vec<u8> {
        self.0
    }
}

fn hex_digit(c: u8) -> Option<u8> {
    match c {
        b'0'..=b'9' => Some(c - b'0'),
        b'A'..=b'F' => Some(c - b'A' + 10),
        b'a'..=b'f' => Some(c - b'a' + 10),
        _ => None,
    }
}

/// Decode a run of hex digits into a number (`ascii_decode_value`).
pub fn decode_hex(data: &[u8]) -> Result<u32> {
    if data.is_empty() || data.len() > 8 {
        return Err(unexpected(format!("bad hex field length {}", data.len())));
    }
    data.iter().try_fold(0u32, |acc, &c| {
        hex_digit(c)
            .map(|d| (acc << 4) | u32::from(d))
            .ok_or_else(|| unexpected(format!("non-hex digit {c:#04x}")))
    })
}

/// Reads fields out of an ASCII-hex reply payload.
#[derive(Debug, Clone)]
pub struct Reader<'a> {
    data: &'a [u8],
    pos: usize,
}

impl<'a> Reader<'a> {
    #[must_use]
    pub fn new(data: &'a [u8]) -> Self {
        Self { data, pos: 0 }
    }

    /// Next `n` raw bytes.
    pub fn raw(&mut self, n: usize) -> Result<&'a [u8]> {
        let end = self
            .pos
            .checked_add(n)
            .filter(|&end| end <= self.data.len())
            .ok_or_else(|| unexpected(format!("reply too short: need {n} more at {}", self.pos)))?;
        let out = &self.data[self.pos..end];
        self.pos = end;
        Ok(out)
    }

    /// Next byte (two hex digits).
    pub fn byte(&mut self) -> Result<u8> {
        let v = decode_hex(self.raw(2)?)?;
        u8::try_from(v).map_err(|_| unexpected("byte out of range"))
    }

    /// Next 16-bit value (four hex digits).
    pub fn word(&mut self) -> Result<u16> {
        let v = decode_hex(self.raw(4)?)?;
        u16::try_from(v).map_err(|_| unexpected("word out of range"))
    }

    /// Fail unless the next bytes are `expected`, hex encoded.
    pub fn expect(&mut self, expected: &Payload) -> Result<()> {
        let got = self.raw(expected.as_bytes().len())?;
        if got == expected.as_bytes() {
            Ok(())
        } else {
            Err(unexpected(format!(
                "expected {:?}, got {:?}",
                String::from_utf8_lossy(expected.as_bytes()),
                String::from_utf8_lossy(got)
            )))
        }
    }

    /// Everything not read yet.
    #[must_use]
    pub fn rest(&mut self) -> &'a [u8] {
        let out = &self.data[self.pos..];
        self.pos = self.data.len();
        out
    }

    #[must_use]
    pub fn remaining(&self) -> usize {
        self.data.len() - self.pos
    }

    #[must_use]
    pub fn position(&self) -> usize {
        self.pos
    }
}

/// One decoded frame.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Frame {
    pub destination: u8,
    pub source: u8,
    pub message_type: u8,
    pub payload: Vec<u8>,
}

/// Encode a frame to `destination`.
pub fn encode(destination: u8, message_type: u8, payload: &[u8]) -> Result<Vec<u8>> {
    if payload.len() > MAX_PAYLOAD {
        return Err(Error::InvalidArgument(format!(
            "payload of {} bytes exceeds {MAX_PAYLOAD}",
            payload.len()
        )));
    }
    let len = u8::try_from(payload.len() + 2)
        .map_err(|_| Error::InvalidArgument("payload too long".into()))?;
    let mut out = Vec::with_capacity(payload.len() + 12);
    out.extend_from_slice(&[SOH, CONTROLLER, destination, CONTROLLER, message_type]);
    out.extend_from_slice(Payload::new().byte(len).as_bytes());
    out.push(STX);
    out.extend_from_slice(payload);
    out.push(ETX);
    out.push(bcc(&out[1..]));
    out.push(CR);
    Ok(out)
}

/// Block check character: XOR of the bytes given.
#[must_use]
pub fn bcc(data: &[u8]) -> u8 {
    data.iter().fold(0, |acc, b| acc ^ b)
}

/// Something frames can be read from one byte run at a time.
pub trait ReadExact {
    /// Fill `buf` completely, or fail with [`Error::Timeout`].
    fn read_exact_timeout(&mut self, buf: &mut [u8]) -> Result<()>;
}

fn read_byte(r: &mut impl ReadExact) -> Result<u8> {
    let mut b = [0u8; 1];
    r.read_exact_timeout(&mut b)?;
    Ok(b[0])
}

/// Read and validate one reply frame. A NULL message (payload `"BE"`)
/// is returned as [`Error::NullMessage`].
pub fn read_frame(r: &mut impl ReadExact) -> Result<Frame> {
    checked_payload(read_raw_frame(r)?)
}

pub(crate) fn checked_payload(frame: Frame) -> Result<Frame> {
    if frame.payload == b"BE" {
        return Err(Error::NullMessage);
    }
    Ok(frame)
}

pub(crate) fn read_raw_frame(r: &mut impl ReadExact) -> Result<Frame> {
    let soh = read_byte(r)?;
    if soh != SOH {
        return Err(unexpected(format!("SOH was {soh:#04x}")));
    }
    let mut header = [0u8; 6];
    r.read_exact_timeout(&mut header)?;
    let [reserved, destination, source, message_type, len_hi, len_lo] = header;
    if reserved != CONTROLLER {
        return Err(unexpected(format!("reserved byte was {reserved:#04x}")));
    }
    let length = usize::try_from(decode_hex(&[len_hi, len_lo])?)
        .map_err(|_| unexpected("message length"))?;
    let mut checksum = bcc(&header);
    let mut payload = Vec::new();
    if length > 0 {
        if length < 2 {
            return Err(unexpected(format!("message length {length}")));
        }
        let stx = read_byte(r)?;
        if stx != STX {
            return Err(unexpected(format!("STX was {stx:#04x}")));
        }
        checksum ^= stx;
        payload.resize(length - 2, 0);
        r.read_exact_timeout(&mut payload)?;
        checksum ^= bcc(&payload);
    }
    let etx = read_byte(r)?;
    if etx != ETX {
        return Err(unexpected(format!("ETX was {etx:#04x}")));
    }
    checksum ^= etx;
    let got = read_byte(r)?;
    if got != checksum {
        return Err(unexpected(format!(
            "checksum {got:#04x}, computed {checksum:#04x}"
        )));
    }
    let cr = read_byte(r)?;
    if cr != CR {
        return Err(unexpected(format!("delimiter was {cr:#04x}")));
    }
    Ok(Frame {
        destination,
        source,
        message_type,
        payload,
    })
}

/// Destination byte for a monitor ID in 1..=100.
pub fn monitor_id_address(id: u8) -> Result<u8> {
    if (1..=100).contains(&id) {
        Ok(0x40 + id)
    } else {
        Err(Error::InvalidArgument(format!(
            "monitor ID {id} not in 1..=100"
        )))
    }
}

/// Destination byte for a group `'A'..='J'`.
pub fn group_address(group: char) -> Result<u8> {
    let g = group.to_ascii_lowercase();
    if ('a'..='j').contains(&g) {
        u8::try_from(g)
            .map(|g| g - b'a' + 0x31)
            .map_err(|_| Error::InvalidArgument(format!("group {group:?}")))
    } else {
        Err(Error::InvalidArgument(format!(
            "group {group:?} not in A..=J"
        )))
    }
}

/// Parse a monitor ID the way `helper_set_destination_monitor_id` does:
/// a number 1-100, `"all"`, or a group letter `A`-`J`.
pub fn parse_monitor_id(value: &str) -> Result<u8> {
    let value = value.trim();
    if let Ok(id) = value.parse::<u8>() {
        return monitor_id_address(id);
    }
    if value.eq_ignore_ascii_case("all") {
        return Ok(ALL_MONITORS);
    }
    let mut chars = value.chars();
    match (chars.next(), chars.next()) {
        (Some(c), None) => group_address(c),
        _ => Err(Error::InvalidArgument(format!("monitor ID {value:?}"))),
    }
}

pub(crate) fn is_monitor_address(address: u8) -> bool {
    (0x41..=0xA4).contains(&address)
}

/// Whether `address` is one the protocol allows (`set_destination_address`).
#[must_use]
pub fn valid_destination(address: u8) -> bool {
    is_monitor_address(address) || (0x31..=0x3A).contains(&address) || address == ALL_MONITORS
}

#[cfg(test)]
mod tests {
    use super::*;

    struct Bytes(Vec<u8>, usize);

    impl ReadExact for Bytes {
        fn read_exact_timeout(&mut self, buf: &mut [u8]) -> Result<()> {
            let end = self.1 + buf.len();
            if end > self.0.len() {
                return Err(Error::Timeout);
            }
            buf.copy_from_slice(&self.0[self.1..end]);
            self.1 = end;
            Ok(())
        }
    }

    #[test]
    fn encodes_power_status_read_like_the_sdk() {
        // The SDK's frame for command_power_status_read to monitor 1,
        // checked byte for byte against write_command.
        let frame = encode(0x41, b'A', b"01D6").unwrap();
        assert_eq!(
            frame,
            [
                0x01, b'0', b'A', b'0', b'A', b'0', b'6', 0x02, b'0', b'1', b'D', b'6', 0x03, 0x74,
                0x0D
            ]
        );
    }

    #[test]
    fn round_trips_a_frame() {
        let mut wire = encode(0x41, b'B', b"0200D60000040001").unwrap();
        // Replies come from the monitor to the controller: swap addresses
        // and recompute the check character.
        wire[2] = b'0';
        wire[3] = b'A';
        let n = wire.len();
        wire[n - 2] = bcc(&wire[1..n - 2]);
        let frame = read_frame(&mut Bytes(wire, 0)).unwrap();
        assert_eq!(frame.source, b'A');
        assert_eq!(frame.message_type, b'B');
        assert_eq!(frame.payload, b"0200D60000040001");
    }

    #[test]
    fn rejects_a_bad_checksum() {
        let mut wire = encode(0x30, b'B', b"00").unwrap();
        let n = wire.len();
        wire[n - 2] ^= 0xFF;
        assert!(matches!(
            read_frame(&mut Bytes(wire, 0)),
            Err(Error::UnexpectedReply(_))
        ));
    }

    #[test]
    fn null_message_is_its_own_error() {
        let wire = encode(0x30, b'B', b"BE").unwrap();
        assert!(matches!(
            read_frame(&mut Bytes(wire, 0)),
            Err(Error::NullMessage)
        ));
    }

    #[test]
    fn truncated_reply_times_out() {
        let wire = encode(0x30, b'B', b"0000").unwrap();
        assert!(matches!(
            read_frame(&mut Bytes(wire[..8].to_vec(), 0)),
            Err(Error::Timeout)
        ));
    }

    #[test]
    fn reader_decodes_fields() {
        let mut r = Reader::new(b"00C203D60001");
        assert_eq!(r.byte().unwrap(), 0);
        assert_eq!(r.byte().unwrap(), 0xC2);
        assert_eq!(r.word().unwrap(), 0x03D6);
        assert_eq!(r.word().unwrap(), 1);
        assert!(r.byte().is_err());
    }

    #[test]
    fn reader_rejects_non_hex() {
        assert!(Reader::new(b"0G").byte().is_err());
    }

    #[test]
    fn monitor_ids() {
        assert_eq!(parse_monitor_id("1").unwrap(), 0x41);
        assert_eq!(parse_monitor_id("100").unwrap(), 0xA4);
        assert_eq!(parse_monitor_id("all").unwrap(), 0x2A);
        assert_eq!(parse_monitor_id("A").unwrap(), 0x31);
        assert_eq!(parse_monitor_id("j").unwrap(), 0x3A);
        assert!(parse_monitor_id("0").is_err());
        assert!(parse_monitor_id("101").is_err());
        assert!(parse_monitor_id("k").is_err());
    }

    #[test]
    fn oversized_payload_is_refused() {
        assert!(encode(0x41, b'A', &[b'0'; MAX_PAYLOAD + 1]).is_err());
    }
}
