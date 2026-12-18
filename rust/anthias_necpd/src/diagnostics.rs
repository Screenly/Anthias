//! One health snapshot of a display: everything it reports about itself.
//!
//! Each field is read on its own, and a field the display does not
//! support (older firmware, a model without fans...) is recorded as an
//! error instead of failing the snapshot. The one exception is the
//! first read, the power state: if that gets no answer the display is
//! not there, and asking 30 more questions would only multiply the
//! timeout.

use std::fmt::Write as _;

use crate::client::Monitor;
use crate::opcode_names;
use crate::opcodes;
use crate::protocol::{Error, Result};
use crate::transport::Transport;

/// A loosely typed value, so the snapshot converts to JSON or a Python
/// dict without a serialisation framework.
#[derive(Debug, Clone, PartialEq)]
pub enum Value {
    Null,
    Bool(bool),
    Int(i64),
    Float(f64),
    Text(String),
    List(Vec<Value>),
    Map(Vec<(String, Value)>),
}

impl Value {
    fn map(entries: impl IntoIterator<Item = (&'static str, Value)>) -> Self {
        Value::Map(
            entries
                .into_iter()
                .map(|(k, v)| (k.to_string(), v))
                .collect(),
        )
    }

    fn error(err: &Error) -> Self {
        Value::map([("error", Value::Text(err.to_string()))])
    }

    /// Compact JSON.
    #[must_use]
    pub fn to_json(&self) -> String {
        let mut out = String::new();
        self.write_json(&mut out);
        out
    }

    fn write_json(&self, out: &mut String) {
        match self {
            Value::Null => out.push_str("null"),
            Value::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
            Value::Int(i) => {
                let _ = write!(out, "{i}");
            }
            // JSON has no NaN or infinity.
            Value::Float(f) => {
                if f.is_finite() {
                    let _ = write!(out, "{f}");
                } else {
                    out.push_str("null");
                }
            }
            Value::Text(s) => write_json_string(out, s),
            Value::List(items) => {
                out.push('[');
                for (i, item) in items.iter().enumerate() {
                    if i > 0 {
                        out.push(',');
                    }
                    item.write_json(out);
                }
                out.push(']');
            }
            Value::Map(entries) => {
                out.push('{');
                for (i, (k, v)) in entries.iter().enumerate() {
                    if i > 0 {
                        out.push(',');
                    }
                    write_json_string(out, k);
                    out.push(':');
                    v.write_json(out);
                }
                out.push('}');
            }
        }
    }
}

fn write_json_string(out: &mut String, s: &str) {
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if u32::from(c) < 0x20 => {
                let _ = write!(out, "\\u{:04x}", u32::from(c));
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

fn text(s: impl Into<String>) -> Value {
    Value::Text(s.into())
}

/// Compute Module slot settings worth reporting (opcode, key). Their
/// values are decoded with NEC's names where `controls.txt` has them.
const COMPUTE_MODULE_SETTINGS: &[(u16, &str)] = &[
    (opcodes::COMPUTE_MODULE_POWER_SUPPLY, "power_supply"),
    (opcodes::COMPUTE_MODULE_AUTO_POWER_ON, "auto_power_on"),
    (opcodes::COMPUTE_MODULE_AUTO_SHUTDOWN, "auto_shutdown"),
    (
        opcodes::COMPUTE_MODULE_POWER_SUPPLY_OFF_DELAY,
        "power_supply_off_delay",
    ),
    (opcodes::COMPUTE_MODULE_MONITOR_CONTROL, "monitor_control"),
    (opcodes::COMPUTE_MODULE_SHUTDOWN_SIGNAL, "shutdown_signal"),
    (opcodes::COMPUTE_MODULE_IR_SIGNAL, "ir_signal"),
    (
        opcodes::COMPUTE_MODULE_WATCHDOG_TIMER_ENABLE,
        "watchdog_enable",
    ),
    (
        opcodes::COMPUTE_MODULE_WATCHDOG_TIMER_START_UP_TIME,
        "watchdog_start_up_time",
    ),
    (
        opcodes::COMPUTE_MODULE_WATCHDOG_TIMER_PERIOD_TIME,
        "watchdog_period_time",
    ),
    (opcodes::COMPUTE_MODULE_FAN_POWER_MODE, "fan_power_mode"),
    (opcodes::COMPUTE_MODULE_FAN_POWER_STATUS, "fan_power_status"),
];

/// Picture/audio state worth reporting.
const STATE_SETTINGS: &[(u16, &str)] = &[
    (opcodes::INPUT, "input"),
    (opcodes::PICTURE__BRIGHTNESS, "brightness"),
    (opcodes::AUDIO__AUDIO_VOLUME, "volume"),
    (opcodes::AUDIO__MUTE, "mute"),
    (opcodes::SCREEN_MUTE, "screen_mute"),
    (opcodes::POWER_SAVE, "power_save"),
];

fn decode_setting(opcode: u16, result: Result<crate::OpcodeValue>) -> Result<Value> {
    let v = result?;
    if !v.supported() {
        return Err(Error::NotSupported);
    }
    let mut entries = vec![
        ("value", Value::Int(i64::from(v.current_value))),
        ("max", Value::Int(i64::from(v.max_value))),
    ];
    if let Some(name) = opcode_names::opcode_value_to_nice_value_name(opcode, v.current_value) {
        entries.push(("text", text(name)));
    }
    Ok(Value::map(entries))
}

/// Reads fields one by one, and stops reading once the display stops
/// answering, so a display that goes away mid-snapshot costs one
/// timeout rather than one per field.
struct Collector<'a, T: Transport> {
    monitor: &'a mut Monitor<T>,
    out: Vec<(String, Value)>,
    stopped: Option<String>,
}

impl<T: Transport> Collector<'_, T> {
    fn add<R>(
        &mut self,
        key: &str,
        read: impl FnOnce(&mut Monitor<T>) -> Result<R>,
        convert: impl FnOnce(R) -> Value,
    ) {
        if self.stopped.is_some() {
            return;
        }
        let value = match read(self.monitor) {
            Ok(r) => convert(r),
            Err(e) => {
                if matches!(e, Error::Timeout | Error::Io(_)) {
                    self.stopped = Some(format!("stopped at {key}: {e}"));
                }
                Value::error(&e)
            }
        };
        self.out.push((key.to_string(), value));
    }

    fn settings(&mut self, key: &str, table: &[(u16, &str)]) {
        let mut inner = Collector {
            monitor: &mut *self.monitor,
            out: Vec::new(),
            stopped: self.stopped.take(),
        };
        for (opcode, name) in table {
            let opcode = *opcode;
            inner.add(
                name,
                |m| decode_setting(opcode, m.get_parameter(opcode)),
                |v| v,
            );
        }
        self.stopped = inner.stopped;
        self.out.push((key.to_string(), Value::Map(inner.out)));
    }
}

/// Leave room in the viewer's 60-second reply budget for the wire lock and connection.
const SNAPSHOT_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(45);

/// Read the display health snapshot. If the display stops replying or
/// the budget expires after the power query, return an incomplete report.
pub fn snapshot<T: Transport>(m: &mut Monitor<T>) -> Result<Value> {
    m.within(SNAPSHOT_TIMEOUT, collect_snapshot)
}

fn collect_snapshot<T: Transport>(m: &mut Monitor<T>) -> Result<Value> {
    let power = m.power_status_read()?;
    let mut c = Collector {
        monitor: m,
        out: vec![("power".to_string(), text(power.name()))],
        stopped: None,
    };
    c.add("model", Monitor::model_name_read, text);
    c.add("serial_number", Monitor::serial_number_read, text);
    c.add("firmware", Monitor::firmware_versions_list, |v| {
        Value::List(v.into_iter().map(text).collect())
    });
    c.add(
        "self_diagnosis",
        Monitor::self_diagnosis_status_read,
        |codes| {
            Value::List(
                codes
                    .into_iter()
                    .map(|code| {
                        Value::map([
                            ("code", Value::Int(i64::from(code))),
                            ("text", text(crate::client::describe_diagnostic_code(code))),
                            ("ok", Value::Bool(code == 0)),
                        ])
                    })
                    .collect(),
            )
        },
    );
    c.add(
        "temperatures",
        Monitor::get_temperature_sensor_values,
        |v| {
            v.map_or(Value::Null, |readings| {
                Value::List(
                    readings
                        .into_iter()
                        .map(|t| {
                            Value::map([
                                ("sensor", Value::Int(i64::from(t.sensor))),
                                ("celsius", Value::Float(t.celsius)),
                            ])
                        })
                        .collect(),
                )
            })
        },
    );
    c.add("fans", Monitor::get_fan_statuses, |v| {
        v.map_or(Value::Null, |fans| {
            Value::List(
                fans.into_iter()
                    .map(|f| {
                        Value::map([
                            ("fan", Value::Int(i64::from(f.fan))),
                            ("status", text(f.text)),
                            ("ok", Value::Bool(!f.is_error())),
                        ])
                    })
                    .collect(),
            )
        })
    });
    c.add("power_on_hours", Monitor::get_power_on_hours, Value::Float);
    c.add(
        "total_operating_hours",
        Monitor::get_total_operating_hours,
        Value::Float,
    );
    c.add("timing", Monitor::timing_report_text, text);
    c.add("clock", Monitor::date_and_time_read, |d| {
        text(format!(
            "20{:02}-{:02}-{:02} {:02}:{:02}",
            d.year, d.month, d.day, d.hour, d.minute
        ))
    });
    c.add("lan_mac", Monitor::lan_mac_address_read, |a| text(a.mac));
    c.add("lan_ip", Monitor::ip_address_read, |a| text(a.ip));
    c.settings("settings", STATE_SETTINGS);
    c.settings("compute_module", COMPUTE_MODULE_SETTINGS);
    if let Some(reason) = c.stopped {
        c.out.push(("incomplete".to_string(), text(reason)));
    }
    Ok(Value::Map(c.out))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testing::{Fake, monitor};

    #[test]
    fn silent_display_fails_fast() {
        let mut m = monitor(Fake::new());
        assert!(matches!(snapshot(&mut m), Err(Error::Timeout)));
    }

    #[test]
    fn unsupported_fields_are_reported_not_fatal() {
        // Power answers, the model is not supported, then the display
        // goes quiet: the snapshot keeps what it has and stops there.
        let mut m = monitor(
            Fake::new()
                .command(b"01D6", b"0200D60000040001")
                .command(b"C217", b"BE")
                .command(b"C217", b"BE"),
        );
        let snap = snapshot(&mut m).unwrap();
        let Value::Map(entries) = &snap else {
            panic!("not a map")
        };
        assert_eq!(entries[0], ("power".into(), text("on")));
        let model = &entries.iter().find(|(k, _)| k == "model").unwrap().1;
        assert!(model.to_json().contains("not supported"));
        let last = &entries.last().unwrap();
        assert_eq!(last.0, "incomplete");
        assert!(last.1.to_json().contains("serial_number"));
        assert!(snap.to_json().starts_with("{\"power\":\"on\""));
    }

    #[test]
    fn snapshot_budget_stops_a_retry_and_keeps_completed_fields() {
        use std::time::Duration;

        let mut m = monitor(
            Fake::new()
                .command(b"01D6", b"0200D60000040001")
                .command(b"C217", b"BE"),
        );
        m.set_retry_delay(Duration::from_secs(2));
        // Use the same scope as snapshot(), with a shorter budget.
        let report = m
            .within(Duration::from_secs(1), collect_snapshot)
            .unwrap()
            .to_json();
        assert!(report.contains(r#""power":"on""#));
        assert!(report.contains(r#""incomplete":"stopped at model:"#));
        assert_eq!(m.into_transport().sent.len(), 2);
    }

    #[test]
    fn json_escapes() {
        assert_eq!(
            Value::map([("a", text("x\"\\\n\u{1}")), ("b", Value::Float(f64::NAN))]).to_json(),
            r#"{"a":"x\"\\\n\u0001","b":null}"#
        );
    }
}
