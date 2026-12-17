//! Control and diagnostics for Sharp/NEC large-format displays.
//!
//! A native Rust implementation of NEC's external control protocol, as
//! used over a display's RS-232C port, its LAN control port (TCP 7142),
//! and the internal UART that links a Raspberry Pi Compute Module 3/4 in
//! the display's slot to the display itself. It covers every command of
//! NEC's Python SDK (<https://github.com/NECDisplaySolutions/necpdsdk>),
//! which served as the protocol reference; nothing here depends on it.
//!
//! - [`protocol`]: framing, check character, ASCII-hex fields.
//! - [`transport`]: serial and TCP connections.
//! - [`Monitor`]: the commands.
//! - [`opcodes`]: opcode numbers and lookup tables.
//! - [`detect`]: finding the display's UART on a Compute Module.
//! - [`diagnostics`]: one health snapshot of a display.

// Every fallible function returns `protocol::Error`, documented once
// there; repeating it on ~150 commands would add nothing.
#![allow(clippy::missing_errors_doc)]

pub mod client;
pub mod commands;
pub mod detect;
pub mod diagnostics;
pub mod opcode_names;
pub mod opcodes;
pub mod protocol;
pub mod transport;

#[cfg(test)]
pub(crate) mod testing;

pub use client::{Monitor, OpcodeValue, PowerState, TimingReport};
pub use protocol::{Error, Result};
pub use transport::{SerialTransport, Target, TcpTransport, Transport};
