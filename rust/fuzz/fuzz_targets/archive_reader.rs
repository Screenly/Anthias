//! The tar reader against arbitrary bytes: it must never panic, never
//! hand out more data than a member declares, and never buffer an
//! extension header past its cap (libFuzzer's RSS limit catches that).

#![no_main]

use anthias_native::archive::Reader;
use anthias_native::restore::plan;
use libfuzzer_sys::fuzz_target;

fuzz_target!(|data: &[u8]| {
    let mut reader = Reader::new(data);
    let mut buf = [0u8; 4096];
    while let Ok(Some(member)) = reader.next_member() {
        let name = String::from_utf8_lossy(&member.name);
        let _ = plan(&name, &member.name, member.kind);
        let mut read = 0u64;
        loop {
            match reader.read_data(&mut buf) {
                Ok(0) | Err(_) => break,
                Ok(n) => read += n as u64,
            }
        }
        assert!(read <= member.size);
    }
});
