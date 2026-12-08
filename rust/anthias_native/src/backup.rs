//! Which members of a backup archive belong to the Anthias runtime.
//!
//! This mirrors `anthias_server.lib.backup_paths`, the pure-Python
//! implementation it replaces. Both implementations run against the same
//! test suite, so behaviour has to stay identical, including the quirks.
//!
//! Only the checks that need nothing but the member name live here. The
//! member type and the confinement to the destination are checked when a
//! member is written (`crate::restore`).

/// The config directory, current and legacy name.
pub const CONFIG_DIRS: [&str; 2] = [".anthias", ".screenly"];

/// The media store, current and legacy name.
pub const ASSET_DIRS: [&str; 2] = ["anthias_assets", "screenly_assets"];

/// The files the runtime keeps directly under the config directory.
pub const CONFIG_FILES: [&str; 5] = [
    "anthias.conf",
    "anthias.db",
    "default_assets.yml",
    "screenly.conf",
    "screenly.db",
];

/// The database files under the config directory, current and legacy.
pub const DB_FILES: [&str; 2] = ["anthias.db", "screenly.db"];

/// SQLite's per-database sidecars, never shipped and never restored.
pub const DB_SIDECAR_SUFFIXES: [&str; 3] = ["-wal", "-shm", "-journal"];

/// Sub-directories of the config directory that are runtime state.
pub const CONFIG_SUBTREES: [&str; 1] = ["backups"];

/// Archives written on Windows can use `\` as the separator. Normalise it
/// the way the Python implementation does, before any splitting.
fn normalise(name: &str) -> String {
    name.replace('\\', "/")
}

/// True if a member name is part of the Anthias runtime: the config
/// directory, its known files and sub-trees, or anything in the media
/// store. Everything else (keys, logs, invented paths) is not ours.
///
/// This is a whitelist only. Confinement to the extraction root is
/// enforced separately by [`is_safe_member_name`] and the caller.
#[must_use]
pub fn is_runtime_member(name: &str) -> bool {
    let normalised = normalise(name);
    let trimmed = normalised.trim_matches('/');
    if trimmed.is_empty() {
        return false;
    }
    let mut parts = trimmed.split('/');
    let Some(top) = parts.next() else {
        return false;
    };
    let rest: Vec<&str> = parts.collect();

    if ASSET_DIRS.contains(&top) {
        return true;
    }
    if !CONFIG_DIRS.contains(&top) {
        return false;
    }
    match rest.as_slice() {
        [] => true,
        [file] if CONFIG_FILES.contains(file) => true,
        [first, ..] => CONFIG_SUBTREES.contains(first),
    }
}

/// The name-only half of the restore-time safety check.
///
/// Rejects empty and absolute names, names with a NUL byte, any empty or
/// `..` path component (which also rejects a leading `\` and doubled
/// separators), and anything [`is_runtime_member`] does not recognise.
#[must_use]
pub fn is_safe_member_name(name: &str) -> bool {
    if name.is_empty() || name.starts_with('/') || name.contains('\0') {
        return false;
    }
    if normalise(name)
        .split('/')
        .any(|part| part.is_empty() || part == "..")
    {
        return false;
    }
    is_runtime_member(name)
}

/// The path components of a name, separators normalised and the
/// leading and trailing ones dropped, as the Python version splits them.
fn parts(name: &str) -> Vec<String> {
    normalise(name)
        .trim_matches('/')
        .split('/')
        .map(str::to_owned)
        .collect()
}

/// True for a member that is a database directly under a config directory.
#[must_use]
pub fn is_db_file(name: &str) -> bool {
    match parts(name).as_slice() {
        [dir, file] => CONFIG_DIRS.contains(&dir.as_str()) && DB_FILES.contains(&file.as_str()),
        _ => false,
    }
}

/// True for a `-wal` / `-shm` / `-journal` member directly under a config
/// directory. A media-store file that merely shares the name is user
/// content and is restored like any other.
#[must_use]
pub fn is_db_sidecar(name: &str) -> bool {
    match parts(name).as_slice() {
        [dir, file] => {
            CONFIG_DIRS.contains(&dir.as_str())
                && DB_FILES.iter().any(|db| {
                    DB_SIDECAR_SUFFIXES
                        .iter()
                        .any(|suffix| file.strip_prefix(db) == Some(suffix))
                })
        }
        _ => false,
    }
}

/// True for a member inside the media store.
#[must_use]
pub fn is_asset_member(name: &str) -> bool {
    let parts = parts(name);
    parts.len() > 1 && ASSET_DIRS.contains(&parts[0].as_str())
}

#[cfg(test)]
mod tests {
    use super::{
        is_asset_member, is_db_file, is_db_sidecar, is_runtime_member, is_safe_member_name,
    };

    #[test]
    fn runtime_members() {
        for name in [
            ".anthias",
            ".anthias/",
            ".anthias/anthias.db",
            ".anthias/anthias.conf",
            ".screenly/screenly.conf",
            ".anthias/backups",
            ".anthias/backups/2026-01-01.dump",
            "anthias_assets",
            "anthias_assets/a/b/c.mp4",
            "screenly_assets/x.png",
            "/anthias_assets/x.png",
            "\\anthias_assets\\x.png",
        ] {
            assert!(is_runtime_member(name), "{name}");
        }
    }

    #[test]
    fn not_runtime_members() {
        for name in [
            "",
            "/",
            "//",
            "anthias-backup.json",
            ".anthias/ssl",
            ".anthias/ssl/node/key.pem",
            ".anthias/anthias.db-wal",
            ".anthias/x/anthias.db",
            ".anthias/./anthias.db",
            ".ssh/authorized_keys",
            "etc/passwd",
            "anthias_assetsx/a",
        ] {
            assert!(!is_runtime_member(name), "{name}");
        }
    }

    #[test]
    fn safe_names() {
        assert!(is_safe_member_name(".anthias/anthias.db"));
        assert!(is_safe_member_name("anthias_assets/clip.mp4"));
        assert!(is_safe_member_name(".screenly/backups/db.dump"));
    }

    #[test]
    fn unsafe_names() {
        for name in [
            "",
            "/anthias_assets/x.png",
            "\\anthias_assets\\x.png",
            "anthias_assets//x.png",
            "anthias_assets/",
            "anthias_assets/../../etc/passwd",
            "anthias_assets\\..\\..\\etc\\passwd",
            "../anthias_assets/x",
            ".ssh/authorized_keys",
        ] {
            assert!(!is_safe_member_name(name), "{name}");
        }
    }

    #[test]
    fn nul_bytes_are_unsafe() {
        assert!(!is_safe_member_name("anthias_assets/a\0b"));
    }

    #[test]
    fn databases_and_sidecars() {
        assert!(is_db_file(".anthias/anthias.db"));
        assert!(is_db_file(".screenly/screenly.db"));
        assert!(is_db_file("/.anthias/anthias.db/"));
        assert!(!is_db_file("anthias_assets/anthias.db"));
        assert!(!is_db_file(".anthias/backups/anthias.db"));
        assert!(is_db_sidecar(".anthias/anthias.db-wal"));
        assert!(is_db_sidecar(".screenly/screenly.db-shm"));
        assert!(is_db_sidecar(".anthias/anthias.db-journal"));
        assert!(!is_db_sidecar(".anthias/anthias.db"));
        assert!(!is_db_sidecar("anthias_assets/anthias.db-wal"));
        assert!(!is_db_sidecar(".anthias/backups/anthias.db-journal"));
    }

    #[test]
    fn asset_members() {
        assert!(is_asset_member("anthias_assets/x.png"));
        assert!(is_asset_member("screenly_assets\\a\\b"));
        assert!(!is_asset_member("anthias_assets"));
        assert!(!is_asset_member("anthias_assets/"));
        assert!(!is_asset_member(".anthias/anthias.db"));
    }

    #[test]
    fn non_ascii_names() {
        assert!(is_safe_member_name("anthias_assets/fête.png"));
        assert!(is_safe_member_name("anthias_assets/\u{fffd}.png"));
        assert!(!is_safe_member_name(".anthias/ключ.pem"));
    }
}
