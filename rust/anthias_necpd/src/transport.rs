//! Byte transports to a display: the Compute Module's internal UART, an
//! external RS-232C port, or the display's LAN control port (TCP 7142).

use std::io::{self, Read, Write};
use std::net::{SocketAddr, TcpStream, ToSocketAddrs};
use std::os::fd::{AsFd, OwnedFd};
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use rustix::event::{PollFd, PollFlags, Timespec, poll};
use rustix::fs::{Mode, OFlags, open};
use rustix::termios::{
    ControlModes, OptionalActions, QueueSelector, tcflush, tcgetattr, tcsetattr,
};

use crate::protocol::{Error, ReadExact, Result};

/// Baud rate of the display's control port (`from_com_port`: 9600 8N1,
/// no flow control).
pub const BAUD_RATE: u32 = 9600;
/// TCP port of the LAN control interface.
pub const LAN_PORT: u16 = 7142;
/// The SDK's reply timeout (`constants.reply_timeout`).
pub const DEFAULT_REPLY_TIMEOUT: Duration = Duration::from_secs(7);
/// The SDK's TCP connect timeout (`constants.connect_timeout`).
pub const CONNECT_TIMEOUT: Duration = Duration::from_secs(2);

/// A connection to a display.
pub trait Transport: ReadExact + Send {
    /// Discard anything unread, then write `data` in full. The SDK
    /// flushes the input before every serial command so a late reply to
    /// an earlier one cannot be read as the answer to this one.
    fn send(&mut self, data: &[u8]) -> Result<()>;
    /// Close and open the connection again, to resynchronise after a
    /// protocol error (`NECPD.reopen`).
    fn reopen(&mut self) -> Result<()>;
    /// The reply timeout.
    fn timeout(&self) -> Duration;
    /// Change the reply timeout (e.g. to wait for an unsolicited reply).
    fn set_timeout(&mut self, timeout: Duration);
}

impl<T: Transport + ?Sized> ReadExact for Box<T> {
    fn read_exact_timeout(&mut self, buf: &mut [u8]) -> Result<()> {
        (**self).read_exact_timeout(buf)
    }
}

impl<T: Transport + ?Sized> Transport for Box<T> {
    fn send(&mut self, data: &[u8]) -> Result<()> {
        (**self).send(data)
    }
    fn reopen(&mut self) -> Result<()> {
        (**self).reopen()
    }
    fn timeout(&self) -> Duration {
        (**self).timeout()
    }
    fn set_timeout(&mut self, timeout: Duration) {
        (**self).set_timeout(timeout);
    }
}

fn remaining(deadline: Instant) -> Result<Duration> {
    deadline
        .checked_duration_since(Instant::now())
        .filter(|d| !d.is_zero())
        .ok_or(Error::Timeout)
}

/// A serial port (`/dev/ttyS0`, `/dev/ttyAMA0`, a USB adapter...).
pub struct SerialTransport {
    path: PathBuf,
    fd: OwnedFd,
    timeout: Duration,
}

impl SerialTransport {
    /// Open `path` at 9600 8N1, raw, without flow control.
    pub fn open(path: impl AsRef<Path>, timeout: Duration) -> Result<Self> {
        let path = path.as_ref().to_path_buf();
        let fd = open_serial(&path)?;
        Ok(Self { path, fd, timeout })
    }

    #[must_use]
    pub fn path(&self) -> &Path {
        &self.path
    }
}

fn open_serial(path: &Path) -> Result<OwnedFd> {
    let fd = open(
        path,
        OFlags::RDWR | OFlags::NOCTTY | OFlags::NONBLOCK | OFlags::CLOEXEC,
        Mode::empty(),
    )
    .map_err(|e| Error::Io(io::Error::from(e)))?;
    let mut tio = tcgetattr(&fd).map_err(|e| Error::Io(io::Error::from(e)))?;
    tio.make_raw();
    tio.control_modes &= !(ControlModes::CSIZE
        | ControlModes::PARENB
        | ControlModes::CSTOPB
        | ControlModes::CRTSCTS);
    tio.control_modes |= ControlModes::CS8 | ControlModes::CREAD | ControlModes::CLOCAL;
    tio.input_modes &= !(rustix::termios::InputModes::IXON
        | rustix::termios::InputModes::IXOFF
        | rustix::termios::InputModes::IXANY);
    tio.set_speed(BAUD_RATE)
        .map_err(|e| Error::Io(io::Error::from(e)))?;
    tcsetattr(&fd, OptionalActions::Now, &tio).map_err(|e| Error::Io(io::Error::from(e)))?;
    tcflush(&fd, QueueSelector::IOFlush).map_err(|e| Error::Io(io::Error::from(e)))?;
    Ok(fd)
}

fn wait_readable(fd: impl AsFd, timeout: Duration) -> Result<bool> {
    let ts = Timespec::try_from(timeout).map_err(|_| Error::Timeout)?;
    let mut fds = [PollFd::new(&fd, PollFlags::IN)];
    match poll(&mut fds, Some(&ts)) {
        Ok(n) => Ok(n > 0),
        Err(rustix::io::Errno::INTR) => Ok(false),
        Err(e) => Err(Error::Io(io::Error::from(e))),
    }
}

impl ReadExact for SerialTransport {
    fn read_exact_timeout(&mut self, buf: &mut [u8]) -> Result<()> {
        let deadline = Instant::now() + self.timeout;
        let mut filled = 0;
        while filled < buf.len() {
            if !wait_readable(&self.fd, remaining(deadline)?)? {
                continue;
            }
            match rustix::io::read(&self.fd, &mut buf[filled..]) {
                Ok(0) => return Err(Error::Io(io::ErrorKind::UnexpectedEof.into())),
                Ok(n) => filled += n,
                Err(rustix::io::Errno::AGAIN | rustix::io::Errno::INTR) => {}
                Err(e) => return Err(Error::Io(io::Error::from(e))),
            }
        }
        Ok(())
    }
}

impl Transport for SerialTransport {
    fn send(&mut self, data: &[u8]) -> Result<()> {
        tcflush(&self.fd, QueueSelector::IFlush).map_err(|e| Error::Io(io::Error::from(e)))?;
        let deadline = Instant::now() + self.timeout;
        let mut sent = 0;
        while sent < data.len() {
            remaining(deadline)?;
            match rustix::io::write(&self.fd, &data[sent..]) {
                Ok(0) => return Err(io::Error::from(io::ErrorKind::WriteZero).into()),
                Ok(n) => sent += n,
                Err(rustix::io::Errno::AGAIN | rustix::io::Errno::INTR) => {
                    let ts =
                        Timespec::try_from(remaining(deadline)?).map_err(|_| Error::Timeout)?;
                    let mut fds = [PollFd::new(&self.fd, PollFlags::OUT)];
                    poll(&mut fds, Some(&ts)).map_err(|e| Error::Io(io::Error::from(e)))?;
                }
                Err(e) => return Err(Error::Io(io::Error::from(e))),
            }
        }
        Ok(())
    }

    fn reopen(&mut self) -> Result<()> {
        self.fd = open_serial(&self.path)?;
        Ok(())
    }

    fn timeout(&self) -> Duration {
        self.timeout
    }

    fn set_timeout(&mut self, timeout: Duration) {
        self.timeout = timeout;
    }
}

/// The display's LAN control port.
pub struct TcpTransport {
    address: SocketAddr,
    stream: TcpStream,
    timeout: Duration,
}

impl TcpTransport {
    /// Connect to `address` (`host:port`; the port defaults to 7142).
    pub fn connect(address: &str, timeout: Duration) -> Result<Self> {
        let address = resolve(address)?;
        let stream = connect(address, timeout)?;
        Ok(Self {
            address,
            stream,
            timeout,
        })
    }

    #[must_use]
    pub fn address(&self) -> SocketAddr {
        self.address
    }
}

fn resolve(address: &str) -> Result<SocketAddr> {
    let with_port = if address.parse::<SocketAddr>().is_ok() || has_port(address) {
        address.to_string()
    } else {
        format!("{address}:{LAN_PORT}")
    };
    with_port
        .to_socket_addrs()?
        .next()
        .ok_or_else(|| Error::InvalidArgument(format!("cannot resolve {address:?}")))
}

fn has_port(address: &str) -> bool {
    // host:port, but not a bare IPv6 address.
    match address.rsplit_once(':') {
        Some((host, port)) => !host.contains(':') && port.parse::<u16>().is_ok(),
        None => false,
    }
}

fn connect(address: SocketAddr, timeout: Duration) -> Result<TcpStream> {
    let stream = TcpStream::connect_timeout(&address, CONNECT_TIMEOUT.min(timeout))?;
    stream.set_read_timeout(Some(timeout))?;
    stream.set_nodelay(true)?;
    Ok(stream)
}

impl ReadExact for TcpTransport {
    fn read_exact_timeout(&mut self, buf: &mut [u8]) -> Result<()> {
        let deadline = Instant::now() + self.timeout;
        let mut filled = 0;
        while filled < buf.len() {
            self.stream.set_read_timeout(Some(remaining(deadline)?))?;
            match self.stream.read(&mut buf[filled..]) {
                Ok(0) => return Err(Error::Io(io::ErrorKind::UnexpectedEof.into())),
                Ok(n) => filled += n,
                Err(e) if e.kind() == io::ErrorKind::Interrupted => {}
                Err(e) => return Err(e.into()),
            }
        }
        Ok(())
    }
}

impl Transport for TcpTransport {
    fn send(&mut self, data: &[u8]) -> Result<()> {
        let deadline = Instant::now() + self.timeout;
        let mut unsent = data;
        while !unsent.is_empty() {
            self.stream.set_write_timeout(Some(remaining(deadline)?))?;
            match self.stream.write(unsent) {
                Ok(0) => return Err(io::Error::from(io::ErrorKind::WriteZero).into()),
                Ok(n) => unsent = &unsent[n..],
                Err(e) if e.kind() == io::ErrorKind::Interrupted => {}
                Err(e) => return Err(e.into()),
            }
        }
        Ok(())
    }

    fn reopen(&mut self) -> Result<()> {
        self.stream = connect(self.address, self.timeout)?;
        Ok(())
    }

    fn timeout(&self) -> Duration {
        self.timeout
    }

    fn set_timeout(&mut self, timeout: Duration) {
        self.timeout = timeout;
    }
}

/// Where a display is reached.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Target {
    Serial(PathBuf),
    Lan(String),
}

impl Target {
    /// `/dev/...` (or any path) is a serial port; `tcp://host[:port]` or
    /// `host[:port]` is the LAN port. This mirrors `NECPD.open`, which
    /// treats anything that parses as an IP address as LAN.
    #[must_use]
    pub fn parse(value: &str) -> Self {
        let value = value.trim();
        if let Some(rest) = value.strip_prefix("tcp://") {
            return Target::Lan(rest.trim_end_matches('/').to_string());
        }
        if value.starts_with('/') {
            Target::Serial(PathBuf::from(value))
        } else {
            Target::Lan(value.to_string())
        }
    }

    /// Open a transport to this target.
    pub fn open(&self, timeout: Duration) -> Result<Box<dyn Transport>> {
        Ok(match self {
            Target::Serial(path) => Box::new(SerialTransport::open(path, timeout)?),
            Target::Lan(address) => Box::new(TcpTransport::connect(address, timeout)?),
        })
    }
}

impl std::fmt::Display for Target {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Target::Serial(path) => write!(f, "{}", path.display()),
            Target::Lan(address) => write!(f, "tcp://{address}"),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_targets() {
        assert_eq!(
            Target::parse("/dev/ttyS0"),
            Target::Serial(PathBuf::from("/dev/ttyS0"))
        );
        assert_eq!(
            Target::parse("tcp://192.168.1.10"),
            Target::Lan("192.168.1.10".into())
        );
        assert_eq!(
            Target::parse("192.168.1.10:7142"),
            Target::Lan("192.168.1.10:7142".into())
        );
    }

    #[test]
    fn adds_the_default_port() {
        assert_eq!(resolve("127.0.0.1").unwrap().port(), LAN_PORT);
        assert_eq!(resolve("127.0.0.1:9").unwrap().port(), 9);
        assert!(!has_port("::1"));
    }
}
