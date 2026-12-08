//! The upload decode entry point: header probe and the full
//! normalisation, for both targets, on arbitrary bytes.
//!
//! The limits are small so a header declaring a big image is rejected
//! instead of spending the run on allocation; the low-RAM fit is on so
//! the resize paths (DCT-scaled JPEG, streamed PNG reduce, NEAREST
//! palette) run too. libfuzzer-sys aborts on a panic, so a decoder
//! panic counts as a crash here even though production turns it into
//! a decode error.
#![no_main]

use std::io::Cursor;

use anthias_native::imaging::{Limits, Target, normalise_bytes, probe};
use libfuzzer_sys::fuzz_target;

const LIMITS: Limits = Limits {
    max_pixels: 4_000_000,
    fit_pixels: Some(250_000),
};

fuzz_target!(|data: &[u8]| {
    // TGA has no magic bytes, so the extension decides it; let the
    // input pick.
    let tga_hint = data.last().is_some_and(|b| b & 1 == 1);
    let _ = probe(Cursor::new(data), tga_hint);
    for target in [Target::Webp, Target::Source] {
        let _ = normalise_bytes(data, tga_hint, target, LIMITS);
    }
});
