//! HDMI-CEC display control fans out across all live kernel adapters.

use std::io;
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::Duration;

use crate::{DisplayControl, PowerStatus};

#[cfg(target_os = "linux")]
mod linux;

const LOCK_WAIT: Duration = Duration::from_secs(2);
const OPERATION_TIMEOUT: Duration = Duration::from_secs(5);
pub const MAX_OPERATION_SECONDS: u64 = LOCK_WAIT.as_secs() + 2 * OPERATION_TIMEOUT.as_secs();

/// Adapter scans can run concurrently. Claiming and clearing addresses is exclusive.
static BUS: (Mutex<bool>, Condvar) = (Mutex::new(false), Condvar::new());

#[derive(Debug)]
pub struct Busy;

/// Why a CEC operation did not complete.
#[derive(Debug, PartialEq, Eq)]
pub enum CecError {
    /// Another process holds the bus: nothing was sent.
    Busy,
    /// An adapter's ioctl timed out, which wedges the adapter for the
    /// rest of the operation, so the remaining adapters were skipped.
    /// A power command is not complete and must be retried.
    Stalled {
        node: String,
        acknowledged: usize,
        skipped: usize,
    },
}

impl From<Busy> for CecError {
    fn from(_: Busy) -> Self {
        Self::Busy
    }
}

impl std::fmt::Display for CecError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Busy => f.write_str("CEC bus busy; command not sent"),
            Self::Stalled {
                node,
                acknowledged,
                skipped,
            } => write!(
                f,
                "CEC transmit on {node} timed out ({acknowledged} display(s) \
                 acknowledged, {skipped} not reached)"
            ),
        }
    }
}

/// The name the TV shows for this device in its source list.
pub const OSD_NAME: &[u8] = b"Anthias";

const TV: u8 = 0x0;
const AUDIO_SYSTEM: u8 = 0x5;
const BROADCAST: u8 = 0xf;

const IMAGE_VIEW_ON: u8 = 0x04;
const STANDBY: u8 = 0x36;
const USER_CONTROL_PRESSED: u8 = 0x44;
const USER_CONTROL_RELEASED: u8 = 0x45;
const SET_OSD_NAME: u8 = 0x47;
const ACTIVE_SOURCE: u8 = 0x82;
const GIVE_DEVICE_POWER_STATUS: u8 = 0x8f;
const REPORT_POWER_STATUS: u8 = 0x90;

/// A remote-control key sent with `<User Control Pressed>` (CEC 1.4
/// table 27).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RemoteKey {
    VolumeUp,
    VolumeDown,
    /// Toggles mute: CEC 1.4 has no separate mute and unmute keys that
    /// TVs honour reliably.
    Mute,
    /// Steps the TV's own tuner. Only meaningful while the TV shows a
    /// broadcast input; on an HDMI input most TVs ignore it.
    ChannelUp,
    ChannelDown,
}

impl RemoteKey {
    #[must_use]
    pub fn ui_command(self) -> u8 {
        match self {
            Self::ChannelUp => 0x30,
            Self::ChannelDown => 0x31,
            Self::VolumeUp => 0x41,
            Self::VolumeDown => 0x42,
            Self::Mute => 0x43,
        }
    }

    #[must_use]
    pub fn parse(name: &str) -> Option<Self> {
        match name {
            "volume_up" => Some(Self::VolumeUp),
            "volume_down" => Some(Self::VolumeDown),
            "mute" => Some(Self::Mute),
            "channel_up" => Some(Self::ChannelUp),
            "channel_down" => Some(Self::ChannelDown),
            _ => None,
        }
    }

    /// Volume belongs to the audio system when there is one: with
    /// System Audio Mode on, a soundbar or AV receiver owns it and the
    /// TV may ignore the key. Channels belong to the TV's tuner.
    fn prefers_audio_system(self) -> bool {
        matches!(self, Self::VolumeUp | Self::VolumeDown | Self::Mute)
    }
}

/// One directed CEC message.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Frame {
    pub destination: u8,
    pub opcode: u8,
    /// At most 14 bytes: a CEC message is 16 bytes including the
    /// header and the opcode.
    pub operands: Vec<u8>,
    /// Opcode of the reply to wait for, or 0 for none.
    pub reply: u8,
}

impl Frame {
    fn new(destination: u8, opcode: u8, operands: &[u8]) -> Self {
        Self {
            destination,
            opcode,
            operands: operands.to_vec(),
            reply: 0,
        }
    }
}

/// Sends the frames in order under one logical-address claim. Returns
/// one result per frame sent; frames after the first failed transmit
/// are not sent and have no entry. An error means nothing was sent, or
/// a transmit timed out (which callers treat as a stall).
type Transmit = fn(&Arc<BusGuard>, &str, Vec<Frame>) -> io::Result<Vec<Transmission>>;
type ReportFailure = fn(&str, &str, &io::Error);

pub struct Cec {
    adapters: fn() -> Vec<Adapter>,
    transmit: Transmit,
    report_failure: ReportFailure,
}

struct Transmission {
    acknowledged: bool,
    status: PowerStatus,
}

impl Cec {
    #[must_use]
    pub fn new(report_failure: ReportFailure) -> Self {
        Self {
            adapters,
            transmit,
            report_failure,
        }
    }

    /// The adapter's power status, and whether it stalled: a timed-out
    /// ioctl worker still holds the bus and its adapter, so the fan-out
    /// must stop rather than start the next adapter alongside it.
    fn query(&self, bus: &Arc<BusGuard>, adapter: &Adapter) -> (PowerStatus, bool) {
        let frame = Frame {
            reply: REPORT_POWER_STATUS,
            ..Frame::new(TV, GIVE_DEVICE_POWER_STATUS, &[])
        };
        match (self.transmit)(bus, &adapter.node, vec![frame]) {
            Ok(sent) => (
                sent.first()
                    .map_or(PowerStatus::NoPeer, |message| message.status),
                false,
            ),
            Err(err) => {
                (self.report_failure)("query", &adapter.node, &err);
                (PowerStatus::Error, err.kind() == io::ErrorKind::TimedOut)
            }
        }
    }

    /// Sends `frames` to one adapter. Returns whether the first
    /// `required` frames were all acknowledged (later ones are best
    /// effort), and whether the adapter stalled (see `query`).
    fn send(
        &self,
        bus: &Arc<BusGuard>,
        adapter: &Adapter,
        operation: &str,
        frames: Vec<Frame>,
        required: usize,
    ) -> (bool, bool) {
        match (self.transmit)(bus, &adapter.node, frames) {
            Ok(sent) => (
                sent.len() >= required && sent[..required].iter().all(|m| m.acknowledged),
                false,
            ),
            Err(err) => {
                (self.report_failure)(operation, &adapter.node, &err);
                (false, err.kind() == io::ErrorKind::TimedOut)
            }
        }
    }

    /// Power on also announces the OSD name, so the TV labels this
    /// input "Anthias". The kernel answers `<Give OSD Name>` itself,
    /// but only while the logical address is claimed, which is for the
    /// few milliseconds of each command; a TV that asks later gets no
    /// answer. Sending `<Set OSD Name>` unprompted covers that. Its
    /// outcome does not decide the command's.
    fn power_frames(on: bool) -> Vec<Frame> {
        if on {
            vec![
                Frame::new(TV, IMAGE_VIEW_ON, &[]),
                Frame::new(TV, SET_OSD_NAME, OSD_NAME),
            ]
        } else {
            vec![Frame::new(TV, STANDBY, &[])]
        }
    }

    /// One Touch Play: wake the TV, then broadcast `<Active Source>`
    /// with this adapter's physical address so the TV switches to the
    /// HDMI input Anthias is on, and name the input. A broadcast has no
    /// acknowledgement; a clean transmit means no device rejected it.
    fn input_frames(physical_address: u16) -> Vec<Frame> {
        vec![
            Frame::new(TV, IMAGE_VIEW_ON, &[]),
            Frame::new(BROADCAST, ACTIVE_SOURCE, &physical_address.to_be_bytes()),
            Frame::new(TV, SET_OSD_NAME, OSD_NAME),
        ]
    }

    fn key_frames(destination: u8, key: RemoteKey) -> Vec<Frame> {
        vec![
            Frame::new(destination, USER_CONTROL_PRESSED, &[key.ui_command()]),
            Frame::new(destination, USER_CONTROL_RELEASED, &[]),
        ]
    }

    /// Volume keys go to the audio system (logical address 5) when one
    /// acknowledges, otherwise to the TV; channel keys go to the TV.
    fn remote_key(&self, bus: &Arc<BusGuard>, adapter: &Adapter, key: RemoteKey) -> (bool, bool) {
        if key.prefers_audio_system() {
            let (acked, stalled) =
                self.send(bus, adapter, "key", Self::key_frames(AUDIO_SYSTEM, key), 1);
            if acked || stalled {
                return (acked, stalled);
            }
        }
        self.send(bus, adapter, "key", Self::key_frames(TV, key), 1)
    }

    fn live(&self) -> Vec<Adapter> {
        (self.adapters)()
            .into_iter()
            .filter(|a| a.has_link() && a.can_transmit())
            .collect()
    }

    /// Runs `command` on every live adapter. Returns `(acknowledged,
    /// attempted)`.
    fn fan_out(
        &self,
        command: impl Fn(&Arc<BusGuard>, &Adapter) -> (bool, bool),
    ) -> Result<(usize, usize), CecError> {
        let live = self.live();
        if live.is_empty() {
            return Ok((0, 0));
        }
        let bus = BusGuard::acquire()?;
        let mut acknowledged = 0;
        for (index, adapter) in live.iter().enumerate() {
            let (acked, stalled) = command(&bus, adapter);
            acknowledged += usize::from(acked);
            if stalled {
                // Not a result to report as delivered: the scheduler
                // would latch it and leave the skipped displays in the
                // wrong state until the next transition.
                return Err(CecError::Stalled {
                    node: adapter.node.clone(),
                    acknowledged,
                    skipped: live.len() - index - 1,
                });
            }
        }
        Ok((acknowledged, live.len()))
    }

    /// Presses and releases a remote key on every live adapter.
    /// Returns `(acknowledged, attempted)`.
    ///
    /// # Errors
    /// `Busy` when another process holds the bus, `Stalled` when an
    /// adapter timed out and the rest were skipped.
    pub fn press(&mut self, key: RemoteKey) -> Result<(usize, usize), CecError> {
        self.fan_out(|bus, adapter| self.remote_key(bus, adapter, key))
    }

    /// Switches every live display to the Anthias input, turning it on
    /// first. Returns `(acknowledged, attempted)`: a display counts
    /// when it acknowledged `<Image View On>` and `<Active Source>` went
    /// out cleanly.
    ///
    /// # Errors
    /// As `press`.
    pub fn switch_input(&mut self) -> Result<(usize, usize), CecError> {
        self.fan_out(|bus, adapter| {
            let frames = Self::input_frames(adapter.physical_address);
            self.send(bus, adapter, "input", frames, 2)
        })
    }
}

#[derive(Debug)]
pub struct Adapter {
    pub node: String,
    pub driver: String,
    pub name: String,
    pub capabilities: u32,
    pub physical_address: u16,
    pub drm_card: Option<u32>,
    pub drm_connector_id: Option<u32>,
}

impl Adapter {
    #[must_use]
    pub fn has_link(&self) -> bool {
        self.physical_address != 0xffff
    }

    #[must_use]
    pub fn can_transmit(&self) -> bool {
        self.capabilities & 0x004 != 0
    }
}

#[must_use]
pub fn adapters() -> Vec<Adapter> {
    #[cfg(target_os = "linux")]
    return linux::adapters();
    #[cfg(not(target_os = "linux"))]
    Vec::new()
}

struct BusGuard;

impl BusGuard {
    fn acquire() -> Result<Arc<Self>, Busy> {
        let (lock, ready) = &BUS;
        let held = lock
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let (mut held, _) = ready
            .wait_timeout_while(held, LOCK_WAIT, |held| *held)
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if *held {
            return Err(Busy);
        }
        *held = true;
        Ok(Arc::new(Self))
    }
}

impl Drop for BusGuard {
    fn drop(&mut self) {
        let (lock, ready) = &BUS;
        *lock
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner) = false;
        ready.notify_one();
    }
}

fn bounded<T: Send + 'static>(
    bus: &Arc<BusGuard>,
    op: impl FnOnce() -> io::Result<T> + Send + 'static,
    timeout: Duration,
) -> io::Result<T> {
    let (tx, rx) = std::sync::mpsc::channel();
    // The worker owns its fd and keeps the bus reserved even if the caller times out.
    let bus = Arc::clone(bus);
    thread::Builder::new()
        .name("cec-ioctl".into())
        .spawn(move || {
            let result = op();
            drop(bus);
            let _ = tx.send(result);
        })?;
    match rx.recv_timeout(timeout) {
        Ok(result) => result,
        Err(std::sync::mpsc::RecvTimeoutError::Timeout) => Err(io::Error::new(
            io::ErrorKind::TimedOut,
            "CEC operation exceeded its timeout",
        )),
        Err(err) => Err(io::Error::other(err)),
    }
}

#[cfg(target_os = "linux")]
fn transmit(bus: &Arc<BusGuard>, node: &str, frames: Vec<Frame>) -> io::Result<Vec<Transmission>> {
    let node = node.to_owned();
    bounded(
        bus,
        move || {
            Ok(linux::transmit(&node, &frames)?
                .iter()
                .map(|message| Transmission {
                    acknowledged: message.acknowledged(),
                    status: message.power_status(),
                })
                .collect())
        },
        OPERATION_TIMEOUT,
    )
}

#[cfg(not(target_os = "linux"))]
fn transmit(
    _bus: &Arc<BusGuard>,
    _node: &str,
    _frames: Vec<Frame>,
) -> io::Result<Vec<Transmission>> {
    Err(io::ErrorKind::Unsupported.into())
}

fn aggregate(results: impl IntoIterator<Item = PowerStatus>) -> PowerStatus {
    use PowerStatus::{Error, NoPeer, On, Standby, Transitioning, Unknown};
    let mut answer = None;
    let mut failed = false;
    for state in results {
        match state {
            On | Standby if answer.is_none() || answer == Some(state) => answer = Some(state),
            On | Standby | Transitioning => answer = Some(Unknown),
            Error => failed = true,
            _ => {}
        }
    }
    answer.unwrap_or(if failed { Error } else { NoPeer })
}

impl DisplayControl for Cec {
    type Error = CecError;

    fn power_status(&mut self) -> Result<PowerStatus, CecError> {
        let adapters = (self.adapters)();
        if adapters.is_empty() {
            return Ok(PowerStatus::NoAdapter);
        }
        let live: Vec<_> = adapters
            .into_iter()
            .filter(|a| a.has_link() && a.can_transmit())
            .collect();
        if live.is_empty() {
            return Ok(PowerStatus::NoLink);
        }
        let bus = BusGuard::acquire()?;
        let mut states = Vec::with_capacity(live.len());
        for adapter in &live {
            let (state, stalled) = self.query(&bus, adapter);
            states.push(state);
            if stalled {
                break;
            }
        }
        Ok(aggregate(states))
    }

    fn set_power(&mut self, on: bool) -> Result<(usize, usize), CecError> {
        self.fan_out(|bus, adapter| self.send(bus, adapter, "command", Self::power_frames(on), 1))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    // Keep tests that exercise the process-wide CEC reservation exclusive.
    static BUS_TEST: Mutex<()> = Mutex::new(());

    #[test]
    fn conservatively_aggregates_all_display_replies() {
        use PowerStatus::{Error, NoPeer, On, Standby, Transitioning, Unknown};
        for (states, expected) in [
            (&[On, Error, NoPeer][..], On),
            (&[Standby, Standby][..], Standby),
            (&[On, Standby][..], Unknown),
            (&[Transitioning][..], Unknown),
            (&[On, Transitioning][..], Unknown),
            (&[NoPeer, Unknown][..], NoPeer),
            (&[NoPeer, Error][..], Error),
        ] {
            assert_eq!(aggregate(states.iter().copied()), expected);
        }
    }

    fn adapter(node: &str, physical_address: u16) -> Adapter {
        Adapter {
            node: node.into(),
            driver: String::new(),
            name: String::new(),
            capabilities: 4,
            physical_address,
            drm_card: None,
            drm_connector_id: None,
        }
    }

    #[test]
    fn a_failed_port_does_not_stop_fan_out() {
        let _exclusive = BUS_TEST
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let mut cec = Cec {
            adapters: || {
                vec![
                    adapter("broken", 0x1000),
                    adapter("working", 0x2000),
                    adapter("offline", 0xffff),
                ]
            },
            transmit: |_, node, frames| {
                assert_eq!(frames.len(), 1);
                let frame = &frames[0];
                assert_eq!(frame.opcode, if frame.reply == 0 { 0x36 } else { 0x8f });
                match node {
                    "broken" => Err(io::ErrorKind::PermissionDenied.into()),
                    "working" => Ok(vec![Transmission {
                        acknowledged: true,
                        status: PowerStatus::On,
                    }]),
                    other => panic!("unexpected adapter: {other}"),
                }
            },
            report_failure: |_, node, error| {
                assert_eq!(node, "broken");
                assert_eq!(error.kind(), io::ErrorKind::PermissionDenied);
            },
        };
        assert_eq!(cec.set_power(false).unwrap(), (1, 2));
        assert_eq!(cec.power_status().unwrap(), PowerStatus::On);
    }

    #[test]
    fn a_stalled_port_stops_fan_out() {
        let _exclusive = BUS_TEST
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let mut cec = Cec {
            adapters: || vec![adapter("stalled", 0x1000), adapter("next", 0x2000)],
            transmit: |_, node, _| match node {
                "stalled" => Err(io::ErrorKind::TimedOut.into()),
                other => panic!("{other} started while the stalled ioctl held the bus"),
            },
            report_failure: |_, node, error| {
                assert_eq!(node, "stalled");
                assert_eq!(error.kind(), io::ErrorKind::TimedOut);
            },
        };
        assert_eq!(
            cec.set_power(true).unwrap_err(),
            CecError::Stalled {
                node: "stalled".into(),
                acknowledged: 0,
                skipped: 1,
            }
        );
        assert_eq!(cec.power_status().unwrap(), PowerStatus::Error);
    }

    #[test]
    fn a_stall_after_an_acknowledgement_still_fails_the_command() {
        let _exclusive = BUS_TEST
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let mut cec = Cec {
            adapters: || {
                vec![
                    adapter("first", 0x1000),
                    adapter("stalled", 0x2000),
                    adapter("skipped", 0x3000),
                ]
            },
            transmit: |_, node, _| match node {
                "first" => Ok(vec![Transmission {
                    acknowledged: true,
                    status: PowerStatus::Unknown,
                }]),
                "stalled" => Err(io::ErrorKind::TimedOut.into()),
                other => panic!("{other} started after a stall"),
            },
            report_failure: |_, _, _| {},
        };
        let err = cec.set_power(false).unwrap_err();
        assert_eq!(
            err,
            CecError::Stalled {
                node: "stalled".into(),
                acknowledged: 1,
                skipped: 1,
            }
        );
        assert!(err.to_string().contains("1 not reached"));
    }

    #[test]
    fn a_held_bus_is_busy_for_queries_too() {
        let _exclusive = BUS_TEST
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let held = BusGuard::acquire().unwrap();
        let mut cec = Cec {
            adapters: || vec![adapter("port", 0x1000)],
            transmit: |_, _, _| panic!("nothing is sent while the bus is held"),
            report_failure: |_, _, _| {},
        };
        assert_eq!(cec.power_status().unwrap_err(), CecError::Busy);
        assert_eq!(cec.set_power(true).unwrap_err(), CecError::Busy);
        drop(held);
    }

    #[test]
    fn bounds_driver_calls_and_preserves_errors() {
        let _exclusive = BUS_TEST
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let bus = BusGuard::acquire().unwrap();
        let (release, block) = std::sync::mpsc::channel::<()>();
        let error = bounded(
            &bus,
            move || {
                let _ = block.recv();
                Ok(())
            },
            Duration::from_millis(20),
        )
        .unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::TimedOut);
        drop(bus);
        assert!(*BUS.0.lock().unwrap());
        let mut cec = Cec {
            adapters: || vec![adapter("offline", 0xffff)],
            transmit: |_, _, _| panic!("offline adapter cannot transmit"),
            report_failure: |_, _, _| {},
        };
        assert_eq!(cec.set_power(true).unwrap(), (0, 0));
        assert_eq!(cec.power_status().unwrap(), PowerStatus::NoLink);
        let _ = release.send(());
        let bus = BusGuard::acquire().unwrap();

        let error = bounded(
            &bus,
            || Err::<(), _>(io::ErrorKind::PermissionDenied.into()),
            Duration::from_secs(1),
        )
        .unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::PermissionDenied);
    }

    fn ack(acknowledged: bool) -> Transmission {
        Transmission {
            acknowledged,
            status: PowerStatus::Unknown,
        }
    }

    #[test]
    fn power_on_announces_the_osd_name_in_the_same_session() {
        let _exclusive = BUS_TEST
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let mut cec = Cec {
            adapters: || vec![adapter("port", 0x1000)],
            transmit: |_, _, frames| {
                let on = frames[0].opcode == IMAGE_VIEW_ON;
                if on {
                    assert_eq!(
                        frames,
                        [
                            Frame::new(TV, IMAGE_VIEW_ON, &[]),
                            Frame::new(TV, SET_OSD_NAME, b"Anthias"),
                        ]
                    );
                    // The name was refused; the power command still counts.
                    return Ok(vec![ack(true), ack(false)]);
                }
                assert_eq!(frames, [Frame::new(TV, STANDBY, &[])]);
                Ok(vec![ack(true)])
            },
            report_failure: |_, _, _| panic!("no failure expected"),
        };
        assert_eq!(cec.set_power(true).unwrap(), (1, 1));
        assert_eq!(cec.set_power(false).unwrap(), (1, 1));
    }

    #[test]
    fn osd_name_fits_a_cec_message_and_the_address_request() {
        assert!(OSD_NAME.len() <= 14);
    }

    #[test]
    fn parses_remote_keys() {
        for (name, command) in [
            ("volume_up", 0x41),
            ("volume_down", 0x42),
            ("mute", 0x43),
            ("channel_up", 0x30),
            ("channel_down", 0x31),
        ] {
            assert_eq!(
                RemoteKey::parse(name).map(RemoteKey::ui_command),
                Some(command)
            );
        }
        assert_eq!(RemoteKey::parse("up"), None);
    }

    #[test]
    fn channel_keys_go_straight_to_the_tv() {
        let _exclusive = BUS_TEST
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let mut cec = Cec {
            adapters: || vec![adapter("port", 0x1000)],
            transmit: |_, _, frames| {
                assert_eq!(
                    frames,
                    [
                        Frame::new(TV, USER_CONTROL_PRESSED, &[0x30]),
                        Frame::new(TV, USER_CONTROL_RELEASED, &[]),
                    ]
                );
                Ok(vec![ack(true), ack(true)])
            },
            report_failure: |_, _, _| panic!("no failure expected"),
        };
        assert_eq!(cec.press(RemoteKey::ChannelUp).unwrap(), (1, 1));
    }

    #[test]
    fn volume_prefers_the_audio_system_and_falls_back_to_the_tv() {
        static SENT: Mutex<Vec<(String, u8)>> = Mutex::new(Vec::new());
        let _exclusive = BUS_TEST
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        SENT.lock().unwrap().clear();
        let mut cec = Cec {
            adapters: || {
                vec![
                    adapter("soundbar", 0x1000),
                    adapter("tv-only", 0x2000),
                    adapter("silent", 0x3000),
                ]
            },
            transmit: |_, node, frames| {
                let destination = frames[0].destination;
                assert_eq!(
                    frames,
                    [
                        Frame::new(destination, USER_CONTROL_PRESSED, &[0x42]),
                        Frame::new(destination, USER_CONTROL_RELEASED, &[]),
                    ]
                );
                SENT.lock().unwrap().push((node.to_owned(), destination));
                let acked = match node {
                    "soundbar" => true,
                    "tv-only" => destination == TV,
                    _ => false,
                };
                Ok(vec![ack(acked), ack(acked)])
            },
            report_failure: |_, _, _| panic!("no failure expected"),
        };
        assert_eq!(cec.press(RemoteKey::VolumeDown).unwrap(), (2, 3));
        let sent: Vec<_> = SENT
            .lock()
            .unwrap()
            .iter()
            .map(|(node, dest)| (node.clone(), *dest))
            .collect();
        assert_eq!(
            sent,
            [
                ("soundbar".into(), AUDIO_SYSTEM),
                ("tv-only".into(), AUDIO_SYSTEM),
                ("tv-only".into(), TV),
                ("silent".into(), AUDIO_SYSTEM),
                ("silent".into(), TV),
            ]
        );
    }

    #[test]
    fn a_stalled_volume_key_is_not_retried_on_the_tv() {
        let _exclusive = BUS_TEST
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let mut cec = Cec {
            adapters: || vec![adapter("stalled", 0x1000), adapter("next", 0x2000)],
            transmit: |_, node, frames| {
                assert_eq!((node, frames[0].destination), ("stalled", AUDIO_SYSTEM));
                Err(io::ErrorKind::TimedOut.into())
            },
            report_failure: |operation, _, _| assert_eq!(operation, "key"),
        };
        assert_eq!(
            cec.press(RemoteKey::Mute).unwrap_err(),
            CecError::Stalled {
                node: "stalled".into(),
                acknowledged: 0,
                skipped: 1,
            }
        );
    }

    #[test]
    fn switch_input_wakes_the_tv_and_claims_the_input() {
        let _exclusive = BUS_TEST
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let mut cec = Cec {
            adapters: || vec![adapter("hdmi0", 0x1000), adapter("hdmi1", 0x2100)],
            transmit: |_, node, frames| {
                let address: &[u8] = if node == "hdmi0" {
                    &[0x10, 0x00]
                } else {
                    &[0x21, 0x00]
                };
                assert_eq!(
                    frames,
                    [
                        Frame::new(TV, IMAGE_VIEW_ON, &[]),
                        Frame::new(BROADCAST, ACTIVE_SOURCE, address),
                        Frame::new(TV, SET_OSD_NAME, OSD_NAME),
                    ]
                );
                Ok(vec![ack(true), ack(true), ack(false)])
            },
            report_failure: |_, _, _| panic!("no failure expected"),
        };
        // The refused name does not fail the switch.
        assert_eq!(cec.switch_input().unwrap(), (2, 2));
    }

    #[test]
    fn switch_input_needs_the_tv_and_the_broadcast() {
        let _exclusive = BUS_TEST
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let mut cec = Cec {
            adapters: || {
                vec![
                    adapter("no-tv", 0x1000),
                    adapter("rejected", 0x2000),
                    adapter("cut-short", 0x3000),
                    adapter("ok", 0x4000),
                ]
            },
            transmit: |_, node, _| {
                Ok(match node {
                    "no-tv" => vec![ack(false), ack(true), ack(false)],
                    "rejected" => vec![ack(true), ack(false), ack(true)],
                    // The broadcast's ioctl failed, so it has no entry.
                    "cut-short" => vec![ack(true)],
                    _ => vec![ack(true), ack(true), ack(true)],
                })
            },
            report_failure: |_, _, _| panic!("no failure expected"),
        };
        assert_eq!(cec.switch_input().unwrap(), (1, 4));
    }
}
