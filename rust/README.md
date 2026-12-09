# Rust

`anthias_native` is a Python extension module (PyO3 + maturin) holding Rust
implementations of selected Anthias modules. Build, test and shipping
instructions: [Developer documentation: the Rust extension](https://anthias.screenly.io/docs/development/#the-rust-extension-anthias_native)
(source: `website/content/docs/developer-documentation.md`).

- `anthias_native/`: the crate and its maturin `pyproject.toml`.
- `scripts/check_wheel.py`: checks an installed wheel against the Python code.
- `scripts/bench_restore.py`: times a backup restore and its peak memory, Python vs Rust.
- `fuzz/`: cargo-fuzz targets for the restore's member validator and tar reader.
- `rust-toolchain.toml`: the pinned compiler, the same one the images use.
- `deny.toml`: `cargo deny` licence and advisory policy.
