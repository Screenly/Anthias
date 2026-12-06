//! Interface addresses over rtnetlink, the port of `anthias_host_agent.ifaddrs`.
//!
//! One `RTM_GETADDR` dump with `AF_UNSPEC` returns an `ifaddrmsg` per
//! address for both families. The constants are Linux uapi
//! (`linux/netlink.h`, `linux/rtnetlink.h`), a stable kernel ABI.

use std::io;
use std::net::{Ipv4Addr, Ipv6Addr};
use std::os::fd::OwnedFd;
use std::time::Duration;

use rustix::net::netlink::SocketAddrNetlink;
use rustix::net::sockopt::{Timeout, set_socket_timeout};
use rustix::net::{AddressFamily, RecvFlags, SendFlags, SocketType, bind, recv, send, socket};

const NLM_F_REQUEST: u16 = 0x001;
const NLM_F_DUMP: u16 = 0x300;
const NLMSG_ERROR: u16 = 0x2;
const NLMSG_DONE: u16 = 0x3;
const RTM_GETADDR: u16 = 22;
const IFA_ADDRESS: u16 = 1;
const IFA_LOCAL: u16 = 2;
const AF_UNSPEC: u8 = 0;
const AF_INET: u8 = 2;
const AF_INET6: u8 = 10;

const NLMSG_HDR_LEN: usize = 16;
const IFADDRMSG_LEN: usize = 8;
const RTATTR_LEN: usize = 4;
const RECV_SIZE: usize = 65536;
const TIMEOUT: Duration = Duration::from_secs(5);

/// One address as the kernel reported it, before the index is resolved.
#[derive(Debug, PartialEq, Eq)]
pub struct RawAddress {
    pub index: u32,
    pub address: String,
}

fn align(length: usize) -> usize {
    (length + 3) & !3
}

fn u16_at(data: &[u8], offset: usize) -> u16 {
    u16::from_ne_bytes([data[offset], data[offset + 1]])
}

fn u32_at(data: &[u8], offset: usize) -> u32 {
    u32::from_ne_bytes([
        data[offset],
        data[offset + 1],
        data[offset + 2],
        data[offset + 3],
    ])
}

/// `rtattr` run → `(type, value)` pairs; a malformed tail ends the run.
fn attributes(payload: &[u8]) -> Vec<(u16, &[u8])> {
    let mut out = Vec::new();
    let mut offset = 0;
    while offset + RTATTR_LEN <= payload.len() {
        let length = usize::from(u16_at(payload, offset));
        let attr_type = u16_at(payload, offset + 2);
        if length < RTATTR_LEN || offset + length > payload.len() {
            break;
        }
        out.push((attr_type, &payload[offset + RTATTR_LEN..offset + length]));
        offset += align(length);
    }
    out
}

/// IPv6 text the way glibc's `inet_ntop` writes it, which is what Python's
/// `socket.inet_ntop` returns on the host. Rust's formatting agrees except
/// for IPv4-compatible addresses (`::a.b.c.d`), which glibc prints dotted.
pub fn format_ipv6(octets: [u8; 16]) -> String {
    let address = Ipv6Addr::from(octets);
    let segments = address.segments();
    if segments[..6].iter().all(|&s| s == 0) && segments[6] != 0 {
        let v4 = Ipv4Addr::new(octets[12], octets[13], octets[14], octets[15]);
        return format!("::{v4}");
    }
    address.to_string()
}

fn parse_address(payload: &[u8]) -> Option<RawAddress> {
    if payload.len() < IFADDRMSG_LEN {
        return None;
    }
    let family = payload[0];
    let index = u32_at(payload, 4);
    let size = match family {
        AF_INET => 4,
        AF_INET6 => 16,
        _ => return None,
    };

    let mut local = None;
    let mut address = None;
    for (attr_type, value) in attributes(&payload[IFADDRMSG_LEN..]) {
        match attr_type {
            IFA_LOCAL => local = Some(value),
            IFA_ADDRESS => address = Some(value),
            _ => {}
        }
    }
    // On a point-to-point link IFA_ADDRESS is the peer and IFA_LOCAL is
    // ours. Python's `raw_local or raw_address` also skips an empty IFA_LOCAL.
    let raw = local.filter(|v| !v.is_empty()).or(address)?;
    if raw.len() != size {
        return None;
    }
    let address = if size == 4 {
        Ipv4Addr::new(raw[0], raw[1], raw[2], raw[3]).to_string()
    } else {
        let mut octets = [0u8; 16];
        octets.copy_from_slice(raw);
        format_ipv6(octets)
    };
    Some(RawAddress { index, address })
}

/// `parse_dump`: one datagram → addresses plus a "dump finished" flag.
pub fn parse_dump(data: &[u8]) -> io::Result<(Vec<RawAddress>, bool)> {
    let mut addresses = Vec::new();
    let mut offset = 0;
    while offset + NLMSG_HDR_LEN <= data.len() {
        let msg_len = u32_at(data, offset) as usize;
        let msg_type = u16_at(data, offset + 4);
        if msg_len < NLMSG_HDR_LEN || offset + msg_len > data.len() {
            break;
        }
        let body = &data[offset + NLMSG_HDR_LEN..offset + msg_len];
        if msg_type == NLMSG_DONE {
            return Ok((addresses, true));
        }
        if msg_type == NLMSG_ERROR {
            if body.len() < 4 {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    "truncated netlink error message",
                ));
            }
            let error = i32::from_ne_bytes([body[0], body[1], body[2], body[3]]);
            if error == 0 {
                return Ok((addresses, true));
            }
            return Err(io::Error::from_raw_os_error(-error));
        }
        if let Some(parsed) = parse_address(body) {
            addresses.push(parsed);
        }
        offset += align(msg_len);
    }
    Ok((addresses, false))
}

fn dump_request() -> Vec<u8> {
    let total = NLMSG_HDR_LEN + IFADDRMSG_LEN;
    let mut request = Vec::with_capacity(total);
    request.extend_from_slice(&u32::try_from(total).unwrap_or(u32::MAX).to_ne_bytes());
    request.extend_from_slice(&RTM_GETADDR.to_ne_bytes());
    request.extend_from_slice(&(NLM_F_REQUEST | NLM_F_DUMP).to_ne_bytes());
    request.extend_from_slice(&1u32.to_ne_bytes());
    request.extend_from_slice(&0u32.to_ne_bytes());
    request.extend_from_slice(&[AF_UNSPEC, 0, 0, 0]);
    request.extend_from_slice(&0u32.to_ne_bytes());
    request
}

fn open_socket() -> io::Result<OwnedFd> {
    let sock = socket(AddressFamily::NETLINK, SocketType::RAW, None)?;
    set_socket_timeout(&sock, Timeout::Recv, Some(TIMEOUT))?;
    set_socket_timeout(&sock, Timeout::Send, Some(TIMEOUT))?;
    bind(&sock, &SocketAddrNetlink::new(0, 0))?;
    Ok(sock)
}

/// `interface_addresses`: interface name → addresses, interfaces in the
/// order the dump first mentions them and addresses in dump order.
pub fn interface_addresses() -> io::Result<Vec<(String, Vec<String>)>> {
    let sock = open_socket()?;
    send(&sock, &dump_request(), SendFlags::empty())?;

    let mut result: Vec<(String, Vec<String>)> = Vec::new();
    let mut buffer = vec![0u8; RECV_SIZE];
    loop {
        let (received, _) = recv(&sock, &mut buffer[..], RecvFlags::empty())?;
        if received == 0 {
            break;
        }
        let (addresses, done) = parse_dump(&buffer[..received.min(RECV_SIZE)])?;
        for RawAddress { index, address } in addresses {
            // The interface can go away between the dump and the lookup.
            let Ok(name) = rustix::net::netdevice::index_to_name(&sock, index) else {
                continue;
            };
            match result.iter_mut().find(|(n, _)| *n == name) {
                Some((_, list)) => list.push(address),
                None => result.push((name, vec![address])),
            }
        }
        if done {
            break;
        }
    }
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn attr(attr_type: u16, value: &[u8]) -> Vec<u8> {
        let mut out = Vec::new();
        out.extend_from_slice(
            &u16::try_from(RTATTR_LEN + value.len())
                .unwrap()
                .to_ne_bytes(),
        );
        out.extend_from_slice(&attr_type.to_ne_bytes());
        out.extend_from_slice(value);
        out.resize(align(out.len()), 0);
        out
    }

    fn message(msg_type: u16, body: &[u8]) -> Vec<u8> {
        let mut out = Vec::new();
        out.extend_from_slice(
            &u32::try_from(NLMSG_HDR_LEN + body.len())
                .unwrap()
                .to_ne_bytes(),
        );
        out.extend_from_slice(&msg_type.to_ne_bytes());
        out.extend_from_slice(&[0, 0, 0, 0, 0, 0, 0, 0, 0, 0]);
        out.extend_from_slice(body);
        out.resize(align(out.len()), 0);
        out
    }

    fn ifaddr(family: u8, index: u32, attrs: &[Vec<u8>]) -> Vec<u8> {
        let mut body = vec![family, 24, 0, 0];
        body.extend_from_slice(&index.to_ne_bytes());
        for a in attrs {
            body.extend_from_slice(a);
        }
        message(20, &body)
    }

    #[test]
    fn parses_both_families_and_prefers_local() {
        let mut data = ifaddr(
            AF_INET,
            2,
            &[
                attr(IFA_ADDRESS, &[10, 0, 0, 2]),
                attr(IFA_LOCAL, &[10, 0, 0, 1]),
            ],
        );
        let mut v6 = [0u8; 16];
        v6[0] = 0xfe;
        v6[1] = 0x80;
        v6[15] = 1;
        data.extend(ifaddr(AF_INET6, 3, &[attr(IFA_ADDRESS, &v6)]));
        data.extend(message(NLMSG_DONE, &[0, 0, 0, 0]));
        let (addresses, done) = parse_dump(&data).unwrap();
        assert!(done);
        assert_eq!(
            addresses,
            vec![
                RawAddress {
                    index: 2,
                    address: "10.0.0.1".to_owned()
                },
                RawAddress {
                    index: 3,
                    address: "fe80::1".to_owned()
                },
            ]
        );
    }

    #[test]
    fn skips_bad_entries_and_reports_errors() {
        let data = ifaddr(AF_INET, 2, &[attr(IFA_ADDRESS, &[10, 0, 0])]);
        assert_eq!(parse_dump(&data).unwrap(), (vec![], false));
        let err = parse_dump(&message(NLMSG_ERROR, &(-13i32).to_ne_bytes())).unwrap_err();
        assert_eq!(err.raw_os_error(), Some(13));
        assert!(parse_dump(&message(NLMSG_ERROR, &[])).is_err());
        assert_eq!(
            parse_dump(&message(NLMSG_ERROR, &0i32.to_ne_bytes())).unwrap(),
            (vec![], true)
        );
    }

    #[test]
    fn ipv6_text_matches_glibc() {
        let mut compat = [0u8; 16];
        compat[12..].copy_from_slice(&[1, 2, 3, 4]);
        assert_eq!(format_ipv6(compat), "::1.2.3.4");
        let mut mapped = [0u8; 16];
        mapped[10] = 0xff;
        mapped[11] = 0xff;
        mapped[12..].copy_from_slice(&[1, 2, 3, 4]);
        assert_eq!(format_ipv6(mapped), "::ffff:1.2.3.4");
        let mut loopback = [0u8; 16];
        loopback[15] = 1;
        assert_eq!(format_ipv6(loopback), "::1");
        assert_eq!(
            format_ipv6("2001:db8:0:1:0:0:0:1".parse::<Ipv6Addr>().unwrap().octets()),
            "2001:db8:0:1::1"
        );
    }
}
