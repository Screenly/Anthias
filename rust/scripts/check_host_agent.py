"""Check the Rust host agent writes the same Redis bytes as the Python one.

The containers read what the host agent writes (``host:*`` facts,
``ip_addresses``, journal replies under ``host:journal:<id>``) and the
server builds its journal requests with ``anthias_common.journal``. This
runs each agent in turn against the same Redis, sends both the same
``hostcmd`` messages, and compares every key they leave behind: type,
value and whether it carries a TTL (which must be close to the 60 s the
consumers rely on). Any difference fails the check. The Rust agent is then
also checked to recover from losing Redis: its connections are dropped and
the database flushed, as a restarted Redis container would, and it must
republish its facts and handle commands again.

Needs a Redis on 127.0.0.1:6379 that it may flush (both agents hardcode
that address), the Python agent's dependencies (redis, requests,
tenacity) importable, and ``curl`` on PATH for the Rust agent's Internet
probe. ``journalctl`` is replaced by a stub that echoes its argv, so the
replies also prove both agents built the same command line.

Run from the repository root:

    python3 rust/scripts/check_host_agent.py path/to/anthias-host-agent

Uses only the standard library, so it runs in a bare Debian container.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
REDIS = ('127.0.0.1', 6379)

# Journal replies expire after RESULT_TTL_SECONDS (60). A snapshot is taken
# right after the reply lands, so its TTL may only have run down by the
# time it takes to publish and handle the sentinel; the allowance covers a
# loaded runner or QEMU.
RESULT_TTL = 60
TTL_ALLOWANCE = 15

# How long one scenario may take. ``set_ip_addresses`` probes the Internet
# up to ten times (5 s each plus a 1 s pause) when it is unreachable, which
# alone is about a minute, so this leaves room for a slow runner on top.
SCENARIO_TIMEOUT = 150

# Why each stub unit exists is in its name; the stub is written to a
# temporary directory that goes first on both agents' PATH.
JOURNALCTL_STUB = r"""#!/usr/bin/env python3
import json, sys, time
argv = sys.argv[1:]
unit = next((a.split('=', 1)[1] for a in argv if a.startswith('--unit=')), '')
out = sys.stdout.buffer
if unit == 'big.service':
    # Over the 4 MiB cap, with multi-byte characters at the cut.
    line = ('{"MESSAGE": "' + 'é\U0001f600' * 40 + '"}\n').encode()
    out.write(line * (5 * 1024 * 1024 // len(line) + 1))
elif unit == 'binary.service':
    out.write(b'{"MESSAGE": "bad \xff\xfe bytes \xc3"}\n\x00\x07\x1b[31m\n')
elif unit == 'fail.service':
    sys.stderr.write('  Failed to add filter: Invalid argument  \n')
    sys.exit(1)
elif unit == 'noisy-fail.service':
    sys.stderr.buffer.write(b'\x1c ' + b'\xff' * 3 + 'é'.encode() * 600)
    sys.exit(1)
elif unit == 'silent-fail.service':
    sys.exit(3)
elif unit == 'stderr-ok.service':
    sys.stderr.write('warning only\n')
    out.write(b'{"MESSAGE": "ok"}\n')
elif unit == 'slow.service':
    time.sleep(30)
else:
    out.write(json.dumps({'MESSAGE': ' '.join(argv), 'E': ' \x7fé'}).encode() + b'\n')
"""


def request(request_id: Any, **args: Any) -> str:
    return json.dumps({'cmd': 'journal_logs', 'id': request_id, 'args': args})


# (description, payload). After each one the whole database is compared,
# so a message that should produce no reply is checked too.
SCENARIOS: list[tuple[str, str]] = [
    ('default request', request('default', count=500)),
    (
        'every filter',
        request(
            'filters',
            count=25,
            unit='docker.service',
            container='anthias-server',
            since='-1h',
            until='2026-01-01 00:00:00',
        ),
    ),
    ('count as a string', request('count-str', count=' 7 ')),
    ('count over the cap', request('count-big', count=99999)),
    ('count zero', request('count-zero', count=0)),
    ('count garbage', request('count-bad', count='seven')),
    ('count float', request('count-float', count=12.9)),
    ('count bool', request('count-bool', count=True)),
    ('count with underscores', request('count-us', count='1_0')),
    ('no args', json.dumps({'cmd': 'journal_logs', 'id': 'noargs'})),
    (
        'args not an object',
        json.dumps({'cmd': 'journal_logs', 'id': 'listargs', 'args': [1]}),
    ),
    ('integer id', request(42, count=3)),
    ('integer unit', request('int-unit', unit=123)),
    ('false unit', request('false-unit', unit=False)),
    ('empty unit', request('empty-unit', unit='')),
    ('null unit', request('null-unit', unit=None)),
    ('unit flag injection', request('bad-follow', unit='--follow')),
    ('unit with space', request('bad-space', unit='a b')),
    ('unit trailing newline', request('bad-nl', unit='docker.service\n')),
    ('unit non-ASCII', request('bad-utf', unit='café')),
    ('unit with quote', request('bad-quote', unit="it's")),
    ('unit with both quotes', request('bad-quotes', unit='a\'b"c')),
    ('unit zero-width', request('bad-zw', unit='a\u200bb')),
    ('unit too long', request('bad-long', unit='a' * 129)),
    ('unit at the limit', request('unit-128', unit='a' * 128)),
    # The longest rejected filter both agents quote in full (the Rust agent
    # cuts the quote past 1 KiB).
    ('unit at the quote cap', request('bad-1k', unit='a' * 1024)),
    ('container injection', request('bad-ct', container='../x')),
    ('since shell', request('bad-since', since='$(id)')),
    ('until too long', request('bad-until', until='1' * 65)),
    ('payload over the cap', request('big', unit='big.service')),
    ('invalid UTF-8 output', request('bin', unit='binary.service')),
    ('journalctl fails', request('fail', unit='fail.service')),
    ('journalctl fails noisily', request('noisy', unit='noisy-fail.service')),
    (
        'journalctl fails silently',
        request('silent', unit='silent-fail.service'),
    ),
    ('stderr on success', request('stderr-ok', unit='stderr-ok.service')),
    ('no correlation id', json.dumps({'cmd': 'journal_logs', 'args': {}})),
    ('empty correlation id', request('', count=1)),
    ('unknown command', 'nope'),
    ('unknown JSON command', ' {"cmd": "nope", "id": "x"} '),
    ('broken JSON', '{"cmd": '),
    ('fast IP refresh', 'set_ip_addresses_fast'),
    ('IP refresh with probe', 'set_ip_addresses'),
]

SLOW_SCENARIOS: list[tuple[str, str]] = [
    ('journalctl times out', request('slow', unit='slow.service')),
]


class Redis:
    """Just enough RESP2 to drive the check without a Redis library."""

    def __init__(self) -> None:
        self.sock = socket.create_connection(REDIS, timeout=60)
        self.file = self.sock.makefile('rb')

    def __call__(self, *args: str | bytes | int) -> Any:
        parts = [a if isinstance(a, bytes) else str(a).encode() for a in args]
        frame = b'*%d\r\n' % len(parts)
        for part in parts:
            frame += b'$%d\r\n%s\r\n' % (len(part), part)
        self.sock.sendall(frame)
        return self._read()

    def _read(self) -> Any:
        line = self.file.readline()[:-2]
        kind, rest = line[:1], line[1:]
        if kind == b'+':
            return rest
        if kind == b'-':
            raise RuntimeError(rest.decode())
        if kind == b':':
            return int(rest)
        if kind == b'$':
            n = int(rest)
            return None if n < 0 else self.file.read(n + 2)[:-2]
        if kind == b'*':
            n = int(rest)
            return None if n < 0 else [self._read() for _ in range(n)]
        raise RuntimeError(f'unexpected reply {line!r}')


def snapshot(redis: Redis) -> dict[bytes, tuple[str, Any, bool]]:
    state = {}
    for key in sorted(redis('KEYS', '*')):
        kind = redis('TYPE', key).decode()
        if kind == 'string':
            value: Any = redis('GET', key)
        elif kind == 'list':
            value = redis('LRANGE', key, 0, -1)
        else:
            value = kind
        ttl = redis('TTL', key)
        if ttl != -1 and not RESULT_TTL - TTL_ALLOWANCE <= ttl <= RESULT_TTL:
            raise AssertionError(
                f'{key!r} has TTL {ttl}, expected about {RESULT_TTL}'
            )
        state[key] = (kind, value, ttl != -1)
    return state


def wait_for(predicate: Any, timeout: float, what: str) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise TimeoutError(f'timed out waiting for {what}')


def wait_handled(redis: Redis, sentinel: str, what: str) -> bytes:
    """Publish a request the agent rejects at once (bad unit) and wait
    for its reply. The agent handles messages one at a time, in order, so
    once it lands everything published before it has been fully handled,
    reply or no reply."""
    redis('PUBLISH', 'hostcmd', request(sentinel, unit='-'))
    key = f'host:journal:{sentinel}'.encode()
    wait_for(lambda: redis('EXISTS', key) == 1, SCENARIO_TIMEOUT, what)
    return key


def check_recovery(redis: Redis, startup: dict[bytes, Any]) -> None:
    """Simulate the Redis container restarting under the agent: drop
    every client connection and lose the data. The agent must notice,
    reconnect, republish exactly its startup facts and keep handling
    commands."""
    redis('FLUSHDB')
    redis('CLIENT', 'KILL', 'TYPE', 'pubsub')
    redis('CLIENT', 'KILL', 'TYPE', 'normal', 'SKIPME', 'yes')
    wait_for(
        lambda: redis('GET', 'host_agent_ready') == b'true',
        30,
        'host_agent_ready after the Redis connection dropped',
    )
    # host_agent_ready is written last, so the facts are all back.
    recovered = snapshot(redis)
    if recovered != startup:
        raise AssertionError(
            'facts after reconnecting differ from startup: '
            f'{describe(recovered)} != {describe(startup)}'
        )
    key = wait_handled(
        redis, 'after-reconnect', 'a command after reconnecting'
    )
    redis('DEL', key)


def run_agent(
    command: list[str],
    scenarios: list[tuple[str, str]],
    env: dict[str, str],
    recovery: bool = False,
) -> tuple[dict[bytes, Any], dict[str, Any]]:
    redis = Redis()
    redis('FLUSHDB')
    agent = subprocess.Popen(command, env=env, cwd=REPO)
    try:
        wait_for(
            lambda: redis('GET', 'host_agent_ready') == b'true',
            30,
            'host_agent_ready',
        )
        startup = snapshot(redis)
        per_scenario: dict[str, Any] = {}
        for number, (description, payload) in enumerate(scenarios):
            redis('PUBLISH', 'hostcmd', payload)
            sentinel_key = wait_handled(
                redis, f'sentinel-{number}', description
            )
            state = snapshot(redis)
            del state[sentinel_key]
            per_scenario[description] = state
            for key in state:
                if key.startswith(b'host:journal:'):
                    redis('DEL', key)
            redis('DEL', sentinel_key)
        if recovery:
            check_recovery(redis, startup)
        return startup, per_scenario
    finally:
        agent.terminate()
        agent.wait(timeout=10)


def describe(value: Any) -> str:
    text = repr(value)
    return text if len(text) < 300 else f'{text[:300]}... ({len(text)} chars)'


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        'binary', type=Path, help='the Rust anthias-host-agent'
    )
    parser.add_argument(
        '--skip-slow',
        action='store_true',
        help='skip the journalctl timeout case (about 20 s per agent)',
    )
    options = parser.parse_args()

    scenarios = SCENARIOS + ([] if options.skip_slow else SLOW_SCENARIOS)
    with tempfile.TemporaryDirectory() as stub_dir:
        stub = Path(stub_dir, 'journalctl')
        stub.write_text(JOURNALCTL_STUB)
        stub.chmod(0o755)
        env = {k: v for k, v in os.environ.items() if k != 'TESTING'}
        env['PATH'] = f'{stub_dir}{os.pathsep}{env.get("PATH", "")}'
        env['PYTHONPATH'] = str(REPO / 'src')

        python_cmd = [sys.executable, '-m', 'anthias_host_agent']
        rust_cmd = [str(options.binary.resolve())]
        started = time.monotonic()
        py_startup, py_results = run_agent(python_cmd, scenarios, env)
        py_seconds = time.monotonic() - started
        started = time.monotonic()
        # Only the Rust agent republishes its facts after a reconnect; the
        # Python one relied on systemd restarting it.
        rs_startup, rs_results = run_agent(
            rust_cmd, scenarios, env, recovery=True
        )
        rs_seconds = time.monotonic() - started

    failures = []
    if py_startup != rs_startup:
        failures.append(('startup facts', py_startup, rs_startup))
    for description, _ in scenarios:
        if py_results[description] != rs_results[description]:
            failures.append(
                (description, py_results[description], rs_results[description])
            )

    for description, python_side, rust_side in failures:
        print(f'MISMATCH: {description}')
        for key in sorted(set(python_side) | set(rust_side)):
            if python_side.get(key) != rust_side.get(key):
                print(f'  {key!r}')
                print(f'    python: {describe(python_side.get(key))}')
                print(f'    rust:   {describe(rust_side.get(key))}')

    replies = sum(
        key.startswith(b'host:journal:')
        for result in py_results.values()
        for key in result
    )
    print(
        f'{len(scenarios)} scenarios, {replies} journal replies compared; '
        f'python agent {py_seconds:.1f}s, rust agent {rs_seconds:.1f}s '
        '(including the reconnect check)'
    )
    if failures:
        print(f'FAILED: {len(failures)} mismatches')
        return 1
    print('ok')
    return 0


if __name__ == '__main__':
    sys.exit(main())
