//! Native (Rust) implementations of selected Anthias modules.
//!
//! Each Python module that has a Rust version keeps its public interface
//! and calls into the matching submodule here. The pure logic lives in
//! plain Rust modules (tested with `cargo test`); this file only holds the
//! Python bindings.

pub mod backup;
pub mod imaging;

#[cfg(feature = "python")]
use pyo3::pymodule;

#[cfg(feature = "python")]
mod image_errors {
    use pyo3::create_exception;
    use pyo3::exceptions::{PyException, PyValueError};

    create_exception!(
        anthias_native.image,
        UnsupportedImageError,
        PyException,
        "Not a format this module decodes; use Pillow."
    );
    create_exception!(
        anthias_native.image,
        ImageTooLargeError,
        PyValueError,
        "Declares more pixels than the cap. Args: (width, height)."
    );
    create_exception!(
        anthias_native.image,
        ImageDecodeError,
        PyValueError,
        "Corrupt or truncated image data."
    );
}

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

    /// Upload image normalisation (`anthias_server.processing`).
    #[pymodule]
    mod image {
        use std::path::PathBuf;

        use pyo3::exceptions::{PyOSError, PyValueError};
        use pyo3::prelude::*;
        use pyo3::types::PyDict;

        use crate::image_errors::{ImageDecodeError, ImageTooLargeError, UnsupportedImageError};
        use crate::imaging::{self, Error, Limits, Probe, Target};

        #[pymodule_init]
        fn init(m: &Bound<'_, PyModule>) -> PyResult<()> {
            let py = m.py();
            py.import("sys")?
                .getattr("modules")?
                .set_item("anthias_native.image", m)?;
            m.add(
                "UnsupportedImageError",
                py.get_type::<UnsupportedImageError>(),
            )?;
            m.add("ImageTooLargeError", py.get_type::<ImageTooLargeError>())?;
            m.add("ImageDecodeError", py.get_type::<ImageDecodeError>())
        }

        fn to_py(err: Error) -> PyErr {
            match err {
                Error::Unsupported(what) => UnsupportedImageError::new_err(what),
                Error::TooLarge { width, height } => ImageTooLargeError::new_err((width, height)),
                Error::Decode(what) => ImageDecodeError::new_err(what),
                Error::Encode(what) => PyOSError::new_err(format!("cannot encode image: {what}")),
                Error::Io(err) => err.into(),
            }
        }

        fn describe<'py>(py: Python<'py>, probe: &Probe) -> PyResult<Bound<'py, PyDict>> {
            let info = PyDict::new(py);
            info.set_item("format", probe.format.name())?;
            info.set_item("source_size", (probe.width, probe.height))?;
            info.set_item("orientation", probe.orientation)?;
            info.set_item("display_size", probe.display_size())?;
            Ok(info)
        }

        /// Read an image header: ``format``, ``source_size``,
        /// ``orientation`` and ``display_size``. Decodes no pixels.
        #[pyfunction]
        fn probe(py: Python<'_>, path: PathBuf) -> PyResult<Bound<'_, PyDict>> {
            let probe = py
                .detach(move || imaging::probe_file(&path))
                .map_err(to_py)?;
            describe(py, &probe)
        }

        /// Normalise ``input`` into ``output``: ``target`` is ``"webp"``
        /// (lossless WebP) or ``"source"`` (JPEG/PNG kept as is). Returns
        /// :func:`probe`'s fields plus ``size``, the written dimensions.
        #[pyfunction]
        #[pyo3(signature = (input, output, *, target, max_pixels, fit_pixels=None))]
        fn normalise<'py>(
            py: Python<'py>,
            input: PathBuf,
            output: PathBuf,
            target: &str,
            max_pixels: u64,
            fit_pixels: Option<u64>,
        ) -> PyResult<Bound<'py, PyDict>> {
            let target = match target {
                "webp" => Target::Webp,
                "source" => Target::Source,
                other => {
                    return Err(PyValueError::new_err(format!(
                        "target must be 'webp' or 'source', not {other:?}"
                    )));
                }
            };
            let limits = Limits {
                max_pixels,
                fit_pixels,
            };
            let outcome = py
                .detach(move || imaging::normalise_file(&input, &output, target, limits))
                .map_err(to_py)?;
            let info = describe(py, &outcome.probe)?;
            info.set_item("size", (outcome.width, outcome.height))?;
            Ok(info)
        }
    }
}
