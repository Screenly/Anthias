# anthias_host_agent

The Anthias host agent as a single static binary (`anthias-host-agent`). It
runs on the host under systemd (`anthias-host-agent.service`) on Raspberry Pi
OS / Debian installs; Balena installs have no host agent. It replaces the Python
agent in `src/anthias_host_agent/`, which stays in the repository as the
reference for the contract below until the binary has shipped in a release.

It talks to nothing but the local Redis (`127.0.0.1:6379`), `/proc`, the
kernel over rtnetlink, and three external commands: `journalctl`,
`sudo systemctl reboot|poweroff` and `curl` (for the Internet probe and for
error reports). Its dependencies are `serde_json`, `rustix` and `sentry`
(the SDK core and its panic hook only, with no HTTP or TLS stack).

## Error reporting

Panics and failures someone has to act on (a refused reboot or shutdown,
rtnetlink failing) go to the same Sentry project as the containers, tagged
`component=host-agent`, with the build's release (`CalVer+short hash`,
`ANTHIAS_RELEASE` at build time). Warnings ride along as breadcrumbs; info
lines are never sent. `src/reporting.rs` has the details.

- `analytics_opt_out` in `~/.anthias/anthias.conf` turns it off, read the
  way `bin/analytics_opt_out.sh` reads it.
- `SENTRY_DSN` in the unit's environment wins: empty turns reporting off,
  anything else reports there.
- Debug builds never report to the project's DSN.
- Repeats are thinned per issue over a day (1st, 2nd, 4th, 8th, …), with the
  count in Redis under `sentry-throttle:host-agent:`, as the server does.

## The Redis contract

The containers read what the agent writes. These keys and payloads are
byte-compatible with the Python agent, and
[`rust/scripts/check_host_agent.py`](../scripts/check_host_agent.py) runs both
agents against the same Redis and fails on any difference. CI runs it for every
architecture.

### Written at startup

Written in this order after subscribing to `hostcmd`, and again whenever the
agent reconnects to Redis (a restarted Redis has lost them):

| Key | Value |
|---|---|
| `host:board_subtype` | `rockpi4`, `rk3566`, or `''` for an unknown board (`anthias_common.device_helper.detect_board_subtype`) |
| `host:device_model` | `/proc/device-tree/model`, sanitised (`read_device_tree_model`); `''` on x86 |
| `host:total_mem_kb` | `MemTotal` from `/proc/meminfo` in KiB, as a decimal string; `''` if unreadable |
| `host_agent_ready` | `true`, last |

### Commands on the `hostcmd` channel

A message is either a bare command name or a JSON object
`{"cmd": …, "id": …, "args": {…}}`. Anything that starts with `{` but isn't a
JSON object is treated as a bare name, and fails as an unknown command.

| Command | Effect |
|---|---|
| `reboot`, `shutdown` | `/usr/bin/sudo -n /usr/bin/systemctl reboot` / `poweroff` |
| `set_ip_addresses` | `ip_addresses_ready=false`; probe `https://1.1.1.1` up to 10 times, 1 s apart; then `ip_addresses` and `ip_addresses_ready=true` |
| `set_ip_addresses_fast` | the same without the probe |
| `journal_logs` | journal snapshot, below |

`ip_addresses` is a JSON list (`json.dumps` formatting: `["192.168.1.2", "fe80::…"]`)
of the IPv4 and IPv6 addresses on interfaces named `wlan*`, `eth*`, `wlp*`,
`enp*`, `eno*`, `ens*` or `end*`, link-local addresses excluded, in kernel dump
order.

With `TESTING` set to a non-empty value, every command except `journal_logs` is
logged instead of run.

### Journal snapshots

The contract lives in `anthias_common.journal`, which the server uses to build
requests and read replies. A request needs a non-empty `id`; the reply is one
JSON string pushed onto the list `host:journal:<id>` with a 60 s TTL. Exactly one
reply per request:

- `{"ok": false, "error": "Invalid <filter> filter: <repr(value)>"}` when
  `unit`, `container`, `since` or `until` fails its allowlist (`UNIT_RE`,
  `CONTAINER_RE`, `TIMESPEC_RE`, matched against the whole value).
- `{"ok": false, "error": "The host agent cannot read the system journal …"}`
  when none of the system journal files is readable (`access(2)`, which
  honours journald's ACLs).
- `{"ok": false, "error": "Timed out reading the system journal."}` after 20 s.
- `{"ok": false, "error": "journalctl is not available on this host."}`.
- `{"ok": false, "error": <stripped stderr, at most 500 characters>}` (or
  `"journalctl failed with no output."`) on a non-zero exit.
- `{"ok": true, "payload": <journalctl -o json output>, "truncated": <bool>, "persistent": <bool>}`.
  The payload is capped at 4 MiB, keeping the newest bytes; `persistent` says
  whether `/var/log/journal` holds the freshest journal file.

The `journalctl` command line is
`journalctl --no-pager --output=json --all --lines=<count> [--unit=…] [--since=…] [--until=…] [CONTAINER_NAME=…]`,
with `count` coerced the way Python's `int()` does and clamped to 1–2000
(default 500).

Replies are serialised the way `json.dumps` does by default: `", "` and `": "`
separators, keys in that order, and everything outside printable ASCII escaped
as `\uXXXX`.

### Where the two agents differ on purpose

None of these change a reply the server can produce:

- `set_ip_addresses` writes `ip_addresses` *before* setting
  `ip_addresses_ready=true`. The Python agent set the flag first on this path, so
  a reader could see "ready" next to the previous list.
- Filter values that are JSON floats, arrays or objects are rejected with
  `Invalid <filter> filter: unsupported value type` rather than stringified.
  The server only sends strings. A JSON `id` must be a string, an integer or
  `true`.
- A `count` string is parsed with ASCII digits only. Python's `int()` also
  accepts other Unicode decimal digits (`'١'` is 1); here they fall back to the
  default of 500. The server sends `count` as an already-clamped integer.
- A rejected filter longer than 1 KiB is quoted in the error as `repr()` of its
  first 1 KiB, then `... (<n> bytes)`, instead of in full. The server can't
  send one (it applies the same allowlists first), and quoting a 64 MiB value
  in full would cost several times that in memory.
- `repr()` and the firmware-string sanitiser treat *unassigned* Unicode code
  points as printable (Python doesn't); everything assigned matches.
- A command that fails (Redis gone mid-command, say) is logged and the agent
  carries on. The Python agent's subscriber loop died with it and waited for
  systemd to restart the unit.
- When the Redis connection drops, the agent reconnects with the same retry
  policy as at startup (60 attempts, 5 s apart, then exit for systemd to
  restart it) and republishes the startup facts.

## Building

From `rust/`:

```bash
$ cargo test -p anthias_host_agent
$ cargo zigbuild --release --locked -p anthias_host_agent --target aarch64-unknown-linux-musl
```

`cargo zigbuild` comes from `uvx --from cargo-zigbuild --with ziglang cargo-zigbuild`
(see `.github/workflows/rust.yaml`). The targets are `x86_64-unknown-linux-musl`,
`aarch64-unknown-linux-musl` and `armv7-unknown-linux-musleabihf`.

## How it ships

The `native-builder` stage builds it for the board and the server image carries
it at `/usr/local/lib/anthias/anthias-host-agent`. It never runs there:
`bin/upgrade_containers.sh` hands the pulled, signature-verified server image to
`bin/install_host_agent.sh`, which copies the binary to
`/usr/local/bin/anthias-host-agent` and (re)starts the unit. The Ansible role
installs the unit. Until the binary is in place, the unit falls back to the
Python agent's venv (`~/installer_venv`) where one exists, so a failed upgrade
never leaves a device without a host agent; the install script removes that venv
once the unit is running on the binary.
