//! Linux CEC ioctl layouts from linux/cec.h.

use std::fs::{self, File, OpenOptions};
use std::io;
use std::path::Path;
use std::thread;
use std::time::{Duration, Instant};

use rustix::ioctl::{self, Opcode, Updater};

use super::{Adapter, PowerStatus};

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
    paths.iter().filter_map(|path| probe(path).ok()).collect()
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
        addresses[16..23].copy_from_slice(b"Anthias");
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

pub(super) struct Message([u8; 56]);

impl Message {
    fn new(initiator: u8, opcode: u8, reply: u8) -> Self {
        let mut buf = [0; 56];
        buf[16..20].copy_from_slice(&2_u32.to_ne_bytes());
        if reply != 0 {
            buf[20..24].copy_from_slice(&1000_u32.to_ne_bytes());
        }
        buf[32] = initiator << 4; // Destination 0 is the TV.
        buf[33] = opcode;
        buf[48] = reply;
        Self(buf)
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

pub(super) fn transmit(node: &str, opcode: u8, reply: u8) -> io::Result<Message> {
    let fd = OpenOptions::new().read(true).write(true).open(node)?;
    let initiator = claim(&fd)?;
    let mut message = Message::new(initiator, opcode, reply);
    let result = request::<TRANSMIT, 56>(&fd, &mut message.0);
    clear(&fd);
    result.map(|()| message)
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
        assert_eq!([bytes[31], bytes[35], bytes[39]], [4, 3, 16]);
        assert_eq!(address_request(false)[7], 0);
    }

    #[test]
    fn builds_directed_requests_and_decodes_power_replies() {
        let mut message = Message::new(4, 0x8f, 0x90);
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
}
