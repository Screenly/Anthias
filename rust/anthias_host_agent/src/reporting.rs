//! Error reporting to Sentry.
//!
//! The containers have reported to Sentry for a long time. The host agent
//! runs outside them, so until now a panic or a failed reboot here left no
//! trace except the journal of a device nobody is looking at.
//!
//! What is sent is deliberately narrow:
//!
//! * panics, through the SDK's panic integration;
//! * [`crate::error!`] lines, as events;
//! * [`crate::warn!`] lines, as breadcrumbs attached to the next event.
//!
//! `INFO` lines are never sent.
//!
//! The switches are the same as the server's
//! (`src/anthias_server/django_project/settings.py`):
//!
//! * `analytics_opt_out` in `anthias.conf` turns reporting off. It is the
//!   one switch for everything that reports home, and this reads it the
//!   way `bin/analytics_opt_out.sh` does.
//! * `SENTRY_DSN` in the environment wins over both: empty turns reporting
//!   off, anything else reports there.
//! * A debug build never uses the project's own DSN. Release images are
//!   built with `--release`; a debug build is a developer's or CI's, and
//!   its deliberately broken setups would read like a broken fleet.
//!
//! Events go out through `curl`, like the Internet probe, rather than an
//! HTTP client built in. `curl` is on every bare-metal install, honours the
//! proxy settings in `/etc/anthias/proxy.env`, and means the agent still
//! carries no TLS stack of its own.
//!
//! A device stuck in a loop must not spend the project's quota, so events
//! go through the same throttle as the server's: per issue, over a day,
//! only the 1st, 2nd, 4th, 8th, … occurrence is sent, tagged with its
//! running count. The count lives in Redis under the server's
//! `sentry-throttle:` prefix so it outlasts a restart, with an in-process
//! count as the fallback.

use std::collections::HashMap;
use std::collections::hash_map::DefaultHasher;
use std::hash::{Hash, Hasher};
use std::io::Write;
use std::net::SocketAddr;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::{Arc, Mutex, PoisonError};
use std::time::{Duration, Instant};

use sentry::protocol::{Event, Level};
use sentry::{ClientInitGuard, ClientOptions, Envelope, Transport, TransportFactory};

use crate::redis::{Connection, Value as RedisValue};

/// The server's default DSN: the same project, so host agent events sit
/// next to the container events from the same device.
pub const DEFAULT_SENTRY_DSN: &str = "https://bd967e3b72cadc28b293e9a8804714a4@sentry.srly.io/2";

/// `CalVer+short hash`, the server's release string for the same build.
/// Set by `docker/native-builder.j2`; absent in a local `cargo build`.
const RELEASE: Option<&str> = option_env!("ANTHIAS_RELEASE");

const THROTTLE_WINDOW: Duration = Duration::from_secs(86_400);
const THROTTLE_REDIS_PREFIX: &str = "sentry-throttle:host-agent:";
/// A throttle lookup runs inline before an event is sent, panics
/// included, so a slow Redis must not hold that up for long.
const THROTTLE_REDIS_TIMEOUT: Duration = Duration::from_millis(500);
/// Bounds the in-process fallback on a long-lived process.
const THROTTLE_MAX_KEYS: usize = 512;

const PANIC_LOCATION_TAG: &str = "panic.location";

const CURL_CONNECT_TIMEOUT_SECONDS: &str = "5";
const CURL_MAX_TIME_SECONDS: &str = "10";

static LOCAL_COUNTS: Mutex<Option<HashMap<u64, (Instant, u64)>>> = Mutex::new(None);

/// Bind the Sentry client for this process, unless reporting is off.
///
/// Keep the returned guard alive for the whole of `main`.
pub fn init(redis: SocketAddr) -> Option<ClientInitGuard> {
    let dsn = resolve_dsn(
        std::env::var("SENTRY_DSN").ok().as_deref(),
        conf_path().is_none_or(|path| opted_out(&path)),
        cfg!(debug_assertions),
    )?;
    let dsn: sentry::types::Dsn = match dsn.parse() {
        Ok(dsn) => dsn,
        Err(error) => {
            crate::warn!("Not reporting errors: SENTRY_DSN does not parse: {error}");
            return None;
        }
    };
    let guard = sentry::init((
        dsn,
        ClientOptions::new()
            .maybe_release(RELEASE)
            .environment("production")
            .send_default_pii(false)
            .transport(CurlTransportFactory)
            .before_send(move |event| throttle(event, redis)),
    ));
    tag_panic_location();
    sentry::configure_scope(|scope| {
        scope.set_tag("component", "host-agent");
        scope.set_tag("balena", "false");
        let uname = rustix::system::uname();
        scope.set_tag("kernel_release", uname.release().to_string_lossy());
        scope.set_tag("kernel_machine", uname.machine().to_string_lossy());
        let model = crate::facts::device_tree_model();
        if !model.is_empty() {
            scope.set_tag("board_model", model);
        }
    });
    Some(guard)
}

/// Report `message` as an error event. A no-op while reporting is off.
///
/// The warnings recorded so far ride along with this event and are then
/// cleared, whether the throttle sent the event or dropped it: they
/// belong to this failure, not to an unrelated one hours later.
pub fn capture_error(message: &str) {
    sentry::capture_message(message, Level::Error);
    sentry::configure_scope(sentry::Scope::clear_breadcrumbs);
}

/// Record `message` as a warning breadcrumb for the next event.
pub fn breadcrumb(message: &str) {
    sentry::add_breadcrumb(sentry::Breadcrumb {
        level: Level::Warning,
        message: Some(message.to_owned()),
        ..sentry::Breadcrumb::default()
    });
}

/// Tag each panic event with where it panicked.
///
/// Without the `backtrace` feature a panic event carries only its message,
/// and `unwrap`/`expect` give the same message at every call site. The
/// location tells those apart, both in Sentry and in [`issue_key`], so a
/// loop at one site can't use up the throttle budget of another. The tag
/// lives in a scope pushed for the panic alone, so it can't leak onto a
/// later event.
fn tag_panic_location() {
    let next = std::panic::take_hook();
    std::panic::set_hook(Box::new(move |info| match info.location() {
        Some(location) => sentry::with_scope(
            |scope| scope.set_tag(PANIC_LOCATION_TAG, location),
            || next(info),
        ),
        None => next(info),
    }));
}

fn conf_path() -> Option<PathBuf> {
    // systemd sets HOME for the unit's User=. Without it there is no
    // anthias.conf to honour, so `init` treats that as opted out rather
    // than guess; an explicit SENTRY_DSN still wins, as documented above.
    std::env::var_os("HOME").map(|home| Path::new(&home).join(".anthias/anthias.conf"))
}

/// The DSN to report to, or `None` for "don't report".
fn resolve_dsn(env_dsn: Option<&str>, opted_out: bool, debug_build: bool) -> Option<String> {
    if let Some(dsn) = env_dsn {
        return (!dsn.is_empty()).then(|| dsn.to_owned());
    }
    if opted_out || debug_build {
        return None;
    }
    Some(DEFAULT_SENTRY_DSN.to_owned())
}

/// Whether `anthias.conf` at `path` opts out of analytics and error
/// reporting. A missing or unreadable file does not.
fn opted_out(path: &Path) -> bool {
    std::fs::read_to_string(path).is_ok_and(|text| parse_opt_out(&text))
}

/// `bin/analytics_opt_out.sh`, line for line: the last
/// `analytics_opt_out` in `[main]` wins, the key is case-insensitive, `=`
/// or `:` separates it from the value, and 1/yes/true/on mean "opted out".
fn parse_opt_out(text: &str) -> bool {
    let mut section = "";
    let mut value = String::new();
    for raw in text.lines() {
        let line = raw.trim_end_matches('\r').trim_start_matches([' ', '\t']);
        if line.starts_with(['#', ';']) {
            continue;
        }
        if let Some(rest) = line.strip_prefix('[') {
            section = rest.split(']').next().unwrap_or_default();
            continue;
        }
        if section != "main" {
            continue;
        }
        let Some(split_at) = line.find(['=', ':']) else {
            continue;
        };
        let key = line[..split_at].trim_end_matches([' ', '\t']);
        if key.eq_ignore_ascii_case("analytics_opt_out") {
            value = line[split_at + 1..]
                .trim_matches([' ', '\t'])
                .to_ascii_lowercase();
        }
    }
    matches!(value.as_str(), "1" | "yes" | "true" | "on")
}

/// A stand-in for the Sentry issue `event` will group into: what it says
/// failed and, for a panic, where.
fn issue_key(event: &Event<'_>) -> u64 {
    let mut hasher = DefaultHasher::new();
    if let Some(exception) = event.exception.values.first() {
        exception.ty.hash(&mut hasher);
        exception.value.hash(&mut hasher);
        event.tags.get(PANIC_LOCATION_TAG).hash(&mut hasher);
    } else {
        event.message.hash(&mut hasher);
        event
            .logentry
            .as_ref()
            .map(|e| &e.message)
            .hash(&mut hasher);
    }
    hasher.finish()
}

/// Keep occurrences 1, 2, 4, 8, … of an issue within the window.
fn keep(count: u64) -> bool {
    count.is_power_of_two()
}

fn throttle(mut event: Event<'static>, redis: SocketAddr) -> Option<Event<'static>> {
    let key = issue_key(&event);
    let count = shared_count(key, redis).unwrap_or_else(|| local_count(key, Instant::now()));
    if !keep(count) {
        return None;
    }
    if count > 1 {
        event
            .tags
            .insert("throttle.occurrence".to_owned(), count.to_string());
    }
    Some(event)
}

/// Increment a throttle counter and make sure it expires, in one atomic
/// step. Separate `SET NX EX` and `INCR` calls race: a counter that
/// expires between them is recreated by `INCR` with no TTL, and that issue
/// then stays throttled for good. The TTL check also heals a counter that
/// was ever left without one.
const THROTTLE_INCR_LUA: &str = "local c = redis.call('INCR', KEYS[1]) \
     if c == 1 or redis.call('TTL', KEYS[1]) < 0 then \
     redis.call('EXPIRE', KEYS[1], ARGV[1]) end \
     return c";

/// `key`'s running count in the device-wide window, or `None` when Redis
/// can't answer.
fn shared_count(key: u64, redis: SocketAddr) -> Option<u64> {
    let mut rdb = Connection::connect_with_timeout(redis, THROTTLE_REDIS_TIMEOUT).ok()?;
    let name = format!("{THROTTLE_REDIS_PREFIX}{key:016x}");
    let ttl = THROTTLE_WINDOW.as_secs().to_string();
    let reply = rdb
        .command(&[
            b"EVAL",
            THROTTLE_INCR_LUA.as_bytes(),
            b"1",
            name.as_bytes(),
            ttl.as_bytes(),
        ])
        .ok()?;
    match reply {
        RedisValue::Int(count) => u64::try_from(count).ok(),
        _ => None,
    }
}

fn local_count(key: u64, now: Instant) -> u64 {
    let mut guard = LOCAL_COUNTS.lock().unwrap_or_else(PoisonError::into_inner);
    let counts = guard.get_or_insert_with(HashMap::new);
    counts.retain(|_, (start, _)| now.duration_since(*start) < THROTTLE_WINDOW);
    if counts.len() >= THROTTLE_MAX_KEYS && !counts.contains_key(&key) {
        // Forgetting windows can only let more events through, never fewer.
        counts.clear();
    }
    let entry = counts.entry(key).or_insert((now, 0));
    entry.1 += 1;
    entry.1
}

struct CurlTransportFactory;

impl TransportFactory for CurlTransportFactory {
    fn create_transport_with_options(
        &self,
        options: sentry::TransportOptions,
    ) -> Arc<dyn Transport> {
        Arc::new(CurlTransport {
            url: options.dsn.envelope_api_url().to_string(),
            auth: options.dsn.to_auth(Some(&options.user_agent)).to_string(),
        })
    }
}

/// Sends each envelope synchronously with one `curl` call. Events from the
/// agent are rare, and sending inline means a panic's event is out before
/// the process exits, with no queue to flush.
struct CurlTransport {
    url: String,
    auth: String,
}

impl Transport for CurlTransport {
    fn send_envelope(&self, envelope: Envelope) {
        let mut body = Vec::new();
        if envelope.to_writer(&mut body).is_err() {
            return;
        }
        if let Err(error) = self.post(&body) {
            // Not warn!: that would add a breadcrumb about the transport
            // to the next event, which is noise for whoever reads it.
            eprintln!("WARNING: Unable to send an error report to Sentry: {error}");
        }
    }
}

impl CurlTransport {
    fn post(&self, body: &[u8]) -> Result<(), String> {
        let mut child = Command::new("curl")
            .args([
                "--silent",
                "--show-error",
                "--fail",
                "--output",
                "/dev/null",
            ])
            .args(["--connect-timeout", CURL_CONNECT_TIMEOUT_SECONDS])
            .args(["--max-time", CURL_MAX_TIME_SECONDS])
            .args(["--header", "Content-Type: application/x-sentry-envelope"])
            .arg("--header")
            .arg(format!("X-Sentry-Auth: {}", self.auth))
            .args(["--data-binary", "@-", &self.url])
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .spawn()
            .map_err(|error| format!("unable to run curl: {error}"))?;
        // Dropping stdin at the end of this block closes the pipe, so curl
        // sees EOF. A failed write (curl exited early, e.g. on a refused
        // connection) is only reported after the wait below: returning
        // first would drop `Child` unreaped and leave a zombie curl under
        // the long-lived agent.
        let written = match child.stdin.take() {
            Some(mut stdin) => stdin
                .write_all(body)
                .map_err(|error| format!("unable to write to curl: {error}")),
            None => Ok(()),
        };
        let status = child
            .wait()
            .map_err(|error| format!("curl did not finish: {error}"))?;
        written?;
        if status.success() {
            Ok(())
        } else {
            Err(format!("curl {status}"))
        }
    }
}

#[cfg(test)]
mod tests {
    use sentry::protocol::Exception;

    use super::*;

    #[test]
    fn opt_out_matches_the_shell_reader() {
        assert!(parse_opt_out("[main]\nanalytics_opt_out = true\n"));
        assert!(parse_opt_out("[main]\r\n  Analytics_Opt_Out: YES\r\n"));
        assert!(parse_opt_out("[main]\nanalytics_opt_out=1\n"));
        assert!(parse_opt_out("[main]\nanalytics_opt_out = on\n"));
        // The last value wins.
        assert!(!parse_opt_out(
            "[main]\nanalytics_opt_out = true\nanalytics_opt_out = false\n"
        ));
        // Only [main] counts, and comments don't.
        assert!(!parse_opt_out("[viewer]\nanalytics_opt_out = true\n"));
        assert!(!parse_opt_out("[main]\n# analytics_opt_out = true\n"));
        assert!(!parse_opt_out("[main]\n; analytics_opt_out = true\n"));
        assert!(!parse_opt_out("[main]\nanalytics_opt_out = maybe\n"));
        assert!(!parse_opt_out(""));
    }

    #[test]
    fn a_missing_conf_does_not_opt_out() {
        assert!(!opted_out(Path::new("/nonexistent/anthias.conf")));
    }

    #[test]
    fn dsn_resolution_follows_the_server() {
        let custom = "https://key@example.com/1";
        // An explicit DSN wins, in any build and despite the opt-out.
        assert_eq!(
            resolve_dsn(Some(custom), true, true).as_deref(),
            Some(custom)
        );
        assert_eq!(resolve_dsn(Some(""), false, false), None);
        // Otherwise the project DSN, unless opted out or a debug build.
        assert_eq!(
            resolve_dsn(None, false, false).as_deref(),
            Some(DEFAULT_SENTRY_DSN)
        );
        assert_eq!(resolve_dsn(None, true, false), None);
        assert_eq!(resolve_dsn(None, false, true), None);
    }

    #[test]
    fn the_default_dsn_parses() {
        assert!(DEFAULT_SENTRY_DSN.parse::<sentry::types::Dsn>().is_ok());
    }

    #[test]
    fn throttle_keeps_powers_of_two() {
        let kept: Vec<u64> = (1..=20).filter(|&n| keep(n)).collect();
        assert_eq!(kept, [1, 2, 4, 8, 16]);
    }

    #[test]
    fn local_count_restarts_after_the_window() {
        let start = Instant::now();
        let key = 0xfeed;
        assert_eq!(local_count(key, start), 1);
        assert_eq!(local_count(key, start), 2);
        assert_eq!(local_count(key, start + THROTTLE_WINDOW), 1);
    }

    #[test]
    fn issues_are_told_apart_by_what_failed() {
        let panic = |value: &str| Event {
            exception: vec![Exception {
                ty: "panic".into(),
                value: Some(value.into()),
                ..Default::default()
            }]
            .into(),
            ..Default::default()
        };
        let message = |text: &str| Event {
            message: Some(text.into()),
            ..Default::default()
        };
        assert_eq!(issue_key(&panic("a")), issue_key(&panic("a")));
        assert_ne!(issue_key(&panic("a")), issue_key(&panic("b")));
        let at = |value: &str, location: &str| {
            let mut event = panic(value);
            event
                .tags
                .insert(PANIC_LOCATION_TAG.to_owned(), location.to_owned());
            event
        };
        // The same message from two call sites is two issues.
        assert_eq!(
            issue_key(&at("a", "x.rs:1:1")),
            issue_key(&at("a", "x.rs:1:1"))
        );
        assert_ne!(
            issue_key(&at("a", "x.rs:1:1")),
            issue_key(&at("a", "x.rs:2:1"))
        );
        assert_eq!(issue_key(&message("x")), issue_key(&message("x")));
        assert_ne!(issue_key(&message("x")), issue_key(&message("y")));
    }

    /// Reads one RESP array of bulk strings, as `Connection::send` writes it.
    fn read_command(reader: &mut impl std::io::BufRead) -> Vec<Vec<u8>> {
        let mut line = String::new();
        reader.read_line(&mut line).unwrap();
        let count: usize = line.trim_end().strip_prefix('*').unwrap().parse().unwrap();
        (0..count)
            .map(|_| {
                line.clear();
                reader.read_line(&mut line).unwrap();
                let len: usize = line.trim_end().strip_prefix('$').unwrap().parse().unwrap();
                let mut arg = vec![0; len + 2];
                std::io::Read::read_exact(reader, &mut arg).unwrap();
                arg.truncate(len);
                arg
            })
            .collect()
    }

    #[test]
    fn breadcrumbs_go_with_the_next_event_only() {
        let events = sentry::test::with_captured_events(|| {
            breadcrumb("redis blip");
            capture_error("first failure");
            capture_error("second failure");
        });
        assert_eq!(events.len(), 2);
        let crumbs = |i: usize| -> Vec<String> {
            events[i]
                .breadcrumbs
                .values
                .iter()
                .filter_map(|b| b.message.clone())
                .collect()
        };
        assert_eq!(crumbs(0), ["redis blip"]);
        assert_eq!(crumbs(1), Vec::<String>::new());
    }

    #[test]
    fn shared_count_bumps_and_expires_in_one_command() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let address = listener.local_addr().unwrap();
        let server = std::thread::spawn(move || {
            let (stream, _) = listener.accept().unwrap();
            let mut writer = stream.try_clone().unwrap();
            let mut reader = std::io::BufReader::new(stream);
            let command = read_command(&mut reader);
            writer.write_all(b":3\r\n").unwrap();
            // Nothing else may follow: a second command would reopen the
            // window in which the counter can expire and lose its TTL.
            let mut rest = Vec::new();
            std::io::Read::read_to_end(&mut reader, &mut rest).unwrap();
            (command, rest)
        });
        assert_eq!(shared_count(0xabc, address), Some(3));
        let (command, rest) = server.join().unwrap();
        assert_eq!(rest, b"");
        let expected: [&[u8]; 5] = [
            b"EVAL",
            THROTTLE_INCR_LUA.as_bytes(),
            b"1",
            b"sentry-throttle:host-agent:0000000000000abc",
            b"86400",
        ];
        assert_eq!(command, expected);
    }

    /// Against a real Redis: `ANTHIAS_TEST_REDIS=127.0.0.1:6379 cargo test`.
    #[test]
    fn shared_count_gives_a_counter_without_a_ttl_one() {
        let Some(address) = std::env::var("ANTHIAS_TEST_REDIS")
            .ok()
            .and_then(|a| a.parse::<SocketAddr>().ok())
        else {
            return;
        };
        let key = 0x7e57_0000_0000_0001;
        let name = format!("{THROTTLE_REDIS_PREFIX}{key:016x}");
        let mut rdb = Connection::connect(address).unwrap();
        rdb.command(&[b"DEL", name.as_bytes()]).unwrap();
        assert_eq!(shared_count(key, address), Some(1));
        assert_eq!(shared_count(key, address), Some(2));
        // What INCR alone leaves behind when the counter expired between
        // the old SET NX EX and INCR: a counter with no TTL.
        rdb.command(&[b"PERSIST", name.as_bytes()]).unwrap();
        assert_eq!(shared_count(key, address), Some(3));
        let ttl = rdb.command(&[b"TTL", name.as_bytes()]).unwrap();
        assert!(
            matches!(ttl, RedisValue::Int(t) if t > 0 && t <= 86_400),
            "{ttl:?}"
        );
        rdb.command(&[b"DEL", name.as_bytes()]).unwrap();
    }
}
