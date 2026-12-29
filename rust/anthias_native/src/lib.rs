//! Native (Rust) implementations of selected Anthias modules.
//!
//! Each Python module that has a Rust version keeps its public interface
//! and calls into the matching submodule here. The pure logic lives in
//! plain Rust modules (tested with `cargo test`); this file only holds the
//! Python bindings.

pub mod archive;
pub mod backup;
pub mod imaging;
pub mod restore;

#[cfg(feature = "python")]
use pyo3::pymodule;

/// The message a caught panic carried, for the display-control
/// bindings' ``*PanicError``.
#[cfg(feature = "python")]
fn panic_message(payload: &(dyn std::any::Any + Send)) -> String {
    payload
        .downcast_ref::<&str>()
        .map(|s| (*s).to_owned())
        .or_else(|| payload.downcast_ref::<String>().cloned())
        .unwrap_or_else(|| "panic with a non-string payload".to_owned())
}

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
        // Forward `log` records from the Rust crates (necpd's retries,
        // a snapshot stopping early) to Python logging, where Sentry's
        // logging integration keeps them as breadcrumbs. Info and up
        // only: the per-frame trace records would cost a GIL round
        // trip each. A logger installed earlier (another extension in
        // the same process) is left alone.
        let logger = pyo3_log::Logger::new(m.py(), pyo3_log::Caching::LoggersAndLevels)?
            .filter(log::LevelFilter::Info);
        drop(logger.install());
        m.add("__version__", env!("CARGO_PKG_VERSION"))
    }

    /// Backup archive member checks (`anthias_server.lib.backup_paths`)
    /// and the restore extraction (`backup_helper.recover`).
    #[pymodule]
    mod backup {
        use std::collections::HashMap;
        use std::ffi::OsString;
        use std::fs::File;
        use std::io::{BufReader, Read};
        use std::os::unix::ffi::{OsStrExt, OsStringExt};
        use std::path::{Path, PathBuf};

        use flate2::bufread::MultiGzDecoder;
        use pyo3::create_exception;
        use pyo3::exceptions::PyException;
        use pyo3::prelude::*;
        use pyo3::types::{PyBytes, PyDict, PyString, PyTuple};

        use crate::archive;
        use crate::backup as checks;
        use crate::restore::{self, Skip};

        create_exception!(
            anthias_native.backup,
            ArchiveError,
            PyException,
            "The backup archive is truncated, corrupt or not a tar.gz."
        );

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
            )?;
            m.add("ArchiveError", py.get_type::<ArchiveError>())?;
            m.add("DB_FILES", PyTuple::new(py, checks::DB_FILES)?)?;
            m.add(
                "DB_SIDECAR_SUFFIXES",
                PyTuple::new(py, checks::DB_SIDECAR_SUFFIXES)?,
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

        /// True for a database directly under a config directory.
        #[pyfunction]
        fn is_db_file(name: &Bound<'_, PyString>) -> bool {
            checks::is_db_file(&name.to_string_lossy())
        }

        /// True for a SQLite sidecar directly under a config directory.
        #[pyfunction]
        fn is_db_sidecar(name: &Bound<'_, PyString>) -> bool {
            checks::is_db_sidecar(&name.to_string_lossy())
        }

        /// True for a member inside the media store.
        #[pyfunction]
        fn is_asset_member(name: &Bound<'_, PyString>) -> bool {
            checks::is_asset_member(&name.to_string_lossy())
        }

        /// Read buffer between the file and the decompressor, and between
        /// the decompressor and the tar reader.
        const READ_BUFFER: usize = 256 * 1024;

        fn open(archive: &Path) -> std::io::Result<impl Read + use<>> {
            let file = BufReader::with_capacity(READ_BUFFER, File::open(archive)?);
            Ok(BufReader::with_capacity(
                READ_BUFFER,
                MultiGzDecoder::new(file),
            ))
        }

        fn archive_error(err: &archive::Error) -> PyErr {
            ArchiveError::new_err(err.to_string())
        }

        /// Read a gzipped backup archive end to end without writing.
        ///
        /// Returns the names from ``present`` that the archive holds, and
        /// for each name in ``wanted`` that it holds, its data (``None``
        /// if that member is not a regular file or is larger than its
        /// limit in bytes).
        /// Raises ``ArchiveError`` if the archive is truncated, corrupt or
        /// not a tar.gz.
        #[pyfunction]
        #[allow(clippy::type_complexity)]
        fn scan(
            py: Python<'_>,
            archive: &Bound<'_, PyAny>,
            wanted: HashMap<OsString, u64>,
            present: Vec<OsString>,
        ) -> PyResult<(Vec<OsString>, HashMap<OsString, Option<Py<PyBytes>>>)> {
            let wanted: Vec<(Vec<u8>, u64)> = wanted
                .into_iter()
                .map(|(name, limit)| (name.into_vec(), limit))
                .collect();
            let present: Vec<Vec<u8>> = present.into_iter().map(OsString::into_vec).collect();
            let archive: PathBuf = archive.extract()?;
            let found = py.detach(|| -> PyResult<restore::Scan> {
                let reader = open(&archive)?;
                restore::scan(reader, &wanted, &present).map_err(|err| archive_error(&err))
            })?;
            let names = found.present.iter().map(|n| restore::os_name(n)).collect();
            let data = found
                .wanted
                .into_iter()
                .map(|(name, data)| {
                    (
                        OsString::from_vec(name),
                        data.map(|d| PyBytes::new(py, &d).unbind()),
                    )
                })
                .collect();
            Ok((names, data))
        }

        /// The Python callbacks `extract` drives.
        struct Callbacks {
            on_skip: Py<PyAny>,
            on_database: Py<PyAny>,
        }

        impl restore::Hooks for Callbacks {
            type Error = PyErr;

            fn skipped(&mut self, name: &[u8], why: &Skip) -> PyResult<()> {
                let reason = match why {
                    Skip::Sidecar => "sidecar",
                    Skip::Unsafe(_) => "unsafe",
                    Skip::TooLarge { .. } => "too-large",
                };
                Python::attach(|py| {
                    self.on_skip
                        .call1(py, (restore::os_name(name), reason, why.to_string()))
                        .map(drop)
                })
            }

            fn database(&mut self, name: &[u8], staged: &Path, target: &Path) -> PyResult<bool> {
                Python::attach(|py| {
                    self.on_database
                        .call1(
                            py,
                            (
                                restore::os_name(name),
                                staged.as_os_str().as_bytes().to_vec(),
                                target.as_os_str().as_bytes().to_vec(),
                            ),
                        )?
                        .extract(py)
                })
            }
        }

        /// Restore the safe members of a gzipped backup archive under
        /// ``home``.
        ///
        /// Members named in ``skip`` are passed over silently. Every other
        /// member that is left out is reported to ``on_skip(name, reason,
        /// detail)``, where ``reason`` is ``"sidecar"``, ``"unsafe"`` or
        /// ``"too-large"``. A database member is written to a hidden
        /// sibling of its destination and handed to ``on_database(name,
        /// staged, target)`` (paths as bytes); it returns True once it has
        /// restored it itself, or False to have the staged file renamed
        /// into place. ``on_database`` reopens those paths by name, so it
        /// must check them again without following links. Returns counts
        /// of what was written.
        #[pyfunction]
        #[pyo3(signature = (archive, home, *, skip, disk_reserve, on_skip, on_database))]
        fn extract<'py>(
            py: Python<'py>,
            archive: &Bound<'py, PyAny>,
            home: &Bound<'py, PyAny>,
            skip: Vec<OsString>,
            disk_reserve: u64,
            on_skip: Py<PyAny>,
            on_database: Py<PyAny>,
        ) -> PyResult<Bound<'py, PyDict>> {
            let options = restore::Options {
                skip: skip.into_iter().map(OsString::into_vec).collect(),
                disk_reserve,
            };
            let archive: PathBuf = archive.extract()?;
            let home: PathBuf = home.extract()?;
            let mut callbacks = Callbacks {
                on_skip,
                on_database,
            };
            let stats = py.detach(|| -> PyResult<restore::Stats> {
                let reader = open(&archive)?;
                restore::extract(reader, &home, &options, &mut callbacks).map_err(|err| match err {
                    restore::Error::Archive(err) => archive_error(&err),
                    restore::Error::Io(err) => err.into(),
                    restore::Error::Hook(err) => err,
                })
            })?;
            let out = PyDict::new(py);
            out.set_item("files", stats.files)?;
            out.set_item("directories", stats.directories)?;
            out.set_item("bytes", stats.bytes)?;
            out.set_item("skipped", stats.skipped)?;
            Ok(out)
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

    /// HDMI-CEC adapter enumeration, power, input switching and remote keys.
    #[pymodule]
    mod cec {
        use anthias_display::{DisplayControl, cec};
        use pyo3::exceptions::{PyOSError, PyTimeoutError, PyValueError};
        use pyo3::prelude::*;

        type AdapterInfo = (String, String, String, u32, u16, Option<u32>, Option<u32>);

        #[pymodule_init]
        fn init(m: &Bound<'_, PyModule>) -> PyResult<()> {
            let py = m.py();
            py.import("sys")?
                .getattr("modules")?
                .set_item("anthias_native.cec", m)?;
            m.add("MAX_OPERATION_S", cec::MAX_OPERATION_SECONDS)
        }

        #[pyfunction]
        fn adapters(py: Python<'_>) -> Vec<AdapterInfo> {
            py.detach(|| {
                cec::adapters()
                    .into_iter()
                    .map(|a| {
                        (
                            a.node,
                            a.driver,
                            a.name,
                            a.capabilities,
                            a.physical_address,
                            a.drm_card,
                            a.drm_connector_id,
                        )
                    })
                    .collect()
            })
        }

        /// Hand one adapter's failure to
        /// ``anthias_server.lib.cec.report_adapter_failure`` as an
        /// ``OSError`` (errno kept), which decides between a Sentry
        /// event and a breadcrumb.
        fn report_failure(operation: &str, node: &str, error: &std::io::Error) {
            Python::attach(|py| {
                let result = (|| -> PyResult<()> {
                    let err = match error.raw_os_error() {
                        Some(errno) => PyOSError::new_err((errno, error.to_string())),
                        None if error.kind() == std::io::ErrorKind::TimedOut => {
                            PyTimeoutError::new_err(error.to_string())
                        }
                        None => PyOSError::new_err(error.to_string()),
                    };
                    py.import("anthias_server.lib.cec")?
                        .call_method1("report_adapter_failure", (operation, node, err.value(py)))?;
                    Ok(())
                })();
                if let Err(error) = result {
                    error.write_unraisable(py, None);
                }
            });
        }

        /// ``None`` when another process holds the CEC bus (nothing was
        /// sent); ``cec.power_status`` raises ``CecBusyError`` for it.
        #[pyfunction]
        fn power_status(py: Python<'_>) -> Option<&'static str> {
            py.detach(|| cec::Cec::new(report_failure).power_status())
                .ok()
                .map(anthias_display::PowerStatus::name)
        }

        /// ``(acknowledged, attempted)``, or ``None`` when another
        /// process holds the CEC bus (nothing was sent). Raises
        /// ``TimeoutError`` when an adapter stalled and the rest were
        /// skipped, so the command is retried rather than recorded.
        #[pyfunction]
        fn set_power(py: Python<'_>, on: bool) -> PyResult<Option<(usize, usize)>> {
            outcome(py.detach(|| cec::Cec::new(report_failure).set_power(on)))
        }

        /// Press and release a remote key (``volume_up``,
        /// ``volume_down``, ``mute``, ``channel_up``, ``channel_down``)
        /// on every live adapter. Same results as ``set_power``;
        /// ``ValueError`` for an unknown key.
        #[pyfunction]
        fn press_key(py: Python<'_>, key: &str) -> PyResult<Option<(usize, usize)>> {
            let key = cec::RemoteKey::parse(key)
                .ok_or_else(|| PyValueError::new_err(format!("unknown remote key {key:?}")))?;
            outcome(py.detach(|| cec::Cec::new(report_failure).press(key)))
        }

        /// Switch every live display to this device's HDMI input (One
        /// Touch Play), turning it on first. Same results as
        /// ``set_power``.
        #[pyfunction]
        fn switch_input(py: Python<'_>) -> PyResult<Option<(usize, usize)>> {
            outcome(py.detach(|| cec::Cec::new(report_failure).switch_input()))
        }

        /// Claim a logical address as Anthias on the adapter at
        /// ``node``, so the kernel answers the TV's name and address
        /// queries from now on. Whether it was claimed; ``None`` when
        /// another process holds the CEC bus. Raises ``TimeoutError``
        /// when the adapter stalled.
        #[pyfunction]
        fn announce(py: Python<'_>, node: &str) -> PyResult<Option<bool>> {
            match py.detach(|| cec::Cec::new(report_failure).announce(node)) {
                Ok(claimed) => Ok(Some(claimed)),
                Err(cec::CecError::Busy) => Ok(None),
                Err(stalled @ cec::CecError::Stalled { .. }) => {
                    Err(PyTimeoutError::new_err(stalled.to_string()))
                }
            }
        }

        fn outcome(
            result: Result<(usize, usize), cec::CecError>,
        ) -> PyResult<Option<(usize, usize)>> {
            match result {
                Ok(result) => Ok(Some(result)),
                Err(cec::CecError::Busy) => Ok(None),
                Err(stalled @ cec::CecError::Stalled { .. }) => {
                    Err(PyTimeoutError::new_err(stalled.to_string()))
                }
            }
        }
    }

    /// Sharp/NEC display control and diagnostics (Screenly-Labs/necpd,
    /// used by `anthias_server.lib.necpd`). Every call opens the target,
    /// does its work and closes it again, with the GIL released.
    #[pymodule]
    mod necpd {
        use std::panic::{AssertUnwindSafe, catch_unwind};
        use std::time::Duration;

        use anthias_display::{DisplayControl, PowerStatus};
        use necpd::commands::clock::CalendarDateTime;
        use necpd::diagnostics::{Value, snapshot};
        use necpd::{CancelToken, Error, Monitor, OpcodeValue, PowerState, Transport};
        use pyo3::create_exception;
        use pyo3::exceptions::{PyException, PyOSError, PyValueError};
        use pyo3::prelude::*;
        use pyo3::types::{PyDict, PyList};

        use crate::panic_message;

        create_exception!(
            anthias_native.necpd,
            NecError,
            PyException,
            "The display could not be reached or gave an unusable reply."
        );
        create_exception!(
            anthias_native.necpd,
            NecTimeoutError,
            NecError,
            "The display did not answer in time."
        );
        create_exception!(
            anthias_native.necpd,
            NecNotSupportedError,
            NecError,
            "The display does not support the command."
        );
        create_exception!(
            anthias_native.necpd,
            NecCancelledError,
            NecError,
            "The operation was cancelled before it finished."
        );
        create_exception!(
            anthias_native.necpd,
            NecTransportError,
            NecError,
            "The port or socket could not be opened, read or written. The \
             underlying OSError (with its errno) is the __cause__."
        );
        create_exception!(
            anthias_native.necpd,
            NecProtocolError,
            NecError,
            "The display's reply was malformed, failed its check character, \
             or was not the one the command expects."
        );
        create_exception!(
            anthias_native.necpd,
            NecPanicError,
            NecError,
            "The native code panicked (a bug). The panic was contained; the \
             process is unharmed."
        );

        /// A flag another thread can raise to stop a running
        /// ``diagnostics`` call before its next command
        /// (``necpd::CancelToken``). One per call.
        #[pyclass(name = "CancelToken", frozen)]
        struct PyCancelToken(CancelToken);

        #[pymethods]
        impl PyCancelToken {
            #[new]
            fn new() -> Self {
                Self(CancelToken::new())
            }

            fn cancel(&self) {
                self.0.cancel();
            }

            #[getter]
            fn cancelled(&self) -> bool {
                self.0.is_cancelled()
            }
        }

        #[pymodule_init]
        fn init(m: &Bound<'_, PyModule>) -> PyResult<()> {
            let py = m.py();
            py.import("sys")?
                .getattr("modules")?
                .set_item("anthias_native.necpd", m)?;
            m.add("NecError", py.get_type::<NecError>())?;
            m.add("NecTimeoutError", py.get_type::<NecTimeoutError>())?;
            m.add(
                "NecNotSupportedError",
                py.get_type::<NecNotSupportedError>(),
            )?;
            m.add("NecCancelledError", py.get_type::<NecCancelledError>())?;
            m.add("NecTransportError", py.get_type::<NecTransportError>())?;
            m.add("NecProtocolError", py.get_type::<NecProtocolError>())?;
            m.add("NecPanicError", py.get_type::<NecPanicError>())?;
            m.add("NECPD_VERSION", necpd::VERSION)
        }

        /// Why a call failed: a protocol error with the command that was
        /// on the wire (``None`` while opening the target), or a panic.
        enum Failure {
            Nec(Error, Option<String>),
            Panic(String),
        }

        /// The typed Python exception for `failure`, with ``operation``
        /// and ``command`` attributes for crash reports and, for an I/O
        /// error, the ``OSError`` (errno kept) as its ``__cause__``.
        fn to_py(py: Python<'_>, operation: &str, failure: Failure) -> PyErr {
            let mut code = None;
            let (err, command, cause) = match failure {
                Failure::Panic(message) => (
                    NecPanicError::new_err(format!("{operation} panicked: {message}")),
                    None,
                    None,
                ),
                Failure::Nec(error, command) => {
                    let message = error.to_string();
                    let (err, cause) = match error {
                        Error::Timeout => (NecTimeoutError::new_err(message), None),
                        Error::NotSupported | Error::NullMessage => {
                            (NecNotSupportedError::new_err(message), None)
                        }
                        Error::Cancelled => (NecCancelledError::new_err(message), None),
                        Error::InvalidArgument(what) => return PyValueError::new_err(what),
                        Error::Io(io) => {
                            let cause = match io.raw_os_error() {
                                Some(errno) => PyOSError::new_err((errno, io.to_string())),
                                None => PyOSError::new_err(io.to_string()),
                            };
                            (NecTransportError::new_err(message), Some(cause))
                        }
                        Error::TransportUnavailable(_) => {
                            (NecTransportError::new_err(message), None)
                        }
                        Error::UnexpectedReply(_) => (NecProtocolError::new_err(message), None),
                        Error::CommandStatus(status) => {
                            code = Some(status);
                            (NecProtocolError::new_err(message), None)
                        }
                    };
                    (err, command, cause)
                }
            };
            let value = err.value(py);
            // Attribute failures cannot happen on a fresh exception
            // instance; if one did, the exception still says what failed.
            drop(value.setattr("operation", operation));
            drop(value.setattr("command", command));
            drop(value.setattr("code", code));
            if cause.is_some() {
                err.set_cause(py, cause);
            }
            err
        }

        /// Open the target, run `op` with the GIL released, and close it
        /// again. A panic anywhere in that is contained and raised as
        /// ``NecPanicError`` instead of tearing through the interpreter.
        fn with_monitor<R: Send>(
            py: Python<'_>,
            operation: &'static str,
            target: &str,
            monitor_id: &str,
            timeout_ms: u64,
            op: impl FnOnce(&mut Monitor<Box<dyn Transport>>) -> necpd::Result<R> + Send,
        ) -> PyResult<R> {
            py.detach(|| {
                catch_unwind(AssertUnwindSafe(|| {
                    let mut m = Monitor::open_for_monitor(
                        target,
                        Duration::from_millis(timeout_ms),
                        monitor_id,
                    )
                    .map_err(|e| Failure::Nec(e, None))?;
                    op(&mut m).map_err(|e| Failure::Nec(e, m.last_command().map(str::to_owned)))
                }))
                .unwrap_or_else(|payload| Err(Failure::Panic(panic_message(&*payload))))
            })
            .map_err(|failure| to_py(py, operation, failure))
        }

        fn value_to_py<'py>(py: Python<'py>, value: &Value) -> PyResult<Bound<'py, PyAny>> {
            Ok(match value {
                Value::Null => py.None().into_bound(py),
                Value::Bool(b) => b.into_pyobject(py)?.to_owned().into_any(),
                Value::Int(i) => i.into_pyobject(py)?.into_any(),
                Value::Float(f) => f.into_pyobject(py)?.into_any(),
                Value::Text(s) => s.into_pyobject(py)?.into_any(),
                Value::List(items) => {
                    let list = PyList::empty(py);
                    for item in items {
                        list.append(value_to_py(py, item)?)?;
                    }
                    list.into_any()
                }
                Value::Map(entries) => {
                    let dict = PyDict::new(py);
                    for (k, v) in entries {
                        dict.set_item(k, value_to_py(py, v)?)?;
                    }
                    dict.into_any()
                }
            })
        }

        fn opcode_value(py: Python<'_>, v: OpcodeValue) -> PyResult<Bound<'_, PyDict>> {
            let d = PyDict::new(py);
            d.set_item("result", v.result)?;
            d.set_item("opcode", v.opcode)?;
            d.set_item("type", v.kind)?;
            d.set_item("max_value", v.max_value)?;
            d.set_item("current_value", v.current_value)?;
            Ok(d)
        }

        /// The Compute Module and the UART wired to the display:
        /// ``model``, ``compute_module``, ``serial_port``, ``method``,
        /// ``warnings``.
        #[pyfunction]
        fn detect(py: Python<'_>) -> PyResult<Bound<'_, PyDict>> {
            let d = py
                .detach(|| catch_unwind(necpd::detect::detect))
                .map_err(|payload| to_py(py, "detect", Failure::Panic(panic_message(&*payload))))?;
            let out = PyDict::new(py);
            out.set_item("model", d.model)?;
            out.set_item(
                "compute_module",
                d.compute_module.map(necpd::detect::ComputeModule::name),
            )?;
            out.set_item(
                "serial_port",
                d.serial_port.map(|p| p.to_string_lossy().into_owned()),
            )?;
            out.set_item("method", d.method)?;
            out.set_item("warnings", d.warnings)?;
            Ok(out)
        }

        /// Power state: ``on``, ``standby``, ``suspend``, ``off``,
        /// ``error`` or ``unknown``.
        #[pyfunction]
        #[pyo3(signature = (target, *, monitor_id="1", timeout_ms=2000))]
        fn power_status(
            py: Python<'_>,
            target: &str,
            monitor_id: &str,
            timeout_ms: u64,
        ) -> PyResult<&'static str> {
            with_monitor(py, "power_status", target, monitor_id, timeout_ms, |m| {
                m.power_status_read().map(PowerState::name)
            })
        }

        /// Turn the display on, or off (its "off" is a standby the
        /// display can be woken from). Returns the state it echoed.
        #[pyfunction]
        #[pyo3(signature = (target, on, *, monitor_id="1", timeout_ms=2000))]
        fn set_power(
            py: Python<'_>,
            target: &str,
            on: bool,
            monitor_id: &str,
            timeout_ms: u64,
        ) -> PyResult<&'static str> {
            let state = if on { PowerState::On } else { PowerState::Off };
            with_monitor(py, "set_power", target, monitor_id, timeout_ms, |m| {
                m.power_status_set(state).map(PowerState::name)
            })
        }

        /// NEC power state in the shared display-control vocabulary.
        #[pyfunction]
        #[pyo3(signature = (target, *, monitor_id="1", timeout_ms=2000))]
        fn display_power_status(
            py: Python<'_>,
            target: &str,
            monitor_id: &str,
            timeout_ms: u64,
        ) -> PyResult<&'static str> {
            with_monitor(
                py,
                "display_power_status",
                target,
                monitor_id,
                timeout_ms,
                |m| m.power_status().map(PowerStatus::name),
            )
        }

        /// Power control with the shared acknowledged/attempted result.
        #[pyfunction]
        #[pyo3(signature = (target, on, *, monitor_id="1", timeout_ms=2000))]
        fn display_set_power(
            py: Python<'_>,
            target: &str,
            on: bool,
            monitor_id: &str,
            timeout_ms: u64,
        ) -> PyResult<(usize, usize)> {
            with_monitor(
                py,
                "display_set_power",
                target,
                monitor_id,
                timeout_ms,
                |m| m.set_power(on),
            )
        }

        /// Turn the volume one step up or down within the display's
        /// range, reading and writing over one open connection.
        /// Returns ``(before, after)``.
        #[pyfunction]
        #[pyo3(signature = (target, up, *, monitor_id="1", timeout_ms=2000))]
        fn step_volume(
            py: Python<'_>,
            target: &str,
            up: bool,
            monitor_id: &str,
            timeout_ms: u64,
        ) -> PyResult<(u16, u16)> {
            with_monitor(py, "step_volume", target, monitor_id, timeout_ms, |m| {
                anthias_display::nec_step_volume(m, up)
            })
        }

        /// Mute the audio, or unmute it when muted, over one open
        /// connection. Returns whether it is muted now.
        #[pyfunction]
        #[pyo3(signature = (target, *, monitor_id="1", timeout_ms=2000))]
        fn toggle_mute(
            py: Python<'_>,
            target: &str,
            monitor_id: &str,
            timeout_ms: u64,
        ) -> PyResult<bool> {
            with_monitor(py, "toggle_mute", target, monitor_id, timeout_ms, |m| {
                anthias_display::nec_toggle_mute(m)
            })
        }

        fn clock_dict(
            py: Python<'_>,
            clock: CalendarDateTime,
            daylight_savings: u8,
        ) -> PyResult<Bound<'_, PyDict>> {
            let d = PyDict::new(py);
            d.set_item("year", clock.year)?;
            d.set_item("month", clock.month)?;
            d.set_item("day", clock.day)?;
            d.set_item("hour", clock.hour)?;
            d.set_item("minute", clock.minute)?;
            d.set_item("daylight_savings", daylight_savings)?;
            Ok(d)
        }

        /// The display's clock, in its own wall-clock time: ``year``,
        /// ``month``, ``day``, ``hour``, ``minute`` and
        /// ``daylight_savings`` (0 or 1). The protocol has no seconds.
        #[pyfunction]
        #[pyo3(signature = (target, *, monitor_id="1", timeout_ms=2000))]
        fn read_clock<'py>(
            py: Python<'py>,
            target: &str,
            monitor_id: &str,
            timeout_ms: u64,
        ) -> PyResult<Bound<'py, PyDict>> {
            let (clock, dst) =
                with_monitor(py, "read_clock", target, monitor_id, timeout_ms, |m| {
                    m.date_and_time_read_calendar()
                })?;
            clock_dict(py, clock, dst)
        }

        /// Set the display's clock to a wall-clock time (2000-2099, to
        /// the minute) with the given daylight saving flag. Returns the
        /// clock the display echoed, in ``read_clock``'s form.
        #[pyfunction]
        #[pyo3(signature = (
            target, year, month, day, hour, minute, daylight_savings,
            *, monitor_id="1", timeout_ms=2000,
        ))]
        #[allow(clippy::too_many_arguments)]
        fn write_clock<'py>(
            py: Python<'py>,
            target: &str,
            year: u16,
            month: u8,
            day: u8,
            hour: u8,
            minute: u8,
            daylight_savings: u8,
            monitor_id: &str,
            timeout_ms: u64,
        ) -> PyResult<Bound<'py, PyDict>> {
            let clock = CalendarDateTime {
                year,
                month,
                day,
                hour,
                minute,
            };
            let echoed = with_monitor(py, "write_clock", target, monitor_id, timeout_ms, |m| {
                m.date_and_time_write_calendar(&clock, daylight_savings)
            })?;
            let echoed_clock = CalendarDateTime {
                year: u16::from(echoed.year) + 2000,
                month: echoed.month,
                day: echoed.day,
                hour: echoed.hour,
                minute: echoed.minute,
            };
            clock_dict(py, echoed_clock, echoed.daylight_savings)
        }

        /// Everything the display reports (``necpd::diagnostics``).
        /// Raising ``cancel`` stops it before its next command with
        /// ``NecCancelledError``.
        #[pyfunction]
        #[pyo3(signature = (target, *, monitor_id="1", timeout_ms=2000, cancel=None))]
        fn diagnostics<'py>(
            py: Python<'py>,
            target: &str,
            monitor_id: &str,
            timeout_ms: u64,
            cancel: Option<&Bound<'py, PyCancelToken>>,
        ) -> PyResult<Bound<'py, PyAny>> {
            let token = cancel.map(|t| t.get().0.clone());
            let snapshot = with_monitor(py, "diagnostics", target, monitor_id, timeout_ms, |m| {
                m.set_cancel_token(token);
                snapshot(m)
            })?;
            value_to_py(py, &snapshot)
        }

        /// Read an opcode: ``result``, ``opcode``, ``type``,
        /// ``max_value``, ``current_value``.
        #[pyfunction]
        #[pyo3(signature = (target, opcode, *, monitor_id="1", timeout_ms=2000))]
        fn get_parameter<'py>(
            py: Python<'py>,
            target: &str,
            opcode: u16,
            monitor_id: &str,
            timeout_ms: u64,
        ) -> PyResult<Bound<'py, PyDict>> {
            let v = with_monitor(py, "get_parameter", target, monitor_id, timeout_ms, |m| {
                m.get_parameter(opcode)
            })?;
            opcode_value(py, v)
        }

        /// Write an opcode; returns what the display echoed.
        #[pyfunction]
        #[pyo3(signature = (target, opcode, value, *, monitor_id="1", timeout_ms=2000))]
        fn set_parameter<'py>(
            py: Python<'py>,
            target: &str,
            opcode: u16,
            value: u16,
            monitor_id: &str,
            timeout_ms: u64,
        ) -> PyResult<Bound<'py, PyDict>> {
            let v = with_monitor(py, "set_parameter", target, monitor_id, timeout_ms, |m| {
                m.set_parameter(opcode, value)
            })?;
            opcode_value(py, v)
        }
    }

    /// Samsung display control over MDC (Screenly-Labs/samsung-rs,
    /// used by `anthias_server.lib.samsung`). Every call opens the
    /// target, does its work and closes it again, with the GIL released.
    #[pymodule]
    mod samsung {
        use std::panic::{AssertUnwindSafe, catch_unwind};
        use std::time::Duration;

        use anthias_display::{DisplayControl, PowerStatus, RequestDeadline};
        use pyo3::create_exception;
        use pyo3::exceptions::{PyException, PyOSError, PyValueError};
        use pyo3::prelude::*;
        use samsung_rs::{Display, Error, Target, Transport};

        use crate::panic_message;

        create_exception!(
            anthias_native.samsung,
            SamsungError,
            PyException,
            "The display could not be reached or gave an unusable reply."
        );
        create_exception!(
            anthias_native.samsung,
            SamsungTimeoutError,
            SamsungError,
            "The display did not answer in time."
        );
        create_exception!(
            anthias_native.samsung,
            SamsungNotSupportedError,
            SamsungError,
            "The display refused the command (MDC NAK). Most commands are \
             refused while the display is off. ``code`` is Samsung's error \
             code."
        );
        create_exception!(
            anthias_native.samsung,
            SamsungTransportError,
            SamsungError,
            "The port or socket could not be opened, read or written. The \
             underlying OSError (with its errno) is the __cause__. A target \
             or display that needs TLS, which this build does not have, is a \
             ValueError."
        );
        create_exception!(
            anthias_native.samsung,
            SamsungProtocolError,
            SamsungError,
            "The display's reply was malformed or not the one the command \
             expects."
        );
        create_exception!(
            anthias_native.samsung,
            SamsungSecuredProtocolError,
            PyValueError,
            "The display has Secured Protocol on, or the target carries a \
             PIN. Either needs TLS, which this build does not have."
        );
        create_exception!(
            anthias_native.samsung,
            SamsungPanicError,
            SamsungError,
            "The native code panicked (a bug). The panic was contained; the \
             process is unharmed."
        );

        #[pymodule_init]
        fn init(m: &Bound<'_, PyModule>) -> PyResult<()> {
            let py = m.py();
            py.import("sys")?
                .getattr("modules")?
                .set_item("anthias_native.samsung", m)?;
            m.add("SamsungError", py.get_type::<SamsungError>())?;
            m.add("SamsungTimeoutError", py.get_type::<SamsungTimeoutError>())?;
            m.add(
                "SamsungNotSupportedError",
                py.get_type::<SamsungNotSupportedError>(),
            )?;
            m.add(
                "SamsungTransportError",
                py.get_type::<SamsungTransportError>(),
            )?;
            m.add(
                "SamsungProtocolError",
                py.get_type::<SamsungProtocolError>(),
            )?;
            m.add(
                "SamsungSecuredProtocolError",
                py.get_type::<SamsungSecuredProtocolError>(),
            )?;
            m.add("SamsungPanicError", py.get_type::<SamsungPanicError>())?;
            m.add("SAMSUNG_RS_VERSION", samsung_rs::VERSION)
        }

        type SamsungDisplay = Display<RequestDeadline<Box<dyn Transport>>>;

        enum Failure {
            Samsung(Error, Option<String>),
            Panic(String),
        }

        fn to_py(py: Python<'_>, operation: &str, failure: Failure) -> PyErr {
            let mut code = None;
            let (err, command, cause) = match failure {
                Failure::Panic(message) => (
                    SamsungPanicError::new_err(format!("{operation} panicked: {message}")),
                    None,
                    None,
                ),
                Failure::Samsung(error, command) => {
                    let message = error.to_string();
                    let (err, cause) = match error {
                        Error::Timeout => (SamsungTimeoutError::new_err(message), None),
                        Error::Nak { code: nak, .. } => {
                            code = Some(nak);
                            (SamsungNotSupportedError::new_err(message), None)
                        }
                        Error::InvalidArgument(what) => return PyValueError::new_err(what),
                        Error::Io(io) => {
                            let cause = match io.raw_os_error() {
                                Some(errno) => PyOSError::new_err((errno, io.to_string())),
                                None => PyOSError::new_err(io.to_string()),
                            };
                            (SamsungTransportError::new_err(message), Some(cause))
                        }
                        // Settings the operator has to change, not faults.
                        Error::TransportUnavailable("tls") | Error::TlsRequired => {
                            return SamsungSecuredProtocolError::new_err(
                                "TLS with a PIN is not supported; turn off Secured \
                                 Protocol on the display and leave the PIN out of the \
                                 address, or use the serial port",
                            );
                        }
                        Error::AuthFailed(_) => {
                            return SamsungSecuredProtocolError::new_err(message);
                        }
                        Error::TransportUnavailable(_) => return PyValueError::new_err(message),
                        Error::UnexpectedReply(_) => (SamsungProtocolError::new_err(message), None),
                    };
                    (err, command, cause)
                }
            };
            let value = err.value(py);
            drop(value.setattr("operation", operation));
            drop(value.setattr("command", command));
            drop(value.setattr("code", code));
            if cause.is_some() {
                err.set_cause(py, cause);
            }
            err
        }

        fn with_display<R: Send>(
            py: Python<'_>,
            operation: &'static str,
            target: &str,
            display_id: u8,
            timeout_ms: u64,
            op: impl FnOnce(&mut SamsungDisplay) -> samsung_rs::Result<R> + Send,
        ) -> PyResult<R> {
            py.detach(|| {
                catch_unwind(AssertUnwindSafe(|| {
                    // The parse error quotes the target, PIN included.
                    let port = Target::parse(target)
                        .map_err(|_| {
                            Error::InvalidArgument(
                                "the display target is not a serial port or \
                                 tcp://host[:port]"
                                    .into(),
                            )
                        })
                        .and_then(|t| t.open(Duration::from_millis(timeout_ms)))
                        .map_err(|e| Failure::Samsung(e, None))?;
                    let mut d = Display::new(RequestDeadline::new(port));
                    d.set_display_id(display_id);
                    op(&mut d).map_err(|e| Failure::Samsung(e, d.last_command().map(str::to_owned)))
                }))
                .unwrap_or_else(|payload| Err(Failure::Panic(panic_message(&*payload))))
            })
            .map_err(|failure| to_py(py, operation, failure))
        }

        /// Power state in the shared display-control vocabulary.
        #[pyfunction]
        #[pyo3(signature = (target, *, display_id=0, timeout_ms=2000))]
        fn display_power_status(
            py: Python<'_>,
            target: &str,
            display_id: u8,
            timeout_ms: u64,
        ) -> PyResult<&'static str> {
            with_display(
                py,
                "display_power_status",
                target,
                display_id,
                timeout_ms,
                |d| DisplayControl::power_status(d).map(PowerStatus::name),
            )
        }

        /// Turn the display on or off; ``(acknowledged, attempted)``.
        #[pyfunction]
        #[pyo3(signature = (target, on, *, display_id=0, timeout_ms=2000))]
        fn display_set_power(
            py: Python<'_>,
            target: &str,
            on: bool,
            display_id: u8,
            timeout_ms: u64,
        ) -> PyResult<(usize, usize)> {
            with_display(
                py,
                "display_set_power",
                target,
                display_id,
                timeout_ms,
                |d| DisplayControl::set_power(d, on),
            )
        }

        /// The display's health report (``samsung_rs::diagnostics``)
        /// as a JSON object string: identity, status, hardware error
        /// flags and panel-on time, with an ``errors`` entry for each
        /// field the display refused.
        #[pyfunction]
        #[pyo3(signature = (target, *, display_id=0, timeout_ms=2000))]
        fn diagnostics(
            py: Python<'_>,
            target: &str,
            display_id: u8,
            timeout_ms: u64,
        ) -> PyResult<String> {
            with_display(py, "diagnostics", target, display_id, timeout_ms, |d| {
                samsung_rs::diagnostics::snapshot(d).map(|s| s.to_json())
            })
        }
    }

    /// LG display control over RS-232C (Screenly-Labs/lg-rs, used by
    /// `anthias_server.lib.lg`). Every call opens the serial port, does
    /// its work and closes it again, with the GIL released.
    #[pymodule]
    mod lg {
        use std::io;
        use std::panic::{AssertUnwindSafe, catch_unwind};
        use std::time::Duration;

        use anthias_display::{DisplayControl, LgSerial, PowerStatus};
        use lg_rs::commands::signage;
        use lg_rs::{Error, Monitor};
        use pyo3::create_exception;
        use pyo3::exceptions::{PyException, PyOSError, PyValueError};
        use pyo3::prelude::*;
        use pyo3::types::PyDict;

        use crate::panic_message;

        create_exception!(
            anthias_native.lg,
            LgError,
            PyException,
            "The display could not be reached or gave an unusable reply."
        );
        create_exception!(
            anthias_native.lg,
            LgTimeoutError,
            LgError,
            "The display did not answer in time."
        );
        create_exception!(
            anthias_native.lg,
            LgNotSupportedError,
            LgError,
            "The display refused the command (NG). ``code`` is LG's error \
             code when it sent one."
        );
        create_exception!(
            anthias_native.lg,
            LgTransportError,
            LgError,
            "The serial port could not be opened, read or written. An \
             underlying OSError (with its errno) is the __cause__."
        );
        create_exception!(
            anthias_native.lg,
            LgProtocolError,
            LgError,
            "The display's acknowledgement was malformed or did not match \
             the command."
        );
        create_exception!(
            anthias_native.lg,
            LgPanicError,
            LgError,
            "The native code panicked (a bug). The panic was contained; the \
             process is unharmed."
        );

        #[pymodule_init]
        fn init(m: &Bound<'_, PyModule>) -> PyResult<()> {
            let py = m.py();
            py.import("sys")?
                .getattr("modules")?
                .set_item("anthias_native.lg", m)?;
            m.add("LgError", py.get_type::<LgError>())?;
            m.add("LgTimeoutError", py.get_type::<LgTimeoutError>())?;
            m.add("LgNotSupportedError", py.get_type::<LgNotSupportedError>())?;
            m.add("LgTransportError", py.get_type::<LgTransportError>())?;
            m.add("LgProtocolError", py.get_type::<LgProtocolError>())?;
            m.add("LgPanicError", py.get_type::<LgPanicError>())
        }

        enum Failure {
            Lg(Error, Option<&'static str>),
            Panic(String),
        }

        fn io_error(io: &io::Error, message: String) -> (PyErr, Option<PyErr>) {
            if matches!(
                io.kind(),
                io::ErrorKind::TimedOut | io::ErrorKind::WouldBlock
            ) {
                return (LgTimeoutError::new_err(message), None);
            }
            let cause = match io.raw_os_error() {
                Some(errno) => PyOSError::new_err((errno, io.to_string())),
                None => PyOSError::new_err(io.to_string()),
            };
            (LgTransportError::new_err(message), Some(cause))
        }

        fn to_py(py: Python<'_>, operation: &str, failure: Failure) -> PyErr {
            let mut code = None;
            let (err, command, cause) = match failure {
                Failure::Panic(message) => (
                    LgPanicError::new_err(format!("{operation} panicked: {message}")),
                    None,
                    None,
                ),
                Failure::Lg(error, command) => {
                    let message = error.to_string();
                    let (err, cause) = match error {
                        Error::Io(io) => io_error(&io, message),
                        Error::Rejected(nak) => {
                            code = Some(nak);
                            (LgNotSupportedError::new_err(message), None)
                        }
                        Error::Unsupported | Error::NegativeAck => {
                            (LgNotSupportedError::new_err(message), None)
                        }
                        Error::InvalidReply => (LgProtocolError::new_err(message), None),
                        Error::InvalidId | Error::InvalidLevel | Error::InvalidField(_) => {
                            return PyValueError::new_err(message);
                        }
                    };
                    (err, command, cause)
                }
            };
            let value = err.value(py);
            drop(value.setattr("operation", operation));
            drop(value.setattr("command", command));
            drop(value.setattr("code", code));
            if cause.is_some() {
                err.set_cause(py, cause);
            }
            err
        }

        type Port = Monitor<LgSerial>;

        fn with_monitor<R: Send>(
            py: Python<'_>,
            operation: &'static str,
            command: &'static str,
            target: &str,
            set_id: u8,
            timeout_ms: u64,
            op: impl FnOnce(&mut Port) -> lg_rs::Result<R> + Send,
        ) -> PyResult<R> {
            // Checked before the port is opened, as lg-rs checks it
            // after: a bad ID is configuration, not a transport fault.
            if !(1..=99).contains(&set_id) {
                return Err(PyValueError::new_err(format!(
                    "LG Set ID must be 1-99, not {set_id}"
                )));
            }
            if target.contains("://") {
                return Err(PyValueError::new_err(
                    "LG displays are controlled over a serial port; \
                     network targets are not supported",
                ));
            }
            py.detach(|| {
                catch_unwind(AssertUnwindSafe(|| {
                    let port = LgSerial::open(target, Duration::from_millis(timeout_ms))
                        .map_err(|e| Failure::Lg(Error::Io(e), None))?;
                    let mut m = Monitor::new(port, set_id).map_err(|e| Failure::Lg(e, None))?;
                    op(&mut m).map_err(|e| Failure::Lg(e, Some(command)))
                }))
                .unwrap_or_else(|payload| Err(Failure::Panic(panic_message(&*payload))))
            })
            .map_err(|failure| to_py(py, operation, failure))
        }

        /// Power state (``ka``) in the shared display-control vocabulary.
        #[pyfunction]
        #[pyo3(signature = (target, *, set_id=1, timeout_ms=2000))]
        fn display_power_status(
            py: Python<'_>,
            target: &str,
            set_id: u8,
            timeout_ms: u64,
        ) -> PyResult<&'static str> {
            with_monitor(
                py,
                "display_power_status",
                "ka",
                target,
                set_id,
                timeout_ms,
                |m| DisplayControl::power_status(m).map(PowerStatus::name),
            )
        }

        /// Turn the display on or off (``ka``); ``(acknowledged,
        /// attempted)``.
        #[pyfunction]
        #[pyo3(signature = (target, on, *, set_id=1, timeout_ms=2000))]
        fn display_set_power(
            py: Python<'_>,
            target: &str,
            on: bool,
            set_id: u8,
            timeout_ms: u64,
        ) -> PyResult<(usize, usize)> {
            with_monitor(
                py,
                "display_set_power",
                "ka",
                target,
                set_id,
                timeout_ms,
                |m| DisplayControl::set_power(m, on),
            )
        }

        /// What an LG display reports about itself: ``power``, and when
        /// it answers them, ``input`` (``xb`` code), ``serial_number``
        /// (``fy``), ``software_version`` (``fz``), ``elapsed`` (``dl``)
        /// and ``temperature_code`` (``dn``). A field the display
        /// refused is left out, with the reason in ``errors``. Only a
        /// failed power read fails the call.
        #[pyfunction]
        #[pyo3(signature = (target, *, set_id=1, timeout_ms=2000))]
        fn diagnostics<'py>(
            py: Python<'py>,
            target: &str,
            set_id: u8,
            timeout_ms: u64,
        ) -> PyResult<Bound<'py, PyDict>> {
            struct Report {
                power: &'static str,
                input: Option<u8>,
                serial_number: Option<String>,
                software_version: Option<String>,
                elapsed: Option<u64>,
                temperature_code: Option<u8>,
                errors: Vec<(&'static str, String)>,
            }
            fn field<T>(
                errors: &mut Vec<(&'static str, String)>,
                name: &'static str,
                r: lg_rs::Result<T>,
            ) -> Option<T> {
                r.map_err(|e| errors.push((name, e.to_string()))).ok()
            }
            let report = with_monitor(py, "diagnostics", "ka", target, set_id, timeout_ms, |m| {
                let power = DisplayControl::power_status(m)?.name();
                let mut errors = Vec::new();
                let input = field(&mut errors, "input", m.input().map(|i| i.0));
                let serial_number = field(
                    &mut errors,
                    "serial_number",
                    m.execute(signage::serial_number()),
                );
                let software_version = field(
                    &mut errors,
                    "software_version",
                    m.execute(signage::software_version()),
                );
                let elapsed = field(&mut errors, "elapsed", m.execute(signage::elapsed()));
                let temperature_code = field(
                    &mut errors,
                    "temperature_code",
                    m.execute(signage::Temperature::read())
                        .map(|t| t.celsius_code),
                );
                Ok(Report {
                    power,
                    input,
                    serial_number,
                    software_version,
                    elapsed,
                    temperature_code,
                    errors,
                })
            })?;
            let out = PyDict::new(py);
            out.set_item("power", report.power)?;
            if let Some(v) = report.input {
                out.set_item("input", v)?;
            }
            if let Some(v) = report.serial_number {
                out.set_item("serial_number", v)?;
            }
            if let Some(v) = report.software_version {
                out.set_item("software_version", v)?;
            }
            if let Some(v) = report.elapsed {
                out.set_item("elapsed", v)?;
            }
            if let Some(v) = report.temperature_code {
                out.set_item("temperature_code", v)?;
            }
            let errors = PyDict::new(py);
            for (name, message) in report.errors {
                errors.set_item(name, message)?;
            }
            out.set_item("errors", errors)?;
            Ok(out)
        }
    }
}
