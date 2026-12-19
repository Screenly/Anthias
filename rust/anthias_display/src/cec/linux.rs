//! Linux CEC ioctl layouts from linux/cec.h.

use std::collections::HashSet;
use std::fs::{self, File, OpenOptions};
use std::io;
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::sync::mpsc;
use std::thread;
use std::time::{Duration, Instant};

use rustix::ioctl::{self, Opcode, Updater};

use super::{Adapter, Frame, OSD_NAME, PowerStatus};

const CAPS: Opcode = ioctl::opcode::read_write::<[u8; 76]>(b'a', 0);
const PHYSICAL_ADDRESS: Opcode = ioctl::opcode::read::<[u8; 2]>(b'a', 1);
const GET_ADDRESSES: Opcode = ioctl::opcode::read::<[u8; 92]>(b'a', 3);
const SET_ADDRESSES: Opcode = ioctl::opcode::read_write::<[u8; 92]>(b'a', 4);
const TRANSMIT: Opcode = ioctl::opcode::read_write::<[u8; 56]>(b'a', 5);
const CONNECTOR_INFO: Opcode = ioctl::opcode::read::<[u8; 68]>(b'a', 10);

#[allow(unsafe_code)]
fn request<const OP: Opcode, const N: usize>(fd: &File, bytes: &mut [u8; N]) -> io::Result<()> {
    // SAFETY: Callers pair each CEC opcode with the corresponding UAPI
    // struct size. The kernel copies bytes, and all byte patterns are valid.
    unsafe { ioctl::ioctl(fd, Updater::<OP, _>::new(bytes))? };
    Ok(())
}

fn c_string(bytes: &[u8]) -> String {
    let end = bytes.iter().position(|b| *b == 0).unwrap_or(bytes.len());
    String::from_utf8_lossy(&bytes[..end]).into_owned()
}

fn probe(node: &Path) -> io::Result<Adapter> {
    let fd = OpenOptions::new().read(true).write(true).open(node)?;
    let mut caps = [0; 76];
    request::<CAPS, 76>(&fd, &mut caps)?;
    let capabilities = u32::from_ne_bytes(caps[68..72].try_into().unwrap());
    let mut address = [0; 2];
    request::<PHYSICAL_ADDRESS, 2>(&fd, &mut address)?;
    let mut connector = [0; 68];
    let (drm_card, drm_connector_id) = if capabilities & 0x100 != 0
        && request::<CONNECTOR_INFO, 68>(&fd, &mut connector).is_ok()
        && u32::from_ne_bytes(connector[..4].try_into().unwrap()) != 0
    {
        (
            Some(u32::from_ne_bytes(connector[4..8].try_into().unwrap())),
            Some(u32::from_ne_bytes(connector[8..12].try_into().unwrap())),
        )
    } else {
        (None, None)
    };
    Ok(Adapter {
        node: node.to_string_lossy().into_owned(),
        driver: c_string(&caps[..32]),
        name: c_string(&caps[32..64]),
        capabilities,
        physical_address: u16::from_ne_bytes(address),
        drm_card,
        drm_connector_id,
    })
}

pub(super) fn adapters() -> Vec<Adapter> {
    let Ok(devices) = fs::read_dir("/dev") else {
        return Vec::new();
    };
    let mut paths: Vec<_> = devices
        .filter_map(Result::ok)
        .filter(|entry| entry.file_name().as_encoded_bytes().starts_with(b"cec"))
        .map(|entry| entry.path())
        .collect();
    paths.sort_unstable();
    probe_all(&paths, probe, &PROBING, PROBE_TIMEOUT)
}

/// How long the adapter probes may take together. They only read driver
/// state, so a healthy adapter answers at once; a wedged driver must not
/// hold up the viewer, which enumerates adapters before every query.
const PROBE_TIMEOUT: Duration = Duration::from_secs(2);

/// Nodes whose probe is still stuck in the kernel. Not probed again until
/// it returns, so a wedged adapter costs one parked thread, not one per call.
static PROBING: Mutex<Option<HashSet<PathBuf>>> = Mutex::new(None);

/// Probe every node on its own thread and keep the adapters that answered
/// within `timeout`. A node that did not answer is left out (and skipped
/// while its probe is still running).
fn probe_all(
    paths: &[PathBuf],
    probe: fn(&Path) -> io::Result<Adapter>,
    probing: &'static Mutex<Option<HashSet<PathBuf>>>,
    timeout: Duration,
) -> Vec<Adapter> {
    let deadline = Instant::now() + timeout;
    let mut pending = Vec::new();
    for path in paths {
        {
            let mut stuck = probing
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner);
            if !stuck.get_or_insert_with(HashSet::new).insert(path.clone()) {
                continue;
            }
        }
        let (tx, rx) = mpsc::channel();
        let node = path.clone();
        let spawned = thread::Builder::new()
            .name("cec-probe".into())
            .spawn(move || {
                let result = probe(&node);
                probing
                    .lock()
                    .unwrap_or_else(std::sync::PoisonError::into_inner)
                    .get_or_insert_with(HashSet::new)
                    .remove(&node);
                let _ = tx.send(result);
            });
        if spawned.is_err() {
            probing
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner)
                .get_or_insert_with(HashSet::new)
                .remove(path);
            continue;
        }
        pending.push(rx);
    }
    pending
        .into_iter()
        .filter_map(|rx| {
            let left = deadline.saturating_duration_since(Instant::now());
            rx.recv_timeout(left).ok()?.ok()
        })
        .collect()
}

/// `struct cec_log_addrs` (`linux/cec.h`), 92 bytes: `log_addr[4]` at 0,
/// `log_addr_mask` at 4, `cec_version` 6, `num_log_addrs` 7, `vendor_id` 8,
/// `flags` 12, `osd_name[15]` 16, then the byte arrays
/// `primary_device_type[4]` at 31, `log_addr_type[4]` at 35 and
/// `all_device_types[4]` at 39. They need no alignment, so there is no
/// padding after the 15-byte name (checked with `offsetof` against the
/// kernel header).
fn address_request(claim: bool) -> [u8; 92] {
    let mut addresses = [0; 92];
    addresses[..4].fill(0xff);
    addresses[8..12].fill(0xff); // No vendor ID.
    if claim {
        addresses[6] = 5; // CEC 1.4
        addresses[7] = 1; // One logical address.
        addresses[16..16 + OSD_NAME.len()].copy_from_slice(OSD_NAME);
        // The three fields use different enums. Claim playback so the TV
        // does not treat Anthias as an audio system and mute its speakers.
        addresses[31] = 4; // Primary device type: playback.
        addresses[35] = 3; // Logical address type: playback.
        addresses[39] = 0x10; // All device types: playback.
    }
    addresses
}

fn clear(fd: &File) {
    let _ = request::<SET_ADDRESSES, 92>(fd, &mut address_request(false));
}

fn claim(fd: &File) -> io::Result<u8> {
    claim_with(
        |claim| request::<SET_ADDRESSES, 92>(fd, &mut address_request(claim)),
        || {
            let mut addresses = [0; 92];
            request::<GET_ADDRESSES, 92>(fd, &mut addresses).ok()?;
            ((addresses[4] != 0 || addresses[5] != 0) && addresses[7] != 0 && addresses[0] != 0xff)
                .then_some(addresses[0])
        },
        Duration::from_secs(2),
    )
}

fn claim_with(
    mut configure: impl FnMut(bool) -> io::Result<()>,
    mut current_address: impl FnMut() -> Option<u8>,
    timeout: Duration,
) -> io::Result<u8> {
    // An earlier process can leave an address configured and cause EBUSY.
    let _ = configure(false);
    configure(true)?;
    let deadline = Instant::now() + timeout;
    while Instant::now() < deadline {
        if let Some(address) = current_address() {
            return Ok(address);
        }
        thread::sleep(Duration::from_millis(20));
    }
    Err(io::Error::new(
        io::ErrorKind::TimedOut,
        "CEC logical address was not claimed",
    ))
}

#[derive(Debug)]
pub(super) struct Message([u8; 56]);

/// Operand bytes that fit in a `cec_msg` after the header and opcode.
const MAX_OPERANDS: usize = 14;

impl Message {
    /// `struct cec_msg`: `len` at 16, `timeout` 20, `msg[16]` at 32
    /// (header, opcode, operands), `reply` 48, `rx_status` 49,
    /// `tx_status` 50.
    fn new(initiator: u8, frame: &Frame) -> io::Result<Self> {
        if frame.operands.len() > MAX_OPERANDS || frame.destination > 0xf {
            return Err(io::ErrorKind::InvalidInput.into());
        }
        let mut buf = [0; 56];
        let length = 2 + frame.operands.len();
        buf[16..20].copy_from_slice(&u32::try_from(length).unwrap().to_ne_bytes());
        if frame.reply != 0 {
            buf[20..24].copy_from_slice(&1000_u32.to_ne_bytes());
        }
        buf[32] = initiator << 4 | frame.destination;
        buf[33] = frame.opcode;
        buf[34..32 + length].copy_from_slice(&frame.operands);
        buf[48] = frame.reply;
        Ok(Self(buf))
    }

    pub(super) fn acknowledged(&self) -> bool {
        self.0[50] & 1 != 0
    }

    pub(super) fn power_status(&self) -> PowerStatus {
        let length = u32::from_ne_bytes(self.0[16..20].try_into().unwrap());
        if !self.acknowledged() || self.0[49] & 1 == 0 || length < 3 {
            return PowerStatus::NoPeer;
        }
        match self.0[34] {
            0 => PowerStatus::On,
            1 => PowerStatus::Standby,
            2 | 3 => PowerStatus::Transitioning,
            _ => PowerStatus::Unknown,
        }
    }
}

/// Sends `frames` in order under one claim. Stops at the first failed
/// transmit. Its error is returned when nothing was sent, and always
/// for a timeout: a stalled transmit fails the whole command, as it
/// does for power, rather than counting as a refused frame. Any other
/// later failure keeps the results of the frames already sent.
pub(super) fn transmit(node: &str, frames: &[Frame]) -> io::Result<Vec<Message>> {
    let fd = OpenOptions::new().read(true).write(true).open(node)?;
    let initiator = claim(&fd)?;
    let result = send_all(initiator, frames, |message| {
        request::<TRANSMIT, 56>(&fd, &mut message.0)
    });
    clear(&fd);
    result
}

fn send_all(
    initiator: u8,
    frames: &[Frame],
    mut transmit_one: impl FnMut(&mut Message) -> io::Result<()>,
) -> io::Result<Vec<Message>> {
    let mut sent = Vec::with_capacity(frames.len());
    for frame in frames {
        let outcome = Message::new(initiator, frame).and_then(|mut message| {
            transmit_one(&mut message)?;
            Ok(message)
        });
        match outcome {
            Ok(message) => sent.push(message),
            Err(err) if sent.is_empty() || err.kind() == io::ErrorKind::TimedOut => {
                return Err(err);
            }
            Err(_) => break,
        }
    }
    Ok(sent)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ioctl_numbers_match_supported_linux_targets() {
        assert_eq!(
            [
                CAPS,
                PHYSICAL_ADDRESS,
                GET_ADDRESSES,
                SET_ADDRESSES,
                TRANSMIT,
                CONNECTOR_INFO
            ],
            [
                0xc04c_6100,
                0x8002_6101,
                0x805c_6103,
                0xc05c_6104,
                0xc038_6105,
                0x8044_610a
            ],
        );
    }

    fn fake_adapter(path: &Path) -> Adapter {
        Adapter {
            node: path.to_string_lossy().into_owned(),
            driver: String::new(),
            name: String::new(),
            capabilities: 0,
            physical_address: 0x1000,
            drm_card: None,
            drm_connector_id: None,
        }
    }

    #[test]
    fn a_wedged_probe_is_left_out_and_not_stacked() {
        static PROBING: Mutex<Option<HashSet<PathBuf>>> = Mutex::new(None);
        static RELEASE: Mutex<bool> = Mutex::new(false);
        fn probe(path: &Path) -> io::Result<Adapter> {
            if path.ends_with("cec1") {
                while !*RELEASE.lock().unwrap() {
                    thread::sleep(Duration::from_millis(5));
                }
            }
            if path.ends_with("cec2") {
                return Err(io::ErrorKind::NotFound.into());
            }
            Ok(fake_adapter(path))
        }
        let paths: Vec<PathBuf> = ["/dev/cec0", "/dev/cec1", "/dev/cec2"]
            .into_iter()
            .map(PathBuf::from)
            .collect();
        let started = Instant::now();
        let found = probe_all(&paths, probe, &PROBING, Duration::from_millis(100));
        assert!(started.elapsed() < Duration::from_secs(2));
        let nodes: Vec<_> = found.iter().map(|a| a.node.as_str()).collect();
        assert_eq!(nodes, ["/dev/cec0"]);
        // Still stuck: skipped rather than given a second thread.
        assert!(
            PROBING
                .lock()
                .unwrap()
                .as_ref()
                .unwrap()
                .contains(Path::new("/dev/cec1"))
        );
        let again = probe_all(&paths, probe, &PROBING, Duration::from_millis(100));
        assert_eq!(again.len(), 1);
        *RELEASE.lock().unwrap() = true;
        let deadline = Instant::now() + Duration::from_secs(2);
        while PROBING
            .lock()
            .unwrap()
            .as_ref()
            .is_some_and(|s| !s.is_empty())
        {
            assert!(Instant::now() < deadline, "the stuck probe never finished");
            thread::sleep(Duration::from_millis(5));
        }
        assert_eq!(
            probe_all(&paths, probe, &PROBING, Duration::from_secs(1)).len(),
            2
        );
    }

    #[test]
    fn clears_stale_registration_before_claiming() {
        let mut calls = Vec::new();
        let address = claim_with(
            |claim| {
                calls.push(claim);
                Ok(())
            },
            || Some(4),
            Duration::from_secs(1),
        )
        .unwrap();
        assert_eq!(calls, [false, true]);
        assert_eq!(address, 4);
    }

    #[test]
    fn there_is_no_unregistered_fallback_on_timeout() {
        let error = claim_with(|_| Ok(()), || None, Duration::from_millis(10)).unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::TimedOut);
    }

    #[test]
    fn claims_a_playback_device() {
        let bytes = address_request(true);
        assert_eq!(&bytes[..8], &[255, 255, 255, 255, 0, 0, 5, 1]);
        assert_eq!(&bytes[16..23], b"Anthias");
        assert_eq!(bytes[23], 0);
        assert_eq!([bytes[31], bytes[35], bytes[39]], [4, 3, 16]);
        assert_eq!(address_request(false)[7], 0);
    }

    #[test]
    fn builds_directed_requests_and_decodes_power_replies() {
        let frame = Frame {
            destination: 0,
            opcode: 0x8f,
            operands: Vec::new(),
            reply: 0x90,
        };
        let mut message = Message::new(4, &frame).unwrap();
        assert_eq!(u32::from_ne_bytes(message.0[16..20].try_into().unwrap()), 2);
        assert_eq!(
            u32::from_ne_bytes(message.0[20..24].try_into().unwrap()),
            1000
        );
        assert_eq!(&message.0[32..34], &[0x40, 0x8f]);
        assert_eq!(message.0[48], 0x90);
        assert_eq!(message.power_status(), PowerStatus::NoPeer);
        message.0[16..20].copy_from_slice(&3_u32.to_ne_bytes());
        message.0[49] = 1;
        message.0[50] = 1;
        for (value, state) in [
            (0, PowerStatus::On),
            (1, PowerStatus::Standby),
            (2, PowerStatus::Transitioning),
            (3, PowerStatus::Transitioning),
            (4, PowerStatus::Unknown),
        ] {
            message.0[34] = value;
            assert_eq!(message.power_status(), state);
        }
        message.0[50] = 0x24; // NACK / maximum retries.
        assert_eq!(message.power_status(), PowerStatus::NoPeer);
    }

    fn frame(destination: u8, opcode: u8, operands: &[u8]) -> Frame {
        Frame {
            destination,
            opcode,
            operands: operands.to_vec(),
            reply: 0,
        }
    }

    #[test]
    fn builds_messages_with_operands() {
        let message = Message::new(4, &frame(0, 0x47, b"Anthias")).unwrap();
        assert_eq!(u32::from_ne_bytes(message.0[16..20].try_into().unwrap()), 9);
        assert_eq!(u32::from_ne_bytes(message.0[20..24].try_into().unwrap()), 0);
        assert_eq!(&message.0[32..41], b"\x40\x47Anthias");
        assert_eq!(message.0[41], 0);
        assert_eq!(message.0[48], 0);

        let message = Message::new(4, &frame(5, 0x44, &[0x41])).unwrap();
        assert_eq!(&message.0[32..35], &[0x45, 0x44, 0x41]);

        // <Active Source> is broadcast with the physical address 2.1.0.0.
        let message = Message::new(4, &frame(0xf, 0x82, &[0x21, 0x00])).unwrap();
        assert_eq!(&message.0[32..36], &[0x4f, 0x82, 0x21, 0x00]);
        assert_eq!(u32::from_ne_bytes(message.0[16..20].try_into().unwrap()), 4);
    }

    #[test]
    fn rejects_oversized_or_misaddressed_frames() {
        for bad in [frame(0, 0x47, &[b'x'; 15]), frame(16, 0x04, &[])] {
            let err = Message::new(4, &bad).err().unwrap();
            assert_eq!(err.kind(), io::ErrorKind::InvalidInput);
        }
        assert!(Message::new(4, &frame(0, 0x47, &[b'x'; 14])).is_ok());
    }

    #[test]
    fn a_later_failure_keeps_what_was_sent() {
        let frames = [
            frame(0, 0x04, &[]),
            frame(0, 0x47, b"Anthias"),
            frame(0, 0x36, &[]),
        ];
        let mut calls = 0;
        let sent = send_all(4, &frames, |message| {
            calls += 1;
            if message.0[33] == 0x47 {
                return Err(io::ErrorKind::Other.into());
            }
            message.0[50] = 1;
            Ok(())
        })
        .unwrap();
        assert_eq!(calls, 2, "frames after a failure are not sent");
        assert_eq!(sent.len(), 1);
        assert!(sent[0].acknowledged());

        let err = send_all(4, &frames, |_| Err(io::ErrorKind::TimedOut.into())).unwrap_err();
        assert_eq!(err.kind(), io::ErrorKind::TimedOut);
    }

    #[test]
    fn a_later_timeout_fails_the_whole_command() {
        // An acknowledged key press whose release timed out must not be
        // reported as delivered.
        let frames = [frame(5, 0x44, &[0x41]), frame(5, 0x45, &[])];
        let err = send_all(4, &frames, |message| {
            if message.0[33] == 0x45 {
                return Err(io::ErrorKind::TimedOut.into());
            }
            message.0[50] = 1;
            Ok(())
        })
        .unwrap_err();
        assert_eq!(err.kind(), io::ErrorKind::TimedOut);
    }
}
