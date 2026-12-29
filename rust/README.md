# Rust

`anthias_native` is a Python extension module (PyO3 + maturin) holding Rust
implementations of selected Anthias modules. Build, test and shipping
instructions: [Developer documentation: the Rust extension](https://anthias.screenly.io/docs/development/#the-rust-extension-anthias_native)
(source: `website/content/docs/developer-documentation.md`).

`anthias_host_agent` is the host agent as a static binary, run on the host by
`anthias-host-agent.service`. Its Redis contract and how it ships:
[`anthias_host_agent/README.md`](anthias_host_agent/README.md).

- `anthias_native/`: the crate and its maturin `pyproject.toml`.
- `anthias_display/`: shared display power interface, the HDMI-CEC backend
  (Anthias' fan-out, bus lock and OSD name over `cec-rs`), and the
  Sharp/NEC, Samsung and LG mappings into it.
- [`cec-rs`](https://github.com/Screenly-Labs/cec-rs): Linux kernel-CEC
  control (adapter discovery, address claiming, frames, power, One Touch
  Play, remote keys) and a CLI, pinned to a release tag.
- `anthias_host_agent/`: the host agent binary.
- [`necpd`](https://github.com/Screenly-Labs/necpd): Sharp/NEC display
  control, diagnostics, and CLI. Cargo pins the Git revision, and
  `anthias_native.necpd` exposes device operations to Python.
- [`samsung-rs`](https://github.com/Screenly-Labs/samsung-rs) and
  [`lg-rs`](https://github.com/Screenly-Labs/lg-rs): Samsung MDC and LG
  RS-232C display control, pinned to a release tag (samsung-rs) and a
  Git revision (lg-rs, which has no tag yet). `anthias_native.samsung`
  and `anthias_native.lg` expose power control and a status report.
- `scripts/check_wheel.py`: checks an installed wheel against the Python code.
- `scripts/check_host_agent.py`: checks the host agent writes the same Redis
  bytes as the Python agent.
- `scripts/measure_host_agent.py`: idle memory and CPU of the running agent.
- `scripts/bench_restore.py`: times a backup restore and its peak memory, Python vs Rust.
- `fuzz/`: cargo-fuzz targets for the restore's member validator and tar reader.
- `rust-toolchain.toml`: the pinned compiler, the same one the images use.
- `deny.toml`: `cargo deny` licence and advisory policy.
