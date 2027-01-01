//! The bits of Python string semantics the Redis contract depends on.
//!
//! The Python agent wrote its Redis values with `json.dumps`, built its
//! error messages with `repr()`, parsed numbers with `int()` and cleaned
//! firmware strings with `str.isspace` / `str.isprintable`. Consumers in
//! the containers read those bytes, so this module reproduces each one
//! closely enough that the contract check (`rust/scripts/check_host_agent.py`)
//! sees identical output.
//!
//! The Unicode tables are the parts that matter in practice: ASCII is exact,
//! and so are the non-ASCII whitespace, format (Cf), private-use and
//! noncharacter code points. Python also treats *unassigned* code points as
//! unprintable; carrying the full Unicode database for that is not worth it
//! for firmware labels and journal filter values, so those are treated as
//! printable here.

use std::fmt::Write;

/// `str.isspace()`: Unicode `White_Space` plus the four ASCII information
/// separators (0x1C-0x1F), which Python counts as whitespace and Rust doesn't.
pub fn is_space(c: char) -> bool {
    matches!(
        c,
        '\t'..='\r'
            | '\x1c'..='\x1f'
            | ' '
            | '\u{85}'
            | '\u{a0}'
            | '\u{1680}'
            | '\u{2000}'..='\u{200a}'
            | '\u{2028}'
            | '\u{2029}'
            | '\u{202f}'
            | '\u{205f}'
            | '\u{3000}'
    )
}

/// `str.isprintable()` for one character.
pub fn is_printable(c: char) -> bool {
    let cp = u32::from(c);
    if cp < 0x80 {
        return (0x20..0x7f).contains(&cp);
    }
    // Every non-ASCII Zs/Zl/Zp character is whitespace, and none of them
    // is printable apart from the ASCII space.
    if is_space(c) {
        return false;
    }
    !(is_c1_control(cp) || is_format(cp) || is_private_use(cp) || is_noncharacter(cp))
}

fn is_c1_control(cp: u32) -> bool {
    (0x80..=0x9f).contains(&cp)
}

/// General category Cf (Unicode 16).
fn is_format(cp: u32) -> bool {
    matches!(
        cp,
        0xad | 0x600..=0x605
            | 0x61c
            | 0x6dd
            | 0x70f
            | 0x890..=0x891
            | 0x8e2
            | 0x180e
            | 0x200b..=0x200f
            | 0x202a..=0x202e
            | 0x2060..=0x2064
            | 0x2066..=0x206f
            | 0xfeff
            | 0xfff9..=0xfffb
            | 0x110bd
            | 0x110cd
            | 0x13430..=0x1343f
            | 0x1bca0..=0x1bca3
            | 0x1d173..=0x1d17a
            | 0xe0001
            | 0xe0020..=0xe007f
    )
}

fn is_private_use(cp: u32) -> bool {
    matches!(cp, 0xe000..=0xf8ff | 0xf_0000..=0xf_fffd | 0x10_0000..=0x10_fffd)
}

fn is_noncharacter(cp: u32) -> bool {
    (0xfdd0..=0xfdef).contains(&cp) || (cp & 0xfffe) == 0xfffe
}

/// `str.strip()` with no arguments.
pub fn strip(s: &str) -> &str {
    s.trim_matches(is_space)
}

/// `repr(s)` for a `str`.
pub fn repr(s: &str) -> String {
    let quote = if s.contains('\'') && !s.contains('"') {
        '"'
    } else {
        '\''
    };
    let mut out = String::with_capacity(s.len() + 2);
    out.push(quote);
    for c in s.chars() {
        match c {
            '\\' => out.push_str("\\\\"),
            '\t' => out.push_str("\\t"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            c if c == quote => {
                out.push('\\');
                out.push(c);
            }
            c if is_printable(c) => out.push(c),
            c => {
                let cp = u32::from(c);
                if cp < 0x100 {
                    let _ = write!(out, "\\x{cp:02x}");
                } else if cp < 0x1_0000 {
                    let _ = write!(out, "\\u{cp:04x}");
                } else {
                    let _ = write!(out, "\\U{cp:08x}");
                }
            }
        }
    }
    out.push(quote);
    out
}

/// `CPython` refuses to convert longer digit strings to `int`
/// (`sys.int_info.str_digits_check_threshold`'s default limit).
const INT_MAX_STR_DIGITS: usize = 4300;

/// `int(s)` for a decimal string, saturated to `i64`.
///
/// Accepts what Python accepts for base 10 with ASCII digits: surrounding
/// whitespace, one sign, and single underscores between digits. `None` is
/// Python's `ValueError`.
///
/// Deliberately ASCII-only. Python's `int()` also takes any Unicode decimal
/// digit (`int('١')` is 1, `int('７')` is 7); here those are `None`. The only
/// caller is the journal `count`, which the server always sends as a JSON
/// integer it has already clamped, so a digit string only arrives from a
/// hand-written `hostcmd` message, and the difference is then which line
/// count in `[1, 2000]` it gets (the 500 default instead of the number).
/// Matching would mean carrying a copy of the Unicode `Nd` table, tied to
/// whichever Unicode version the reference Python happens to ship.
pub fn int_from_str(s: &str) -> Option<i64> {
    let s = strip(s);
    let (negative, digits) = match s.as_bytes().first() {
        Some(b'-') => (true, &s[1..]),
        Some(b'+') => (false, &s[1..]),
        _ => (false, s),
    };
    if digits.is_empty() || digits.starts_with('_') || digits.ends_with('_') {
        return None;
    }
    let mut value: i64 = 0;
    let mut count = 0usize;
    let mut previous_underscore = false;
    for b in digits.bytes() {
        match b {
            b'_' if !previous_underscore => previous_underscore = true,
            b'0'..=b'9' => {
                previous_underscore = false;
                count += 1;
                if count > INT_MAX_STR_DIGITS {
                    return None;
                }
                value = value.saturating_mul(10).saturating_add(i64::from(b - b'0'));
            }
            _ => return None,
        }
    }
    Some(if negative { -value } else { value })
}

/// `json.dumps(s)` for a `str` (default `ensure_ascii=True`).
pub fn json_string(s: &str, out: &mut String) {
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            ' '..='~' => out.push(c),
            c => {
                let mut units = [0u16; 2];
                for unit in c.encode_utf16(&mut units) {
                    let _ = write!(out, "\\u{unit:04x}");
                }
            }
        }
    }
    out.push('"');
}

/// A value `json.dumps` can serialise, for the few shapes the agent writes.
pub enum Json<'a> {
    Bool(bool),
    Str(&'a str),
}

/// `json.dumps(dict)` with default separators, keys in insertion order.
pub fn json_object(pairs: &[(&str, Json<'_>)]) -> String {
    let mut out = String::from("{");
    for (i, (key, value)) in pairs.iter().enumerate() {
        if i > 0 {
            out.push_str(", ");
        }
        json_string(key, &mut out);
        out.push_str(": ");
        match value {
            Json::Bool(true) => out.push_str("true"),
            Json::Bool(false) => out.push_str("false"),
            Json::Str(s) => json_string(s, &mut out),
        }
    }
    out.push('}');
    out
}

/// `json.dumps(list_of_str)` with default separators.
pub fn json_string_list<S: AsRef<str>>(items: &[S]) -> String {
    let mut out = String::from("[");
    for (i, item) in items.iter().enumerate() {
        if i > 0 {
            out.push_str(", ");
        }
        json_string(item.as_ref(), &mut out);
    }
    out.push(']');
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn repr_matches_python() {
        assert_eq!(repr("abc"), "'abc'");
        assert_eq!(repr("it's"), "\"it's\"");
        assert_eq!(repr("both ' and \""), "'both \\' and \"'");
        assert_eq!(repr("a\\b\tc\nd\re"), "'a\\\\b\\tc\\nd\\re'");
        assert_eq!(repr("\x00\x1b\x7f"), "'\\x00\\x1b\\x7f'");
        assert_eq!(repr("caf\u{e9}"), "'caf\u{e9}'");
        assert_eq!(repr("\u{a0}\u{ad}\u{200b}"), "'\\xa0\\xad\\u200b'");
        assert_eq!(repr("\u{e0001}"), "'\\U000e0001'");
    }

    #[test]
    fn int_matches_python() {
        assert_eq!(int_from_str("42"), Some(42));
        assert_eq!(int_from_str("  -7\n"), Some(-7));
        assert_eq!(int_from_str("+1_000"), Some(1000));
        assert_eq!(int_from_str("007"), Some(7));
        assert_eq!(int_from_str("1__0"), None);
        assert_eq!(int_from_str("_1"), None);
        assert_eq!(int_from_str("1_"), None);
        assert_eq!(int_from_str("1.5"), None);
        assert_eq!(int_from_str(""), None);
        assert_eq!(int_from_str("-"), None);
        assert_eq!(int_from_str("99999999999999999999999"), Some(i64::MAX));
        assert_eq!(
            int_from_str(&"1".repeat(INT_MAX_STR_DIGITS)),
            Some(i64::MAX)
        );
        assert_eq!(int_from_str(&"1".repeat(INT_MAX_STR_DIGITS + 1)), None);
        assert_eq!(
            int_from_str(
                &"1_"
                    .repeat(INT_MAX_STR_DIGITS - 1)
                    .chars()
                    .chain(['1'])
                    .collect::<String>()
            ),
            Some(i64::MAX)
        );
    }

    /// Python's `int()` accepts these; this parser deliberately doesn't (see
    /// `int_from_str`).
    #[test]
    fn int_rejects_non_ascii_digits() {
        assert_eq!(int_from_str("\u{661}"), None); // ARABIC-INDIC DIGIT ONE
        assert_eq!(int_from_str("\u{664}\u{662}"), None);
        assert_eq!(int_from_str("\u{ff17}"), None); // FULLWIDTH DIGIT SEVEN
        assert_eq!(int_from_str("1\u{966}"), None); // DEVANAGARI DIGIT ZERO
        assert_eq!(int_from_str("-\u{1d7ce}"), None); // MATHEMATICAL BOLD DIGIT ZERO
    }

    #[test]
    fn json_matches_python() {
        let mut out = String::new();
        json_string("a\"b\\c\u{7f}\u{e9}\u{1f600}\x01\x08\x0c", &mut out);
        assert_eq!(
            out,
            "\"a\\\"b\\\\c\\u007f\\u00e9\\ud83d\\ude00\\u0001\\b\\f\""
        );
        assert_eq!(
            json_object(&[("ok", Json::Bool(false)), ("error", Json::Str("x"))]),
            "{\"ok\": false, \"error\": \"x\"}"
        );
        assert_eq!(json_string_list::<&str>(&[]), "[]");
        assert_eq!(
            json_string_list(&["1.2.3.4", "::1"]),
            "[\"1.2.3.4\", \"::1\"]"
        );
    }

    #[test]
    fn whitespace_and_printable() {
        assert!(is_space('\x1c'));
        assert!(!'\x1c'.is_whitespace());
        assert!(!is_printable('\u{2028}'));
        assert!(!is_printable('\u{e000}'));
        assert!(!is_printable('\u{fffe}'));
        assert!(is_printable('\u{e9}'));
        assert_eq!(strip("\x1f a \u{3000}"), "a");
    }
}
