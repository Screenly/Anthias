//! The member validator: `restore::plan` decides from a member's name and
//! type whether a restore may write it. Whatever the input, a member it
//! lets through must land inside one of the runtime directories.

#![no_main]

use anthias_native::archive::Kind;
use anthias_native::backup::{ASSET_DIRS, CONFIG_DIRS};
use anthias_native::restore::{Plan, plan};
use libfuzzer_sys::fuzz_target;

fuzz_target!(|data: &[u8]| {
    let Some((&kind, raw)) = data.split_first() else {
        return;
    };
    let kind = match kind % 3 {
        0 => Kind::File,
        1 => Kind::Directory,
        _ => Kind::Other,
    };
    let name = String::from_utf8_lossy(raw);
    let Ok(decision) = plan(&name, raw, kind) else {
        return;
    };

    // Never anything but a file or a directory.
    assert_ne!(kind, Kind::Other);
    assert_eq!(decision == Plan::Directory, kind == Kind::Directory);

    // Relative, with no way up and nothing a path can't hold.
    assert!(!raw.is_empty());
    assert!(!raw.starts_with(b"/"));
    assert!(!raw.contains(&0));
    assert!(!raw.contains(&b'\\'));
    let parts: Vec<&[u8]> = raw.split(|&b| b == b'/').collect();
    assert!(parts.iter().all(|part| !part.is_empty() && *part != b".."));

    // Inside a runtime directory, as the bytes on disk read.
    let top = parts[0];
    assert!(
        ASSET_DIRS
            .iter()
            .chain(CONFIG_DIRS.iter())
            .any(|dir| dir.as_bytes() == top),
        "{name:?} escapes the runtime directories"
    );
});
