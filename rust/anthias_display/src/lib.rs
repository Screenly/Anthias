//! Common power control for HDMI-CEC, Sharp/NEC, Samsung and LG displays.

pub mod cec;

use std::time::{Duration, Instant};

use necpd::{Monitor, PowerState, Transport};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PowerStatus {
    On,
    Standby,
    Transitioning,
    NoPeer,
    NoLink,
    NoAdapter,
    Unknown,
    Error,
}

impl PowerStatus {
    #[must_use]
    pub fn name(self) -> &'static str {
        match self {
            Self::On => "on",
            Self::Standby => "standby",
            Self::Transitioning => "transitioning",
            Self::NoPeer => "no-peer",
            Self::NoLink => "no-link",
            Self::NoAdapter => "no-adapter",
            Self::Unknown => "unknown",
            Self::Error => "error",
        }
    }
}

impl From<PowerState> for PowerStatus {
    fn from(state: PowerState) -> Self {
        match state {
            PowerState::On => Self::On,
            PowerState::Standby | PowerState::Suspend | PowerState::Off => Self::Standby,
            PowerState::Error => Self::Error,
            PowerState::Other(_) => Self::Unknown,
        }
    }
}

pub trait DisplayControl {
    type Error;

    /// # Errors
    /// Returns a backend error if the query could not be made.
    fn power_status(&mut self) -> Result<PowerStatus, Self::Error>;

    /// Returns the number of displays that acknowledged and the number attempted.
    ///
    /// # Errors
    /// Returns a backend error if the operation could not be made.
    fn set_power(&mut self, on: bool) -> Result<(usize, usize), Self::Error>;
}

impl<T: Transport> DisplayControl for Monitor<T> {
    type Error = necpd::Error;

    fn power_status(&mut self) -> Result<PowerStatus, Self::Error> {
        self.power_status_read().map(PowerStatus::from)
    }

    fn set_power(&mut self, on: bool) -> Result<(usize, usize), Self::Error> {
        self.power_status_set(if on { PowerState::On } else { PowerState::Off })?;
        Ok((1, 1))
    }
}

impl From<samsung_rs::PowerState> for PowerStatus {
    fn from(state: samsung_rs::PowerState) -> Self {
        match state {
            samsung_rs::PowerState::On => Self::On,
            samsung_rs::PowerState::Off => Self::Standby,
            samsung_rs::PowerState::Reboot => Self::Transitioning,
            samsung_rs::PowerState::Other(_) => Self::Unknown,
        }
    }
}

impl<T: samsung_rs::Transport> DisplayControl for samsung_rs::Display<T> {
    type Error = samsung_rs::Error;

    fn power_status(&mut self) -> Result<PowerStatus, Self::Error> {
        self.power().map(PowerStatus::from)
    }

    fn set_power(&mut self, on: bool) -> Result<(usize, usize), Self::Error> {
        let state = if on {
            samsung_rs::PowerState::On
        } else {
            samsung_rs::PowerState::Off
        };
        samsung_rs::Display::set_power(self, state)?;
        Ok((1, 1))
    }
}

impl From<lg_rs::PowerState> for PowerStatus {
    fn from(state: lg_rs::PowerState) -> Self {
        match state {
            lg_rs::PowerState::On => Self::On,
            lg_rs::PowerState::Off => Self::Standby,
        }
    }
}

/// A serial port for lg-rs: samsung-rs's POSIX transport (9600 baud,
/// 8N1, no flow control, the framing every two-character LG profile
/// uses) behind `Read + Write`. lg-rs writes a whole request and then
/// flushes, so the request goes out on `flush`, after the transport
/// has discarded any stale input.
///
/// lg-rs reads the acknowledgement a byte at a time, and the transport
/// times each read separately. The timeout here covers the whole
/// exchange instead, from the start of the flush to the last byte of
/// the acknowledgement, so a display trickling bytes cannot stretch it.
pub struct LgSerial<T = samsung_rs::SerialTransport> {
    port: T,
    pending: Vec<u8>,
    timeout: Duration,
    deadline: Option<Instant>,
}

impl LgSerial {
    /// Open `path` with `timeout` for each request and its
    /// acknowledgement together.
    ///
    /// # Errors
    /// The port could not be opened or configured.
    pub fn open(path: &str, timeout: Duration) -> std::io::Result<Self> {
        samsung_rs::SerialTransport::open(path, timeout)
            .map(Self::new)
            .map_err(samsung_to_io)
    }
}

impl<T: samsung_rs::Transport> LgSerial<T> {
    pub fn new(port: T) -> Self {
        Self {
            timeout: port.timeout(),
            port,
            pending: Vec::new(),
            deadline: None,
        }
    }

    /// Limit the next transport call to what is left of the exchange.
    fn limit_to_deadline(&mut self) -> std::io::Result<()> {
        let now = Instant::now();
        let deadline = *self.deadline.get_or_insert(now + self.timeout);
        let left = deadline.saturating_duration_since(now);
        if left.is_zero() {
            return Err(std::io::ErrorKind::TimedOut.into());
        }
        self.port.set_timeout(left);
        Ok(())
    }
}

fn samsung_to_io(error: samsung_rs::Error) -> std::io::Error {
    match error {
        samsung_rs::Error::Io(io) => io,
        samsung_rs::Error::Timeout => std::io::ErrorKind::TimedOut.into(),
        other => std::io::Error::other(other),
    }
}

impl<T: samsung_rs::Transport> std::io::Read for LgSerial<T> {
    fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
        let Some(first) = buf.first_mut() else {
            return Ok(0);
        };
        self.limit_to_deadline()?;
        let mut byte = [0];
        self.port
            .read_exact_timeout(&mut byte)
            .map_err(samsung_to_io)?;
        *first = byte[0];
        Ok(1)
    }
}

impl<T: samsung_rs::Transport> std::io::Write for LgSerial<T> {
    fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
        self.pending.extend_from_slice(buf);
        Ok(buf.len())
    }

    fn flush(&mut self) -> std::io::Result<()> {
        if self.pending.is_empty() {
            return Ok(());
        }
        // A new request starts a new exchange.
        self.deadline = None;
        self.limit_to_deadline()?;
        let result = self.port.send(&self.pending).map_err(samsung_to_io);
        self.pending.clear();
        result
    }
}

impl<T: lg_rs::Transport> DisplayControl for lg_rs::Monitor<T> {
    type Error = lg_rs::Error;

    fn power_status(&mut self) -> Result<PowerStatus, Self::Error> {
        self.power_status_read().map(PowerStatus::from)
    }

    fn set_power(&mut self, on: bool) -> Result<(usize, usize), Self::Error> {
        let state = if on {
            lg_rs::PowerState::On
        } else {
            lg_rs::PowerState::Off
        };
        lg_rs::Monitor::set_power(self, state)?;
        Ok((1, 1))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{self, Read, Write};

    #[test]
    fn maps_samsung_states_into_the_display_power_vocabulary() {
        for (raw, expected) in [
            (samsung_rs::PowerState::On, PowerStatus::On),
            (samsung_rs::PowerState::Off, PowerStatus::Standby),
            (samsung_rs::PowerState::Reboot, PowerStatus::Transitioning),
            (samsung_rs::PowerState::Other(7), PowerStatus::Unknown),
        ] {
            assert_eq!(PowerStatus::from(raw), expected);
        }
    }

    #[test]
    fn maps_lg_states_into_the_display_power_vocabulary() {
        assert_eq!(PowerStatus::from(lg_rs::PowerState::On), PowerStatus::On);
        assert_eq!(
            PowerStatus::from(lg_rs::PowerState::Off),
            PowerStatus::Standby
        );
    }

    #[test]
    fn samsung_power_round_trip_over_a_scripted_display() {
        let mock = samsung_rs::MockTransport::new()
            .expect_ack(samsung_rs::commands::POWER, 0, &[], &[0x00])
            .expect_ack(samsung_rs::commands::POWER, 0, &[0x01], &[0x01]);
        let mut display = samsung_rs::Display::new(mock);
        assert_eq!(
            DisplayControl::power_status(&mut display).unwrap(),
            PowerStatus::Standby
        );
        assert_eq!(
            DisplayControl::set_power(&mut display, true).unwrap(),
            (1, 1)
        );
        display.into_transport().assert_done();
    }

    /// Replays `reply` to every read and records what was written.
    struct Scripted {
        reply: io::Cursor<Vec<u8>>,
        sent: Vec<u8>,
    }

    impl Read for Scripted {
        fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
            self.reply.read(buf)
        }
    }

    impl Write for Scripted {
        fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
            self.sent.extend_from_slice(buf);
            Ok(buf.len())
        }

        fn flush(&mut self) -> io::Result<()> {
            Ok(())
        }
    }

    #[test]
    fn lg_power_round_trip_over_a_scripted_display() {
        let stream = Scripted {
            reply: io::Cursor::new(b"a 01 OK00xa 01 OK01x".to_vec()),
            sent: Vec::new(),
        };
        let mut display = lg_rs::Monitor::new(stream, 1).unwrap();
        assert_eq!(
            DisplayControl::power_status(&mut display).unwrap(),
            PowerStatus::Standby
        );
        assert_eq!(
            DisplayControl::set_power(&mut display, true).unwrap(),
            (1, 1)
        );
        assert_eq!(display.into_inner().sent, b"ka 01 FF\rka 01 01\r");
    }

    #[test]
    fn lg_requests_go_out_on_flush_over_the_serial_adapter() {
        let mock = samsung_rs::MockTransport::new()
            .expect_raw(b"ka 01 FF\r", Some(b"a 01 OK01x"))
            .expect_raw(b"ka 01 00\r", Some(b"a 01 OK00x"));
        let mut display = lg_rs::Monitor::new(LgSerial::new(mock), 1).unwrap();
        assert_eq!(
            DisplayControl::power_status(&mut display).unwrap(),
            PowerStatus::On
        );
        assert_eq!(
            DisplayControl::set_power(&mut display, false).unwrap(),
            (1, 1)
        );
        display.into_inner().port.assert_done();
    }

    #[test]
    fn a_silent_lg_display_is_a_timeout() {
        let mock = samsung_rs::MockTransport::new().expect_raw(b"ka 01 FF\r", None);
        let mut display = lg_rs::Monitor::new(LgSerial::new(mock), 1).unwrap();
        match DisplayControl::power_status(&mut display) {
            Err(lg_rs::Error::Io(io)) => assert_eq!(io.kind(), std::io::ErrorKind::TimedOut),
            other => panic!("expected a timeout, got {other:?}"),
        }
    }

    /// Sends `reply` one byte per `gap`, honoring the read timeout.
    struct Trickle {
        reply: std::vec::IntoIter<u8>,
        gap: Duration,
        timeout: Duration,
    }

    impl samsung_rs::protocol::ReadExact for Trickle {
        fn read_exact_timeout(&mut self, buf: &mut [u8]) -> samsung_rs::Result<()> {
            for byte in buf {
                std::thread::sleep(self.gap.min(self.timeout));
                if self.gap > self.timeout {
                    return Err(samsung_rs::Error::Timeout);
                }
                *byte = self.reply.next().ok_or(samsung_rs::Error::Timeout)?;
            }
            Ok(())
        }
    }

    impl samsung_rs::Transport for Trickle {
        fn send(&mut self, _data: &[u8]) -> samsung_rs::Result<()> {
            Ok(())
        }

        fn reopen(&mut self) -> samsung_rs::Result<()> {
            Ok(())
        }

        fn timeout(&self) -> Duration {
            self.timeout
        }

        fn set_timeout(&mut self, timeout: Duration) {
            self.timeout = timeout;
        }
    }

    #[test]
    fn a_trickling_lg_display_gets_one_timeout_for_the_whole_reply() {
        // Each byte is well within the timeout; ten of them are not.
        let port = Trickle {
            reply: b"a 01 OK01x".to_vec().into_iter(),
            gap: Duration::from_millis(100),
            timeout: Duration::from_millis(300),
        };
        let mut display = lg_rs::Monitor::new(LgSerial::new(port), 1).unwrap();
        let started = Instant::now();
        match DisplayControl::power_status(&mut display) {
            Err(lg_rs::Error::Io(io)) => assert_eq!(io.kind(), std::io::ErrorKind::TimedOut),
            other => panic!("expected a timeout, got {other:?}"),
        }
        assert!(started.elapsed() < Duration::from_millis(900));
    }

    #[test]
    fn each_lg_request_gets_a_fresh_timeout() {
        // Two replies of about 200 ms each: together over the timeout,
        // separately within it.
        let port = Trickle {
            reply: b"a 01 OK01xa 01 OK01x".to_vec().into_iter(),
            gap: Duration::from_millis(20),
            timeout: Duration::from_millis(390),
        };
        let mut display = lg_rs::Monitor::new(LgSerial::new(port), 1).unwrap();
        for _ in 0..2 {
            assert_eq!(
                DisplayControl::power_status(&mut display).unwrap(),
                PowerStatus::On
            );
        }
    }

    #[test]
    fn maps_nec_states_into_the_display_power_vocabulary() {
        for (raw, expected) in [
            (PowerState::On, PowerStatus::On),
            (PowerState::Standby, PowerStatus::Standby),
            (PowerState::Suspend, PowerStatus::Standby),
            (PowerState::Off, PowerStatus::Standby),
            (PowerState::Error, PowerStatus::Error),
            (PowerState::Other(42), PowerStatus::Unknown),
        ] {
            assert_eq!(PowerStatus::from(raw), expected);
        }
    }
}
