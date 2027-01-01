//! HDMI-CEC display control: Anthias' policy over the
//! [cec-rs](https://github.com/Screenly-Labs/cec-rs) kernel-CEC crate.
//!
//! cec-rs owns the kernel interface: adapter discovery, claiming a
//! logical address, frames, acknowledgements and the ioctl timeout.
//! This module adds what is Anthias': the OSD name, fanning a command
//! out to every connected display and combining their answers, the
//! process-wide bus lock and its budgets, and failure reporting.
//!
//! The logical address stays claimed between commands (see
//! [`KeepClaim`]). While it is claimed the kernel answers the TV's
//! `<Give OSD Name>`, `<Give Physical Address>`, `<Give Device Vendor
//! ID>` and `<Get CEC Version>` itself, and claims it again and
//! re-announces this device after the TV cycles hot-plug detect, which
//! it does on every power-on. A TV that builds its source list by
//! asking (Samsung does) only learns the name "Anthias" this way.

use std::io;
use std::sync::{Arc, Condvar, Mutex};
use std::time::Duration;

pub use cec_rs::{Adapter, Frame};
use cec_rs::{Config, Delivery, KernelTransport, Session, Transport, UiCommand, sequence};

use crate::{DisplayControl, PowerStatus};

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

const TV: u8 = cec_rs::address::TV;
const AUDIO_SYSTEM: u8 = cec_rs::address::AUDIO_SYSTEM;

/// The remote-control keys Anthias exposes (`/api/v2/display/...`).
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
    pub fn command(self) -> UiCommand {
        match self {
            Self::ChannelUp => UiCommand::ChannelUp,
            Self::ChannelDown => UiCommand::ChannelDown,
            Self::VolumeUp => UiCommand::VolumeUp,
            Self::VolumeDown => UiCommand::VolumeDown,
            Self::Mute => UiCommand::Mute,
        }
    }

    #[must_use]
    pub fn ui_command(self) -> u8 {
        self.command().code()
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

impl Transmission {
    /// What Anthias reads from one delivery: no acknowledgement or no
    /// reply is no peer; a `<Feature Abort>` or an undefined status is
    /// an answer Anthias cannot use.
    fn from_delivery(delivery: &Delivery) -> Self {
        use cec_rs::PowerStatus as Cec;
        let status = match delivery.power_status() {
            Some(Cec::On) => PowerStatus::On,
            Some(Cec::Standby) => PowerStatus::Standby,
            Some(Cec::TransitionToOn | Cec::TransitionToStandby) => PowerStatus::Transitioning,
            Some(Cec::Other(_)) => PowerStatus::Unknown,
            None if delivery.reply().is_some_and(|reply| reply.len() >= 2) => PowerStatus::Unknown,
            None => PowerStatus::NoPeer,
        };
        Self {
            acknowledged: delivery.is_acknowledged(),
            status,
        }
    }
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
        let frame = Frame::give_device_power_status(TV);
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
    /// input "Anthias" (see `cec_rs::sequence::power_on`). Its outcome
    /// does not decide the command's.
    fn power_frames(on: bool) -> Vec<Frame> {
        if on {
            sequence::power_on(OSD_NAME)
        } else {
            vec![Frame::standby(TV)]
        }
    }

    /// One Touch Play: wake the TV, then broadcast `<Active Source>`
    /// with this adapter's physical address so the TV switches to the
    /// HDMI input Anthias is on, and name the input. A broadcast has no
    /// acknowledgement; a clean transmit means no device rejected it.
    fn input_frames(physical_address: u16) -> Vec<Frame> {
        sequence::one_touch_play(physical_address, OSD_NAME)
    }

    fn key_frames(destination: u8, key: RemoteKey) -> Vec<Frame> {
        sequence::key_press(destination, key.command())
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

    /// Claims a logical address as Anthias on the adapter at `node` and
    /// sends nothing else. Claiming makes the kernel broadcast
    /// `<Report Physical Address>`, and from then on it answers the
    /// TV's name and address queries (see [`KeepClaim`]). The viewer
    /// calls it for each adapter that gains a link, so the TV can name
    /// this input before any command has been sent.
    ///
    /// One adapter at a time, so retrying one that fails does not clear
    /// and re-claim the others while a TV may be asking them. `false`
    /// when the claim failed, or `node` is not a live adapter.
    ///
    /// # Errors
    /// `Busy` when another process holds the bus, `Stalled` when the
    /// adapter's ioctl timed out.
    pub fn announce(&mut self, node: &str) -> Result<bool, CecError> {
        let Some(adapter) = self.live().into_iter().find(|a| a.node == node) else {
            return Ok(false);
        };
        let bus = BusGuard::acquire()?;
        let (claimed, stalled) = self.send(&bus, &adapter, "announce", Vec::new(), 0);
        if stalled {
            return Err(CecError::Stalled {
                node: adapter.node,
                acknowledged: 0,
                skipped: 0,
            });
        }
        Ok(claimed)
    }
}

/// Every adapter that answered its probe, with or without a display.
#[must_use]
pub fn adapters() -> Vec<Adapter> {
    cec_rs::adapters()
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

/// The kernel adapter, with the logical address left claimed when the
/// [`Session`] ends.
///
/// cec-rs gives the address back when a session drops. Anthias' used to
/// last only for the frames of one command, so the TV's own
/// `<Give OSD Name>`, which a Samsung sends after every power-on once
/// hot-plug detect settles, seconds after `<Image View On>`, went
/// unanswered and the input kept its generic "HDMI" label. The kernel
/// keeps a configured address after the file is closed, answers the core
/// queries for it, and claims it again whenever the physical address
/// comes back. The next command's claim replaces it (cec-rs clears
/// whatever is configured first), so nothing accumulates.
struct KeepClaim<T>(T);

impl<T: Transport> Transport for KeepClaim<T> {
    fn claim(&mut self, config: &Config) -> io::Result<u8> {
        self.0.claim(config)
    }

    fn transmit(
        &mut self,
        initiator: u8,
        frame: &Frame,
        reply_timeout: Duration,
    ) -> io::Result<Delivery> {
        self.0.transmit(initiator, frame, reply_timeout)
    }

    fn physical_address(&mut self) -> io::Result<u16> {
        self.0.physical_address()
    }

    /// Deliberately keeps the address: see the type's documentation.
    fn release(&mut self) {}
}

/// Opens the adapter, claims a logical address as Anthias and sends
/// `frames`, all on a worker bounded by `OPERATION_TIMEOUT` that keeps
/// the bus reserved until the kernel returns, even after a timeout. The
/// address stays claimed afterwards ([`KeepClaim`]).
fn transmit(bus: &Arc<BusGuard>, node: &str, frames: Vec<Frame>) -> io::Result<Vec<Transmission>> {
    let node = node.to_owned();
    cec_rs::with_timeout(OPERATION_TIMEOUT, Arc::clone(bus), move || {
        let name = String::from_utf8_lossy(OSD_NAME).into_owned();
        let transport = KeepClaim(KernelTransport::open(&node)?);
        let mut session = Session::new(transport, Config::new(name))?;
        Ok(session
            .transmit(&frames)?
            .iter()
            .map(Transmission::from_delivery)
            .collect())
    })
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
    use cec_rs::address::BROADCAST;
    use cec_rs::opcode::{
        ACTIVE_SOURCE, IMAGE_VIEW_ON, SET_OSD_NAME, STANDBY, USER_CONTROL_PRESSED,
        USER_CONTROL_RELEASED,
    };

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
        let error = cec_rs::with_timeout(Duration::from_millis(20), Arc::clone(&bus), move || {
            let _ = block.recv();
            Ok(())
        })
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

        let error = cec_rs::with_timeout(Duration::from_secs(1), Arc::clone(&bus), || {
            Err::<(), _>(io::ErrorKind::PermissionDenied.into())
        })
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
        let name = String::from_utf8_lossy(OSD_NAME).into_owned();
        assert!(Config::new(name).validate().is_ok());
    }

    #[test]
    fn reads_deliveries_as_before_the_extraction() {
        use cec_rs::{rx_status, tx_status};
        let read = |tx, rx, reply: &[u8]| {
            let t = Transmission::from_delivery(&Delivery::new(tx, rx, reply));
            (t.acknowledged, t.status)
        };
        let (ok, rx_ok) = (tx_status::OK, rx_status::OK);
        for (code, state) in [
            (0, PowerStatus::On),
            (1, PowerStatus::Standby),
            (2, PowerStatus::Transitioning),
            (3, PowerStatus::Transitioning),
            (4, PowerStatus::Unknown),
        ] {
            assert_eq!(read(ok, rx_ok, &[0x90, code]), (true, state));
        }
        // No reply, or a reply without its operand: no peer.
        assert_eq!(read(ok, 0, &[]), (true, PowerStatus::NoPeer));
        assert_eq!(read(ok, rx_ok, &[0x90]), (true, PowerStatus::NoPeer));
        // <Feature Abort> for the request: an answer, but not a status.
        let abort = rx_ok | rx_status::FEATURE_ABORT;
        assert_eq!(
            read(ok, abort, &[0x00, 0x8f, 0x04]),
            (true, PowerStatus::Unknown)
        );
        // Not acknowledged: whatever is in the buffer is ignored.
        assert_eq!(
            read(tx_status::NACK, rx_ok, &[0x90, 0]),
            (false, PowerStatus::NoPeer)
        );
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
    fn announce_claims_on_one_adapter_and_sends_nothing() {
        let _exclusive = BUS_TEST
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let mut cec = Cec {
            adapters: || {
                vec![
                    adapter("hdmi0", 0x1000),
                    adapter("broken", 0x2000),
                    adapter("offline", 0xffff),
                ]
            },
            transmit: |_, node, frames| {
                assert!(frames.is_empty(), "announcing is the claim alone");
                assert_ne!(node, "offline", "no link, nothing to claim on");
                match node {
                    "broken" => Err(io::ErrorKind::PermissionDenied.into()),
                    "stalled" => Err(io::ErrorKind::TimedOut.into()),
                    _ => Ok(Vec::new()),
                }
            },
            report_failure: |operation, node, _| {
                assert_eq!(operation, "announce");
                assert!(matches!(node, "broken" | "stalled"));
            },
        };
        assert!(cec.announce("hdmi0").unwrap());
        assert!(!cec.announce("broken").unwrap());
        assert!(!cec.announce("offline").unwrap());
        assert!(!cec.announce("missing").unwrap());
        cec.adapters = || vec![adapter("stalled", 0x1000)];
        assert!(matches!(
            cec.announce("stalled"),
            Err(CecError::Stalled { .. })
        ));
    }

    #[test]
    fn the_claim_outlives_the_session() {
        use cec_rs::MockTransport;
        // Control: a plain session gives the address back when it ends.
        let session = Session::new(MockTransport::new(), Config::new("Anthias")).unwrap();
        assert!(session.close().released());
        // Anthias' keeps it, so the kernel goes on answering for it.
        let session =
            Session::new(KeepClaim(MockTransport::new()), Config::new("Anthias")).unwrap();
        assert!(!session.close().0.released());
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
