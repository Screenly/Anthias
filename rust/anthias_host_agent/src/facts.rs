//! Host facts published at startup: board subtype, device model, `MemTotal`.
//!
//! Mirrors `anthias_common.device_helper` (`sanitize_firmware_string`,
//! `read_firmware_file`, `read_device_tree_model`,
//! `read_device_tree_compatibles`, `detect_board_subtype`) and
//! `detect_total_mem_kb` from the Python agent. The containers keep using
//! the Python versions, so the two must agree; the contract check compares
//! what each agent writes to Redis.

use std::fs::File;
use std::io::Read;
use std::path::Path;

use crate::py;

const MAX_FIRMWARE_STRING_LEN: usize = 128;
const MAX_FIRMWARE_READ_BYTES: u64 = 4096;
const MAX_DEVICE_TREE_COMPATIBLES: usize = 16;

const DEVICE_TREE_MODEL: &str = "/proc/device-tree/model";
const DEVICE_TREE_COMPATIBLE: &str = "/proc/device-tree/compatible";
const MEMINFO: &str = "/proc/meminfo";

/// `SoC` `compatible` entry → board subtype (`_SOC_COMPATIBLE_SUBTYPES`).
const SOC_COMPATIBLE_SUBTYPES: &[(&str, &str)] = &[("rockchip,rk3566", "rk3566")];

/// `sanitize_firmware_string`: cut at the first NUL, fold whitespace, drop
/// unprintable characters, collapse runs of spaces and cap the length.
pub fn sanitize_firmware_string(value: &str) -> String {
    let head = value.split('\0').next().unwrap_or_default();
    let printable: String = head
        .chars()
        .map(|c| if py::is_space(c) { ' ' } else { c })
        .filter(|&c| py::is_printable(c))
        .collect();
    let joined = printable
        .split(' ')
        .filter(|w| !w.is_empty())
        .collect::<Vec<_>>()
        .join(" ");
    joined.chars().take(MAX_FIRMWARE_STRING_LEN).collect()
}

/// At most 4 KiB of a firmware file, decoded like Python's
/// `bytes.decode('utf-8', 'replace')`. `None` when it can't be read.
fn read_bounded(path: &Path) -> Option<String> {
    let mut raw = Vec::new();
    File::open(path)
        .and_then(|f| f.take(MAX_FIRMWARE_READ_BYTES).read_to_end(&mut raw))
        .ok()?;
    Some(String::from_utf8_lossy(&raw).into_owned())
}

/// `read_firmware_file`.
pub fn read_firmware_file(path: &Path) -> String {
    read_bounded(path).map_or_else(String::new, |raw| sanitize_firmware_string(&raw))
}

/// `read_device_tree_model`.
pub fn device_tree_model() -> String {
    read_firmware_file(Path::new(DEVICE_TREE_MODEL))
}

/// `read_device_tree_compatibles`.
fn device_tree_compatibles() -> Vec<String> {
    let Some(raw) = read_bounded(Path::new(DEVICE_TREE_COMPATIBLE)) else {
        return Vec::new();
    };
    raw.split('\0')
        .map(sanitize_firmware_string)
        .filter(|entry| !entry.is_empty())
        .take(MAX_DEVICE_TREE_COMPATIBLES)
        .collect()
}

/// `detect_board_subtype`, with `''` for "no known subtype".
pub fn board_subtype() -> String {
    board_subtype_from(&device_tree_model(), device_tree_compatibles)
}

fn board_subtype_from(model: &str, compatibles: impl FnOnce() -> Vec<String>) -> String {
    if model.to_lowercase().contains("rock pi 4") {
        return "rockpi4".to_owned();
    }
    for compatible in compatibles() {
        if let Some((_, subtype)) = SOC_COMPATIBLE_SUBTYPES
            .iter()
            .find(|(c, _)| *c == compatible)
        {
            return (*subtype).to_owned();
        }
    }
    String::new()
}

/// `detect_total_mem_kb`: `MemTotal` from `/proc/meminfo`, in KiB.
pub fn total_mem_kb() -> Option<i64> {
    parse_meminfo(&std::fs::read_to_string(MEMINFO).ok()?)
}

fn parse_meminfo(meminfo: &str) -> Option<i64> {
    // Like the Python loop: a MemTotal line without a value is skipped, the
    // first one with a value decides, parseable or not.
    meminfo
        .lines()
        .filter(|line| line.starts_with("MemTotal:"))
        .find_map(|line| line.split(py::is_space).filter(|p| !p.is_empty()).nth(1))
        .and_then(py::int_from_str)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sanitizes_like_python() {
        assert_eq!(
            sanitize_firmware_string("Raspberry Pi 5 Model B Rev 1.0\0"),
            "Raspberry Pi 5 Model B Rev 1.0"
        );
        assert_eq!(sanitize_firmware_string("first\0second"), "first");
        assert_eq!(sanitize_firmware_string("  a\n\tb \x1c c  "), "a b c");
        assert_eq!(
            sanitize_firmware_string("x\x1b[31my\u{202e}z\u{200b}"),
            "x[31myz"
        );
        assert_eq!(sanitize_firmware_string("a\u{a0}b"), "a b");
        assert_eq!(
            sanitize_firmware_string(&"\u{e9}".repeat(200))
                .chars()
                .count(),
            128
        );
    }

    #[test]
    fn subtype_from_model_then_soc() {
        assert_eq!(board_subtype_from("Radxa ROCK Pi 4B", Vec::new), "rockpi4");
        assert_eq!(
            board_subtype_from("FriendlyElec NanoPi R3S LTS", || vec![
                "friendlyarm,nanopi-r3s-lts".to_owned(),
                "rockchip,rk3566".to_owned()
            ]),
            "rk3566"
        );
        assert_eq!(board_subtype_from("Raspberry Pi 4 Model B", Vec::new), "");
    }

    #[test]
    fn meminfo() {
        assert_eq!(
            parse_meminfo("MemFree: 1 kB\nMemTotal:       948304 kB\n"),
            Some(948_304)
        );
        assert_eq!(parse_meminfo("MemTotal: x kB\nMemTotal: 5 kB\n"), None);
        assert_eq!(parse_meminfo("MemTotal:\n"), None);
        assert_eq!(parse_meminfo("MemTotal:\nMemTotal: 5 kB\n"), Some(5));
        assert_eq!(parse_meminfo("MemFree: 1 kB\n"), None);
    }
}
