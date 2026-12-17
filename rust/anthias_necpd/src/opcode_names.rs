//! Opcode and value names (`nec_pd_sdk/opcode_decoding.py`).
//!
//! The names come from NEC's `controls.txt` (MIT, (C) 2017-18 NEC Display
//! Solutions, Ltd.; see `data/LICENSE-necpdsdk.txt`), compiled into the
//! crate. Each line is `opcode,"Name",enumerated[,value,"Value name"]...`.

use std::collections::BTreeMap;
use std::sync::OnceLock;

const CONTROLS: &str = include_str!("../data/controls.txt");

struct Tables {
    names: BTreeMap<u16, &'static str>,
    values: BTreeMap<u16, Vec<(u16, &'static str)>>,
}

fn unquote(s: &str) -> &str {
    let s = s.trim();
    s.strip_prefix('"')
        .and_then(|s| s.strip_suffix('"'))
        .unwrap_or(s)
}

fn tables() -> &'static Tables {
    static TABLES: OnceLock<Tables> = OnceLock::new();
    TABLES.get_or_init(|| {
        let mut names = BTreeMap::new();
        let mut values = BTreeMap::new();
        for line in CONTROLS.lines() {
            let line = line.trim_end_matches('\r');
            if line.starts_with('#') {
                continue;
            }
            let words: Vec<&str> = line.split(',').collect();
            if words.len() < 3 {
                continue;
            }
            let Ok(opcode) = u16::from_str_radix(words[0].trim(), 16) else {
                continue;
            };
            names.insert(opcode, unquote(words[1]));
            if words[2].trim() == "1" {
                let (pairs, _) = words[3..].as_chunks::<2>();
                let pairs = pairs
                    .iter()
                    .filter_map(|[value, name]| {
                        value.trim().parse::<u16>().ok().map(|v| (v, unquote(name)))
                    })
                    .collect();
                values.insert(opcode, pairs);
            }
        }
        Tables { names, values }
    })
}

/// `opcode_to_nice_name`: `0x0060` → `"Input"`.
#[must_use]
pub fn opcode_to_nice_name(opcode: u16) -> Option<&'static str> {
    tables().names.get(&opcode).copied()
}

/// `nice_name_to_opcode`: exact, case-sensitive match.
#[must_use]
pub fn nice_name_to_opcode(name: &str) -> Option<u16> {
    tables()
        .names
        .iter()
        .find(|(_, n)| **n == name)
        .map(|(op, _)| *op)
}

/// `opcode_value_to_nice_value_name`: `(0x0060, 1)` → `"VGA"`.
#[must_use]
pub fn opcode_value_to_nice_value_name(opcode: u16, value: u16) -> Option<&'static str> {
    tables()
        .values
        .get(&opcode)?
        .iter()
        .find(|(v, _)| *v == value)
        .map(|(_, n)| *n)
}

/// `opcode_nice_value_name_to_value`: `(0x0060, "VGA")` → `1`.
#[must_use]
pub fn opcode_nice_value_name_to_value(opcode: u16, name: &str) -> Option<u16> {
    tables()
        .values
        .get(&opcode)?
        .iter()
        .find(|(_, n)| *n == name)
        .map(|(v, _)| *v)
}

/// `get_opcode_list`: every known opcode, sorted.
#[must_use]
pub fn get_opcode_list() -> Vec<u16> {
    tables().names.keys().copied().collect()
}

/// `get_opcode_nice_value_name_list`.
#[must_use]
pub fn get_opcode_nice_value_name_list(opcode: u16) -> Option<Vec<&'static str>> {
    Some(
        tables()
            .values
            .get(&opcode)?
            .iter()
            .map(|(_, n)| *n)
            .collect(),
    )
}

/// `get_opcode_value_list`.
#[must_use]
pub fn get_opcode_value_list(opcode: u16) -> Option<Vec<u16>> {
    Some(
        tables()
            .values
            .get(&opcode)?
            .iter()
            .map(|(v, _)| *v)
            .collect(),
    )
}

/// `get_opcode_value_dict`.
#[must_use]
pub fn get_opcode_value_dict(opcode: u16) -> Option<&'static [(u16, &'static str)]> {
    tables().values.get(&opcode).map(Vec::as_slice)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn looks_up_names_and_values() {
        assert_eq!(opcode_to_nice_name(0x0060), Some("Input"));
        assert_eq!(nice_name_to_opcode("Input"), Some(0x0060));
        assert_eq!(opcode_value_to_nice_value_name(0x0060, 1), Some("VGA"));
        assert_eq!(
            opcode_value_to_nice_value_name(0x0060, 136),
            Some("Compute Module")
        );
        assert_eq!(opcode_nice_value_name_to_value(0x0060, "HDMI"), Some(17));
        assert_eq!(opcode_to_nice_name(0x0010), Some("Picture|Brightness"));
        assert!(get_opcode_value_list(0x0010).is_none());
        assert!(get_opcode_list().len() > 300);
        assert_eq!(
            get_opcode_nice_value_name_list(0x008D).unwrap(),
            ["Unmute (Set only)", "Mute", "Unmute"]
        );
    }
}
