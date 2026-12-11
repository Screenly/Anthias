//! A minimal RESP2 client: the handful of commands the agent sends
//! (SET, RPUSH, EXPIRE, SUBSCRIBE) over a plain TCP socket to the local
//! Redis. Small enough to read in one sitting, which is the point for a
//! process that runs on the host outside the container sandbox.

use std::io::{self, BufRead, BufReader, Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::time::Duration;

const CONNECT_TIMEOUT: Duration = Duration::from_secs(5);
const COMMAND_TIMEOUT: Duration = Duration::from_secs(10);

/// Anything larger than this on the wire is treated as a protocol error.
/// Redis caps a bulk string at 512 MB; nothing the agent reads comes close
/// to this smaller cap, and it keeps a hostile publisher on the local Redis
/// from making the agent allocate without bound.
const MAX_BULK_BYTES: usize = 64 * 1024 * 1024;
const MAX_ARRAY_ITEMS: usize = 1024;
const MAX_LINE_BYTES: usize = 64 * 1024;

#[derive(Debug, PartialEq, Eq)]
pub enum Value {
    Simple(Vec<u8>),
    Int(i64),
    Bulk(Option<Vec<u8>>),
    Array(Option<Vec<Value>>),
}

pub struct Connection {
    reader: BufReader<TcpStream>,
    writer: TcpStream,
}

fn protocol_error(message: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message.to_owned())
}

impl Connection {
    pub fn connect(address: SocketAddr) -> io::Result<Self> {
        Self::connect_with_timeouts(address, CONNECT_TIMEOUT, COMMAND_TIMEOUT)
    }

    /// For a caller that can't wait the default timeouts out: the Sentry
    /// throttle, which runs inline before an event is sent.
    pub fn connect_with_timeout(address: SocketAddr, timeout: Duration) -> io::Result<Self> {
        Self::connect_with_timeouts(address, timeout, timeout)
    }

    fn connect_with_timeouts(
        address: SocketAddr,
        connect_timeout: Duration,
        command_timeout: Duration,
    ) -> io::Result<Self> {
        let stream = TcpStream::connect_timeout(&address, connect_timeout)?;
        stream.set_nodelay(true)?;
        stream.set_read_timeout(Some(command_timeout))?;
        stream.set_write_timeout(Some(command_timeout))?;
        let writer = stream.try_clone()?;
        Ok(Self {
            reader: BufReader::new(stream),
            writer,
        })
    }

    /// Run one command and return its reply; a Redis error reply is an `Err`.
    pub fn command(&mut self, args: &[&[u8]]) -> io::Result<Value> {
        self.send(args)?;
        self.read_value()
    }

    pub fn set(&mut self, key: &str, value: &str) -> io::Result<()> {
        self.command(&[b"SET", key.as_bytes(), value.as_bytes()])
            .map(drop)
    }

    pub fn send(&mut self, args: &[&[u8]]) -> io::Result<()> {
        let mut buffer = format!("*{}\r\n", args.len()).into_bytes();
        for arg in args {
            buffer.extend_from_slice(format!("${}\r\n", arg.len()).as_bytes());
            buffer.extend_from_slice(arg);
            buffer.extend_from_slice(b"\r\n");
        }
        self.writer.write_all(&buffer)
    }

    /// Subscribe and switch to blocking reads for the pub/sub stream.
    pub fn subscribe(mut self, channel: &str) -> io::Result<Subscription> {
        self.send(&[b"SUBSCRIBE", channel.as_bytes()])?;
        match self.read_value()? {
            Value::Array(Some(items))
                if items.first() == Some(&Value::Bulk(Some(b"subscribe".to_vec()))) => {}
            other => {
                return Err(protocol_error(&format!(
                    "unexpected SUBSCRIBE reply: {other:?}"
                )));
            }
        }
        // Messages arrive whenever someone publishes; wait for them forever.
        // A dead Redis shows up as EOF or a reset, which ends the read.
        self.reader.get_ref().set_read_timeout(None)?;
        Ok(Subscription { connection: self })
    }

    fn read_line(&mut self) -> io::Result<Vec<u8>> {
        let mut line = Vec::new();
        let read = (&mut self.reader)
            .take(MAX_LINE_BYTES as u64)
            .read_until(b'\n', &mut line)?;
        if read == 0 {
            return Err(io::Error::new(
                io::ErrorKind::UnexpectedEof,
                "redis closed the connection",
            ));
        }
        if !line.ends_with(b"\r\n") {
            return Err(protocol_error("malformed reply line"));
        }
        line.truncate(line.len() - 2);
        Ok(line)
    }

    fn read_length(line: &[u8], limit: usize) -> io::Result<Option<usize>> {
        let text = std::str::from_utf8(line).map_err(|_| protocol_error("bad length"))?;
        let length: i64 = text.parse().map_err(|_| protocol_error("bad length"))?;
        if length < 0 {
            return Ok(None);
        }
        let length = usize::try_from(length).map_err(|_| protocol_error("bad length"))?;
        if length > limit {
            return Err(protocol_error("reply too large"));
        }
        Ok(Some(length))
    }

    pub fn read_value(&mut self) -> io::Result<Value> {
        let line = self.read_line()?;
        let (&kind, rest) = line
            .split_first()
            .ok_or_else(|| protocol_error("empty reply"))?;
        match kind {
            b'+' => Ok(Value::Simple(rest.to_vec())),
            b'-' => Err(io::Error::other(format!(
                "redis error: {}",
                String::from_utf8_lossy(rest)
            ))),
            b':' => std::str::from_utf8(rest)
                .ok()
                .and_then(|s| s.parse().ok())
                .map(Value::Int)
                .ok_or_else(|| protocol_error("bad integer")),
            b'$' => match Self::read_length(rest, MAX_BULK_BYTES)? {
                None => Ok(Value::Bulk(None)),
                Some(length) => {
                    let mut data = vec![0u8; length + 2];
                    self.reader.read_exact(&mut data)?;
                    if !data.ends_with(b"\r\n") {
                        return Err(protocol_error("malformed bulk string"));
                    }
                    data.truncate(length);
                    Ok(Value::Bulk(Some(data)))
                }
            },
            b'*' => match Self::read_length(rest, MAX_ARRAY_ITEMS)? {
                None => Ok(Value::Array(None)),
                Some(count) => (0..count)
                    .map(|_| self.read_value())
                    .collect::<io::Result<_>>()
                    .map(|v| Value::Array(Some(v))),
            },
            _ => Err(protocol_error("unknown reply type")),
        }
    }
}

pub struct Subscription {
    connection: Connection,
}

impl Subscription {
    /// The next `message` payload. Other pub/sub frames (subscribe
    /// confirmations, pongs) come back as `None`.
    pub fn next_message(&mut self, channel: &str) -> io::Result<Option<Vec<u8>>> {
        let Value::Array(Some(mut items)) = self.connection.read_value()? else {
            return Ok(None);
        };
        if items.len() == 3
            && items[0] == Value::Bulk(Some(b"message".to_vec()))
            && items[1] == Value::Bulk(Some(channel.as_bytes().to_vec()))
            && let Value::Bulk(Some(data)) = items.swap_remove(2)
        {
            return Ok(Some(data));
        }
        Ok(None)
    }
}
