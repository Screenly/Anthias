//! The bare-metal backend of `GET /api/v2/system/logs`.
//!
//! The contract is defined in `anthias_common.journal`, which the server
//! keeps using: the caps, the filter allowlists, the `journalctl` argv and
//! the reply key. This module mirrors it; `rust/scripts/check_host_agent.py`
//! runs both agents and fails if their replies differ by a byte.

use std::borrow::Cow;
use std::io::{self, Read};
use std::path::PathBuf;
use std::process::{Child, Command, ExitStatus, Stdio};
use std::sync::mpsc;
use std::thread;
use std::time::{Duration, Instant, SystemTime};

use serde_json::{Map, Value};

use crate::py::{self, Json};

pub const JOURNAL_LOGS_COMMAND: &str = "journal_logs";
const DEFAULT_COUNT: i64 = 500;
const MAX_COUNT: i64 = 2000;
const MAX_PAYLOAD_BYTES: usize = 4 * 1024 * 1024;
pub const RESULT_TTL_SECONDS: u32 = 60;
const SUBPROCESS_TIMEOUT: Duration = Duration::from_secs(20);
const STDERR_KEEP_BYTES: usize = 500;

const PERSISTENT_JOURNAL_DIR: &str = "/var/log/journal";
const VOLATILE_JOURNAL_DIR: &str = "/run/log/journal";

const PERMISSION_ERROR: &str = "The host agent cannot read the system journal (insufficient permissions). \
     Update anthias-host-agent.service so it runs with SupplementaryGroups=systemd-journal, \
     then restart it.";

/// `result_key`.
pub fn result_key(request_id: &str) -> String {
    format!("host:journal:{request_id}")
}

/// `clamp_count(args.get('count'))`, including `int()`'s coercions.
fn clamp_count(count: Option<&Value>) -> i64 {
    let value = match count {
        Some(Value::Bool(b)) => Some(i64::from(*b)),
        Some(Value::Number(n)) => n
            .as_i64()
            .or_else(|| n.as_u64().map(|_| i64::MAX))
            // `int(float)` truncates toward zero; the cast saturates, which
            // the clamp below makes harmless.
            .or_else(|| {
                #[allow(clippy::cast_possible_truncation)]
                n.as_f64().map(|f| f.trunc() as i64)
            }),
        Some(Value::String(s)) => py::int_from_str(s),
        _ => None,
    };
    value.map_or(DEFAULT_COUNT, |v| v.clamp(1, MAX_COUNT))
}

#[derive(Clone, Copy)]
enum Pattern {
    Unit,
    Container,
    Timespec,
}

impl Pattern {
    /// The longest value the allowlist can match, in bytes. Every character
    /// the allowlists accept is ASCII, so this is also its length in
    /// characters.
    const fn max_len(self) -> usize {
        match self {
            Self::Unit | Self::Container => 128,
            Self::Timespec => 64,
        }
    }

    /// The allowlist regexes (`UNIT_RE`, `CONTAINER_RE`, `TIMESPEC_RE`),
    /// matched against the whole value.
    ///
    /// `hostcmd` arrives over the unauthenticated local Redis, so a filter
    /// can be as long as a bulk string (64 MiB). The length is checked
    /// first, as the regex's `{0,127}` / `{1,64}` bound stops Python's
    /// matcher early, and the scan is over bytes in place: nothing is
    /// copied before a value is known to fit. Non-ASCII bytes are never in
    /// an allowlist, so a byte scan accepts exactly what a char scan would.
    fn matches(self, value: &str) -> bool {
        let bytes = value.as_bytes();
        if bytes.is_empty() || bytes.len() > self.max_len() {
            return false;
        }
        match self {
            Self::Unit | Self::Container => {
                let allowed = |b: u8| match self {
                    Self::Unit => b.is_ascii_alphanumeric() || b"@:_.\\*?-".contains(&b),
                    _ => b.is_ascii_alphanumeric() || b"_.-".contains(&b),
                };
                bytes[0].is_ascii_alphanumeric() && bytes[1..].iter().all(|&b| allowed(b))
            }
            Self::Timespec => bytes
                .iter()
                .all(|&b| b.is_ascii_alphanumeric() || b" :@+-".contains(&b)),
        }
    }
}

/// How much of a rejected filter the error quotes. Anything the server can
/// send is far shorter (it applies the same allowlists first), so replies
/// stay byte-identical to the Python agent's for real requests; past this,
/// `repr()` of the whole value would cost up to five times its size once
/// JSON-escaped.
const QUOTED_FILTER_MAX_BYTES: usize = 1024;

/// `repr(value)` for the rejection message, cut to its first
/// `QUOTED_FILTER_MAX_BYTES` bytes (at a character boundary) when longer.
fn quote_rejected(value: &str) -> String {
    if value.len() <= QUOTED_FILTER_MAX_BYTES {
        return py::repr(value);
    }
    let mut cut = QUOTED_FILTER_MAX_BYTES;
    while !value.is_char_boundary(cut) {
        cut -= 1;
    }
    format!("{}... ({} bytes)", py::repr(&value[..cut]), value.len())
}

/// One filter value as Python sees it: `str(value)`, and whether it is
/// truthy (only truthy filters reach the argv).
enum Filter<'a> {
    Absent,
    Present { text: Cow<'a, str>, truthy: bool },
    Unsupported,
}

fn filter(value: Option<&Value>) -> Filter<'_> {
    match value {
        None | Some(Value::Null) => Filter::Absent,
        Some(Value::String(s)) if s.is_empty() => Filter::Absent,
        Some(Value::String(s)) => Filter::Present {
            text: Cow::Borrowed(s),
            truthy: true,
        },
        Some(Value::Bool(b)) => Filter::Present {
            text: Cow::Borrowed(if *b { "True" } else { "False" }),
            truthy: *b,
        },
        Some(Value::Number(n)) if n.is_i64() || n.is_u64() => Filter::Present {
            text: Cow::Owned(n.to_string()),
            truthy: n.as_i64() != Some(0),
        },
        // Python would stringify these too (`'1.5'`, `"['a']"`). The server
        // only ever sends strings, so refuse rather than reimplement repr().
        Some(_) => Filter::Unsupported,
    }
}

/// `build_journalctl_argv(**args)`, or the message `JournalRequestError`
/// would carry.
pub fn build_argv(request: &Map<String, Value>) -> Result<Vec<String>, String> {
    let fields = [
        ("unit", Pattern::Unit),
        ("container", Pattern::Container),
        ("since", Pattern::Timespec),
        ("until", Pattern::Timespec),
    ];
    let mut values: Vec<Option<String>> = Vec::with_capacity(fields.len());
    for (name, pattern) in fields {
        match filter(request.get(name)) {
            Filter::Absent => values.push(None),
            Filter::Unsupported => {
                return Err(format!("Invalid {name} filter: unsupported value type"));
            }
            Filter::Present { text, truthy } => {
                if !pattern.matches(&text) {
                    return Err(format!("Invalid {name} filter: {}", quote_rejected(&text)));
                }
                values.push(truthy.then(|| text.into_owned()));
            }
        }
    }

    let mut argv: Vec<String> = ["journalctl", "--no-pager", "--output=json", "--all"]
        .map(String::from)
        .to_vec();
    argv.push(format!("--lines={}", clamp_count(request.get("count"))));
    let [unit, container, since, until] =
        <[Option<String>; 4]>::try_from(values).map_err(|_| String::new())?;
    if let Some(unit) = unit {
        argv.push(format!("--unit={unit}"));
    }
    if let Some(since) = since {
        argv.push(format!("--since={since}"));
    }
    if let Some(until) = until {
        argv.push(format!("--until={until}"));
    }
    if let Some(container) = container {
        // A match expression, not an option, so it goes last.
        argv.push(format!("CONTAINER_NAME={container}"));
    }
    Ok(argv)
}

/// Journal files in `<dir>/*/*.journal*`, as Python's `glob` finds them
/// (hidden names don't match `*`).
fn journal_files(dir: &str) -> Vec<PathBuf> {
    let visible = |name: &str| !name.starts_with('.');
    let Ok(machines) = std::fs::read_dir(dir) else {
        return Vec::new();
    };
    let mut files = Vec::new();
    for machine in machines.flatten() {
        let name = machine.file_name();
        if !name.to_str().is_some_and(visible) || !machine.path().is_dir() {
            continue;
        }
        let Ok(entries) = std::fs::read_dir(machine.path()) else {
            continue;
        };
        for entry in entries.flatten() {
            let name = entry.file_name();
            if name
                .to_str()
                .is_some_and(|n| visible(n) && n.contains(".journal"))
            {
                files.push(entry.path());
            }
        }
    }
    files
}

fn newest_mtime(dir: &str) -> Option<SystemTime> {
    journal_files(dir)
        .iter()
        .filter_map(|path| std::fs::metadata(path).and_then(|m| m.modified()).ok())
        .max()
}

/// `journal_is_persistent`: is journald writing to `/var/log/journal`
/// right now, judged by which location holds the freshest file.
fn journal_is_persistent() -> bool {
    let Some(persistent) = newest_mtime(PERSISTENT_JOURNAL_DIR) else {
        return false;
    };
    newest_mtime(VOLATILE_JOURNAL_DIR).is_none_or(|volatile| persistent >= volatile)
}

/// `system_journal_is_readable`: `access(R_OK)` on the system journal files,
/// which honours the ACL journald grants. `user-*.journal` is skipped
/// because a user can always read their own.
fn system_journal_is_readable() -> bool {
    let candidates: Vec<PathBuf> = [PERSISTENT_JOURNAL_DIR, VOLATILE_JOURNAL_DIR]
        .iter()
        .flat_map(|dir| journal_files(dir))
        .filter(|path| {
            !path
                .file_name()
                .and_then(std::ffi::OsStr::to_str)
                .is_some_and(|n| n.starts_with("user-"))
        })
        .collect();
    candidates.is_empty()
        || candidates
            .iter()
            .any(|path| rustix::fs::access(path.as_path(), rustix::fs::Access::READ_OK).is_ok())
}

/// How many 64 KiB reads may wait between the pipe readers and the trim
/// loop: 1 MiB at most, independent of how much journalctl prints.
const PIPE_QUEUE_CHUNKS: usize = 16;

enum Chunk {
    Stdout(Vec<u8>),
    Stderr(Vec<u8>),
    Closed,
    ReadError(io::Error),
}

fn pump(
    mut source: impl Read + Send + 'static,
    wrap: fn(Vec<u8>) -> Chunk,
    tx: mpsc::SyncSender<Chunk>,
) {
    thread::spawn(move || {
        let mut buffer = vec![0u8; 64 * 1024];
        loop {
            match source.read(&mut buffer) {
                Ok(0) => break,
                // Interrupted reads are not EOF: keep draining the pipe.
                Err(error) if error.kind() == io::ErrorKind::Interrupted => {}
                Err(error) => {
                    let _ = tx.send(Chunk::ReadError(error));
                    return;
                }
                Ok(n) => {
                    if tx.send(wrap(buffer[..n].to_vec())).is_err() {
                        break;
                    }
                }
            }
        }
        let _ = tx.send(Chunk::Closed);
    });
}

struct Completed {
    status: ExitStatus,
    stdout: Vec<u8>,
    stderr: Vec<u8>,
}

enum RunError {
    Spawn(io::Error),
    Read(io::Error),
    Timeout,
}

fn kill(child: &mut Child) {
    let _ = child.kill();
    let _ = child.wait();
}

/// `_run_journalctl`: drain both pipes, keep only the newest
/// `MAX_PAYLOAD_BYTES + 1` bytes of stdout and the first 500 of stderr, and
/// give the whole thing one 20 s deadline.
fn run_journalctl(argv: &[String]) -> Result<Completed, RunError> {
    let deadline = Instant::now() + SUBPROCESS_TIMEOUT;
    let mut child = Command::new(&argv[0])
        .args(&argv[1..])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(RunError::Spawn)?;

    // Bounded, so a reader thread blocks (and journalctl with it) instead of
    // queueing output faster than the loop below trims it.
    let (tx, rx) = mpsc::sync_channel(PIPE_QUEUE_CHUNKS);
    if let Some(stdout) = child.stdout.take() {
        pump(stdout, Chunk::Stdout, tx.clone());
    }
    if let Some(stderr) = child.stderr.take() {
        pump(stderr, Chunk::Stderr, tx);
    }

    let mut stdout = Vec::new();
    let mut stderr = Vec::new();
    let mut open = 2;
    while open > 0 {
        // Checked before every chunk: a steady stream of queued chunks must
        // not keep `recv_timeout` succeeding past the deadline.
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            kill(&mut child);
            return Err(RunError::Timeout);
        }
        match rx.recv_timeout(remaining) {
            Ok(Chunk::Stdout(chunk)) => {
                stdout.extend_from_slice(&chunk);
                let overflow = stdout.len().saturating_sub(MAX_PAYLOAD_BYTES + 1);
                if overflow > 0 {
                    stdout.drain(..overflow);
                }
            }
            Ok(Chunk::Stderr(chunk)) => {
                let room = STDERR_KEEP_BYTES.saturating_sub(stderr.len());
                stderr.extend_from_slice(&chunk[..chunk.len().min(room)]);
            }
            Ok(Chunk::ReadError(error)) => {
                kill(&mut child);
                return Err(RunError::Read(error));
            }
            Ok(Chunk::Closed) => open -= 1,
            Err(mpsc::RecvTimeoutError::Timeout) => {
                kill(&mut child);
                return Err(RunError::Timeout);
            }
            Err(mpsc::RecvTimeoutError::Disconnected) => break,
        }
    }

    // The pipes can close before the process exits; the deadline still holds.
    loop {
        match child.try_wait() {
            Ok(Some(status)) => {
                return Ok(Completed {
                    status,
                    stdout,
                    stderr,
                });
            }
            Ok(None) if Instant::now() < deadline => thread::sleep(Duration::from_millis(10)),
            Ok(None) | Err(_) => {
                kill(&mut child);
                return Err(RunError::Timeout);
            }
        }
    }
}

fn error_reply(message: &str) -> String {
    py::json_object(&[("ok", Json::Bool(false)), ("error", Json::Str(message))])
}

/// `collect_journal_logs` minus the Redis write: the JSON reply for one
/// request. Every path produces exactly one reply.
pub fn collect(request_id: &str, request: &Map<String, Value>) -> String {
    let argv = match build_argv(request) {
        Ok(argv) => argv,
        Err(error) => {
            crate::warn!("Rejecting journal request {request_id}: {error}");
            return error_reply(&error);
        }
    };

    if !system_journal_is_readable() {
        crate::warn!(
            "Refusing journal request {request_id}: the host agent cannot read the system journal. \
             The unit needs SupplementaryGroups=systemd-journal."
        );
        return error_reply(PERMISSION_ERROR);
    }

    crate::info!("Collecting journal snapshot {request_id}: {argv:?}");
    let completed = match run_journalctl(&argv) {
        Ok(completed) => completed,
        Err(RunError::Timeout) => {
            crate::warn!(
                "journalctl timed out after {}s for request {request_id}",
                SUBPROCESS_TIMEOUT.as_secs()
            );
            return error_reply("Timed out reading the system journal.");
        }
        Err(RunError::Read(error)) => {
            crate::warn!("Unable to read journalctl output for request {request_id}: {error}");
            return error_reply("Unable to read the system journal output.");
        }
        Err(RunError::Spawn(error)) => {
            crate::warn!("Unable to execute journalctl: {error}");
            return error_reply("journalctl is not available on this host.");
        }
    };

    if !completed.status.success() {
        let stderr = String::from_utf8_lossy(&completed.stderr);
        let stderr: String = py::strip(&stderr).chars().take(STDERR_KEEP_BYTES).collect();
        crate::warn!(
            "journalctl exited {} for request {request_id}: {stderr}",
            completed.status
        );
        return error_reply(if stderr.is_empty() {
            "journalctl failed with no output."
        } else {
            &stderr
        });
    }

    let (payload, truncated) = trim_payload(&completed.stdout);
    py::json_object(&[
        ("ok", Json::Bool(true)),
        ("payload", Json::Str(&payload)),
        ("truncated", Json::Bool(truncated)),
        ("persistent", Json::Bool(journal_is_persistent())),
    ])
}

/// Decode the kept stdout and cap it at `MAX_PAYLOAD_BYTES`, keeping the
/// newest bytes. Decoded before measuring, as Python does, so replacement
/// characters count towards the cap.
fn trim_payload(stdout: &[u8]) -> (String, bool) {
    let decoded = String::from_utf8_lossy(stdout).into_owned();
    if decoded.len() <= MAX_PAYLOAD_BYTES {
        return (decoded, false);
    }
    let tail = &decoded.as_bytes()[decoded.len() - MAX_PAYLOAD_BYTES..];
    (String::from_utf8_lossy(tail).into_owned(), true)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn args(value: &Value) -> Map<String, Value> {
        value.as_object().unwrap().clone()
    }

    struct InterruptedReader {
        data: io::Cursor<Vec<u8>>,
        interrupt: bool,
    }

    impl Read for InterruptedReader {
        fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
            self.interrupt = !self.interrupt;
            if self.interrupt {
                Err(io::ErrorKind::Interrupted.into())
            } else {
                self.data.read(buffer)
            }
        }
    }

    #[test]
    fn pipe_reader_retries_interruptions_and_drains_past_the_cap() {
        let data = vec![b'x'; MAX_PAYLOAD_BYTES + 128 * 1024];
        let (tx, rx) = mpsc::sync_channel(PIPE_QUEUE_CHUNKS);
        pump(
            InterruptedReader {
                data: io::Cursor::new(data.clone()),
                interrupt: false,
            },
            Chunk::Stdout,
            tx,
        );
        let mut received = Vec::new();
        loop {
            match rx.recv_timeout(Duration::from_secs(5)).unwrap() {
                Chunk::Stdout(chunk) => received.extend(chunk),
                Chunk::Closed => break,
                _ => panic!("unexpected pipe event"),
            }
        }
        assert_eq!(received, data);
        assert!(rx.recv().is_err());
    }

    #[test]
    fn pipe_reader_reports_failures_instead_of_eof() {
        struct FailedReader;
        impl Read for FailedReader {
            fn read(&mut self, _buffer: &mut [u8]) -> io::Result<usize> {
                Err(io::ErrorKind::PermissionDenied.into())
            }
        }
        let (tx, rx) = mpsc::sync_channel(PIPE_QUEUE_CHUNKS);
        pump(FailedReader, Chunk::Stderr, tx);
        match rx.recv_timeout(Duration::from_secs(5)).unwrap() {
            Chunk::ReadError(error) => assert_eq!(error.kind(), io::ErrorKind::PermissionDenied),
            _ => panic!("read failure was not reported"),
        }
        assert!(rx.recv().is_err());
    }

    #[test]
    fn argv_matches_python() {
        assert_eq!(
            build_argv(&args(&json!({}))).unwrap(),
            [
                "journalctl",
                "--no-pager",
                "--output=json",
                "--all",
                "--lines=500"
            ]
        );
        assert_eq!(
            build_argv(&args(&json!({
                "count": 50, "unit": "docker.service", "container": "anthias-server",
                "since": "-1h", "until": "2026-01-01 00:00:00"
            })))
            .unwrap(),
            [
                "journalctl",
                "--no-pager",
                "--output=json",
                "--all",
                "--lines=50",
                "--unit=docker.service",
                "--since=-1h",
                "--until=2026-01-01 00:00:00",
                "CONTAINER_NAME=anthias-server",
            ]
        );
        assert_eq!(
            build_argv(&args(&json!({"unit": 0, "since": false})))
                .unwrap()
                .len(),
            5
        );
        assert_eq!(
            build_argv(&args(&json!({"unit": true}))).unwrap()[5],
            "--unit=True"
        );
    }

    #[test]
    fn rejects_like_python() {
        assert_eq!(
            build_argv(&args(&json!({"unit": "--follow"}))).unwrap_err(),
            "Invalid unit filter: '--follow'"
        );
        assert_eq!(
            build_argv(&args(&json!({"unit": "ok.service", "container": "a b"}))).unwrap_err(),
            "Invalid container filter: 'a b'"
        );
        assert_eq!(
            build_argv(&args(&json!({"since": "1h\n"}))).unwrap_err(),
            "Invalid since filter: '1h\\n'"
        );
        assert!(build_argv(&args(&json!({"until": "x".repeat(65)}))).is_err());
        assert!(build_argv(&args(&json!({"unit": format!("a{}", "b".repeat(127))}))).is_ok());
        assert!(build_argv(&args(&json!({"unit": format!("a{}", "b".repeat(128))}))).is_err());
        assert!(build_argv(&args(&json!({"unit": ["a"]}))).is_err());
    }

    #[test]
    fn oversized_filters_are_rejected_before_scanning() {
        for pattern in [Pattern::Unit, Pattern::Container, Pattern::Timespec] {
            let limit = pattern.max_len();
            assert!(pattern.matches(&"a".repeat(limit)));
            assert!(!pattern.matches(&"a".repeat(limit + 1)));
            assert!(!pattern.matches(""));
        }
        // Multi-byte characters are never allowed, whatever the length.
        assert!(!Pattern::Unit.matches("é"));
        assert!(!Pattern::Timespec.matches(&"é".repeat(32)));

        // A filter as long as the Redis client allows: rejected, and the
        // error quotes a bounded prefix, cut at a character boundary.
        // 16 MiB: 'a' then two-byte characters, so byte 1024 falls inside
        // one and the cut has to step back to 1023.
        let huge = format!("a{}", "\u{e9}".repeat(8 * 1024 * 1024));
        let huge_len = huge.len();
        let error = build_argv(&args(&json!({"unit": huge}))).unwrap_err();
        assert_eq!(
            error,
            format!(
                "Invalid unit filter: 'a{}'... ({huge_len} bytes)",
                "\u{e9}".repeat(511)
            )
        );
    }

    #[test]
    fn rejections_up_to_the_quote_cap_match_python() {
        // Past the allowlist's own limit but within the quote cap: the
        // whole value is quoted, exactly as `{value!r}` would.
        let value = "a".repeat(QUOTED_FILTER_MAX_BYTES);
        assert_eq!(
            build_argv(&args(&json!({"until": value}))).unwrap_err(),
            format!("Invalid until filter: '{value}'")
        );
    }

    #[test]
    fn count_coercion() {
        assert_eq!(clamp_count(None), 500);
        assert_eq!(clamp_count(Some(&json!(null))), 500);
        assert_eq!(clamp_count(Some(&json!(0))), 1);
        assert_eq!(clamp_count(Some(&json!(99999))), 2000);
        assert_eq!(clamp_count(Some(&json!(12.9))), 12);
        assert_eq!(clamp_count(Some(&json!(" 7 "))), 7);
        assert_eq!(clamp_count(Some(&json!("x"))), 500);
        assert_eq!(clamp_count(Some(&json!(true))), 1);
        assert_eq!(clamp_count(Some(&json!(u64::MAX))), 2000);
        assert_eq!(clamp_count(Some(&json!([1]))), 500);
        // Python's int() would read these as 1 and 7; non-ASCII digits are
        // deliberately unparseable here and fall back to the default.
        assert_eq!(clamp_count(Some(&json!("\u{661}"))), 500);
        assert_eq!(clamp_count(Some(&json!("\u{ff17}"))), 500);
    }

    #[test]
    fn payload_cap_keeps_the_newest_bytes() {
        let (small, truncated) = trim_payload(b"abc");
        assert_eq!((small.as_str(), truncated), ("abc", false));
        let mut big = vec![b'a'; MAX_PAYLOAD_BYTES];
        big.push(b'z');
        let (payload, truncated) = trim_payload(&big);
        assert!(truncated);
        assert_eq!(payload.len(), MAX_PAYLOAD_BYTES);
        assert!(payload.ends_with('z'));
    }

    #[test]
    fn payload_cap_can_cut_inside_a_utf8_character() {
        let data = "é".repeat(MAX_PAYLOAD_BYTES / 2 + 1) + "z";
        let (payload, truncated) = trim_payload(data.as_bytes());
        assert!(truncated);
        assert_eq!(payload, String::from_utf8_lossy(&data.as_bytes()[3..]));
        assert!(payload.starts_with('\u{fffd}'));
        assert!(payload.ends_with('z'));
    }

    #[test]
    fn reply_shape() {
        assert_eq!(error_reply("nope"), "{\"ok\": false, \"error\": \"nope\"}");
        assert_eq!(result_key("abc"), "host:journal:abc");
    }
}
