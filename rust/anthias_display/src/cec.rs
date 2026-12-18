//! HDMI-CEC power control fans out across all live kernel adapters.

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

type Transmit = fn(&Arc<BusGuard>, &str, u8, u8) -> io::Result<Transmission>;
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
        match (self.transmit)(bus, &adapter.node, 0x8f, 0x90) {
            Ok(message) => (message.status, false),
            Err(err) => {
                (self.report_failure)("query", &adapter.node, &err);
                (PowerStatus::Error, err.kind() == io::ErrorKind::TimedOut)
            }
        }
    }

    /// Whether the adapter's display acknowledged, and whether it
    /// stalled (see `query`).
    fn command(&self, bus: &Arc<BusGuard>, adapter: &Adapter, on: bool) -> (bool, bool) {
        match (self.transmit)(bus, &adapter.node, if on { 0x04 } else { 0x36 }, 0) {
            Ok(message) => (message.acknowledged, false),
            Err(err) => {
                (self.report_failure)("command", &adapter.node, &err);
                (false, err.kind() == io::ErrorKind::TimedOut)
            }
        }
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
fn transmit(bus: &Arc<BusGuard>, node: &str, opcode: u8, reply: u8) -> io::Result<Transmission> {
    let node = node.to_owned();
    bounded(
        bus,
        move || {
            let message = linux::transmit(&node, opcode, reply)?;
            Ok(Transmission {
                acknowledged: message.acknowledged(),
                status: message.power_status(),
            })
        },
        OPERATION_TIMEOUT,
    )
}

#[cfg(not(target_os = "linux"))]
fn transmit(
    _bus: &Arc<BusGuard>,
    _node: &str,
    _opcode: u8,
    _reply: u8,
) -> io::Result<Transmission> {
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
        let live: Vec<_> = (self.adapters)()
            .into_iter()
            .filter(|a| a.has_link() && a.can_transmit())
            .collect();
        if live.is_empty() {
            return Ok((0, 0));
        }
        let bus = BusGuard::acquire()?;
        let mut acknowledged = 0;
        for (index, adapter) in live.iter().enumerate() {
            let (acked, stalled) = self.command(&bus, adapter, on);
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
            transmit: |_, node, opcode, reply| {
                assert_eq!(opcode, if reply == 0 { 0x36 } else { 0x8f });
                match node {
                    "broken" => Err(io::ErrorKind::PermissionDenied.into()),
                    "working" => Ok(Transmission {
                        acknowledged: true,
                        status: PowerStatus::On,
                    }),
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
            transmit: |_, node, _, _| match node {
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
            transmit: |_, node, _, _| match node {
                "first" => Ok(Transmission {
                    acknowledged: true,
                    status: PowerStatus::Unknown,
                }),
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
            transmit: |_, _, _, _| panic!("nothing is sent while the bus is held"),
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
            transmit: |_, _, _, _| panic!("offline adapter cannot transmit"),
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
}
