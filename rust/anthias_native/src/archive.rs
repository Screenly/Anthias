//! A streaming reader for the tar archives a backup restore is handed.
//!
//! The archive is untrusted input, so this reads it one 512-byte block at
//! a time and never buffers more than a small, fixed amount of it: member
//! data is handed out as a stream, and the extension headers that carry
//! long names and PAX records are capped (`MAX_EXTENSION_BYTES`). An
//! extension header claiming gigabytes is refused before a byte of it is
//! read. Python's `tarfile` reads those headers whole, so a gzip bomb
//! dressed as a long name runs a small board out of memory.
//!
//! Member names and types follow `tarfile`'s rules (ustar prefixes, GNU
//! long names, PAX `path` and `size`, V7 directories, which types carry
//! data), so both implementations see the same members. Where `tarfile`
//! quietly treats a damaged header as the end of the archive, this reader
//! reports it instead: a restore should not succeed half way on an
//! archive that is cut short.

use std::io::{self, Read};

/// Size of a tar block. Headers are one block; data is padded to blocks.
pub const BLOCK: usize = 512;

/// Most bytes one extension header (GNU long name or link, PAX record
/// set) may hold. Real ones are a path or two long; 1 MiB leaves room for
/// any extended attributes another tar implementation may have recorded.
pub const MAX_EXTENSION_BYTES: u64 = 1024 * 1024;

/// What a member is, as far as a restore cares.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Kind {
    /// A regular file (`0`, NUL, or contiguous `7`).
    File,
    /// A directory (`5`, or a V7 regular file whose name ends in `/`).
    Directory,
    /// Anything else: hard and symbolic links, devices, FIFOs, sparse
    /// files, and types this reader does not know. A restore never
    /// writes these.
    Other,
}

/// One archive member: its header, decoded. The data follows it in the
/// stream and is read with [`Reader::read_data`].
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Member {
    /// The name as stored, undecoded. A directory's trailing `/` is
    /// removed, as `tarfile` does.
    pub name: Vec<u8>,
    pub kind: Kind,
    /// Bytes of data that follow the header.
    pub size: u64,
    /// Permission bits from the header.
    pub mode: u32,
    /// Modification time in seconds since the epoch.
    pub mtime: i64,
}

/// Why an archive could not be read.
#[derive(Debug)]
pub enum Error {
    /// The stream ended inside a header or inside a member's data.
    Truncated,
    /// The archive is not a tar stream this reader accepts.
    Malformed(&'static str),
    /// Reading the underlying stream failed, which for a gzip archive
    /// also covers a corrupt or cut-off compressed stream.
    Io(io::Error),
}

impl std::fmt::Display for Error {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Truncated => f.write_str("the archive is truncated"),
            Self::Malformed(why) => write!(f, "the archive is malformed: {why}"),
            Self::Io(err) => write!(f, "the archive could not be read: {err}"),
        }
    }
}

impl std::error::Error for Error {}

/// Extension records that apply to the member that follows them.
#[derive(Default)]
struct Pending {
    long_name: Option<Vec<u8>>,
    pax: Pax,
    /// True once any extension header was seen for this member. `tarfile`
    /// does not apply the V7 directory rule to the header after one.
    extended: bool,
}

/// The PAX keys a restore uses.
#[derive(Clone, Default)]
struct Pax {
    path: Option<Vec<u8>>,
    size: Option<u64>,
    mtime: Option<i64>,
    sparse: bool,
}

impl Pax {
    fn merge(&mut self, other: &Self) {
        if other.path.is_some() {
            self.path.clone_from(&other.path);
        }
        if other.size.is_some() {
            self.size = other.size;
        }
        if other.mtime.is_some() {
            self.mtime = other.mtime;
        }
        self.sparse |= other.sparse;
    }
}

/// Reads members from a tar stream, in order.
pub struct Reader<R> {
    inner: R,
    /// Data bytes of the current member not yet read.
    remaining: u64,
    /// Padding after the current member's data.
    padding: u64,
    /// PAX records from global (`g`) headers, applied to every member.
    global: Pax,
    done: bool,
}

impl<R: Read> Reader<R> {
    pub fn new(inner: R) -> Self {
        Self {
            inner,
            remaining: 0,
            padding: 0,
            global: Pax::default(),
            done: false,
        }
    }

    /// The next member, or `None` at the end of the archive. Whatever the
    /// caller did not read of the previous member's data is skipped.
    ///
    /// # Errors
    ///
    /// Any [`Error`]: the stream ends early, a header is damaged, or an
    /// extension header is over [`MAX_EXTENSION_BYTES`].
    pub fn next_member(&mut self) -> Result<Option<Member>, Error> {
        if self.done {
            return Ok(None);
        }
        self.skip_rest()?;
        let mut pending = Pending::default();
        loop {
            let mut header = [0u8; BLOCK];
            if !self.read_header(&mut header)? {
                if pending.extended {
                    return Err(Error::Malformed("an extension header has no member"));
                }
                self.done = true;
                return Ok(None);
            }
            let type_flag = header[156];
            match type_flag {
                b'L' | b'K' => {
                    let data = self.read_extension(&header)?;
                    if type_flag == b'L' {
                        if pending.long_name.is_some() {
                            return Err(Error::Malformed("two long names for one member"));
                        }
                        pending.long_name = Some(nts(&data).to_vec());
                    }
                    pending.extended = true;
                }
                b'x' | b'X' => {
                    let data = self.read_extension(&header)?;
                    pending.pax.merge(&parse_pax(&data)?);
                    pending.extended = true;
                }
                b'g' => {
                    let data = self.read_extension(&header)?;
                    self.global.merge(&parse_pax(&data)?);
                }
                _ => return self.member(&header, pending).map(Some),
            }
        }
    }

    /// Read the current member's data into `buf`. Returns 0 once all of it
    /// has been read.
    ///
    /// # Errors
    ///
    /// `Error::Truncated` if the stream ends first, `Error::Io` if reading
    /// it fails.
    pub fn read_data(&mut self, buf: &mut [u8]) -> Result<usize, Error> {
        if self.remaining == 0 || buf.is_empty() {
            return Ok(0);
        }
        let want = usize::try_from(self.remaining).map_or(buf.len(), |r| r.min(buf.len()));
        let n = read_retrying(&mut self.inner, &mut buf[..want])?;
        if n == 0 {
            return Err(Error::Truncated);
        }
        self.remaining -= n as u64;
        Ok(n)
    }

    /// Read whatever is left of the stream after the end of the archive,
    /// so a compressed stream is checked to its end (gzip's length and CRC
    /// trailer). A stream that still has data after `limit` bytes is
    /// refused rather than accepted unchecked: its trailer was never read.
    ///
    /// # Errors
    ///
    /// `Error::Io` if the rest of the stream is corrupt, `Error::Malformed`
    /// if more than `limit` bytes follow the archive.
    pub fn drain(&mut self, limit: u64) -> Result<(), Error> {
        let copied = io::copy(
            &mut (&mut self.inner).take(limit.saturating_add(1)),
            &mut io::sink(),
        )
        .map_err(Error::Io)?;
        if copied > limit {
            return Err(Error::Malformed(
                "too much data after the end of the archive",
            ));
        }
        Ok(())
    }

    fn member(&mut self, header: &[u8; BLOCK], pending: Pending) -> Result<Member, Error> {
        let type_flag = header[156];
        let mut pax = self.global.clone();
        pax.merge(&pending.pax);

        let mut kind = match type_flag {
            b'0' | 0 | b'7' => Kind::File,
            b'5' => Kind::Directory,
            _ => Kind::Other,
        };
        let mut name = nts(&header[..100]).to_vec();
        if !pending.extended && type_flag == 0 && name.ends_with(b"/") {
            kind = Kind::Directory;
        }
        if kind == Kind::Directory {
            trim_trailing_slashes(&mut name);
        }
        let prefix = nts(&header[345..500]);
        if !prefix.is_empty() && type_flag != b'S' {
            let mut joined = prefix.to_vec();
            joined.push(b'/');
            joined.extend_from_slice(&name);
            name = joined;
        }
        if let Some(long_name) = pending.long_name {
            name = long_name;
        }
        if let Some(path) = pax.path {
            name = path;
        }
        if kind == Kind::Directory {
            trim_trailing_slashes(&mut name);
        }

        if type_flag == b'S' {
            // Old GNU sparse: the sparse map can continue into extra
            // header blocks, which are not counted in the size.
            let mut extended = header[482] != 0;
            while extended {
                let mut block = [0u8; BLOCK];
                if !self.read_block(&mut block)? {
                    return Err(Error::Truncated);
                }
                extended = block[504] != 0;
            }
        }
        if type_flag == b'S' || pax.sparse {
            kind = Kind::Other;
        }

        let size = match pax.size {
            Some(size) => size,
            None => non_negative(number(&header[124..136])?)?,
        };
        let mode = u32::try_from(number(&header[100..108])? & 0o7777).unwrap_or(0);
        let mtime = match pax.mtime {
            Some(mtime) => mtime,
            None => i64::try_from(number(&header[136..148])?).unwrap_or(0),
        };

        // Only regular files and unknown types carry data; `tarfile`
        // ignores the size field of directories, links, devices and FIFOs.
        let carries_data = matches!(type_flag, b'0' | 0 | b'7' | b'S') || !is_known_type(type_flag);
        let data = if carries_data { size } else { 0 };
        // A PAX size can be any u64; one whose padded length does not fit
        // would wrap when the rest of the member is skipped.
        if data.checked_add(padding(data)).is_none() {
            return Err(Error::Malformed("a member is too large"));
        }
        self.remaining = data;
        self.padding = padding(data);
        Ok(Member {
            name,
            kind,
            size: data,
            mode,
            mtime,
        })
    }

    /// Read an extension header's data, refusing one over the cap.
    fn read_extension(&mut self, header: &[u8; BLOCK]) -> Result<Vec<u8>, Error> {
        let size = non_negative(number(&header[124..136])?)?;
        if size > MAX_EXTENSION_BYTES {
            return Err(Error::Malformed("an extension header is too large"));
        }
        let len = usize::try_from(size).map_err(|_| Error::Malformed("bad size"))?;
        let mut data = vec![0u8; len];
        let mut filled = 0;
        while filled < len {
            let n = read_retrying(&mut self.inner, &mut data[filled..])?;
            if n == 0 {
                return Err(Error::Truncated);
            }
            filled += n;
        }
        self.skip(padding(size))?;
        Ok(data)
    }

    /// Read the next header block. `false` at the end of the archive: the
    /// stream ending exactly between members, or a zero block.
    fn read_header(&mut self, header: &mut [u8; BLOCK]) -> Result<bool, Error> {
        if !self.read_block(header)? {
            return Ok(false);
        }
        if header.iter().all(|&b| b == 0) {
            return Ok(false);
        }
        let stored = number(&header[148..156])?;
        let (unsigned, signed) = checksums(header);
        if stored != unsigned && stored != signed {
            return Err(Error::Malformed("bad header checksum"));
        }
        Ok(true)
    }

    /// Fill one block. `false` if the stream ends before its first byte,
    /// `Error::Truncated` if it ends part way through.
    fn read_block(&mut self, block: &mut [u8; BLOCK]) -> Result<bool, Error> {
        let mut filled = 0;
        while filled < BLOCK {
            let n = read_retrying(&mut self.inner, &mut block[filled..])?;
            if n == 0 {
                if filled == 0 {
                    return Ok(false);
                }
                return Err(Error::Truncated);
            }
            filled += n;
        }
        Ok(true)
    }

    fn skip_rest(&mut self) -> Result<(), Error> {
        let rest = self
            .remaining
            .checked_add(self.padding)
            .ok_or(Error::Malformed("a member is too large"))?;
        self.remaining = 0;
        self.padding = 0;
        self.skip(rest)
    }

    fn skip(&mut self, amount: u64) -> Result<(), Error> {
        let copied =
            io::copy(&mut (&mut self.inner).take(amount), &mut io::sink()).map_err(Error::Io)?;
        if copied < amount {
            return Err(Error::Truncated);
        }
        Ok(())
    }
}

fn read_retrying<R: Read>(reader: &mut R, buf: &mut [u8]) -> Result<usize, Error> {
    loop {
        match reader.read(buf) {
            Ok(n) => return Ok(n),
            Err(err) if err.kind() == io::ErrorKind::Interrupted => {}
            Err(err) if err.kind() == io::ErrorKind::UnexpectedEof => {
                return Err(Error::Truncated);
            }
            Err(err) => return Err(Error::Io(err)),
        }
    }
}

/// Header types `tarfile` knows; other types are read as regular files.
fn is_known_type(type_flag: u8) -> bool {
    matches!(
        type_flag,
        b'0' | 0 | b'1' | b'2' | b'3' | b'4' | b'5' | b'6' | b'7' | b'L' | b'K' | b'S'
    )
}

fn padding(size: u64) -> u64 {
    let block = BLOCK as u64;
    (block - size % block) % block
}

fn trim_trailing_slashes(name: &mut Vec<u8>) {
    while name.last() == Some(&b'/') {
        name.pop();
    }
}

/// A NUL-terminated header field.
fn nts(field: &[u8]) -> &[u8] {
    field
        .iter()
        .position(|&b| b == 0)
        .map_or(field, |end| &field[..end])
}

/// A numeric header field: octal digits, or GNU base-256 when the first
/// byte has its high bit set (`0x80` positive, `0xff` negative).
fn number(field: &[u8]) -> Result<i128, Error> {
    if let Some(&marker @ (0x80 | 0xff)) = field.first() {
        if field.len() > 16 {
            return Err(Error::Malformed("numeric field too large"));
        }
        let mut n: i128 = 0;
        for &b in &field[1..] {
            n = (n << 8) | i128::from(b);
        }
        if marker == 0xff {
            n -= 1i128 << (8 * (field.len() - 1));
        }
        return Ok(n);
    }
    let text = std::str::from_utf8(nts(field))
        .map_err(|_| Error::Malformed("bad numeric field"))?
        .trim_matches(|c: char| c.is_ascii_whitespace());
    if text.is_empty() {
        return Ok(0);
    }
    i128::from_str_radix(text, 8).map_err(|_| Error::Malformed("bad numeric field"))
}

fn non_negative(n: i128) -> Result<u64, Error> {
    u64::try_from(n).map_err(|_| Error::Malformed("negative size"))
}

/// The header checksum computed both ways `tarfile` accepts: over
/// unsigned and over signed bytes, with the checksum field as spaces.
fn checksums(header: &[u8; BLOCK]) -> (i128, i128) {
    let mut unsigned: i128 = 256;
    let mut signed: i128 = 256;
    for (i, &b) in header.iter().enumerate() {
        if (148..156).contains(&i) {
            continue;
        }
        unsigned += i128::from(b);
        signed += i128::from(i8::from_ne_bytes([b]));
    }
    (unsigned, signed)
}

/// Parse PAX records: `"<length> <key>=<value>\n"`, where the length
/// counts the whole record.
fn parse_pax(data: &[u8]) -> Result<Pax, Error> {
    let mut pax = Pax::default();
    let mut pos = 0;
    while pos < data.len() && data[pos] != 0 {
        let rest = &data[pos..];
        let space = rest
            .iter()
            .position(|&b| b == b' ')
            .ok_or(Error::Malformed("bad PAX record"))?;
        let length: usize = std::str::from_utf8(&rest[..space])
            .ok()
            .filter(|digits| !digits.is_empty() && digits.bytes().all(|b| b.is_ascii_digit()))
            .and_then(|digits| digits.parse().ok())
            .ok_or(Error::Malformed("bad PAX record"))?;
        if length < 5 || length > rest.len() || rest[length - 1] != b'\n' || space + 1 >= length {
            return Err(Error::Malformed("bad PAX record"));
        }
        let record = &rest[space + 1..length - 1];
        let equals = record
            .iter()
            .position(|&b| b == b'=')
            .filter(|&at| at > 0)
            .ok_or(Error::Malformed("bad PAX record"))?;
        let (key, value) = (&record[..equals], &record[equals + 1..]);
        match key {
            b"path" => pax.path = Some(value.to_vec()),
            b"size" => {
                pax.size = Some(
                    std::str::from_utf8(value)
                        .ok()
                        .and_then(|v| v.parse().ok())
                        .ok_or(Error::Malformed("bad PAX size"))?,
                );
            }
            b"mtime" => {
                // Seconds, possibly with a fraction; whole seconds are
                // all a restore keeps.
                let whole = value.split(|&b| b == b'.').next().unwrap_or_default();
                pax.mtime = std::str::from_utf8(whole).ok().and_then(|v| v.parse().ok());
            }
            _ if key.starts_with(b"GNU.sparse.") => pax.sparse = true,
            _ => {}
        }
        pos += length;
    }
    Ok(pax)
}

#[cfg(test)]
mod tests {
    use super::{BLOCK, Error, Kind, MAX_EXTENSION_BYTES, Member, Reader};

    /// A ustar header block with a valid checksum.
    fn header(name: &[u8], type_flag: u8, size: u64) -> [u8; BLOCK] {
        let mut h = [0u8; BLOCK];
        h[..name.len()].copy_from_slice(name);
        h[100..107].copy_from_slice(b"0000644");
        h[124..135].copy_from_slice(format!("{size:011o}").as_bytes());
        h[136..147].copy_from_slice(b"00000000001");
        h[156] = type_flag;
        h[257..263].copy_from_slice(b"ustar\0");
        h[263..265].copy_from_slice(b"00");
        h[148..156].copy_from_slice(b"        ");
        let sum: u32 = h.iter().map(|&b| u32::from(b)).sum();
        h[148..155].copy_from_slice(format!("{sum:06o}\0").as_bytes());
        h
    }

    fn entry(out: &mut Vec<u8>, name: &[u8], type_flag: u8, data: &[u8]) {
        out.extend_from_slice(&header(name, type_flag, data.len() as u64));
        out.extend_from_slice(data);
        out.resize(out.len().div_ceil(BLOCK) * BLOCK, 0);
    }

    fn finish(out: &mut Vec<u8>) {
        out.extend_from_slice(&[0u8; BLOCK * 2]);
    }

    fn members(archive: &[u8]) -> Result<Vec<(Member, Vec<u8>)>, Error> {
        let mut reader = Reader::new(archive);
        let mut out = Vec::new();
        while let Some(member) = reader.next_member()? {
            let mut data = Vec::new();
            let mut buf = [0u8; 7];
            loop {
                let n = reader.read_data(&mut buf)?;
                if n == 0 {
                    break;
                }
                data.extend_from_slice(&buf[..n]);
            }
            out.push((member, data));
        }
        Ok(out)
    }

    #[test]
    fn reads_files_and_directories() {
        let mut archive = Vec::new();
        entry(&mut archive, b".anthias/", b'5', b"");
        entry(&mut archive, b".anthias/anthias.conf", b'0', b"[main]\n");
        entry(&mut archive, b"anthias_assets/old/", 0, b"");
        finish(&mut archive);
        let got = members(&archive).unwrap();
        assert_eq!(got.len(), 3);
        assert_eq!(got[0].0.name, b".anthias");
        assert_eq!(got[0].0.kind, Kind::Directory);
        assert_eq!(got[1].0.kind, Kind::File);
        assert_eq!(got[1].1, b"[main]\n");
        assert_eq!(got[1].0.mode, 0o644);
        assert_eq!(got[2].0.name, b"anthias_assets/old");
        assert_eq!(got[2].0.kind, Kind::Directory);
    }

    #[test]
    fn links_devices_and_fifos_are_other_and_carry_no_data() {
        let mut archive = Vec::new();
        for flag in *b"12346" {
            // A size on a link is ignored, as tarfile does.
            archive.extend_from_slice(&header(b"anthias_assets/x", flag, 1024));
        }
        entry(&mut archive, b"anthias_assets/y", b'0', b"Y");
        finish(&mut archive);
        let got = members(&archive).unwrap();
        assert_eq!(got.len(), 6);
        assert!(
            got[..5]
                .iter()
                .all(|(m, _)| m.kind == Kind::Other && m.size == 0)
        );
        assert_eq!(got[5].1, b"Y");
    }

    #[test]
    fn unknown_types_carry_data() {
        let mut archive = Vec::new();
        entry(&mut archive, b"anthias_assets/v", b'V', b"vendor data");
        entry(&mut archive, b"anthias_assets/y", b'0', b"Y");
        finish(&mut archive);
        let got = members(&archive).unwrap();
        assert_eq!(got[0].0.kind, Kind::Other);
        assert_eq!(got[1].1, b"Y");
    }

    #[test]
    fn gnu_long_names_and_pax_paths() {
        let long = format!("anthias_assets/{}", "a".repeat(300));
        let mut archive = Vec::new();
        entry(
            &mut archive,
            b"././@LongLink",
            b'L',
            format!("{long}\0").as_bytes(),
        );
        entry(&mut archive, b"short", b'0', b"L");
        let record = format!("path={long}2\n");
        let pax = format!("{} {record}", record.len() + 4);
        entry(&mut archive, b"PaxHeader", b'x', pax.as_bytes());
        entry(&mut archive, b"short", b'0', b"P");
        finish(&mut archive);
        let got = members(&archive).unwrap();
        assert_eq!(got[0].0.name, long.as_bytes());
        assert_eq!(got[1].0.name, format!("{long}2").as_bytes());
    }

    #[test]
    fn pax_size_overrides_the_header() {
        let mut archive = Vec::new();
        entry(&mut archive, b"PaxHeader", b'x', b"10 size=3\n");
        archive.extend_from_slice(&header(b"anthias_assets/f", b'0', 0));
        archive.extend_from_slice(b"abc");
        archive.resize(archive.len().div_ceil(BLOCK) * BLOCK, 0);
        finish(&mut archive);
        let got = members(&archive).unwrap();
        assert_eq!(got[0].1, b"abc");
    }

    #[test]
    fn refuses_an_oversized_extension_header() {
        let mut archive = Vec::new();
        archive.extend_from_slice(&header(b"././@LongLink", b'L', MAX_EXTENSION_BYTES + 1));
        assert!(matches!(members(&archive), Err(Error::Malformed(_))));
    }

    #[test]
    fn truncation_is_an_error() {
        let mut archive = Vec::new();
        entry(&mut archive, b"anthias_assets/f", b'0', &[7u8; 2000]);
        finish(&mut archive);
        for cut in [100, BLOCK + 10, BLOCK + 1500] {
            assert!(
                matches!(members(&archive[..cut]), Err(Error::Truncated)),
                "cut at {cut}"
            );
        }
    }

    #[test]
    fn a_bad_checksum_is_an_error() {
        let mut archive = Vec::new();
        entry(&mut archive, b"anthias_assets/f", b'0', b"x");
        archive[0] = b'b';
        assert!(matches!(members(&archive), Err(Error::Malformed(_))));
    }

    #[test]
    fn an_archive_without_end_blocks_ends_cleanly() {
        let mut archive = Vec::new();
        entry(&mut archive, b"anthias_assets/f", b'0', b"x");
        assert_eq!(members(&archive).unwrap().len(), 1);
    }

    #[test]
    fn an_extension_with_no_member_is_an_error() {
        let mut archive = Vec::new();
        entry(&mut archive, b"././@LongLink", b'L', b"name\0");
        finish(&mut archive);
        assert!(matches!(members(&archive), Err(Error::Malformed(_))));
    }

    #[test]
    fn a_pax_size_near_u64_max_is_refused() {
        let mut archive = Vec::new();
        let record = format!("size={}\n", u64::MAX);
        let pax = format!("{} {record}", record.len() + 3);
        entry(&mut archive, b"PaxHeader", b'x', pax.as_bytes());
        archive.extend_from_slice(&header(b"anthias_assets/f", b'0', 0));
        finish(&mut archive);
        assert!(matches!(members(&archive), Err(Error::Malformed(_))));
    }

    #[test]
    fn drain_refuses_data_past_the_limit() {
        let mut archive = Vec::new();
        finish(&mut archive);
        archive.extend_from_slice(&[1u8; 100]);
        let mut reader = Reader::new(&archive[..]);
        assert!(reader.next_member().unwrap().is_none());
        assert!(matches!(reader.drain(99), Err(Error::Malformed(_))));
        let mut reader = Reader::new(&archive[..]);
        assert!(reader.next_member().unwrap().is_none());
        reader.drain(BLOCK as u64 + 100).unwrap();
    }

    #[test]
    fn base256_sizes() {
        let mut h = header(b"anthias_assets/big", b'0', 0);
        h[124..136].copy_from_slice(&[0x80, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0x10, 0]);
        h[148..156].copy_from_slice(b"        ");
        let sum: u32 = h.iter().map(|&b| u32::from(b)).sum();
        h[148..155].copy_from_slice(format!("{sum:06o}\0").as_bytes());
        let mut reader = Reader::new(&h[..]);
        assert_eq!(reader.next_member().unwrap().unwrap().size, 4096);
    }
}
