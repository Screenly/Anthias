//! Anthias host agent.
//!
//! Runs on the host (not in a container) under systemd, from
//! `ansible/roles/anthias/templates/anthias-host-agent.service`. It
//! publishes host facts the containers can't read themselves into the local
//! Redis, and runs a short whitelist of host commands published on the
//! `hostcmd` channel. Replaces the Python agent in `src/anthias_host_agent`
//! key for key; see this crate's README for the contract.

mod facts;
mod ifaddrs;
mod journal;
mod py;
mod redis;
mod reporting;

use std::net::{Ipv4Addr, SocketAddr};
use std::process::{Command, ExitCode, Stdio};
use std::thread;
use std::time::Duration;

use serde_json::{Map, Value};

use crate::redis::Connection;

const REDIS_ADDRESS: SocketAddr = SocketAddr::new(std::net::IpAddr::V4(Ipv4Addr::LOCALHOST), 6379);
const CHANNEL_NAME: &str = "hostcmd";
const CONNECT_ATTEMPTS: u32 = 60;
const CONNECT_RETRY_WAIT: Duration = Duration::from_secs(5);

const SUPPORTED_INTERFACES: &[&str] = &["wlan", "eth", "wlp", "enp", "eno", "ens", "end"];

/// Cloudflare's public anycast resolver, used only as an Internet
/// reachability probe before reading the interface addresses.
const INTERNET_PROBE_URL: &str = "https://1.1.1.1";
const PROBE_ATTEMPTS: u32 = 10;
const PROBE_RETRY_WAIT: Duration = Duration::from_secs(1);

const REBOOT: &[&str] = &["/usr/bin/sudo", "-n", "/usr/bin/systemctl", "reboot"];
const SHUTDOWN: &[&str] = &["/usr/bin/sudo", "-n", "/usr/bin/systemctl", "poweroff"];

#[macro_export]
macro_rules! info {
    ($($arg:tt)*) => { eprintln!("INFO: {}", format_args!($($arg)*)) };
}

/// Logged, and kept as a breadcrumb for the next Sentry event.
#[macro_export]
macro_rules! warn {
    ($($arg:tt)*) => {{
        let message = format!($($arg)*);
        eprintln!("WARNING: {message}");
        $crate::reporting::breadcrumb(&message);
    }};
}

/// Logged, and reported to Sentry as an event. For failures someone has to
/// act on, not for the transient ones the agent retries past.
#[macro_export]
macro_rules! error {
    ($($arg:tt)*) => {{
        let message = format!($($arg)*);
        eprintln!("ERROR: {message}");
        $crate::reporting::capture_error(&message);
    }};
}

/// A parsed `hostcmd` message (`parse_host_command`).
#[derive(Debug, PartialEq)]
struct HostCommand {
    name: String,
    request_id: Option<String>,
    args: Map<String, Value>,
}

/// Two wire shapes: a bare command name (`"reboot"`), and a JSON object
/// `{"cmd": …, "id": …, "args": {…}}` for commands with a reply. Something
/// that only looks like JSON falls back to the bare-name path and fails
/// there as an unknown command.
fn parse_host_command(payload: &str) -> HostCommand {
    let stripped = py::strip(payload);
    if stripped.starts_with('{')
        && let Ok(Value::Object(mut message)) = serde_json::from_str::<Value>(stripped)
    {
        let name = match message.remove("cmd") {
            Some(Value::String(s)) => s,
            None => String::new(),
            Some(other) => format!("<{other}>"),
        };
        // Python keeps any truthy id and uses `str(id)` as the key suffix.
        // The server always sends a string; accept the scalar types whose
        // `str()` is unambiguous and drop the rest.
        let request_id = match message.remove("id") {
            Some(Value::String(s)) if !s.is_empty() => Some(s),
            Some(Value::Number(n)) if n.is_i64() || n.is_u64() => {
                (n.as_i64() != Some(0)).then(|| n.to_string())
            }
            Some(Value::Bool(true)) => Some("True".to_owned()),
            _ => None,
        };
        let args = match message.remove("args") {
            Some(Value::Object(args)) => args,
            _ => Map::new(),
        };
        return HostCommand {
            name,
            request_id,
            args,
        };
    }
    HostCommand {
        name: payload.to_owned(),
        request_id: None,
        args: Map::new(),
    }
}

fn command_connection() -> std::io::Result<Connection> {
    Connection::connect(REDIS_ADDRESS)
}

fn ip_addresses() -> Vec<String> {
    let interfaces = match ifaddrs::interface_addresses() {
        Ok(interfaces) => interfaces,
        Err(error) => {
            // Never fatal: report no addresses and let the next request retry.
            error!("Unable to read host interface addresses over rtnetlink: {error}");
            return Vec::new();
        }
    };
    interfaces
        .into_iter()
        .filter(|(name, _)| {
            SUPPORTED_INTERFACES
                .iter()
                .any(|prefix| name.starts_with(prefix))
        })
        .flat_map(|(_, addresses)| addresses)
        .filter(|address| !is_link_local(address))
        .collect()
}

fn is_link_local(address: &str) -> bool {
    match address.parse::<std::net::IpAddr>() {
        Ok(std::net::IpAddr::V4(v4)) => v4.is_link_local(),
        Ok(std::net::IpAddr::V6(v6)) => v6.is_unicast_link_local(),
        Err(_) => false,
    }
}

/// One reachability check. `curl` is on every bare-metal install (the
/// installer needs it) and reads the same proxy variables
/// (`/etc/anthias/proxy.env`) the Python agent's `requests` call honoured,
/// so the agent needs no TLS stack of its own. Each attempt is capped at 5
/// seconds, as the Python agent's request was, so ten failed attempts hold
/// up the command loop for about a minute at most, not nearly two.
fn probe_internet_once() -> Result<(), String> {
    let status = Command::new("curl")
        .args([
            "--silent",
            "--show-error",
            "--fail",
            "--location",
            "--output",
            "/dev/null",
        ])
        .args([
            "--connect-timeout",
            "5",
            "--max-time",
            "5",
            INTERNET_PROBE_URL,
        ])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .status()
        .map_err(|error| format!("unable to run curl: {error}"))?;
    if status.success() {
        Ok(())
    } else {
        Err(format!("curl {status}"))
    }
}

fn wait_for_internet() {
    for attempt in 1..=PROBE_ATTEMPTS {
        match probe_internet_once() {
            Ok(()) => return,
            Err(error) if error.starts_with("unable to run curl") => {
                warn!("Skipping the Internet probe: {error}");
                return;
            }
            Err(error) if attempt < PROBE_ATTEMPTS => {
                warn!(
                    "Internet probe failed (attempt {attempt}/{PROBE_ATTEMPTS}), retrying: {error}"
                );
                thread::sleep(PROBE_RETRY_WAIT);
            }
            Err(_) => {}
        }
    }
    warn!("Unable to connect to the Internet. Proceeding with the current IP addresses available.");
}

/// `set_ip_addresses`. With `probe_internet`, waits (up to ~10 s offline)
/// for an outbound request to succeed first, so a cold boot reports the
/// addresses DHCP settles on; the WiFi-setup poll skips that.
///
/// Both paths write the list before flipping `ip_addresses_ready` back to
/// true, so a reader gating on the flag never sees the previous list.
fn set_ip_addresses(probe_internet: bool) -> std::io::Result<()> {
    let mut rdb = command_connection()?;
    rdb.set("ip_addresses_ready", "false")?;
    if probe_internet {
        wait_for_internet();
        // The probe can take a while; don't reuse a connection that sat
        // idle through it.
        rdb = command_connection()?;
    }
    rdb.set("ip_addresses", &py::json_string_list(&ip_addresses()))?;
    rdb.set("ip_addresses_ready", "true")
}

fn deliver_journal_reply(request_id: &str, reply: &str) {
    let key = journal::result_key(request_id);
    let ttl = journal::RESULT_TTL_SECONDS.to_string();
    let result = command_connection().and_then(|mut rdb| {
        rdb.command(&[b"RPUSH", key.as_bytes(), reply.as_bytes()])?;
        rdb.command(&[b"EXPIRE", key.as_bytes(), ttl.as_bytes()])
    });
    if let Err(error) = result {
        // The requester's BLPOP times out and reports the snapshot as
        // unavailable; nothing else to do.
        warn!("Unable to deliver journal reply {request_id} to redis: {error}");
    }
}

fn run_power_command(name: &str, argv: &[&str]) {
    info!("Executing host command {name}");
    match Command::new(argv[0]).args(&argv[1..]).status() {
        // A reboot that returns at all has usually been refused (sudo
        // wanting a password, a missing sudoers rule): the operator
        // pressed the button and nothing happened.
        Ok(status) if status.success() => info!("Host command {name} ({argv:?}) returned {status}"),
        Ok(status) => error!("Host command {name} ({argv:?}) returned {status}"),
        Err(error) => error!("Host command {name} ({argv:?}) failed to start: {error}"),
    }
}

fn testing() -> bool {
    std::env::var_os("TESTING").is_some_and(|v| !v.is_empty())
}

/// `execute_host_command`. Errors are logged and never end the loop.
fn execute_host_command(payload: &str) {
    let command = parse_host_command(payload);

    if command.name == journal::JOURNAL_LOGS_COMMAND {
        let Some(request_id) = command.request_id else {
            warn!("Ignoring journal request with no correlation id");
            return;
        };
        // Read-only, so deliberately not gated on TESTING.
        let reply = journal::collect(&request_id, &command.args);
        deliver_journal_reply(&request_id, &reply);
        return;
    }

    let name = command.name.as_str();
    if !matches!(
        name,
        "reboot" | "shutdown" | "set_ip_addresses" | "set_ip_addresses_fast"
    ) {
        warn!("Unable to perform host command {name}: no such command!");
        return;
    }
    if testing() {
        warn!("Would have executed {name} but not doing so as TESTING is defined");
        return;
    }
    let result = match name {
        "reboot" => {
            run_power_command(name, REBOOT);
            Ok(())
        }
        "shutdown" => {
            run_power_command(name, SHUTDOWN);
            Ok(())
        }
        "set_ip_addresses" => set_ip_addresses(true),
        _ => set_ip_addresses(false),
    };
    if let Err(error) = result {
        warn!("Host command {name} failed: {error}");
    }
}

/// The facts consumers wait on `host_agent_ready` for, then the flag.
fn publish_host_facts() -> std::io::Result<()> {
    let mut rdb = command_connection()?;

    let subtype = facts::board_subtype();
    rdb.set("host:board_subtype", &subtype)?;
    if subtype.is_empty() {
        info!(
            "No known board subtype for /proc/device-tree/model, staying on the DEVICE_TYPE-derived envelope"
        );
    } else {
        info!("Published board subtype {} to redis", py::repr(&subtype));
    }

    let model = facts::device_tree_model();
    rdb.set("host:device_model", &model)?;
    if model.is_empty() {
        info!(
            "No /proc/device-tree/model on this host, device label falls back to DMI / CPU / generic"
        );
    } else {
        info!("Published host device model {} to redis", py::repr(&model));
    }

    let total_mem_kb = facts::total_mem_kb();
    rdb.set(
        "host:total_mem_kb",
        &total_mem_kb.map(|v| v.to_string()).unwrap_or_default(),
    )?;
    if let Some(value) = total_mem_kb {
        info!("Published host total_mem_kb={value} to redis");
    } else {
        warn!(
            "Could not read MemTotal from /proc/meminfo; low-RAM detection will fall back to \
             \"unknown\" and not enforce the resolution cap."
        );
    }

    rdb.set("host_agent_ready", "true")
}

/// Subscribe, retrying while Redis comes up (it may not accept connections
/// yet on first boot). Gives up after 60 attempts 5 s apart, and systemd
/// restarts the unit.
fn subscribe_with_retry() -> Option<redis::Subscription> {
    for attempt in 1..=CONNECT_ATTEMPTS {
        match Connection::connect(REDIS_ADDRESS).and_then(|c| c.subscribe(CHANNEL_NAME)) {
            Ok(subscription) => return Some(subscription),
            Err(error) if attempt < CONNECT_ATTEMPTS => {
                warn!("Unable to connect to redis (attempt {attempt}/{CONNECT_ATTEMPTS}): {error}");
                thread::sleep(CONNECT_RETRY_WAIT);
            }
            Err(error) => warn!("Unable to connect to redis, giving up: {error}"),
        }
    }
    None
}

fn main() -> ExitCode {
    if let Some(arg) = std::env::args().nth(1) {
        if arg == "--version" {
            println!("anthias-host-agent {}", env!("CARGO_PKG_VERSION"));
            return ExitCode::SUCCESS;
        }
        eprintln!("usage: anthias-host-agent [--version]");
        return ExitCode::from(2);
    }

    // When the Redis connection drops (the container restarted), start over:
    // subscribe again and republish the facts, which a fresh Redis has lost.
    let _sentry = reporting::init(REDIS_ADDRESS);

    loop {
        info!("Connecting to redis...");
        let Some(mut subscription) = subscribe_with_retry() else {
            return ExitCode::FAILURE;
        };
        if let Err(error) = publish_host_facts() {
            warn!("Unable to publish host facts: {error}");
            thread::sleep(CONNECT_RETRY_WAIT);
            continue;
        }
        info!("Subscribed to channel {CHANNEL_NAME}, ready to process messages");
        loop {
            match subscription.next_message(CHANNEL_NAME) {
                Ok(Some(data)) => execute_host_command(&String::from_utf8_lossy(&data)),
                Ok(None) => {}
                Err(error) => {
                    warn!("Lost the redis subscription: {error}");
                    break;
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_both_wire_shapes() {
        assert_eq!(
            parse_host_command("reboot"),
            HostCommand {
                name: "reboot".to_owned(),
                request_id: None,
                args: Map::new()
            }
        );
        // The bare form is not stripped.
        assert_eq!(parse_host_command("reboot\n").name, "reboot\n");
        let parsed =
            parse_host_command(r#" {"cmd": "journal_logs", "id": "abc", "args": {"count": 5}} "#);
        assert_eq!(parsed.name, "journal_logs");
        assert_eq!(parsed.request_id.as_deref(), Some("abc"));
        assert_eq!(parsed.args.get("count"), Some(&Value::from(5)));
        assert_eq!(
            parse_host_command(r#"{"cmd": "x", "args": []}"#).args,
            Map::new()
        );
        assert_eq!(
            parse_host_command(r#"{"cmd": "x", "id": 7}"#)
                .request_id
                .as_deref(),
            Some("7")
        );
        assert_eq!(
            parse_host_command(r#"{"cmd": "x", "id": ""}"#).request_id,
            None
        );
        assert_eq!(parse_host_command("{not json").name, "{not json");
        assert_eq!(parse_host_command("[1]").name, "[1]");
    }

    #[test]
    fn link_local() {
        assert!(is_link_local("169.254.1.1"));
        assert!(is_link_local("fe80::1"));
        assert!(!is_link_local("192.168.1.2"));
        assert!(!is_link_local("2001:db8::1"));
    }
}
