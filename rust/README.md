# Rust

`anthias_native` is a Python extension module (PyO3 + maturin) holding Rust
implementations of selected Anthias modules. Build, test and shipping
instructions: [Developer documentation: the Rust extension](https://anthias.screenly.io/docs/development/#the-rust-extension-anthias_native)
(source: `website/content/docs/developer-documentation.md`).

`anthias_host_agent` is the host agent as a static binary, run on the host by
`anthias-host-agent.service`. Its Redis contract and how it ships:
[`anthias_host_agent/README.md`](anthias_host_agent/README.md).

- `anthias_native/`: the crate and its maturin `pyproject.toml`.
- `anthias_display/`: shared display power interface and the Linux HDMI-CEC backend.
- `anthias_host_agent/`: the host agent binary.
- `anthias_necpd/`: Sharp/NEC display control and diagnostics (NEC's external
  control protocol, every command of NEC's Python SDK, Compute Module UART
  detection) and the `necpd` CLI; exposed to Python as `anthias_native.necpd`.
- `scripts/check_wheel.py`: checks an installed wheel against the Python code.
- `scripts/check_host_agent.py`: checks the host agent writes the same Redis
  bytes as the Python agent.
- `scripts/measure_host_agent.py`: idle memory and CPU of the running agent.
- `scripts/bench_restore.py`: times a backup restore and its peak memory, Python vs Rust.
- `fuzz/`: cargo-fuzz targets for the restore's member validator and tar reader.
- `rust-toolchain.toml`: the pinned compiler, the same one the images use.
- `deny.toml`: `cargo deny` licence and advisory policy.
