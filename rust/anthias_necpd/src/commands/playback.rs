//! Proof of play logs, tile matrix profiles and PIP/PBP profiles.
//!
//! Every command fails with [`Error`]: an I/O error or timeout, an
//! unexpected reply, [`Error::NotSupported`], [`Error::CommandStatus`]
//! when the display rejects it, or [`Error::InvalidArgument`] for a value
//! out of range (checked before anything is sent).

use crate::client::Monitor;
use crate::protocol::{Error, Payload, Reader, Result, unexpected};
use crate::transport::Transport;

const PROOF_OF_PLAY: u16 = 0xCA15;
const PROOF_OF_PLAY_REPLY: u16 = 0xCB15;
const TILE_MATRIX_PROFILE: u16 = 0xCA17;
const TILE_MATRIX_PROFILE_REPLY: u16 = 0xCB17;
const PIP_PBP_PROFILE: u16 = 0xCA20;
const PIP_PBP_PROFILE_REPLY: u16 = 0xCB20;

/// Highest profile memory number for tile matrix and PIP/PBP profiles.
const MAX_PROFILE: u8 = 4;

/// Proof of play status (`PDProofOfPlayStatusTuple`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ProofOfPlayStatus {
    pub error_status: u8,
    pub total_number: u16,
    pub maximum_number: u16,
    pub current_status: u8,
}

/// One proof of play log entry (`PDProofOfPlayLogItemTuple`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ProofOfPlayLogItem {
    pub status: u8,
    pub log_number: u16,
    pub input: u8,
    pub signal_h_resolution: u16,
    pub signal_v_resolution: u16,
    pub audio_input: u8,
    pub audio_input_status: u8,
    pub picture_status: u8,
    pub audio_status: u8,
    pub year: u16,
    pub month: u8,
    pub day: u8,
    pub hour: u8,
    pub minute: u8,
    pub second: u8,
    pub reserved_1: u8,
    pub reserved_2: u8,
    pub reserved_3: u8,
}

/// A validated date and time from a proof of play log entry.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ProofOfPlayDateTime {
    pub year: u16,
    pub month: u8,
    pub day: u8,
    pub hour: u8,
    pub minute: u8,
    pub second: u8,
}

/// A proof of play log entry with its date and time combined
/// (`PDHelperProofOfPlayLogItemTuple`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct HelperProofOfPlayLogItem {
    pub status: u8,
    pub log_number: u16,
    pub input: u8,
    pub signal_h_resolution: u16,
    pub signal_v_resolution: u16,
    pub audio_input: u8,
    pub audio_input_status: u8,
    pub picture_status: u8,
    pub audio_status: u8,
    pub date_time: ProofOfPlayDateTime,
    pub reserved_1: u8,
    pub reserved_2: u8,
    pub reserved_3: u8,
}

impl TryFrom<ProofOfPlayLogItem> for HelperProofOfPlayLogItem {
    type Error = Error;

    /// The SDK builds a `datetime.datetime`, which raises on an
    /// impossible date; this reports it as an unexpected reply instead.
    /// The SDK also drops the seconds, which are kept here.
    fn try_from(item: ProofOfPlayLogItem) -> Result<Self> {
        let valid = (1..=12).contains(&item.month)
            && (1..=31).contains(&item.day)
            && item.hour < 24
            && item.minute < 60
            && item.second < 60;
        if !valid {
            return Err(unexpected(format!(
                "invalid log date/time {:04}-{:02}-{:02} {:02}:{:02}:{:02}",
                item.year, item.month, item.day, item.hour, item.minute, item.second
            )));
        }
        Ok(Self {
            status: item.status,
            log_number: item.log_number,
            input: item.input,
            signal_h_resolution: item.signal_h_resolution,
            signal_v_resolution: item.signal_v_resolution,
            audio_input: item.audio_input,
            audio_input_status: item.audio_input_status,
            picture_status: item.picture_status,
            audio_status: item.audio_status,
            date_time: ProofOfPlayDateTime {
                year: item.year,
                month: item.month,
                day: item.day,
                hour: item.hour,
                minute: item.minute,
                second: item.second,
            },
            reserved_1: item.reserved_1,
            reserved_2: item.reserved_2,
            reserved_3: item.reserved_3,
        })
    }
}

/// Tile matrix settings held in a profile memory
/// (`PDTileMatrixProfileTuple`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct TileMatrixProfile {
    /// Memory location, 0-4.
    pub profile_number: u8,
    /// Columns, 1-10.
    pub h_monitors: u8,
    /// Rows, 1-10.
    pub v_monitors: u8,
    /// Position of this display from the top left, 1-100.
    pub position: u8,
    /// Tile compensation: 1 = off, 2 = on.
    pub tile_comp: u8,
}

/// PIP/PBP settings held in a profile memory (`PDPIPPBPProfileTuple`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct PipPbpProfile {
    pub profile_number: u8,
    pub pip_pbp_mode: u8,
    pub picture1_input: u8,
    pub picture2_input: u8,
    pub picture3_input: u8,
    pub picture4_input: u8,
    pub picture1_size: u8,
    pub picture2_size: u8,
    pub picture3_size: u8,
    pub picture4_size: u8,
    pub picture1_aspect: u8,
    pub picture2_aspect: u8,
    pub picture3_aspect: u8,
    pub picture4_aspect: u8,
    pub picture1_h_position: u8,
    pub picture2_h_position: u8,
    pub picture3_h_position: u8,
    pub picture4_h_position: u8,
    pub picture1_v_position: u8,
    pub picture2_v_position: u8,
    pub picture3_v_position: u8,
    pub picture4_v_position: u8,
    pub reserved_11: u8,
    pub reserved_12: u8,
    pub reserved_13: u8,
    pub reserved_14: u8,
    pub reserved_15: u8,
    pub reserved_16: u8,
    pub reserved_17: u8,
    pub reserved_18: u8,
    pub reserved_19: u8,
    pub reserved_20: u8,
    pub reserved_21: u8,
    pub reserved_22: u8,
}

impl PipPbpProfile {
    /// Every field after `profile_number`, in wire order.
    fn fields(&self) -> [u8; 33] {
        [
            self.pip_pbp_mode,
            self.picture1_input,
            self.picture2_input,
            self.picture3_input,
            self.picture4_input,
            self.picture1_size,
            self.picture2_size,
            self.picture3_size,
            self.picture4_size,
            self.picture1_aspect,
            self.picture2_aspect,
            self.picture3_aspect,
            self.picture4_aspect,
            self.picture1_h_position,
            self.picture2_h_position,
            self.picture3_h_position,
            self.picture4_h_position,
            self.picture1_v_position,
            self.picture2_v_position,
            self.picture3_v_position,
            self.picture4_v_position,
            self.reserved_11,
            self.reserved_12,
            self.reserved_13,
            self.reserved_14,
            self.reserved_15,
            self.reserved_16,
            self.reserved_17,
            self.reserved_18,
            self.reserved_19,
            self.reserved_20,
            self.reserved_21,
            self.reserved_22,
        ]
    }

    fn from_fields(profile_number: u8, f: &[u8; 33]) -> Self {
        Self {
            profile_number,
            pip_pbp_mode: f[0],
            picture1_input: f[1],
            picture2_input: f[2],
            picture3_input: f[3],
            picture4_input: f[4],
            picture1_size: f[5],
            picture2_size: f[6],
            picture3_size: f[7],
            picture4_size: f[8],
            picture1_aspect: f[9],
            picture2_aspect: f[10],
            picture3_aspect: f[11],
            picture4_aspect: f[12],
            picture1_h_position: f[13],
            picture2_h_position: f[14],
            picture3_h_position: f[15],
            picture4_h_position: f[16],
            picture1_v_position: f[17],
            picture2_v_position: f[18],
            picture3_v_position: f[19],
            picture4_v_position: f[20],
            reserved_11: f[21],
            reserved_12: f[22],
            reserved_13: f[23],
            reserved_14: f[24],
            reserved_15: f[25],
            reserved_16: f[26],
            reserved_17: f[27],
            reserved_18: f[28],
            reserved_19: f[29],
            reserved_20: f[30],
            reserved_21: f[31],
            reserved_22: f[32],
        }
    }
}

fn check_len(r: &Reader<'_>, expected: usize) -> Result<()> {
    if r.remaining() == expected {
        Ok(())
    } else {
        Err(unexpected(format!(
            "reply length {} (expected {expected})",
            r.remaining()
        )))
    }
}

/// Check `<reply command><sub-command>`, then a status byte that must be 0.
fn expect_header_and_status(r: &mut Reader<'_>, reply: u16, sub: u8) -> Result<()> {
    r.expect(&Payload::new().word(reply))?;
    r.expect(&Payload::new().byte(sub))?;
    match r.byte()? {
        0 => Ok(()),
        status => Err(Error::CommandStatus(status)),
    }
}

fn check_profile(profile_number: u8) -> Result<()> {
    if profile_number > MAX_PROFILE {
        return Err(Error::InvalidArgument(format!(
            "profile number {profile_number} not in 0..={MAX_PROFILE}"
        )));
    }
    Ok(())
}

/// Parse the 50-character log entry reply of sub-command `sub`.
fn parse_log_item(r: &mut Reader<'_>, sub: u8) -> Result<ProofOfPlayLogItem> {
    check_len(r, 50)?;
    expect_header_and_status(r, PROOF_OF_PLAY_REPLY, sub)?;
    Ok(ProofOfPlayLogItem {
        status: 0,
        log_number: r.word()?,
        input: r.byte()?,
        signal_h_resolution: r.word()?,
        signal_v_resolution: r.word()?,
        audio_input: r.byte()?,
        audio_input_status: r.byte()?,
        picture_status: r.byte()?,
        audio_status: r.byte()?,
        year: r.word()?,
        month: r.byte()?,
        day: r.byte()?,
        hour: r.byte()?,
        minute: r.byte()?,
        second: r.byte()?,
        reserved_1: r.byte()?,
        reserved_2: r.byte()?,
        reserved_3: r.byte()?,
    })
}

impl<T: Transport> Monitor<T> {
    /// `command_set_proof_of_play_operation_mode`: `mode` 0-2. Returns
    /// the status byte the display replies with.
    pub fn set_proof_of_play_operation_mode(&mut self, mode: u8) -> Result<u8> {
        if mode > 2 {
            return Err(Error::InvalidArgument(format!(
                "proof of play mode {mode} not in 0..=2"
            )));
        }
        let payload = Payload::new().word(PROOF_OF_PLAY).byte(0x00).byte(mode);
        self.command(&payload, |r| {
            check_len(r, 8)?;
            r.expect(&Payload::new().word(PROOF_OF_PLAY_REPLY))?;
            r.expect(&Payload::new().byte(0x00))?;
            r.byte()
        })
    }

    /// `command_get_proof_of_play_status`.
    pub fn get_proof_of_play_status(&mut self) -> Result<ProofOfPlayStatus> {
        let payload = Payload::new().word(PROOF_OF_PLAY).byte(0x02);
        self.command(&payload, |r| {
            check_len(r, 18)?;
            r.expect(&Payload::new().word(PROOF_OF_PLAY_REPLY))?;
            r.expect(&Payload::new().byte(0x02))?;
            Ok(ProofOfPlayStatus {
                error_status: r.byte()?,
                total_number: r.word()?,
                maximum_number: r.word()?,
                current_status: r.byte()?,
            })
        })
    }

    /// `command_get_proof_of_play_current`: the latest log entry.
    pub fn get_proof_of_play_current(&mut self) -> Result<ProofOfPlayLogItem> {
        let payload = Payload::new().word(PROOF_OF_PLAY).byte(0x01);
        self.command(&payload, |r| parse_log_item(r, 0x01))
    }

    /// `command_get_proof_of_play_number_to_number`: like the SDK, only
    /// one entry at a time, so `from_number` must equal `to_number`.
    pub fn get_proof_of_play_number_to_number(
        &mut self,
        from_number: u16,
        to_number: u16,
    ) -> Result<ProofOfPlayLogItem> {
        if from_number != to_number {
            return Err(Error::InvalidArgument(
                "only one proof of play log can be read at a time".into(),
            ));
        }
        let payload = Payload::new()
            .word(PROOF_OF_PLAY)
            .byte(0x03)
            .word(from_number)
            .word(to_number);
        self.command(&payload, |r| parse_log_item(r, 0x03))
    }

    /// `helper_get_proof_of_play_current`.
    pub fn get_proof_of_play_current_helper(&mut self) -> Result<HelperProofOfPlayLogItem> {
        self.get_proof_of_play_current()?.try_into()
    }

    /// `helper_get_proof_of_play_number`: log `number` (1 = first).
    pub fn get_proof_of_play_number(&mut self, number: u16) -> Result<HelperProofOfPlayLogItem> {
        self.get_proof_of_play_number_to_number(number, number)?
            .try_into()
    }

    /// `command_tile_matrix_profile_contents_write`.
    pub fn tile_matrix_profile_contents_write(
        &mut self,
        settings: &TileMatrixProfile,
    ) -> Result<()> {
        check_profile(settings.profile_number)?;
        let in_range = (1..=10).contains(&settings.h_monitors)
            && (1..=10).contains(&settings.v_monitors)
            && (1..=100).contains(&settings.position)
            && (1..=2).contains(&settings.tile_comp);
        if !in_range {
            return Err(Error::InvalidArgument(format!(
                "tile matrix profile {settings:?}"
            )));
        }
        let payload = Payload::new()
            .word(TILE_MATRIX_PROFILE)
            .byte(0x00)
            .byte(settings.profile_number)
            .byte(settings.h_monitors)
            .byte(settings.v_monitors)
            .byte(settings.position)
            .byte(settings.tile_comp);
        self.command(&payload, |r| {
            check_len(r, 8)?;
            expect_header_and_status(r, TILE_MATRIX_PROFILE_REPLY, 0x00)
        })
    }

    /// `command_tile_matrix_profile_contents_read`.
    pub fn tile_matrix_profile_contents_read(
        &mut self,
        profile_number: u8,
    ) -> Result<TileMatrixProfile> {
        check_profile(profile_number)?;
        let payload = Payload::new()
            .word(TILE_MATRIX_PROFILE)
            .byte(0x01)
            .byte(profile_number);
        self.command(&payload, |r| {
            check_len(r, 18)?;
            expect_header_and_status(r, TILE_MATRIX_PROFILE_REPLY, 0x01)?;
            Ok(TileMatrixProfile {
                profile_number: r.byte()?,
                h_monitors: r.byte()?,
                v_monitors: r.byte()?,
                position: r.byte()?,
                tile_comp: r.byte()?,
            })
        })
    }

    /// `command_tile_matrix_profile_write`: select profile 0-4.
    pub fn tile_matrix_profile_write(&mut self, profile_number: u8) -> Result<()> {
        check_profile(profile_number)?;
        let payload = Payload::new()
            .word(TILE_MATRIX_PROFILE)
            .byte(0x02)
            .byte(profile_number);
        self.command(&payload, |r| {
            check_len(r, 8)?;
            expect_header_and_status(r, TILE_MATRIX_PROFILE_REPLY, 0x02)
        })
    }

    /// `command_pbp_pip_profile_contents_write`.
    pub fn pbp_pip_profile_contents_write(&mut self, settings: &PipPbpProfile) -> Result<()> {
        check_profile(settings.profile_number)?;
        let payload = settings.fields().into_iter().fold(
            Payload::new()
                .word(PIP_PBP_PROFILE)
                .byte(0x00)
                .byte(settings.profile_number),
            Payload::byte,
        );
        self.command(&payload, |r| {
            check_len(r, 8)?;
            expect_header_and_status(r, PIP_PBP_PROFILE_REPLY, 0x00)
        })
    }

    /// `command_pbp_pip_profile_contents_read`.
    ///
    /// The SDK only accepts a 52-character reply, which carries the
    /// profile number and the 21 fields up to `picture4_v_position`, yet
    /// it goes on to decode `reserved_11`..`reserved_22` past the end of
    /// the data (getting 0 for each). This accepts that reply with the
    /// reserved fields 0, and also a full 76-character reply carrying
    /// them, the same shape the write command sends.
    pub fn pbp_pip_profile_contents_read(&mut self, profile_number: u8) -> Result<PipPbpProfile> {
        check_profile(profile_number)?;
        let payload = Payload::new()
            .word(PIP_PBP_PROFILE)
            .byte(0x01)
            .byte(profile_number);
        self.command(&payload, |r| {
            let len = r.remaining();
            if len != 52 && len != 76 {
                return Err(unexpected(format!(
                    "reply length {len} (expected 52 or 76)"
                )));
            }
            expect_header_and_status(r, PIP_PBP_PROFILE_REPLY, 0x01)?;
            let number = r.byte()?;
            let mut fields = [0u8; 33];
            for field in fields.iter_mut().take(r.remaining() / 2) {
                *field = r.byte()?;
            }
            Ok(PipPbpProfile::from_fields(number, &fields))
        })
    }

    /// `command_pbp_pip_profile_write`: select profile 0-4.
    pub fn pbp_pip_profile_write(&mut self, profile_number: u8) -> Result<()> {
        check_profile(profile_number)?;
        let payload = Payload::new()
            .word(PIP_PBP_PROFILE)
            .byte(0x02)
            .byte(profile_number);
        self.command(&payload, |r| {
            check_len(r, 8)?;
            expect_header_and_status(r, PIP_PBP_PROFILE_REPLY, 0x02)
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testing::{Fake, monitor};

    // status 00, log 0005, input 11, 1920x1080, audio input 01, audio
    // input status 00, picture status 01, audio status 00,
    // 2024-03-15 13:45:30, reserved 00 00 00.
    const LOG_BODY: &[u8] = b"00000511078004380100010007E8030F0D2D1E000000";

    fn log_reply(sub: &[u8]) -> Vec<u8> {
        let mut out = b"CB15".to_vec();
        out.extend_from_slice(sub);
        out.extend_from_slice(LOG_BODY);
        out
    }

    #[test]
    fn sets_operation_mode() {
        let mut m = monitor(Fake::new().command(b"CA150002", b"CB150000"));
        assert_eq!(m.set_proof_of_play_operation_mode(2).unwrap(), 0);
        assert!(matches!(
            m.set_proof_of_play_operation_mode(3),
            Err(Error::InvalidArgument(_))
        ));
    }

    #[test]
    fn reads_status() {
        let mut m = monitor(Fake::new().command(b"CA1502", b"CB150200000A0FA001"));
        assert_eq!(
            m.get_proof_of_play_status().unwrap(),
            ProofOfPlayStatus {
                error_status: 0,
                total_number: 10,
                maximum_number: 4000,
                current_status: 1,
            }
        );
    }

    #[test]
    fn reads_current_log() {
        assert_eq!(log_reply(b"01").len(), 50);
        let mut m = monitor(Fake::new().command(b"CA1501", &log_reply(b"01")));
        let item = m.get_proof_of_play_current().unwrap();
        assert_eq!(item.log_number, 5);
        assert_eq!(item.input, 0x11);
        assert_eq!(
            (item.signal_h_resolution, item.signal_v_resolution),
            (1920, 1080)
        );
        assert_eq!(item.picture_status, 1);
        assert_eq!((item.year, item.month, item.day), (2024, 3, 15));
        assert_eq!((item.hour, item.minute, item.second), (13, 45, 30));
    }

    #[test]
    fn helper_combines_date_and_time() {
        let mut m = monitor(Fake::new().command(b"CA150300050005", &log_reply(b"03")));
        let item = m.get_proof_of_play_number(5).unwrap();
        assert_eq!(
            item.date_time,
            ProofOfPlayDateTime {
                year: 2024,
                month: 3,
                day: 15,
                hour: 13,
                minute: 45,
                second: 30,
            }
        );
    }

    #[test]
    fn helper_rejects_an_impossible_date() {
        let mut reply = log_reply(b"01");
        // Month 13.
        reply[34..36].copy_from_slice(b"0D");
        let mut m = monitor(
            Fake::new()
                .command(b"CA1501", &reply)
                .command(b"CA1501", &reply),
        );
        assert!(matches!(
            m.get_proof_of_play_current_helper(),
            Err(Error::UnexpectedReply(_))
        ));
    }

    #[test]
    fn log_status_error_is_reported() {
        let mut reply = log_reply(b"01");
        reply[6..8].copy_from_slice(b"01");
        let mut m = monitor(Fake::new().command(b"CA1501", &reply));
        assert!(matches!(
            m.get_proof_of_play_current(),
            Err(Error::CommandStatus(1))
        ));
    }

    #[test]
    fn number_range_is_one_entry() {
        let mut m = monitor(Fake::new());
        assert!(matches!(
            m.get_proof_of_play_number_to_number(1, 2),
            Err(Error::InvalidArgument(_))
        ));
    }

    #[test]
    fn tile_matrix_profiles() {
        let mut m = monitor(
            Fake::new()
                .command(b"CA17000102020302", b"CB170000")
                .command(b"CA170101", b"CB1701000102020302")
                .command(b"CA170201", b"CB170200"),
        );
        let profile = TileMatrixProfile {
            profile_number: 1,
            h_monitors: 2,
            v_monitors: 2,
            position: 3,
            tile_comp: 2,
        };
        m.tile_matrix_profile_contents_write(&profile).unwrap();
        assert_eq!(m.tile_matrix_profile_contents_read(1).unwrap(), profile);
        m.tile_matrix_profile_write(1).unwrap();
        assert!(matches!(
            m.tile_matrix_profile_write(5),
            Err(Error::InvalidArgument(_))
        ));
        let bad = TileMatrixProfile {
            h_monitors: 11,
            ..profile
        };
        assert!(matches!(
            m.tile_matrix_profile_contents_write(&bad),
            Err(Error::InvalidArgument(_))
        ));
    }

    #[test]
    fn tile_matrix_write_status_error() {
        let mut m = monitor(Fake::new().command(b"CA170202", b"CB170201"));
        assert!(matches!(
            m.tile_matrix_profile_write(2),
            Err(Error::CommandStatus(1))
        ));
    }

    fn sample_profile() -> PipPbpProfile {
        PipPbpProfile {
            profile_number: 2,
            pip_pbp_mode: 1,
            picture1_input: 0x11,
            picture2_input: 0x0F,
            picture1_size: 3,
            picture2_h_position: 0x40,
            picture4_v_position: 0x7F,
            ..PipPbpProfile::default()
        }
    }

    fn profile_hex(p: &PipPbpProfile, with_reserved: bool) -> Vec<u8> {
        let fields = p.fields();
        let n = if with_reserved { 33 } else { 21 };
        std::iter::once(&p.profile_number)
            .chain(&fields[..n])
            .flat_map(|f| format!("{f:02X}").into_bytes())
            .collect()
    }

    #[test]
    fn writes_pip_profiles() {
        let p = sample_profile();
        let mut request = b"CA2000".to_vec();
        request.extend(profile_hex(&p, true));
        assert_eq!(request.len(), 6 + 68);
        let mut m = monitor(Fake::new().command(&request, b"CB200000"));
        m.pbp_pip_profile_contents_write(&p).unwrap();
    }

    #[test]
    fn reads_short_and_full_pip_profiles() {
        let mut p = sample_profile();
        let mut short = b"CB200100".to_vec();
        short.extend(profile_hex(&p, false));
        assert_eq!(short.len(), 52);
        p.reserved_22 = 9;
        let mut full = b"CB200100".to_vec();
        full.extend(profile_hex(&p, true));
        assert_eq!(full.len(), 76);
        let mut m = monitor(
            Fake::new()
                .command(b"CA200102", &short)
                .command(b"CA200102", &full)
                .command(b"CA200202", b"CB200200"),
        );
        assert_eq!(
            m.pbp_pip_profile_contents_read(2).unwrap(),
            sample_profile()
        );
        assert_eq!(m.pbp_pip_profile_contents_read(2).unwrap(), p);
        m.pbp_pip_profile_write(2).unwrap();
    }

    #[test]
    fn pip_profile_bad_length_is_unexpected() {
        let mut m = monitor(
            Fake::new()
                .command(b"CA200100", b"CB200100")
                .command(b"CA200100", b"CB200100"),
        );
        assert!(matches!(
            m.pbp_pip_profile_contents_read(0),
            Err(Error::UnexpectedReply(_))
        ));
    }
}
