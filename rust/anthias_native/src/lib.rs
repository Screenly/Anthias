//! Native (Rust) implementations of selected Anthias modules.
//!
//! Each Python module that has a Rust version keeps its public interface
//! and calls into the matching submodule here. The pure logic lives in
//! plain Rust modules (tested with `cargo test`); this file only holds the
//! Python bindings.

pub mod backup;

#[cfg(feature = "python")]
use pyo3::pymodule;

#[cfg(feature = "python")]
#[pymodule]
mod anthias_native {
    use pyo3::prelude::*;

    #[pymodule_init]
    fn init(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add("__version__", env!("CARGO_PKG_VERSION"))
    }

    /// Backup archive member checks (`anthias_server.lib.backup_paths`).
    #[pymodule]
    mod backup {
        use pyo3::prelude::*;
        use pyo3::types::{PyString, PyTuple};

        use crate::backup as checks;

        #[pymodule_init]
        fn init(m: &Bound<'_, PyModule>) -> PyResult<()> {
            let py = m.py();
            // Make `import anthias_native.backup` work, not only
            // `from anthias_native import backup`.
            py.import("sys")?
                .getattr("modules")?
                .set_item("anthias_native.backup", m)?;
            m.add("CONFIG_DIRS", PyTuple::new(py, checks::CONFIG_DIRS)?)?;
            m.add("ASSET_DIRS", PyTuple::new(py, checks::ASSET_DIRS)?)?;
            m.add("CONFIG_FILES", PyTuple::new(py, checks::CONFIG_FILES)?)?;
            m.add(
                "CONFIG_SUBTREES",
                PyTuple::new(py, checks::CONFIG_SUBTREES)?,
            )
        }

        // Tar member names that aren't valid UTF-8 reach Python as
        // strings with lone surrogates (surrogateescape), which `&str`
        // can't hold. Lossy conversion turns each into U+FFFD; the checks
        // only compare ASCII separators and names, so the answer is the
        // same as Python's.

        /// True if a tar member name is part of the Anthias runtime.
        #[pyfunction]
        fn is_runtime_member(name: &Bound<'_, PyString>) -> bool {
            checks::is_runtime_member(&name.to_string_lossy())
        }

        /// True if a tar member name is safe to restore (name checks only).
        #[pyfunction]
        fn is_safe_member_name(name: &Bound<'_, PyString>) -> bool {
            checks::is_safe_member_name(&name.to_string_lossy())
        }
    }
}
