//! HDMI-CEC power control fans out across all live kernel adapters.

use std::io;
use std::sync::{Condvar, Mutex};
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

pub struct Cec;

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
    fn acquire() -> Result<Self, Busy> {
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
        Ok(Self)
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
    op: impl FnOnce() -> io::Result<T> + Send + 'static,
    timeout: Duration,
) -> io::Result<T> {
    let (tx, rx) = std::sync::mpsc::channel();
    // Each worker owns its fd. A wedged ioctl can outlive the caller's deadline.
    thread::Builder::new()
        .name("cec-ioctl".into())
        .spawn(move || {
            let _ = tx.send(op());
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
fn transmit(node: &str, opcode: u8, reply: u8) -> io::Result<linux::Message> {
    let node = node.to_owned();
    bounded(
        move || linux::transmit(&node, opcode, reply),
        OPERATION_TIMEOUT,
    )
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
    type Error = Busy;

    fn power_status(&mut self) -> Result<PowerStatus, Busy> {
        let adapters = adapters();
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
        let Ok(_bus) = BusGuard::acquire() else {
            return Ok(PowerStatus::Error);
        };
        Ok(aggregate(live.iter().map(query)))
    }

    fn set_power(&mut self, on: bool) -> Result<(usize, usize), Busy> {
        let live: Vec<_> = adapters()
            .into_iter()
            .filter(|a| a.has_link() && a.can_transmit())
            .collect();
        if live.is_empty() {
            return Ok((0, 0));
        }
        let _bus = BusGuard::acquire()?;
        Ok((live.iter().filter(|a| command(a, on)).count(), live.len()))
    }
}

#[cfg(target_os = "linux")]
fn query(adapter: &Adapter) -> PowerStatus {
    match transmit(&adapter.node, 0x8f, 0x90) {
        Ok(message) => message.power_status(),
        Err(err) => {
            eprintln!("CEC power query failed on {}: {err}", adapter.node);
            PowerStatus::Error
        }
    }
}

#[cfg(not(target_os = "linux"))]
fn query(_adapter: &Adapter) -> PowerStatus {
    PowerStatus::NoAdapter
}

#[cfg(target_os = "linux")]
fn command(adapter: &Adapter, on: bool) -> bool {
    match transmit(&adapter.node, if on { 0x04 } else { 0x36 }, 0) {
        Ok(message) => message.acknowledged(),
        Err(err) => {
            eprintln!("CEC power command failed on {}: {err}", adapter.node);
            false
        }
    }
}

#[cfg(not(target_os = "linux"))]
fn command(_adapter: &Adapter, _on: bool) -> bool {
    false
}

#[cfg(test)]
mod tests {
    use super::*;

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

    #[test]
    fn bounds_driver_calls_and_preserves_errors() {
        let (release, block) = std::sync::mpsc::channel::<()>();
        let error = bounded(
            move || {
                let _ = block.recv();
                Ok(())
            },
            Duration::from_millis(20),
        )
        .unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::TimedOut);
        let _ = release.send(());

        let error = bounded(
            || Err::<(), _>(io::ErrorKind::PermissionDenied.into()),
            Duration::from_secs(1),
        )
        .unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::PermissionDenied);
    }
}
