//! Which members of a backup archive belong to the Anthias runtime.
//!
//! This mirrors `anthias_server.lib.backup_paths`, the pure-Python
//! implementation it replaces. Both implementations run against the same
//! test suite, so behaviour has to stay identical, including the quirks.
//!
//! Only the checks that need nothing but the member name live here. The
//! member type and the `realpath` confinement check stay in Python because
//! they need the `TarInfo` and the filesystem.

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
/// Rejects empty and absolute names, any empty or `..` path component
/// (which also rejects a leading `\` and doubled separators), and anything
/// [`is_runtime_member`] does not recognise.
#[must_use]
pub fn is_safe_member_name(name: &str) -> bool {
    if name.is_empty() || name.starts_with('/') {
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

#[cfg(test)]
mod tests {
    use super::{is_runtime_member, is_safe_member_name};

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
    fn non_ascii_names() {
        assert!(is_safe_member_name("anthias_assets/fête.png"));
        assert!(is_safe_member_name("anthias_assets/\u{fffd}.png"));
        assert!(!is_safe_member_name(".anthias/ключ.pem"));
    }
}
