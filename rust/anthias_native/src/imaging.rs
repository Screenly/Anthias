//! Upload image normalisation (`anthias_server.processing`).
//!
//! Decodes an uploaded image with pure-Rust decoders, rejects it if it
//! declares more pixels than the decode cap, fits it to the board's
//! pixel budget, bakes the EXIF orientation into the pixels and writes
//! either lossless WebP or the source format (JPEG/PNG) again.
//!
//! It mirrors the Pillow implementation in `processing.py` step for
//! step, including the size `Image.thumbnail` picks, so both produce an
//! image of the same dimensions. Formats this module has no decoder for
//! (HEIC/HEIF, AVIF, JPEG 2000, GIF, WebP) come back as
//! [`Error::Unsupported`], and the caller uses Pillow for those.
//!
//! Memory: the caps are checked from the header, before any pixel
//! buffer exists. A JPEG that will be shrunk is decoded at 1/2, 1/4 or
//! 1/8 scale in the DCT domain (what Pillow's `draft` does), and a
//! non-interlaced PNG is box-reduced row by row as it streams in, so
//! the full-resolution image is never held in memory on that path.

use std::fs::File;
use std::io::{self, BufRead, BufReader, BufWriter, Read, Seek, SeekFrom, Write};
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::path::Path;

use fast_image_resize as fr;
use image::metadata::Orientation;
use image::{DynamicImage, ImageDecoder, ImageFormat, ImageReader};

/// The source formats this module decodes, named the way Pillow names
/// them in `Image.format`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Format {
    Jpeg,
    Png,
    Tiff,
    Bmp,
    Ico,
    Tga,
}

impl Format {
    #[must_use]
    pub fn name(self) -> &'static str {
        match self {
            Format::Jpeg => "JPEG",
            Format::Png => "PNG",
            Format::Tiff => "TIFF",
            Format::Bmp => "BMP",
            Format::Ico => "ICO",
            Format::Tga => "TGA",
        }
    }
}

/// What to write.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Target {
    /// Lossless WebP, RGBA (`_convert_image_to_webp`).
    Webp,
    /// The source format again: JPEG at quality 90 or PNG
    /// (`_downscale_image_in_place`). Only JPEG and PNG sources.
    Source,
}

/// The board's limits, decided in Python.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Limits {
    /// Reject anything that declares more pixels than this.
    pub max_pixels: u64,
    /// Shrink anything with more pixels than this to fit (low-RAM
    /// boards); `None` keeps the full resolution.
    pub fit_pixels: Option<u64>,
}

/// What the header says, before any pixel is decoded.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Probe {
    pub format: Format,
    /// Stored dimensions.
    pub width: u32,
    pub height: u32,
    /// EXIF orientation, 1 to 8 (1 when absent or invalid).
    pub orientation: u8,
}

impl Probe {
    /// The dimensions as displayed, after the orientation.
    #[must_use]
    pub fn display_size(&self) -> (u32, u32) {
        if self.orientation >= 5 {
            (self.height, self.width)
        } else {
            (self.width, self.height)
        }
    }

    fn pixels(&self) -> u64 {
        u64::from(self.width) * u64::from(self.height)
    }
}

/// The result of a normalisation.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Outcome {
    pub probe: Probe,
    /// Dimensions of the written image.
    pub width: u32,
    pub height: u32,
}

#[derive(Debug)]
pub enum Error {
    /// Not a format (or a variant of one) handled here: use Pillow.
    Unsupported(String),
    /// Declares more pixels than `Limits::max_pixels`.
    TooLarge {
        width: u32,
        height: u32,
    },
    /// Corrupt or truncated input.
    Decode(String),
    /// The encoder refused the image.
    Encode(String),
    Io(io::Error),
}

impl std::fmt::Display for Error {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Error::Unsupported(what) => write!(f, "unsupported image: {what}"),
            Error::TooLarge { width, height } => {
                write!(f, "image dimensions {width}x{height} exceed the cap")
            }
            Error::Decode(what) => write!(f, "cannot decode image: {what}"),
            Error::Encode(what) => write!(f, "cannot encode image: {what}"),
            Error::Io(err) => write!(f, "{err}"),
        }
    }
}

impl std::error::Error for Error {}

impl From<io::Error> for Error {
    fn from(err: io::Error) -> Self {
        Error::Io(err)
    }
}

/// An I/O error from inside a decoder: running out of data or reading
/// nonsense is a corrupt file, not a failing disk.
fn decoder_io(err: io::Error) -> Error {
    match err.kind() {
        io::ErrorKind::UnexpectedEof | io::ErrorKind::InvalidData => Error::Decode(err.to_string()),
        _ => Error::Io(err),
    }
}

impl From<image::ImageError> for Error {
    fn from(err: image::ImageError) -> Self {
        match err {
            image::ImageError::Unsupported(what) => Error::Unsupported(what.to_string()),
            image::ImageError::IoError(err) => decoder_io(err),
            image::ImageError::Limits(what) => Error::Decode(what.to_string()),
            other => Error::Decode(other.to_string()),
        }
    }
}

impl From<jpeg_decoder::Error> for Error {
    fn from(err: jpeg_decoder::Error) -> Self {
        match err {
            jpeg_decoder::Error::Unsupported(what) => Error::Unsupported(format!("{what:?}")),
            jpeg_decoder::Error::Io(err) => decoder_io(err),
            other => Error::Decode(other.to_string()),
        }
    }
}

impl From<png::DecodingError> for Error {
    fn from(err: png::DecodingError) -> Self {
        match err {
            png::DecodingError::IoError(err) => decoder_io(err),
            other => Error::Decode(other.to_string()),
        }
    }
}

pub type Result<T> = std::result::Result<T, Error>;

// ---------------------------------------------------------------------------
// Entry points
// ---------------------------------------------------------------------------

/// Read the header of the image at `path`.
///
/// # Errors
///
/// [`Error::Unsupported`] for a format not handled here, otherwise a
/// decode or I/O error.
pub fn probe_file(path: &Path) -> Result<Probe> {
    let reader = BufReader::new(File::open(path)?);
    guarded(|| probe(reader, has_tga_extension(path)))
}

/// Normalise the image at `input` into `output`.
///
/// `output` is only created once the image has decoded, so an
/// unsupported or corrupt input leaves nothing behind.
///
/// # Errors
///
/// See [`Error`].
pub fn normalise_file(
    input: &Path,
    output: &Path,
    target: Target,
    limits: Limits,
) -> Result<Outcome> {
    let reader = BufReader::new(File::open(input)?);
    guarded(|| {
        let (outcome, raster) = decode(reader, has_tga_extension(input), target, limits)?;
        let mut writer = BufWriter::new(File::create(output)?);
        encode(&raster, outcome.probe.format, target, &mut writer)?;
        writer.flush()?;
        Ok(outcome)
    })
}

/// Read the header of an image.
///
/// # Errors
///
/// See [`probe_file`].
pub fn probe<R: BufRead + Seek>(mut reader: R, tga_hint: bool) -> Result<Probe> {
    let format = sniff(&mut reader, tga_hint)?;
    match format {
        Format::Jpeg => {
            let mut decoder = jpeg_decoder::Decoder::new(reader);
            decoder.read_info()?;
            jpeg_probe(&decoder)
        }
        Format::Png => {
            let decoder = png_decoder(reader, u64::MAX);
            let png_reader = decoder.read_info()?;
            Ok(png_probe(png_reader.info()))
        }
        _ => {
            let mut decoder = generic_decoder(reader, format, None)?;
            Ok(generic_probe(&mut decoder, format))
        }
    }
}

/// Normalise an image held in memory and return the encoded bytes.
/// For tests and the fuzz target.
///
/// # Errors
///
/// See [`Error`].
pub fn normalise_bytes(
    data: &[u8],
    tga_hint: bool,
    target: Target,
    limits: Limits,
) -> Result<(Outcome, Vec<u8>)> {
    guarded(|| {
        let (outcome, raster) = decode(io::Cursor::new(data), tga_hint, target, limits)?;
        let mut out = Vec::new();
        encode(&raster, outcome.probe.format, target, &mut out)?;
        Ok((outcome, out))
    })
}

/// A decoder that panics on hostile input must not take the worker
/// down with it: report it as the corrupt input it is.
fn guarded<T>(work: impl FnOnce() -> Result<T>) -> Result<T> {
    catch_unwind(AssertUnwindSafe(work))
        .unwrap_or_else(|_| Err(Error::Decode("the decoder panicked".into())))
}

fn has_tga_extension(path: &Path) -> bool {
    path.extension()
        .and_then(std::ffi::OsStr::to_str)
        .is_some_and(|ext| ext.eq_ignore_ascii_case("tga"))
}

/// Identify the format from its magic bytes. TGA has none, so the
/// extension decides that one, as it does for Pillow.
fn sniff<R: Read + Seek>(reader: &mut R, tga_hint: bool) -> Result<Format> {
    let mut head = [0u8; 12];
    let mut len = 0;
    while len < head.len() {
        match reader.read(&mut head[len..])? {
            0 => break,
            n => len += n,
        }
    }
    reader.seek(SeekFrom::Start(0))?;
    let head = &head[..len];
    let format = if head.starts_with(&[0xFF, 0xD8, 0xFF]) {
        Format::Jpeg
    } else if head.starts_with(b"\x89PNG\r\n\x1a\n") {
        Format::Png
    } else if head.starts_with(b"II*\0")
        || head.starts_with(b"MM\0*")
        || head.starts_with(b"II+\0")
        || head.starts_with(b"MM\0+")
    {
        Format::Tiff
    } else if head.starts_with(b"BM") {
        Format::Bmp
    } else if head.starts_with(&[0, 0, 1, 0]) {
        Format::Ico
    } else if tga_hint {
        Format::Tga
    } else {
        return Err(Error::Unsupported("unrecognised format".into()));
    };
    Ok(format)
}

fn check_cap(probe: &Probe, limits: Limits) -> Result<()> {
    if probe.pixels() > limits.max_pixels {
        return Err(Error::TooLarge {
            width: probe.width,
            height: probe.height,
        });
    }
    Ok(())
}

fn decode<R: BufRead + Seek>(
    mut reader: R,
    tga_hint: bool,
    target: Target,
    limits: Limits,
) -> Result<(Outcome, Raster)> {
    let format = sniff(&mut reader, tga_hint)?;
    if target == Target::Source && !matches!(format, Format::Jpeg | Format::Png) {
        // Pillow would write such a file as JPEG; leave that to it.
        return Err(Error::Unsupported(format!(
            "{} cannot be resized in place",
            format.name()
        )));
    }
    let (probe, raster) = match format {
        Format::Jpeg => decode_jpeg(reader, limits)?,
        Format::Png => decode_png(reader, limits)?,
        _ => decode_generic(reader, format, limits)?,
    };
    // Pillow's TIFF reader applies the orientation while loading, so
    // `decode_generic` already did, before fitting (see there).
    let raster = if format == Format::Tiff {
        raster
    } else {
        raster.oriented(probe.orientation)
    };
    let outcome = Outcome {
        probe,
        width: raster.width,
        height: raster.height,
    };
    Ok((outcome, raster))
}

// ---------------------------------------------------------------------------
// Fitting to the board: the size `Image.thumbnail` picks
// ---------------------------------------------------------------------------

/// The box `_guard_and_fit_for_board` hands `thumbnail`, or `None` when
/// the image is within the budget.
fn fit_box(width: u32, height: u32, fit_pixels: Option<u64>) -> Option<(u32, u32)> {
    let fit = fit_pixels?;
    let pixels = u64::from(width) * u64::from(height);
    if pixels <= fit || width == 0 || height == 0 {
        return None;
    }
    #[allow(clippy::cast_precision_loss)]
    let scale = (fit as f64 / pixels as f64).sqrt();
    Some((
        floor_u32(f64::from(width) * scale).max(1),
        floor_u32(f64::from(height) * scale).max(1),
    ))
}

#[allow(clippy::cast_possible_truncation, clippy::cast_sign_loss)]
fn floor_u32(value: f64) -> u32 {
    value.floor().clamp(0.0, f64::from(u32::MAX)) as u32
}

/// `Image.thumbnail`'s `preserve_aspect_ratio`: the final size for a
/// `width`x`height` image fitted into `bx`, or `None` if it already fits.
fn thumbnail_size(width: u32, height: u32, bx: (u32, u32)) -> Option<(u32, u32)> {
    let (x, y) = bx;
    if x >= width && y >= height {
        return None;
    }
    let aspect = f64::from(width) / f64::from(height);
    let (x, y) = (f64::from(x), f64::from(y));
    // Of floor and ceil, the one whose key is smaller; floor on a tie.
    let round_aspect = |number: f64, key: &dyn Fn(f64) -> f64| -> u32 {
        let lo = number.floor();
        let hi = number.ceil();
        let pick = if key(hi) < key(lo) { hi } else { lo };
        floor_u32(pick).max(1)
    };
    let size = if x / y >= aspect {
        let nx = round_aspect(y * aspect, &|n| (aspect - n / y).abs());
        (nx, floor_u32(y))
    } else {
        let ny = round_aspect(x / aspect, &|n| {
            if n == 0.0 {
                0.0
            } else {
                (aspect - x / n).abs()
            }
        });
        (floor_u32(x), ny)
    };
    if size == (width, height) {
        None
    } else {
        Some(size)
    }
}

/// The final size for an image fitted to `limits`, with the box it was
/// fitted into (Pillow sizes the JPEG draft from the box).
fn plan_fit(width: u32, height: u32, limits: Limits) -> Option<((u32, u32), (u32, u32))> {
    let bx = fit_box(width, height, limits.fit_pixels)?;
    thumbnail_size(width, height, bx).map(|size| (size, bx))
}

// ---------------------------------------------------------------------------
// Rasters
// ---------------------------------------------------------------------------

#[derive(Clone, Debug, PartialEq, Eq)]
enum Layout {
    L8,
    La8,
    Rgb8,
    Rgba8,
    /// 16-bit grayscale, native-endian samples.
    L16,
    /// 1-bit black and white held as 0/255 bytes (Pillow mode "1").
    Bilevel,
    /// Palette indices (Pillow mode "P").
    Indexed {
        palette: Vec<u8>,
        trns: Option<Vec<u8>>,
    },
}

impl Layout {
    fn bytes_per_pixel(&self) -> usize {
        match self {
            Layout::L8 | Layout::Bilevel | Layout::Indexed { .. } => 1,
            Layout::La8 | Layout::L16 => 2,
            Layout::Rgb8 => 3,
            Layout::Rgba8 => 4,
        }
    }

    fn has_alpha(&self) -> bool {
        matches!(self, Layout::La8 | Layout::Rgba8)
    }

    /// Pillow resizes palette and bilevel images with NEAREST.
    fn nearest(&self) -> bool {
        matches!(self, Layout::Bilevel | Layout::Indexed { .. })
    }

    fn pixel_type(&self) -> fr::PixelType {
        match self {
            Layout::L8 | Layout::Bilevel | Layout::Indexed { .. } => fr::PixelType::U8,
            Layout::La8 => fr::PixelType::U8x2,
            Layout::Rgb8 => fr::PixelType::U8x3,
            Layout::Rgba8 => fr::PixelType::U8x4,
            Layout::L16 => fr::PixelType::U16,
        }
    }
}

#[derive(Clone, Debug)]
struct Raster {
    width: u32,
    height: u32,
    layout: Layout,
    data: Vec<u8>,
    /// PNG tRNS colour key for L/RGB images: one value per channel, at
    /// the raster's own depth (0-255, or 0-65535 for `L16`).
    trns_key: Option<Vec<u16>>,
}

impl Raster {
    /// Apply an EXIF orientation (1 to 8) to the pixels.
    fn oriented(self, orientation: u8) -> Raster {
        if orientation <= 1 || orientation > 8 {
            return self;
        }
        let (w, h) = (self.width as usize, self.height as usize);
        let bpp = self.layout.bytes_per_pixel();
        let (ow, oh) = if orientation >= 5 { (h, w) } else { (w, h) };
        let mut out = vec![0u8; self.data.len()];
        for oy in 0..oh {
            for ox in 0..ow {
                // Source pixel for each output pixel, per Pillow's
                // `exif_transpose` methods.
                let (sx, sy) = match orientation {
                    2 => (w - 1 - ox, oy),         // FLIP_LEFT_RIGHT
                    3 => (w - 1 - ox, h - 1 - oy), // ROTATE_180
                    4 => (ox, h - 1 - oy),         // FLIP_TOP_BOTTOM
                    5 => (oy, ox),                 // TRANSPOSE
                    6 => (oy, h - 1 - ox),         // ROTATE_270 (90° clockwise)
                    7 => (w - 1 - oy, h - 1 - ox), // TRANSVERSE
                    _ => (w - 1 - oy, ox),         // 8: ROTATE_90
                };
                let src = (sy * w + sx) * bpp;
                let dst = (oy * ow + ox) * bpp;
                out[dst..dst + bpp].copy_from_slice(&self.data[src..src + bpp]);
            }
        }
        #[allow(clippy::cast_possible_truncation)]
        Raster {
            width: ow as u32,
            height: oh as u32,
            data: out,
            ..self
        }
    }

    /// RGBA8, the way Pillow's `convert('RGBA')` does it.
    fn to_rgba8(&self) -> Vec<u8> {
        let pixels = self.width as usize * self.height as usize;
        let mut out = Vec::with_capacity(pixels * 4);
        match &self.layout {
            Layout::L8 | Layout::Bilevel => {
                let key = self.trns_key.as_deref().and_then(|k| k.first().copied());
                for &v in &self.data {
                    let a = if key == Some(u16::from(v)) { 0 } else { 255 };
                    out.extend_from_slice(&[v, v, v, a]);
                }
            }
            Layout::La8 => {
                for px in self.data.as_chunks::<2>().0 {
                    out.extend_from_slice(&[px[0], px[0], px[0], px[1]]);
                }
            }
            Layout::Rgb8 => {
                let key = self
                    .trns_key
                    .as_deref()
                    .and_then(|k| <[u16; 3]>::try_from(k).ok());
                for px in self.data.as_chunks::<3>().0 {
                    let transparent = key.is_some_and(|k| {
                        k == [u16::from(px[0]), u16::from(px[1]), u16::from(px[2])]
                    });
                    out.extend_from_slice(&[
                        px[0],
                        px[1],
                        px[2],
                        if transparent { 0 } else { 255 },
                    ]);
                }
            }
            Layout::Rgba8 => out.extend_from_slice(&self.data),
            Layout::L16 => {
                // The key is a 16-bit sample: compare before narrowing.
                let key = self.trns_key.as_deref().and_then(|k| k.first().copied());
                for px in self.data.as_chunks::<2>().0 {
                    let sample = u16::from_ne_bytes([px[0], px[1]]);
                    let a = if key == Some(sample) { 0 } else { 255 };
                    let v = high_byte(sample);
                    out.extend_from_slice(&[v, v, v, a]);
                }
            }
            Layout::Indexed { palette, trns } => {
                for &index in &self.data {
                    let i = usize::from(index);
                    let rgb = palette.get(i * 3..i * 3 + 3).unwrap_or(&[0, 0, 0]);
                    let a = trns.as_ref().and_then(|t| t.get(i).copied()).unwrap_or(255);
                    out.extend_from_slice(&[rgb[0], rgb[1], rgb[2], a]);
                }
            }
        }
        out
    }
}

fn high_byte(v: u16) -> u8 {
    v.to_be_bytes()[0]
}

/// The tRNS colour key in the raster's scale. The png crate keeps one
/// byte per channel below 16 bits and the raw big-endian pairs at 16.
fn png_trns_key(trns: &[u8], depth: png::BitDepth, strip: bool, unpack: Unpack) -> Vec<u16> {
    let samples: Vec<u16> = if depth == png::BitDepth::Sixteen {
        trns.as_chunks::<2>()
            .0
            .iter()
            .map(|pair| u16::from_be_bytes(*pair))
            .collect()
    } else {
        trns.iter().map(|&v| u16::from(v)).collect()
    };
    samples
        .into_iter()
        .map(|v| match unpack {
            // 16 bits narrowed to the high byte, like the samples.
            _ if strip => v >> 8,
            // 1/2/4-bit gray samples are scaled to 0-255; so is the key.
            Unpack::Bits { depth, scale: true } => {
                let mask = (1u16 << depth) - 1;
                (v & mask) * 255 / mask
            }
            _ => v,
        })
        .collect()
}

// ---------------------------------------------------------------------------
// Resampling: rows in, a fitted raster out
// ---------------------------------------------------------------------------

/// Takes rows one at a time and builds the output raster, shrinking on
/// the way when a fit is planned. Only the shrunk image is ever held.
struct RowSink {
    width: u32,
    height: u32,
    layout: Layout,
    trns_key: Option<Vec<u16>>,
    mode: SinkMode,
    row: u32,
}

enum SinkMode {
    /// No resize: keep every row.
    Keep(Vec<u8>),
    /// NEAREST: keep only the rows the output samples.
    Nearest {
        size: (u32, u32),
        xs: Vec<usize>,
        next_out_row: u32,
        out: Vec<u8>,
    },
    /// Box-reduce by an integer factor while streaming (Pillow's
    /// `reducing_gap` step), then Lanczos to the final size.
    Reduce {
        size: (u32, u32),
        /// The source region, in source pixels.
        region: (f64, f64),
        factor: (u32, u32),
        reduced: (u32, u32),
        sums: Vec<u64>,
        counts_y: u32,
        out: Vec<u8>,
    },
}

impl RowSink {
    /// `region` is the part of the incoming image the output covers,
    /// in incoming pixels (smaller than the image only after a JPEG
    /// DCT-scaled decode, whose last block can be partial).
    fn new(
        width: u32,
        height: u32,
        layout: Layout,
        trns_key: Option<Vec<u16>>,
        target: Option<((u32, u32), (f64, f64))>,
    ) -> RowSink {
        let bpp = layout.bytes_per_pixel();
        let mode = match target {
            None => SinkMode::Keep(Vec::with_capacity(width as usize * height as usize * bpp)),
            Some((size, _)) if layout.nearest() => {
                let xs = (0..size.0)
                    .map(|x| nearest_index(x, width, size.0) * bpp)
                    .collect();
                SinkMode::Nearest {
                    size,
                    xs,
                    next_out_row: 0,
                    out: Vec::with_capacity(size.0 as usize * size.1 as usize * bpp),
                }
            }
            Some((size, region)) => {
                // Pillow: factor = int(box / size / reducing_gap) or 1,
                // per axis, with reducing_gap = 2.
                let factor_of =
                    |region: f64, out: u32| floor_u32(region / f64::from(out) / 2.0).max(1);
                let factor = (factor_of(region.0, size.0), factor_of(region.1, size.1));
                let reduced = (width.div_ceil(factor.0), height.div_ceil(factor.1));
                let channels = bpp / sample_bytes(&layout);
                SinkMode::Reduce {
                    size,
                    region,
                    factor,
                    reduced,
                    sums: vec![0; reduced.0 as usize * channels],
                    counts_y: 0,
                    out: Vec::with_capacity(reduced.0 as usize * reduced.1 as usize * bpp),
                }
            }
        };
        RowSink {
            width,
            height,
            layout,
            trns_key,
            mode,
            row: 0,
        }
    }

    /// Feed the next row, already in `layout`.
    fn push(&mut self, row: &[u8]) {
        if self.row >= self.height {
            return;
        }
        let y = self.row;
        self.row += 1;
        let height = self.height;
        let width = self.width;
        let layout = self.layout.clone();
        match &mut self.mode {
            SinkMode::Keep(out) => out.extend_from_slice(row),
            SinkMode::Nearest {
                size,
                xs,
                next_out_row,
                out,
            } => {
                let bpp = layout.bytes_per_pixel();
                while *next_out_row < size.1
                    && nearest_index(*next_out_row, height, size.1) == y as usize
                {
                    for &x in xs.iter() {
                        out.extend_from_slice(&row[x..x + bpp]);
                    }
                    *next_out_row += 1;
                }
            }
            SinkMode::Reduce {
                factor,
                reduced,
                sums,
                counts_y,
                out,
                ..
            } => {
                let sample = sample_bytes(&layout);
                let channels = layout.bytes_per_pixel() / sample;
                let alpha = layout.has_alpha();
                for x in 0..width as usize {
                    let px = &row[x * channels * sample..(x + 1) * channels * sample];
                    let cell = (x / factor.0 as usize) * channels;
                    let a = if alpha {
                        u32::from(px[channels - 1])
                    } else {
                        255
                    };
                    for c in 0..channels {
                        let v = if sample == 2 {
                            u32::from(u16::from_ne_bytes([px[2 * c], px[2 * c + 1]]))
                        } else if alpha && c + 1 < channels {
                            // Premultiply, as Pillow resizes RGBa/La.
                            muldiv255(u32::from(px[c]), a)
                        } else {
                            u32::from(px[c])
                        };
                        sums[cell + c] += u64::from(v);
                    }
                }
                *counts_y += 1;
                if *counts_y == factor.1 || y + 1 == height {
                    flush_reduced(
                        sums, *counts_y, *factor, width, reduced.0, channels, sample, out,
                    );
                    *counts_y = 0;
                }
            }
        }
    }

    fn finish(self) -> Result<Raster> {
        if self.row < self.height {
            return Err(Error::Decode("image data ended early".into()));
        }
        let RowSink {
            layout,
            trns_key,
            mode,
            width,
            height,
            ..
        } = self;
        match mode {
            SinkMode::Keep(data) => Ok(Raster {
                width,
                height,
                layout,
                data,
                trns_key,
            }),
            SinkMode::Nearest { size, out, .. } => Ok(Raster {
                width: size.0,
                height: size.1,
                layout,
                data: out,
                trns_key,
            }),
            SinkMode::Reduce {
                size,
                region,
                factor,
                reduced,
                out,
                ..
            } => {
                let crop = (
                    region.0 / f64::from(factor.0),
                    region.1 / f64::from(factor.1),
                );
                let data = lanczos(&layout, reduced, out, crop, size)?;
                Ok(Raster {
                    width: size.0,
                    height: size.1,
                    layout,
                    data,
                    trns_key,
                })
            }
        }
    }
}

fn sample_bytes(layout: &Layout) -> usize {
    if *layout == Layout::L16 { 2 } else { 1 }
}

/// Pillow's NEAREST sample position: floor((i + 0.5) * src / dst).
fn nearest_index(i: u32, src: u32, dst: u32) -> usize {
    let pos = (f64::from(i) + 0.5) * f64::from(src) / f64::from(dst);
    (floor_u32(pos) as usize).min(src as usize - 1)
}

/// Pillow's MULDIV255: a * b / 255, rounded.
fn muldiv255(a: u32, b: u32) -> u32 {
    let t = a * b + 128;
    ((t >> 8) + t) >> 8
}

#[allow(clippy::too_many_arguments)]
fn flush_reduced(
    sums: &mut [u64],
    rows: u32,
    factor: (u32, u32),
    width: u32,
    reduced_width: u32,
    channels: usize,
    sample: usize,
    out: &mut Vec<u8>,
) {
    for cell in 0..reduced_width as usize {
        // The last column of cells can be narrower than the factor.
        let cols = (width as usize - cell * factor.0 as usize).min(factor.0 as usize);
        let count = (cols as u64) * u64::from(rows);
        for c in 0..channels {
            let sum = &mut sums[cell * channels + c];
            let v = (*sum + count / 2) / count;
            *sum = 0;
            if sample == 2 {
                #[allow(clippy::cast_possible_truncation)]
                out.extend_from_slice(&(v as u16).to_ne_bytes());
            } else {
                #[allow(clippy::cast_possible_truncation)]
                out.push(v as u8);
            }
        }
    }
}

/// Lanczos3 from the `crop` region of `src` (premultiplied when the
/// layout has alpha) to `size`, un-premultiplying the result.
fn lanczos(
    layout: &Layout,
    src_size: (u32, u32),
    src: Vec<u8>,
    crop: (f64, f64),
    size: (u32, u32),
) -> Result<Vec<u8>> {
    let pixel_type = layout.pixel_type();
    let src_image = fr::images::Image::from_vec_u8(src_size.0, src_size.1, src, pixel_type)
        .map_err(|err| Error::Decode(err.to_string()))?;
    let mut dst_image = fr::images::Image::new(size.0, size.1, pixel_type);
    let options = fr::ResizeOptions::new()
        .resize_alg(fr::ResizeAlg::Convolution(fr::FilterType::Lanczos3))
        .crop(0.0, 0.0, crop.0, crop.1)
        .use_alpha(false);
    fr::Resizer::new()
        .resize(&src_image, &mut dst_image, &options)
        .map_err(|err| Error::Decode(err.to_string()))?;
    if layout.has_alpha() {
        fr::MulDiv::new()
            .divide_alpha_inplace(&mut dst_image)
            .map_err(|err| Error::Decode(err.to_string()))?;
    }
    Ok(dst_image.into_vec())
}

/// Fit an image already decoded in full. Without a fit it is returned
/// as it is, so the buffer is never copied.
fn fit_decoded(raster: Raster, target: Option<((u32, u32), (f64, f64))>) -> Result<Raster> {
    if target.is_none() {
        return Ok(raster);
    }
    let row_bytes = raster.width as usize * raster.layout.bytes_per_pixel();
    let mut sink = RowSink::new(
        raster.width,
        raster.height,
        raster.layout.clone(),
        raster.trns_key.clone(),
        target,
    );
    for row in raster.data.chunks_exact(row_bytes) {
        sink.push(row);
    }
    drop(raster);
    sink.finish()
}

// ---------------------------------------------------------------------------
// JPEG
// ---------------------------------------------------------------------------

fn jpeg_probe<R: Read>(decoder: &jpeg_decoder::Decoder<R>) -> Result<Probe> {
    let info = decoder
        .info()
        .ok_or_else(|| Error::Decode("no JPEG frame header".into()))?;
    let orientation = decoder.exif_data().map_or(1, exif_orientation);
    Ok(Probe {
        format: Format::Jpeg,
        width: u32::from(info.width),
        height: u32::from(info.height),
        orientation,
    })
}

fn decode_jpeg<R: BufRead + Seek>(reader: R, limits: Limits) -> Result<(Probe, Raster)> {
    let mut decoder = jpeg_decoder::Decoder::new(reader);
    decoder.read_info()?;
    let probe = jpeg_probe(&decoder)?;
    check_cap(&probe, limits)?;
    let plan = plan_fit(probe.width, probe.height, limits);
    let (mut width, mut height) = (probe.width, probe.height);
    let mut region = (f64::from(width), f64::from(height));
    if let Some((_, bx)) = plan {
        // Pillow drafts at reducing_gap (2) times the box.
        let request = |side: u32| u16::try_from(side.saturating_mul(2)).unwrap_or(u16::MAX);
        let (w, h) = decoder.scale(request(bx.0), request(bx.1))?;
        let scale = f64::from(w) / f64::from(probe.width);
        // The scaled decode rounds partial blocks up, so the image
        // proper covers a fractional region of it.
        let idct = [1u32, 2, 4, 8]
            .into_iter()
            .find(|s| (probe.width * s).div_ceil(8) == u32::from(w))
            .map_or(scale, |s| f64::from(s) / 8.0);
        region = (
            f64::from(probe.width) * idct,
            f64::from(probe.height) * idct,
        );
        width = u32::from(w);
        height = u32::from(h);
    }
    decoder.set_max_decoding_buffer_size(
        usize::try_from(limits.max_pixels.saturating_mul(4)).unwrap_or(usize::MAX),
    );
    let pixels = decoder.decode()?;
    let info = decoder
        .info()
        .ok_or_else(|| Error::Decode("no JPEG frame header".into()))?;
    let (layout, data) = match info.pixel_format {
        jpeg_decoder::PixelFormat::L8 => (Layout::L8, pixels),
        jpeg_decoder::PixelFormat::RGB24 => (Layout::Rgb8, pixels),
        jpeg_decoder::PixelFormat::CMYK32 => (Layout::Rgb8, cmyk_to_rgb(&pixels)),
        jpeg_decoder::PixelFormat::L16 => {
            return Err(Error::Unsupported("12-bit JPEG".into()));
        }
    };
    let expected = width as usize * height as usize * layout.bytes_per_pixel();
    if data.len() != expected {
        return Err(Error::Decode("unexpected JPEG buffer size".into()));
    }
    let raster = Raster {
        width,
        height,
        layout,
        data,
        trns_key: None,
    };
    Ok((
        probe,
        fit_decoded(raster, plan.map(|(size, _)| (size, region)))?,
    ))
}

/// Pillow's CMYK to RGB: each channel is (255 - c) * (255 - k) / 255.
fn cmyk_to_rgb(cmyk: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(cmyk.len() / 4 * 3);
    for px in cmyk.as_chunks::<4>().0 {
        let nk = 255 - u32::from(px[3]);
        for &c in &px[..3] {
            #[allow(clippy::cast_possible_truncation)]
            out.push((nk - muldiv255(u32::from(c), nk)) as u8);
        }
    }
    out
}

/// The orientation in a raw EXIF block (with or without the `Exif\0\0`
/// APP1 prefix); 1 when absent or out of range, as Pillow treats it.
fn exif_orientation(exif: &[u8]) -> u8 {
    let exif = exif.strip_prefix(b"Exif\0\0").unwrap_or(exif);
    Orientation::from_exif_chunk(exif).map_or(1, Orientation::to_exif)
}

// ---------------------------------------------------------------------------
// PNG
// ---------------------------------------------------------------------------

fn png_decoder<R: BufRead + Seek>(reader: R, max_bytes: u64) -> png::Decoder<R> {
    let mut decoder = png::Decoder::new_with_limits(
        reader,
        png::Limits {
            bytes: usize::try_from(max_bytes).unwrap_or(usize::MAX),
        },
    );
    decoder.set_ignore_text_chunk(true);
    decoder
}

fn png_probe(info: &png::Info<'_>) -> Probe {
    Probe {
        format: Format::Png,
        width: info.width,
        height: info.height,
        orientation: info.exif_metadata.as_deref().map_or(1, exif_orientation),
    }
}

fn decode_png<R: BufRead + Seek>(reader: R, limits: Limits) -> Result<(Probe, Raster)> {
    let mut decoder = png_decoder(reader, limits.max_pixels.saturating_mul(8));
    let info = decoder.read_header_info()?;
    let (color, depth) = (info.color_type, info.bit_depth);
    // Straight from IHDR, before reading on to the image data.
    check_cap(&png_probe(info), limits)?;
    // 16-bit samples become 8-bit (high byte, like Pillow) except for
    // 16-bit grayscale, which Pillow keeps as mode "I;16".
    let strip = depth == png::BitDepth::Sixteen && color != png::ColorType::Grayscale;
    decoder.set_transformations(if strip {
        png::Transformations::STRIP_16
    } else {
        png::Transformations::IDENTITY
    });
    let mut reader = decoder.read_info()?;
    let probe = png_probe(reader.info());
    let info = reader.info();
    let (width, height) = (info.width, info.height);
    let (layout, unpack) = png_layout(info, color, depth)?;
    let trns_key = match color {
        png::ColorType::Grayscale | png::ColorType::Rgb => info
            .trns
            .as_deref()
            .map(|t| png_trns_key(t, depth, strip, unpack)),
        _ => None,
    };
    let plan = plan_fit(width, height, limits);
    let region = (f64::from(width), f64::from(height));
    let row_bytes = width as usize * layout.bytes_per_pixel();
    let mut sink = RowSink::new(
        width,
        height,
        layout,
        trns_key,
        plan.map(|(size, _)| (size, region)),
    );
    let mut converted = vec![0u8; row_bytes];
    if reader.info().interlaced {
        // Adam7 rows arrive out of order: decode the frame first.
        let size = reader
            .output_buffer_size()
            .ok_or_else(|| Error::Decode("PNG frame too large".into()))?;
        let mut frame = vec![0u8; size];
        let out = reader.next_frame(&mut frame)?;
        for row in frame.chunks_exact(out.line_size).take(height as usize) {
            unpack.apply(row, &mut converted, width);
            sink.push(&converted);
        }
    } else {
        while let Some(row) = reader.next_row()? {
            unpack.apply(row.data(), &mut converted, width);
            sink.push(&converted);
        }
    }
    Ok((probe, sink.finish()?))
}

/// How one stored PNG row becomes one row in the raster's layout.
#[derive(Clone, Copy)]
enum Unpack {
    Copy,
    /// 16-bit big-endian grayscale to native-endian.
    Swap16,
    /// Packed 1/2/4-bit samples to bytes, scaled to 0-255 or kept as
    /// indices.
    Bits {
        depth: u8,
        scale: bool,
    },
}

impl Unpack {
    fn apply(self, row: &[u8], out: &mut [u8], width: u32) {
        match self {
            Unpack::Copy => out.copy_from_slice(&row[..out.len()]),
            Unpack::Swap16 => {
                for (dst, src) in out
                    .as_chunks_mut::<2>()
                    .0
                    .iter_mut()
                    .zip(row.as_chunks::<2>().0.iter())
                {
                    dst.copy_from_slice(&u16::from_be_bytes([src[0], src[1]]).to_ne_bytes());
                }
            }
            Unpack::Bits { depth, scale } => {
                let per_byte = 8 / usize::from(depth);
                let mask = (1u16 << depth) - 1;
                for (x, dst) in out.iter_mut().enumerate().take(width as usize) {
                    let byte = row[x / per_byte];
                    let shift = 8 - usize::from(depth) * (x % per_byte + 1);
                    let v = (u16::from(byte) >> shift) & mask;
                    #[allow(clippy::cast_possible_truncation)]
                    let v = if scale { v * 255 / mask } else { v } as u8;
                    *dst = v;
                }
            }
        }
    }
}

fn png_layout(
    info: &png::Info<'_>,
    color: png::ColorType,
    depth: png::BitDepth,
) -> Result<(Layout, Unpack)> {
    use png::{BitDepth as D, ColorType as C};
    let bits = |depth: D| match depth {
        D::One => 1,
        D::Two => 2,
        D::Four => 4,
        D::Eight => 8,
        D::Sixteen => 16,
    };
    Ok(match (color, depth) {
        (C::Grayscale, D::Sixteen) => (Layout::L16, Unpack::Swap16),
        (C::Grayscale, D::Eight) => (Layout::L8, Unpack::Copy),
        (C::Grayscale, D::One) => (
            Layout::Bilevel,
            Unpack::Bits {
                depth: 1,
                scale: true,
            },
        ),
        (C::Grayscale, d) => (
            Layout::L8,
            Unpack::Bits {
                depth: bits(d),
                scale: true,
            },
        ),
        (C::GrayscaleAlpha, _) => (Layout::La8, Unpack::Copy),
        (C::Rgb, _) => (Layout::Rgb8, Unpack::Copy),
        (C::Rgba, _) => (Layout::Rgba8, Unpack::Copy),
        (C::Indexed, d) => {
            let palette = info
                .palette
                .as_deref()
                .ok_or_else(|| Error::Decode("palette image without PLTE".into()))?
                .to_vec();
            let trns = info.trns.as_deref().map(<[u8]>::to_vec);
            let unpack = if d == D::Eight {
                Unpack::Copy
            } else {
                Unpack::Bits {
                    depth: bits(d),
                    scale: false,
                }
            };
            (Layout::Indexed { palette, trns }, unpack)
        }
    })
}

// ---------------------------------------------------------------------------
// TIFF, BMP, ICO, TGA: through the `image` crate
// ---------------------------------------------------------------------------

fn generic_decoder<'a, R: BufRead + Seek + 'a>(
    reader: R,
    format: Format,
    max_alloc: Option<u64>,
) -> Result<impl ImageDecoder + 'a> {
    let image_format = match format {
        Format::Tiff => ImageFormat::Tiff,
        Format::Bmp => ImageFormat::Bmp,
        Format::Ico => ImageFormat::Ico,
        Format::Tga => ImageFormat::Tga,
        Format::Jpeg | Format::Png => unreachable!("decoded natively"),
    };
    let mut image_reader = ImageReader::with_format(reader, image_format);
    let mut limits = image::Limits::default();
    limits.max_alloc = max_alloc;
    image_reader.limits(limits);
    Ok(image_reader.into_decoder()?)
}

fn generic_probe(decoder: &mut impl ImageDecoder, format: Format) -> Probe {
    let (width, height) = decoder.dimensions();
    let orientation = decoder.orientation().map_or(1, Orientation::to_exif);
    Probe {
        format,
        width,
        height,
        orientation,
    }
}

fn decode_generic<R: BufRead + Seek>(
    reader: R,
    format: Format,
    limits: Limits,
) -> Result<(Probe, Raster)> {
    // Room for the largest decode the cap allows (RGBA, 16 bits).
    let max_alloc = limits.max_pixels.saturating_mul(8).saturating_add(1 << 20);
    let mut decoder = generic_decoder(reader, format, Some(max_alloc))?;
    let probe = generic_probe(&mut decoder, format);
    check_cap(&probe, limits)?;
    let image = DynamicImage::from_decoder(decoder)?;
    let (layout, data) = match image {
        DynamicImage::ImageLuma8(buf) => (Layout::L8, buf.into_raw()),
        DynamicImage::ImageLumaA8(buf) => (Layout::La8, buf.into_raw()),
        DynamicImage::ImageRgb8(buf) => (Layout::Rgb8, buf.into_raw()),
        DynamicImage::ImageRgba8(buf) => (Layout::Rgba8, buf.into_raw()),
        other if other.color().has_alpha() => (Layout::Rgba8, other.into_rgba8().into_raw()),
        other => (Layout::Rgb8, other.into_rgb8().into_raw()),
    };
    let (width, height) = (probe.width, probe.height);
    if data.len() != width as usize * height as usize * layout.bytes_per_pixel() {
        return Err(Error::Decode("unexpected buffer size".into()));
    }
    let mut raster = Raster {
        width,
        height,
        layout,
        data,
        trns_key: None,
    };
    if format == Format::Tiff {
        // Pillow transposes a TIFF on load and reports the display
        // size from the start, so `thumbnail` fits the upright image.
        // Rotating first gives the same final size.
        raster = raster.oriented(probe.orientation);
    }
    let plan = plan_fit(raster.width, raster.height, limits);
    let region = (f64::from(raster.width), f64::from(raster.height));
    Ok((
        probe,
        fit_decoded(raster, plan.map(|(size, _)| (size, region)))?,
    ))
}

// ---------------------------------------------------------------------------
// Encoding
// ---------------------------------------------------------------------------

fn encode<W: Write>(raster: &Raster, format: Format, target: Target, out: &mut W) -> Result<()> {
    match (target, format) {
        (Target::Webp, _) => encode_webp(raster, out),
        (Target::Source, Format::Png) => encode_png(raster, out),
        (Target::Source, _) => encode_jpeg(raster, out),
    }
}

fn encode_webp<W: Write>(raster: &Raster, out: &mut W) -> Result<()> {
    if raster.layout == Layout::Rgb8 && raster.trns_key.is_none() {
        // The common case, encoded straight from the decoded buffer.
        return image_webp::WebPEncoder::new(out)
            .encode(
                &raster.data,
                raster.width,
                raster.height,
                image_webp::ColorType::Rgb8,
            )
            .map_err(|err| Error::Encode(err.to_string()));
    }
    let rgba = raster.to_rgba8();
    // Like libwebp, leave the alpha channel out when nothing uses it:
    // the decoded RGBA is the same and the file is smaller.
    let (pixels, color) = if rgba.as_chunks::<4>().0.iter().all(|px| px[3] == 255) {
        let rgb: Vec<u8> = rgba
            .as_chunks::<4>()
            .0
            .iter()
            .flat_map(|px| [px[0], px[1], px[2]])
            .collect();
        (rgb, image_webp::ColorType::Rgb8)
    } else {
        (rgba, image_webp::ColorType::Rgba8)
    };
    image_webp::WebPEncoder::new(out)
        .encode(&pixels, raster.width, raster.height, color)
        .map_err(|err| Error::Encode(err.to_string()))
}

fn encode_jpeg<W: Write>(raster: &Raster, out: &mut W) -> Result<()> {
    let width =
        u16::try_from(raster.width).map_err(|_| Error::Encode("too wide for JPEG".into()))?;
    let height =
        u16::try_from(raster.height).map_err(|_| Error::Encode("too tall for JPEG".into()))?;
    let (color, pixels): (jpeg_encoder::ColorType, std::borrow::Cow<'_, [u8]>) = match raster.layout
    {
        Layout::L8 => (jpeg_encoder::ColorType::Luma, (&raster.data).into()),
        Layout::Rgb8 => (jpeg_encoder::ColorType::Rgb, (&raster.data).into()),
        // Anything else is flattened to RGB, dropping alpha, as
        // Pillow's `convert('RGB')` does.
        _ => {
            let rgb: Vec<u8> = raster
                .to_rgba8()
                .as_chunks::<4>()
                .0
                .iter()
                .flat_map(|px| [px[0], px[1], px[2]])
                .collect();
            (jpeg_encoder::ColorType::Rgb, rgb.into())
        }
    };
    let mut encoder = jpeg_encoder::Encoder::new(out, 90);
    encoder.set_sampling_factor(jpeg_encoder::SamplingFactor::R_4_2_0);
    encoder.set_optimized_huffman_tables(true);
    encoder
        .encode(&pixels, width, height, color)
        .map_err(|err| Error::Encode(err.to_string()))
}

fn encode_png<W: Write>(raster: &Raster, out: &mut W) -> Result<()> {
    let mut encoder = png::Encoder::new(out, raster.width, raster.height);
    encoder.set_compression(png::Compression::High);
    let packed;
    let data: &[u8] = match &raster.layout {
        Layout::L8 => {
            encoder.set_color(png::ColorType::Grayscale);
            encoder.set_depth(png::BitDepth::Eight);
            &raster.data
        }
        Layout::La8 => {
            encoder.set_color(png::ColorType::GrayscaleAlpha);
            encoder.set_depth(png::BitDepth::Eight);
            &raster.data
        }
        Layout::Rgb8 => {
            encoder.set_color(png::ColorType::Rgb);
            encoder.set_depth(png::BitDepth::Eight);
            &raster.data
        }
        Layout::Rgba8 => {
            encoder.set_color(png::ColorType::Rgba);
            encoder.set_depth(png::BitDepth::Eight);
            &raster.data
        }
        Layout::L16 => {
            encoder.set_color(png::ColorType::Grayscale);
            encoder.set_depth(png::BitDepth::Sixteen);
            packed = raster
                .data
                .as_chunks::<2>()
                .0
                .iter()
                .flat_map(|px| u16::from_ne_bytes([px[0], px[1]]).to_be_bytes())
                .collect::<Vec<u8>>();
            &packed
        }
        Layout::Bilevel => {
            encoder.set_color(png::ColorType::Grayscale);
            encoder.set_depth(png::BitDepth::One);
            packed = pack_bits(&raster.data, raster.width as usize);
            &packed
        }
        Layout::Indexed { palette, trns } => {
            encoder.set_color(png::ColorType::Indexed);
            encoder.set_depth(png::BitDepth::Eight);
            encoder.set_palette(palette.clone());
            if let Some(trns) = trns {
                encoder.set_trns(trns.clone());
            }
            &raster.data
        }
    };
    if let Some(key) = &raster.trns_key {
        // The chunk holds a big-endian pair per channel; a 1-bit image
        // is written at depth 1, so its 0/255 key goes back to 0/1.
        let bilevel = raster.layout == Layout::Bilevel;
        let chunk: Vec<u8> = key
            .iter()
            .flat_map(|&v| (if bilevel { v / 255 } else { v }).to_be_bytes())
            .collect();
        encoder.set_trns(chunk);
    }
    let mut writer = encoder
        .write_header()
        .map_err(|err| Error::Encode(err.to_string()))?;
    writer
        .write_image_data(data)
        .map_err(|err| Error::Encode(err.to_string()))?;
    writer
        .finish()
        .map_err(|err| Error::Encode(err.to_string()))
}

/// 0/255 bytes to 1-bit rows, most significant bit first.
fn pack_bits(data: &[u8], width: usize) -> Vec<u8> {
    let mut out = Vec::with_capacity(data.len() / 8 + 1);
    for row in data.chunks_exact(width) {
        for chunk in row.chunks(8) {
            let mut byte = 0u8;
            for (i, &v) in chunk.iter().enumerate() {
                if v >= 128 {
                    byte |= 0x80 >> i;
                }
            }
            out.push(byte);
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    const LIMITS: Limits = Limits {
        max_pixels: 50_000_000,
        fit_pixels: None,
    };
    const LOW_RAM: Limits = Limits {
        max_pixels: 50_000_000,
        fit_pixels: Some(1920 * 1080),
    };

    fn png_bytes(width: u32, height: u32, color: png::ColorType, data: &[u8]) -> Vec<u8> {
        let mut out = Vec::new();
        let mut encoder = png::Encoder::new(&mut out, width, height);
        encoder.set_color(color);
        encoder.set_depth(png::BitDepth::Eight);
        let mut writer = encoder.write_header().unwrap();
        writer.write_image_data(data).unwrap();
        writer.finish().unwrap();
        out
    }

    fn header_only_png(width: u32, height: u32) -> Vec<u8> {
        let mut ihdr = Vec::new();
        ihdr.extend_from_slice(&width.to_be_bytes());
        ihdr.extend_from_slice(&height.to_be_bytes());
        ihdr.extend_from_slice(&[8, 2, 0, 0, 0]);
        let mut out = b"\x89PNG\r\n\x1a\n".to_vec();
        out.extend_from_slice(&13u32.to_be_bytes());
        let mut chunk = b"IHDR".to_vec();
        chunk.extend_from_slice(&ihdr);
        out.extend_from_slice(&chunk);
        out.extend_from_slice(&crc32(&chunk).to_be_bytes());
        out
    }

    fn crc32(data: &[u8]) -> u32 {
        let mut crc = 0xFFFF_FFFFu32;
        for &byte in data {
            crc ^= u32::from(byte);
            for _ in 0..8 {
                crc = if crc & 1 == 1 {
                    (crc >> 1) ^ 0xEDB8_8320
                } else {
                    crc >> 1
                };
            }
        }
        !crc
    }

    #[test]
    fn thumbnail_size_matches_pillow() {
        // Values from Pillow 13's Image.thumbnail with the same boxes.
        let fit = Some(1920 * 1080);
        let size = |w, h| {
            plan_fit(
                w,
                h,
                Limits {
                    max_pixels: u64::MAX,
                    fit_pixels: fit,
                },
            )
            .map(|p| p.0)
        };
        assert_eq!(size(4000, 3000), Some((1662, 1247)));
        assert_eq!(size(6000, 4000), Some((1762, 1175)));
        assert_eq!(size(8660, 5773), Some((1763, 1175)));
        assert_eq!(size(3001, 1999), Some((1764, 1175)));
        assert_eq!(size(100_000, 30), Some((80_000, 24)));
        assert_eq!(size(30, 100_000), Some((24, 80_000)));
        assert_eq!(size(1920, 1080), None);
        assert_eq!(size(1280, 720), None);
    }

    #[test]
    fn over_cap_is_rejected_from_the_header() {
        let bomb = header_only_png(20_000, 20_000);
        let err = normalise_bytes(&bomb, false, Target::Webp, LIMITS).unwrap_err();
        assert!(matches!(
            err,
            Error::TooLarge {
                width: 20_000,
                height: 20_000
            }
        ));
    }

    #[test]
    fn unknown_formats_are_unsupported() {
        let err = normalise_bytes(b"GIF89a\0\0\0\0\0\0", false, Target::Webp, LIMITS).unwrap_err();
        assert!(matches!(err, Error::Unsupported(_)));
        let err = probe(io::Cursor::new(b"RIFF\0\0\0\0WEBPVP8 "), false).unwrap_err();
        assert!(matches!(err, Error::Unsupported(_)));
    }

    #[test]
    fn truncated_input_is_a_decode_error() {
        let png = png_bytes(64, 64, png::ColorType::Rgb, &[7; 64 * 64 * 3]);
        let err = normalise_bytes(&png[..png.len() / 2], false, Target::Webp, LIMITS).unwrap_err();
        assert!(matches!(err, Error::Decode(_)), "{err:?}");
    }

    #[test]
    fn png_round_trips_losslessly_to_webp() {
        let data: Vec<u8> = (0..16u32 * 8 * 4)
            .map(|i| u8::try_from(i * 7 % 256).unwrap())
            .collect();
        let png = png_bytes(16, 8, png::ColorType::Rgba, &data);
        let (outcome, webp) = normalise_bytes(&png, false, Target::Webp, LIMITS).unwrap();
        assert_eq!((outcome.width, outcome.height), (16, 8));
        let decoded = image::load_from_memory_with_format(&webp, ImageFormat::WebP)
            .unwrap()
            .into_rgba8();
        assert_eq!(decoded.into_raw(), data);
    }

    #[test]
    fn low_ram_fit_streams_png_down() {
        let (w, h) = (4000u32, 3000u32);
        let png = png_bytes(w, h, png::ColorType::Rgb, &vec![90; (w * h * 3) as usize]);
        let (outcome, out) = normalise_bytes(&png, false, Target::Source, LOW_RAM).unwrap();
        assert_eq!((outcome.width, outcome.height), (1662, 1247));
        let decoded = image::load_from_memory_with_format(&out, ImageFormat::Png).unwrap();
        assert_eq!((decoded.width(), decoded.height()), (1662, 1247));
        assert!(decoded.into_rgb8().pixels().all(|p| p.0 == [90, 90, 90]));
    }

    #[test]
    fn orientation_maps_like_pillow() {
        // 2x1 image, pixels A B. Orientation 6 (rotate 90° clockwise)
        // gives a 1x2 column A over B; 8 gives B over A.
        let raster = |o| {
            Raster {
                width: 2,
                height: 1,
                layout: Layout::L8,
                data: vec![1, 2],
                trns_key: None,
            }
            .oriented(o)
        };
        assert_eq!(raster(6).data, vec![1, 2]);
        assert_eq!((raster(6).width, raster(6).height), (1, 2));
        assert_eq!(raster(8).data, vec![2, 1]);
        assert_eq!(raster(2).data, vec![2, 1]);
        assert_eq!(raster(3).data, vec![2, 1]);
        assert_eq!(raster(4).data, vec![1, 2]);
        assert_eq!(raster(5).data, vec![1, 2]);
        assert_eq!(raster(7).data, vec![2, 1]);
    }

    #[test]
    fn exif_orientation_reads_both_byte_orders() {
        let le = [
            b'I', b'I', 42, 0, 8, 0, 0, 0, 1, 0, 0x12, 0x01, 3, 0, 1, 0, 0, 0, 6, 0, 0, 0, 0, 0,
        ];
        assert_eq!(exif_orientation(&le), 6);
        let mut prefixed = b"Exif\0\0".to_vec();
        prefixed.extend_from_slice(&le);
        assert_eq!(exif_orientation(&prefixed), 6);
        assert_eq!(exif_orientation(b"junk"), 1);
    }

    fn gray_png(
        width: u32,
        height: u32,
        depth: png::BitDepth,
        trns: &[u8],
        data: &[u8],
    ) -> Vec<u8> {
        let mut out = Vec::new();
        let mut encoder = png::Encoder::new(&mut out, width, height);
        encoder.set_color(png::ColorType::Grayscale);
        encoder.set_depth(depth);
        encoder.set_trns(trns.to_vec());
        let mut writer = encoder.write_header().unwrap();
        writer.write_image_data(data).unwrap();
        writer.finish().unwrap();
        out
    }

    #[test]
    fn low_depth_gray_key_is_scaled_with_the_samples() {
        // 4-bit gray, two pixels per byte: 15 (white, the key) and 0.
        let png = gray_png(2, 1, png::BitDepth::Four, &[0, 15], &[0xF0]);
        let (_, webp) = normalise_bytes(&png, false, Target::Webp, LIMITS).unwrap();
        let rgba = image::load_from_memory_with_format(&webp, ImageFormat::WebP)
            .unwrap()
            .into_rgba8()
            .into_raw();
        assert_eq!(rgba[3], 0, "the keyed white pixel is transparent");
        assert_eq!(rgba[7], 255);
    }

    #[test]
    fn gray16_key_is_compared_at_16_bits() {
        // 0x1234 is the key; 0x12FF shares its high byte but isn't it.
        let png = gray_png(
            2,
            1,
            png::BitDepth::Sixteen,
            &[0x12, 0x34],
            &[0x12, 0x34, 0x12, 0xFF],
        );
        let (_, webp) = normalise_bytes(&png, false, Target::Webp, LIMITS).unwrap();
        let rgba = image::load_from_memory_with_format(&webp, ImageFormat::WebP)
            .unwrap()
            .into_rgba8()
            .into_raw();
        assert_eq!((rgba[3], rgba[7]), (0, 255));
    }

    #[test]
    fn cmyk_matches_pillow() {
        assert_eq!(cmyk_to_rgb(&[0, 0, 0, 0]), vec![255, 255, 255]);
        assert_eq!(cmyk_to_rgb(&[255, 0, 0, 0]), vec![0, 255, 255]);
        assert_eq!(cmyk_to_rgb(&[0, 0, 0, 255]), vec![0, 0, 0]);
        assert_eq!(cmyk_to_rgb(&[128, 64, 0, 64]), vec![95, 143, 191]);
    }
}
