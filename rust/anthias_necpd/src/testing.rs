//! A scripted display for unit tests.

use std::collections::VecDeque;
use std::time::Duration;

use crate::client::Monitor;
use crate::protocol::{self, Error, ReadExact, Result, message_type};
use crate::transport::Transport;

/// Expects requests in order and answers each with a scripted reply.
/// A request that does not match the script panics; running out of
/// script means the display stays silent.
#[derive(Default)]
pub struct Fake {
    script: VecDeque<(u8, Vec<u8>, u8, Vec<u8>)>,
    pending: VecDeque<u8>,
    pub sent: Vec<(u8, Vec<u8>)>,
    reply_addresses: Option<(u8, u8)>,
}

impl Fake {
    #[must_use]
    pub fn new() -> Self {
        Self::default()
    }

    /// Expect `(message type, payload)` and reply with `(type, payload)`.
    #[must_use]
    pub fn expect(mut self, kind: u8, request: &[u8], reply_kind: u8, reply: &[u8]) -> Self {
        self.script
            .push_back((kind, request.to_vec(), reply_kind, reply.to_vec()));
        self
    }

    /// Override the scripted replies' destination and source.
    #[must_use]
    pub fn reply_addresses(mut self, destination: u8, source: u8) -> Self {
        self.reply_addresses = Some((destination, source));
        self
    }

    /// Queue a frame the display sends without being asked.
    #[must_use]
    pub fn unsolicited(mut self, kind: u8, payload: &[u8]) -> Self {
        self.pending.extend(reply_frame(b'A', kind, payload));
        self
    }

    #[must_use]
    pub fn command(self, request: &[u8], reply: &[u8]) -> Self {
        self.expect(
            message_type::COMMAND,
            request,
            message_type::COMMAND_REPLY,
            reply,
        )
    }

    #[must_use]
    pub fn get(self, request: &[u8], reply: &[u8]) -> Self {
        self.expect(
            message_type::GET_PARAMETER,
            request,
            message_type::GET_PARAMETER_REPLY,
            reply,
        )
    }

    #[must_use]
    pub fn set(self, request: &[u8], reply: &[u8]) -> Self {
        self.expect(
            message_type::SET_PARAMETER,
            request,
            message_type::SET_PARAMETER_REPLY,
            reply,
        )
    }
}

/// The reply frame a display would send for `payload`.
#[must_use]
pub fn reply_frame(source: u8, kind: u8, payload: &[u8]) -> Vec<u8> {
    let mut frame = protocol::encode(protocol::CONTROLLER, kind, payload).expect("short payload");
    frame[3] = source;
    let n = frame.len();
    frame[n - 2] = protocol::bcc(&frame[1..n - 2]);
    frame
}

impl ReadExact for Fake {
    fn read_exact_timeout(&mut self, buf: &mut [u8]) -> Result<()> {
        if self.pending.len() < buf.len() {
            self.pending.clear();
            return Err(Error::Timeout);
        }
        for b in buf.iter_mut() {
            *b = self.pending.pop_front().expect("length checked");
        }
        Ok(())
    }
}

impl Transport for Fake {
    fn send(&mut self, data: &[u8]) -> Result<()> {
        self.pending.clear();
        assert_eq!(data[0], protocol::SOH);
        let kind = data[4];
        let stx = data.iter().position(|&b| b == protocol::STX).expect("STX");
        let etx = data.len() - 3;
        assert_eq!(data[etx], protocol::ETX);
        assert_eq!(data[etx + 1], protocol::bcc(&data[1..=etx]), "bad BCC");
        let payload = data[stx + 1..etx].to_vec();
        self.sent.push((kind, payload.clone()));
        if let Some((want_kind, want, reply_kind, reply)) = self.script.pop_front() {
            assert_eq!(
                (char::from(kind), String::from_utf8_lossy(&payload)),
                (char::from(want_kind), String::from_utf8_lossy(&want)),
                "unexpected request"
            );
            let (destination, source) = self
                .reply_addresses
                .unwrap_or((protocol::CONTROLLER, data[2]));
            let mut frame = reply_frame(source, reply_kind, &reply);
            frame[2] = destination;
            let n = frame.len();
            frame[n - 2] = protocol::bcc(&frame[1..n - 2]);
            self.pending.extend(frame);
        }
        Ok(())
    }

    fn reopen(&mut self) -> Result<()> {
        self.pending.clear();
        Ok(())
    }

    fn timeout(&self) -> Duration {
        Duration::from_secs(1)
    }

    fn set_timeout(&mut self, _timeout: Duration) {}
}

/// A [`Monitor`] over `fake` that retries without sleeping.
#[must_use]
pub fn monitor(fake: Fake) -> Monitor<Fake> {
    let mut m = Monitor::new(fake);
    m.set_retry_delay(Duration::ZERO);
    m
}
