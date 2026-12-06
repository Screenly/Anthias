//! Restoring a backup archive onto the device.
//!
//! This is the untrusted-input half of `anthias_server.lib.backup_helper
//! .recover()`. A restore reads the archive twice:
//!
//! 1. [`scan`] reads it end to end without writing anything: which of
//!    the layout names it holds, the few small members Python needs before it commits to the
//!    restore (the version manifest, the device keys), and a check that
//!    the archive is whole. A truncated or corrupt archive fails here, so
//!    it is refused before the first file is touched.
//! 2. [`extract`] streams it again and writes what is safe to write.
//!
//! Every member [`extract`] writes has passed the same checks the Python
//! restore applies: the name whitelist (`crate::backup`), regular files
//! and directories only, and a destination that stays inside the
//! extraction root after every symlink on disk is resolved. The writes
//! themselves are relative to a directory handle opened by walking down
//! from the root one component at a time without following a link at
//! any step, so swapping any path component for a link between the
//! check and the write cannot redirect it. Each file is written to a hidden
//! sibling and renamed over its final name, so a reader of the old file
//! never sees half of the new one and a failed restore leaves no partial
//! file behind.

use std::collections::HashMap;
use std::ffi::{OsStr, OsString};
use std::fs::{self, File};
use std::io::{self, Read, Write};
use std::os::fd::{AsFd, OwnedFd};
use std::os::unix::ffi::{OsStrExt, OsStringExt};
use std::path::{Path, PathBuf};

use rustix::fs::{Mode, OFlags, Timespec, Timestamps};

use crate::archive::{self, Kind, Reader};
use crate::backup;

/// Bytes read past the end of the archive to reach the end of the
/// compressed stream (tar pads to 10 KiB records), so its trailer is
/// checked. A stream with more than this after the archive is not read
/// further.
const DRAIN_LIMIT: u64 = 1024 * 1024;

const HEX: &[u8; 16] = b"0123456789abcdef";

/// Size of the copy buffer for member data.
const COPY_BUFFER: usize = 1024 * 1024;

/// What [`scan`] found.
#[derive(Debug, Default)]
pub struct Scan {
    /// The names from `present` that the archive holds, in the order they
    /// first occur. Only these are kept, so the memory a scan needs does
    /// not grow with the number of members.
    pub present: Vec<Vec<u8>>,
    /// For each requested name that is present: its data, or `None` if
    /// the member is not a regular file or is larger than its limit. When
    /// a name occurs twice the last one counts, as with `tarfile`.
    pub wanted: HashMap<Vec<u8>, Option<Vec<u8>>>,
}

/// Read the whole archive without writing anything.
///
/// `wanted` lists the members to return the data of, each with the most
/// bytes it may hold. `present` lists names to report the presence of.
///
/// # Errors
///
/// An [`archive::Error`] if the archive is truncated, corrupt or not tar.
pub fn scan<R: Read>(
    archive: R,
    wanted: &[(Vec<u8>, u64)],
    present: &[Vec<u8>],
) -> Result<Scan, archive::Error> {
    let mut reader = Reader::new(archive);
    let mut found = Scan::default();
    while let Some(member) = reader.next_member()? {
        if let Some((_, limit)) = wanted.iter().find(|(name, _)| *name == member.name) {
            let data = if member.kind == Kind::File && member.size <= *limit {
                Some(read_all(&mut reader, member.size)?)
            } else {
                None
            };
            found.wanted.insert(member.name.clone(), data);
        }
        if present.contains(&member.name) && !found.present.contains(&member.name) {
            found.present.push(member.name);
        }
    }
    reader.drain(DRAIN_LIMIT)?;
    Ok(found)
}

fn read_all<R: Read>(reader: &mut Reader<R>, size: u64) -> Result<Vec<u8>, archive::Error> {
    let mut data = Vec::with_capacity(usize::try_from(size).unwrap_or(0));
    let mut buf = [0u8; 8192];
    loop {
        let n = reader.read_data(&mut buf)?;
        if n == 0 {
            return Ok(data);
        }
        data.extend_from_slice(&buf[..n]);
    }
}

/// Why [`extract`] left a member out.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Skip {
    /// A SQLite `-wal` / `-shm` / `-journal` from an older archive. Not
    /// unsafe, just never restored.
    Sidecar,
    /// The member fails a safety check; the text says which.
    Unsafe(&'static str),
    /// The member would not fit in the free space at its destination.
    TooLarge { size: u64, available: u64 },
}

impl std::fmt::Display for Skip {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Sidecar => f.write_str("a SQLite sidecar"),
            Self::Unsafe(why) => f.write_str(why),
            Self::TooLarge { size, available } => write!(
                f,
                "{size} bytes, more than the {available} bytes free at its destination"
            ),
        }
    }
}

/// What [`extract`] calls back into its caller for.
pub trait Hooks {
    type Error;

    /// A member was left out.
    ///
    /// # Errors
    ///
    /// Whatever the caller's error is; it stops the restore.
    fn skipped(&mut self, name: &[u8], why: &Skip) -> Result<(), Self::Error>;

    /// A database member has been written to `staged`, a hidden sibling of
    /// `target`, where it belongs. Return `true` once it has been restored
    /// some other way (the live database is copied into through SQLite);
    /// `false` renames `staged` over `target`. `staged` is removed either
    /// way.
    ///
    /// Both are paths: the directory handle the walk verified stays here.
    /// Anything that reopens them by name (SQLite does, and resolves links
    /// to a path of its own first) has to check again that they are still
    /// the files under `root` that were checked, and refuse if not.
    ///
    /// # Errors
    ///
    /// Whatever the caller's error is; it stops the restore, with nothing
    /// left of `staged`.
    fn database(&mut self, name: &[u8], staged: &Path, target: &Path) -> Result<bool, Self::Error>;
}

/// Settings for [`extract`].
#[derive(Debug, Default)]
pub struct Options {
    /// Member names to pass over without a word: the manifest and the
    /// device keys, which the caller has already read.
    pub skip: Vec<Vec<u8>>,
    /// Free space a media-store file must leave at its destination. One
    /// that would eat into it is skipped, so restoring the library cannot
    /// fill the card. Other members (the settings, the database) only
    /// have to fit.
    pub disk_reserve: u64,
}

/// What [`extract`] wrote.
#[derive(Debug, Default, Clone, Copy, PartialEq, Eq)]
pub struct Stats {
    pub files: u64,
    pub directories: u64,
    pub bytes: u64,
    pub skipped: u64,
}

/// Why [`extract`] stopped.
#[derive(Debug)]
pub enum Error<E> {
    /// The archive could not be read.
    Archive(archive::Error),
    /// Writing to the destination failed.
    Io(io::Error),
    /// A hook failed.
    Hook(E),
}

impl<E> From<archive::Error> for Error<E> {
    fn from(err: archive::Error) -> Self {
        Self::Archive(err)
    }
}

impl<E> From<io::Error> for Error<E> {
    fn from(err: io::Error) -> Self {
        Self::Io(err)
    }
}

impl<E> From<rustix::io::Errno> for Error<E> {
    fn from(err: rustix::io::Errno) -> Self {
        Self::Io(err.into())
    }
}

/// Write the safe members of `archive` under `root`.
///
/// # Errors
///
/// [`Error::Archive`] if the archive turns out to be unreadable part way,
/// [`Error::Io`] if writing fails, [`Error::Hook`] if a hook does. Members
/// written before the error stay written; a member being written when it
/// happens leaves nothing behind.
pub fn extract<R: Read, H: Hooks>(
    archive: R,
    root: &Path,
    options: &Options,
    hooks: &mut H,
) -> Result<Stats, Error<H::Error>> {
    let root = fs::canonicalize(root)?;
    let mut reader = Reader::new(archive);
    let mut buffer = vec![0u8; COPY_BUFFER];
    let mut stats = Stats::default();
    while let Some(member) = reader.next_member()? {
        if options.skip.contains(&member.name) {
            continue;
        }
        let name = String::from_utf8_lossy(&member.name);
        let plan = match plan(&name, &member.name, member.kind) {
            Ok(plan) => plan,
            Err(why) => {
                stats.skipped += 1;
                hooks.skipped(&member.name, &why).map_err(Error::Hook)?;
                continue;
            }
        };
        let components: Vec<&OsStr> = member
            .name
            .split(|&b| b == b'/')
            .filter(|part| *part != b".")
            .map(OsStr::from_bytes)
            .collect();
        let outcome = match resolve(&root, &components)? {
            Resolved::Refused(why) => Err(Skip::Unsafe(why)),
            Resolved::Root => {
                if plan == Plan::Directory {
                    Ok(())
                } else {
                    Err(Skip::Unsafe("a directory is in the way on disk"))
                }
            }
            Resolved::Target { parent, leaf } => match open_verified(&root, &parent)? {
                None => Err(Skip::Unsafe("the destination changed while it was checked")),
                Some(dir) => {
                    let target = Target {
                        dir: &dir,
                        parent: &parent,
                        leaf: &leaf,
                    };
                    match plan {
                        Plan::Directory => make_directory(&target).inspect(|()| {
                            stats.directories += 1;
                        }),
                        Plan::File { database } => {
                            let member = Incoming {
                                name: &member.name,
                                size: member.size,
                                mode: member.mode,
                                mtime: member.mtime,
                                database,
                                reserve: if backup::is_asset_member(&name) {
                                    options.disk_reserve
                                } else {
                                    0
                                },
                            };
                            write_file(&target, &member, &mut reader, &mut buffer, hooks)?.inspect(
                                |()| {
                                    stats.files += 1;
                                    stats.bytes += member.size;
                                },
                            )
                        }
                    }
                }
            },
        };
        if let Err(why) = outcome {
            stats.skipped += 1;
            hooks.skipped(&member.name, &why).map_err(Error::Hook)?;
        }
    }
    // Check the compressed stream to its end here as well, so this pass
    // refuses a damaged upload on its own rather than relying on `scan`.
    reader.drain(DRAIN_LIMIT)?;
    Ok(stats)
}

/// What to do with a member that passed the name and type checks.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Plan {
    Directory,
    File { database: bool },
}

/// Decide what to do with a member from its name and type alone. This is
/// the member validator the fuzz target drives.
///
/// `name` is the lossy UTF-8 form of `raw`, which the whitelist checks
/// compare against; `raw` is what would be written.
///
/// # Errors
///
/// The [`Skip`] that says why the member must not be written.
pub fn plan(name: &str, raw: &[u8], kind: Kind) -> Result<Plan, Skip> {
    if backup::is_db_sidecar(name) {
        return Err(Skip::Sidecar);
    }
    if !backup::is_safe_member_name(name) {
        return Err(Skip::Unsafe("not a safe runtime path"));
    }
    // The whitelist reads `\` as a separator, so a name with one passed it
    // as if it were nested; on disk it is a single file at the top of the
    // destination, outside the runtime directories.
    if raw.contains(&b'\\') {
        return Err(Skip::Unsafe("a backslash in the name"));
    }
    match kind {
        Kind::Directory => Ok(Plan::Directory),
        Kind::File => Ok(Plan::File {
            database: backup::is_db_file(name),
        }),
        Kind::Other => Err(Skip::Unsafe("a link, device, FIFO or sparse file")),
    }
}

enum Resolved {
    /// The member resolves to the extraction root itself.
    Root,
    /// The member's place on disk: `leaf` in the directory `parent`, both
    /// with every link resolved.
    Target {
        parent: PathBuf,
        leaf: OsString,
    },
    Refused(&'static str),
}

/// Find where `components` lands under `root`, creating missing parent
/// directories, and resolving links on disk the way `realpath` does.
/// Refuses a path that leaves `root` or runs through something that is
/// not a directory.
fn resolve(root: &Path, components: &[&OsStr]) -> io::Result<Resolved> {
    let Some((leaf, parents)) = components.split_last() else {
        return Ok(Resolved::Root);
    };
    let mut dir = root.to_path_buf();
    for component in parents {
        let next = dir.join(component);
        match fs::symlink_metadata(&next) {
            Err(err) if err.kind() == io::ErrorKind::NotFound => {
                // Create it through a handle on `dir` reached without
                // following links, not by path: a component of the path
                // swapped for a link since it was checked would otherwise
                // put the new directory outside `root`.
                let Some(handle) = open_verified(root, &dir)? else {
                    return Ok(Resolved::Refused(
                        "the destination changed while it was checked",
                    ));
                };
                match rustix::fs::mkdirat(&handle, *component, Mode::from_raw_mode(0o777)) {
                    Ok(()) | Err(rustix::io::Errno::EXIST) => {}
                    Err(err) => return Err(err.into()),
                }
                if !fs::symlink_metadata(&next)?.is_dir() {
                    return Ok(Resolved::Refused("a parent on disk is not a directory"));
                }
                dir = next;
            }
            Err(err) => return Err(err),
            Ok(meta) if meta.file_type().is_symlink() => match confined(root, &next)? {
                Some(target) if target.is_dir() => dir = target,
                Some(_) => return Ok(Resolved::Refused("a parent on disk is not a directory")),
                None => return Ok(Resolved::Refused("a link on disk leads outside")),
            },
            Ok(meta) if meta.is_dir() => dir = next,
            Ok(_) => return Ok(Resolved::Refused("a parent on disk is not a directory")),
        }
    }
    let path = dir.join(leaf);
    let is_link = fs::symlink_metadata(&path).is_ok_and(|meta| meta.file_type().is_symlink());
    if !is_link {
        return Ok(Resolved::Target {
            parent: dir,
            leaf: (*leaf).to_os_string(),
        });
    }
    let Some(target) = confined(root, &path)? else {
        return Ok(Resolved::Refused("a link on disk leads outside"));
    };
    if target == root {
        return Ok(Resolved::Root);
    }
    match (target.parent(), target.file_name()) {
        (Some(parent), Some(leaf)) => Ok(Resolved::Target {
            parent: parent.to_path_buf(),
            leaf: leaf.to_os_string(),
        }),
        _ => Ok(Resolved::Refused("a link on disk leads outside")),
    }
}

/// Where the link at `path` leads, if that is inside `root`. A dangling
/// link counts as leading outside.
fn confined(root: &Path, path: &Path) -> io::Result<Option<PathBuf>> {
    match fs::canonicalize(path) {
        Ok(target) => Ok(target.starts_with(root).then_some(target)),
        Err(err) if err.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(err) => Err(err),
    }
}

/// Open the directory at `path`, which `resolve` found inside `root`
/// with every link resolved, by walking down from `root` one component
/// at a time and refusing to follow a link at any step. `None` if the
/// walk fails: something on the way was swapped for a link, a file, or
/// removed after it was checked.
///
/// Only `root` itself is opened by path; it is the canonical extraction
/// root, which the archive cannot change. Every later step is an
/// `openat` with `O_NOFOLLOW` relative to the handle before it, so no
/// component, intermediate or last, can be redirected outside `root`.
fn open_verified(root: &Path, path: &Path) -> io::Result<Option<OwnedFd>> {
    const FLAGS: OFlags = OFlags::RDONLY
        .union(OFlags::DIRECTORY)
        .union(OFlags::NOFOLLOW)
        .union(OFlags::CLOEXEC);
    let Ok(relative) = path.strip_prefix(root) else {
        return Ok(None);
    };
    let mut dir = rustix::fs::open(root, FLAGS, Mode::empty())?;
    for component in relative.components() {
        let std::path::Component::Normal(name) = component else {
            return Ok(None);
        };
        dir = match rustix::fs::openat(&dir, name, FLAGS, Mode::empty()) {
            Ok(fd) => fd,
            Err(rustix::io::Errno::LOOP | rustix::io::Errno::NOTDIR | rustix::io::Errno::NOENT) => {
                return Ok(None);
            }
            Err(err) => return Err(err.into()),
        };
    }
    Ok(Some(dir))
}

struct Target<'a> {
    dir: &'a OwnedFd,
    parent: &'a Path,
    leaf: &'a OsStr,
}

struct Incoming<'a> {
    name: &'a [u8],
    size: u64,
    mode: u32,
    mtime: i64,
    database: bool,
    /// Free space to leave behind (see `Options::disk_reserve`).
    reserve: u64,
}

/// What is at `leaf` in `dir`, without following a link.
fn existing(dir: &OwnedFd, leaf: &OsStr) -> io::Result<Option<rustix::fs::FileType>> {
    match rustix::fs::statat(dir, leaf, rustix::fs::AtFlags::SYMLINK_NOFOLLOW) {
        Ok(stat) => Ok(Some(rustix::fs::FileType::from_raw_mode(stat.st_mode))),
        Err(rustix::io::Errno::NOENT) => Ok(None),
        Err(err) => Err(err.into()),
    }
}

fn make_directory(target: &Target<'_>) -> Result<(), Skip> {
    let made = match existing(target.dir, target.leaf) {
        Ok(Some(rustix::fs::FileType::Directory)) => return Ok(()),
        Ok(Some(_)) => return Err(Skip::Unsafe("a file is in the way on disk")),
        Ok(None) => rustix::fs::mkdirat(target.dir, target.leaf, Mode::from_raw_mode(0o700)),
        Err(_) => return Err(Skip::Unsafe("the destination could not be inspected")),
    };
    match made {
        Ok(()) | Err(rustix::io::Errno::EXIST) => Ok(()),
        Err(_) => Err(Skip::Unsafe("the directory could not be created")),
    }
}

/// Stage a file member beside its destination and swap it in.
fn write_file<R: Read, H: Hooks>(
    target: &Target<'_>,
    member: &Incoming<'_>,
    reader: &mut Reader<R>,
    buffer: &mut [u8],
    hooks: &mut H,
) -> Result<Result<(), Skip>, Error<H::Error>> {
    if existing(target.dir, target.leaf)? == Some(rustix::fs::FileType::Directory) {
        return Ok(Err(Skip::Unsafe("a directory is in the way on disk")));
    }
    let free = rustix::fs::fstatvfs(target.dir)?;
    let available = free.f_bavail.saturating_mul(free.f_frsize);
    if member.size.saturating_add(member.reserve) > available {
        return Ok(Err(Skip::TooLarge {
            size: member.size,
            available,
        }));
    }

    let (staged, file) = create_staged(target.dir)?;
    let swapped = fill(file, member, reader, buffer).and_then(|()| {
        let consumed = if member.database {
            hooks
                .database(
                    member.name,
                    &target.parent.join(&staged),
                    &target.parent.join(target.leaf),
                )
                .map_err(Error::Hook)?
        } else {
            false
        };
        if !consumed {
            rustix::fs::renameat(target.dir, &staged, target.dir, target.leaf)?;
        }
        Ok(())
    });
    match rustix::fs::unlinkat(target.dir, &staged, rustix::fs::AtFlags::empty()) {
        Ok(()) | Err(rustix::io::Errno::NOENT) => {}
        Err(err) if swapped.is_ok() => return Err(err.into()),
        Err(_) => {}
    }
    swapped.map(Ok)
}

/// Create a new hidden file in `dir`. The name is dot-prefixed and
/// `.tmp`-suffixed like every other transient file in the media store, so
/// it is never served, never backed up, and swept up if the process dies.
fn create_staged(dir: &OwnedFd) -> io::Result<(OsString, File)> {
    loop {
        let mut random = [0u8; 16];
        rustix::rand::getrandom(&mut random, rustix::rand::GetRandomFlags::empty())?;
        let mut hex = String::with_capacity(random.len() * 2);
        for b in random {
            hex.push(char::from(HEX[usize::from(b >> 4)]));
            hex.push(char::from(HEX[usize::from(b & 0xf)]));
        }
        let name = OsString::from(format!(".restore-{hex}.tmp"));
        match rustix::fs::openat(
            dir,
            &name,
            OFlags::WRONLY | OFlags::CREATE | OFlags::EXCL | OFlags::NOFOLLOW | OFlags::CLOEXEC,
            Mode::from_raw_mode(0o600),
        ) {
            Ok(fd) => return Ok((name, File::from(fd))),
            Err(rustix::io::Errno::EXIST) => {}
            Err(err) => return Err(err.into()),
        }
    }
}

fn fill<R: Read, E>(
    mut file: File,
    member: &Incoming<'_>,
    reader: &mut Reader<R>,
    buffer: &mut [u8],
) -> Result<(), Error<E>> {
    loop {
        let n = reader.read_data(buffer)?;
        if n == 0 {
            break;
        }
        file.write_all(&buffer[..n])?;
    }
    rustix::fs::fchmod(file.as_fd(), Mode::from_raw_mode(file_mode(member.mode)))?;
    let mtime = Timespec {
        tv_sec: member.mtime,
        tv_nsec: 0,
    };
    rustix::fs::futimens(
        file.as_fd(),
        &Timestamps {
            last_access: mtime,
            last_modification: mtime,
        },
    )?;
    Ok(())
}

/// The permissions `tarfile`'s `data` filter gives a regular file: no
/// set-id or sticky bits, no group or other write, owner read and write
/// always, and execute for others only if the owner has it.
fn file_mode(mode: u32) -> u32 {
    let mut mode = mode & 0o755;
    if mode & 0o100 == 0 {
        mode &= !0o111;
    }
    mode | 0o600
}

/// A member name as an `OsString`, for messages and callbacks.
#[must_use]
pub fn os_name(raw: &[u8]) -> OsString {
    OsString::from_vec(raw.to_vec())
}

#[cfg(test)]
mod tests {
    use std::fs;
    use std::os::unix::fs::{MetadataExt, PermissionsExt, symlink};
    use std::path::Path;

    use super::{
        Hooks, Options, Plan, Resolved, Skip, extract, open_verified, plan, resolve, scan,
    };
    use crate::archive::Kind;
    use std::ffi::OsStr;

    const BLOCK: usize = 512;
    const NONE: [&str; 0] = [];

    fn header(name: &[u8], type_flag: u8, size: u64, mode: u32) -> [u8; BLOCK] {
        let mut h = [0u8; BLOCK];
        h[..name.len()].copy_from_slice(name);
        h[100..107].copy_from_slice(format!("{mode:07o}").as_bytes());
        h[124..135].copy_from_slice(format!("{size:011o}").as_bytes());
        h[136..147].copy_from_slice(b"14000000000");
        h[156] = type_flag;
        h[257..263].copy_from_slice(b"ustar\0");
        h[263..265].copy_from_slice(b"00");
        h[148..156].copy_from_slice(b"        ");
        let sum: u32 = h.iter().map(|&b| u32::from(b)).sum();
        h[148..155].copy_from_slice(format!("{sum:06o}\0").as_bytes());
        h
    }

    #[derive(Default)]
    struct Archive(Vec<u8>);

    impl Archive {
        fn add(&mut self, name: &str, type_flag: u8, data: &[u8]) -> &mut Self {
            self.0.extend_from_slice(&header(
                name.as_bytes(),
                type_flag,
                data.len() as u64,
                0o644,
            ));
            self.0.extend_from_slice(data);
            self.0.resize(self.0.len().div_ceil(BLOCK) * BLOCK, 0);
            self
        }
        fn file(&mut self, name: &str, data: &[u8]) -> &mut Self {
            self.add(name, b'0', data)
        }
        fn dir(&mut self, name: &str) -> &mut Self {
            self.add(name, b'5', b"")
        }
        fn bytes(&self) -> Vec<u8> {
            let mut out = self.0.clone();
            out.extend_from_slice(&[0u8; BLOCK * 2]);
            out
        }
    }

    #[derive(Default)]
    struct Recorder {
        skipped: Vec<(String, Skip)>,
        databases: Vec<String>,
        consume_databases: bool,
    }

    impl Hooks for Recorder {
        type Error = String;
        fn skipped(&mut self, name: &[u8], why: &Skip) -> Result<(), String> {
            self.skipped
                .push((String::from_utf8_lossy(name).into_owned(), why.clone()));
            Ok(())
        }
        fn database(&mut self, name: &[u8], staged: &Path, target: &Path) -> Result<bool, String> {
            assert!(staged.exists());
            assert_eq!(staged.parent(), target.parent());
            self.databases
                .push(String::from_utf8_lossy(name).into_owned());
            Ok(self.consume_databases)
        }
    }

    fn home() -> tempfile::TempDir {
        let home = tempfile::tempdir().unwrap();
        fs::create_dir(home.path().join(".anthias")).unwrap();
        fs::create_dir(home.path().join("anthias_assets")).unwrap();
        home
    }

    fn run(home: &Path, archive: &Archive) -> Recorder {
        let mut hooks = Recorder::default();
        extract(&archive.bytes()[..], home, &Options::default(), &mut hooks).unwrap();
        hooks
    }

    fn entries(dir: &Path) -> Vec<String> {
        let mut names: Vec<String> = fs::read_dir(dir)
            .unwrap()
            .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
            .collect();
        names.sort();
        names
    }

    #[test]
    fn writes_runtime_files() {
        let home = home();
        let mut archive = Archive::default();
        archive
            .dir(".anthias")
            .file(".anthias/anthias.conf", b"[main]\n")
            .file(".anthias/backups/dump", b"DUMP")
            .file("anthias_assets/pic.jpg", b"JPEG");
        let hooks = run(home.path(), &archive);
        assert!(hooks.skipped.is_empty(), "{:?}", hooks.skipped);
        let h = home.path();
        assert_eq!(
            fs::read(h.join(".anthias/anthias.conf")).unwrap(),
            b"[main]\n"
        );
        assert_eq!(fs::read(h.join(".anthias/backups/dump")).unwrap(), b"DUMP");
        assert_eq!(fs::read(h.join("anthias_assets/pic.jpg")).unwrap(), b"JPEG");
        assert_eq!(entries(&h.join("anthias_assets")), ["pic.jpg"]);
        let meta = fs::metadata(h.join("anthias_assets/pic.jpg")).unwrap();
        assert_eq!(meta.permissions().mode() & 0o777, 0o644);
        assert_eq!(meta.mtime(), 0o14_000_000_000);
    }

    #[test]
    fn replaces_files_with_a_new_inode() {
        let home = home();
        let target = home.path().join("anthias_assets/pic.jpg");
        fs::write(&target, b"OLD").unwrap();
        let before = fs::metadata(&target).unwrap().ino();
        let mut archive = Archive::default();
        archive.file("anthias_assets/pic.jpg", b"NEW");
        run(home.path(), &archive);
        assert_eq!(fs::read(&target).unwrap(), b"NEW");
        assert_ne!(fs::metadata(&target).unwrap().ino(), before);
    }

    #[test]
    fn skips_unsafe_members() {
        let home = home();
        let outside = tempfile::tempdir().unwrap();
        symlink(outside.path(), home.path().join("anthias_assets/out")).unwrap();
        let mut archive = Archive::default();
        archive
            .file("../escape", b"X")
            .file("/abs", b"X")
            .file(".ssh/authorized_keys", b"X")
            .file(".anthias/ssl/key.pem", b"X")
            .file(".anthias/anthias.db-wal", b"X")
            .file("anthias_assets\\x.png", b"X")
            .file("anthias_assets/out/planted", b"X")
            .add("anthias_assets/link", b'2', b"")
            .add("anthias_assets/hard", b'1', b"")
            .add("anthias_assets/dev", b'3', b"")
            .add("anthias_assets/fifo", b'6', b"");
        let hooks = run(home.path(), &archive);
        assert_eq!(hooks.skipped.len(), 11, "{:?}", hooks.skipped);
        assert_eq!(hooks.skipped[4].1, Skip::Sidecar);
        assert_eq!(entries(&home.path().join("anthias_assets")), ["out"]);
        assert_eq!(entries(outside.path()), NONE);
        assert_eq!(entries(home.path()), [".anthias", "anthias_assets"]);
    }

    #[test]
    fn follows_links_that_stay_inside() {
        let home = home();
        let h = home.path();
        symlink(".anthias", h.join(".screenly")).unwrap();
        fs::write(h.join(".anthias/anthias.conf"), b"old").unwrap();
        symlink("anthias.conf", h.join(".anthias/screenly.conf")).unwrap();
        let mut archive = Archive::default();
        archive
            .dir(".screenly")
            .file(".screenly/screenly.conf", b"legacy");
        let hooks = run(h, &archive);
        assert!(hooks.skipped.is_empty(), "{:?}", hooks.skipped);
        assert_eq!(
            fs::read(h.join(".anthias/anthias.conf")).unwrap(),
            b"legacy"
        );
        assert!(
            fs::symlink_metadata(h.join(".anthias/screenly.conf"))
                .unwrap()
                .file_type()
                .is_symlink()
        );
    }

    #[test]
    fn type_conflicts_on_disk_are_skipped() {
        let home = home();
        let h = home.path();
        fs::create_dir(h.join("anthias_assets/adir")).unwrap();
        fs::write(h.join("anthias_assets/afile"), b"keep").unwrap();
        let mut archive = Archive::default();
        archive
            .file("anthias_assets/adir", b"X")
            .dir("anthias_assets/afile")
            .file("anthias_assets/afile/nested", b"X")
            .file("anthias_assets/ok", b"OK");
        let hooks = run(h, &archive);
        assert_eq!(hooks.skipped.len(), 3, "{:?}", hooks.skipped);
        assert_eq!(fs::read(h.join("anthias_assets/afile")).unwrap(), b"keep");
        assert_eq!(fs::read(h.join("anthias_assets/ok")).unwrap(), b"OK");
    }

    #[test]
    fn duplicates_keep_the_last_copy() {
        let home = home();
        let mut archive = Archive::default();
        archive
            .file("anthias_assets/pic.jpg", b"first")
            .file("anthias_assets/pic.jpg", b"second");
        run(home.path(), &archive);
        let h = home.path();
        assert_eq!(
            fs::read(h.join("anthias_assets/pic.jpg")).unwrap(),
            b"second"
        );
        assert_eq!(entries(&h.join("anthias_assets")), ["pic.jpg"]);
    }

    #[test]
    fn databases_go_through_the_hook() {
        let home = home();
        let h = home.path();
        let mut archive = Archive::default();
        archive.file(".anthias/anthias.db", b"DB");
        let hooks = run(h, &archive);
        assert_eq!(hooks.databases, [".anthias/anthias.db"]);
        assert_eq!(fs::read(h.join(".anthias/anthias.db")).unwrap(), b"DB");

        fs::write(h.join(".anthias/anthias.db"), b"LIVE").unwrap();
        let mut hooks = Recorder {
            consume_databases: true,
            ..Recorder::default()
        };
        extract(&archive.bytes()[..], h, &Options::default(), &mut hooks).unwrap();
        assert_eq!(fs::read(h.join(".anthias/anthias.db")).unwrap(), b"LIVE");
        assert_eq!(entries(&h.join(".anthias")), ["anthias.db"]);
    }

    #[test]
    fn a_failing_hook_leaves_no_staged_file() {
        struct Failing;
        impl Hooks for Failing {
            type Error = &'static str;
            fn skipped(&mut self, _: &[u8], _: &Skip) -> Result<(), Self::Error> {
                Ok(())
            }
            fn database(&mut self, _: &[u8], _: &Path, _: &Path) -> Result<bool, Self::Error> {
                Err("locked")
            }
        }
        let home = home();
        let mut archive = Archive::default();
        archive.file(".anthias/anthias.db", b"DB");
        let result = extract(
            &archive.bytes()[..],
            home.path(),
            &Options::default(),
            &mut Failing,
        );
        assert!(matches!(result, Err(super::Error::Hook("locked"))));
        assert_eq!(entries(&home.path().join(".anthias")), NONE);
    }

    #[test]
    fn media_too_large_for_the_disk_is_skipped() {
        let home = home();
        let mut archive = Archive::default();
        archive
            .file("anthias_assets/big", b"0123456789")
            .file(".anthias/anthias.conf", b"[main]");
        let options = Options {
            disk_reserve: u64::MAX / 2,
            ..Options::default()
        };
        let mut hooks = Recorder::default();
        extract(&archive.bytes()[..], home.path(), &options, &mut hooks).unwrap();
        assert_eq!(hooks.skipped.len(), 1);
        assert!(matches!(
            hooks.skipped[0].1,
            Skip::TooLarge { size: 10, .. }
        ));
        assert_eq!(entries(&home.path().join("anthias_assets")), NONE);
        // The reserve is for the media library; the settings only have
        // to fit.
        assert!(home.path().join(".anthias/anthias.conf").exists());
    }

    #[test]
    fn a_truncated_member_leaves_no_staged_file() {
        let home = home();
        let mut archive = Archive::default();
        archive.file("anthias_assets/big", &[1u8; 4000]);
        let bytes = archive.bytes();
        let mut hooks = Recorder::default();
        let result = extract(&bytes[..2000], home.path(), &Options::default(), &mut hooks);
        assert!(matches!(result, Err(super::Error::Archive(_))));
        assert_eq!(entries(&home.path().join("anthias_assets")), NONE);
    }

    #[test]
    fn named_members_are_passed_over() {
        let home = home();
        let mut archive = Archive::default();
        archive.file("anthias-backup.json", b"{}");
        let options = Options {
            skip: vec![b"anthias-backup.json".to_vec()],
            ..Options::default()
        };
        let mut hooks = Recorder::default();
        extract(&archive.bytes()[..], home.path(), &options, &mut hooks).unwrap();
        assert_eq!(hooks.skipped, []);
    }

    #[test]
    fn scan_reads_wanted_members() {
        let mut archive = Archive::default();
        archive
            .file("anthias-backup.json", b"{\"format\": 1}")
            .file("keys", &[0u8; 100])
            .dir(".anthias");
        let found = scan(
            &archive.bytes()[..],
            &[
                (b"anthias-backup.json".to_vec(), 1000),
                (b"keys".to_vec(), 10),
            ],
            &[b".anthias".to_vec(), b"anthias_assets".to_vec()],
        )
        .unwrap();
        assert_eq!(found.present, [b".anthias".to_vec()]);
        assert_eq!(
            found.wanted[&b"anthias-backup.json".to_vec()].as_deref(),
            Some(&b"{\"format\": 1}"[..])
        );
        assert_eq!(found.wanted[&b"keys".to_vec()], None);
    }

    #[test]
    fn a_parent_swapped_for_a_link_is_not_opened() {
        let home = home();
        let outside = tempfile::tempdir().unwrap();
        let root = fs::canonicalize(home.path()).unwrap();
        fs::create_dir_all(root.join("a/b")).unwrap();
        fs::create_dir_all(outside.path().join("b")).unwrap();
        assert!(open_verified(&root, &root.join("a/b")).unwrap().is_some());

        // The intermediate component, not the last, becomes a link out.
        fs::remove_dir_all(root.join("a")).unwrap();
        std::os::unix::fs::symlink(outside.path(), root.join("a")).unwrap();
        assert!(open_verified(&root, &root.join("a/b")).unwrap().is_none());
        assert!(open_verified(&root, &root.join("a")).unwrap().is_none());
        assert!(open_verified(&root, outside.path()).unwrap().is_none());
        assert!(open_verified(&root, &root).unwrap().is_some());
    }

    #[test]
    fn missing_parents_are_created_inside_the_root() {
        let home = home();
        let root = fs::canonicalize(home.path()).unwrap();
        let components = [OsStr::new("x"), OsStr::new("y"), OsStr::new("file")];
        match resolve(&root, &components).unwrap() {
            Resolved::Target { parent, leaf } => {
                assert_eq!(parent, root.join("x/y"));
                assert_eq!(leaf, "file");
            }
            _ => panic!("expected a target"),
        }
        assert!(root.join("x/y").is_dir());
    }

    #[test]
    fn plans() {
        assert_eq!(
            plan(".anthias/anthias.db", b".anthias/anthias.db", Kind::File),
            Ok(Plan::File { database: true })
        );
        assert_eq!(
            plan("anthias_assets/a", b"anthias_assets/a", Kind::Directory),
            Ok(Plan::Directory)
        );
        assert!(plan("anthias_assets/a", b"anthias_assets/a", Kind::Other).is_err());
    }
}
