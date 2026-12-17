//! Common power control for HDMI-CEC and Sharp/NEC displays.

pub mod cec;

use anthias_necpd::{Monitor, PowerState, Transport};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PowerStatus {
    On,
    Standby,
    Transitioning,
    NoPeer,
    NoLink,
    NoAdapter,
    Unknown,
    Error,
}

impl PowerStatus {
    #[must_use]
    pub fn name(self) -> &'static str {
        match self {
            Self::On => "on",
            Self::Standby => "standby",
            Self::Transitioning => "transitioning",
            Self::NoPeer => "no-peer",
            Self::NoLink => "no-link",
            Self::NoAdapter => "no-adapter",
            Self::Unknown => "unknown",
            Self::Error => "error",
        }
    }
}

impl From<PowerState> for PowerStatus {
    fn from(state: PowerState) -> Self {
        match state {
            PowerState::On => Self::On,
            PowerState::Standby | PowerState::Suspend | PowerState::Off => Self::Standby,
            PowerState::Error => Self::Error,
            PowerState::Other(_) => Self::Unknown,
        }
    }
}

pub trait DisplayControl {
    type Error;

    /// # Errors
    /// Returns a backend error if the query could not be made.
    fn power_status(&mut self) -> Result<PowerStatus, Self::Error>;

    /// Returns the number of displays that acknowledged and the number attempted.
    ///
    /// # Errors
    /// Returns a backend error if the operation could not be made.
    fn set_power(&mut self, on: bool) -> Result<(usize, usize), Self::Error>;
}

impl<T: Transport> DisplayControl for Monitor<T> {
    type Error = anthias_necpd::Error;

    fn power_status(&mut self) -> Result<PowerStatus, Self::Error> {
        self.power_status_read().map(PowerStatus::from)
    }

    fn set_power(&mut self, on: bool) -> Result<(usize, usize), Self::Error> {
        self.power_status_set(if on { PowerState::On } else { PowerState::Off })?;
        Ok((1, 1))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn maps_nec_states_into_the_display_power_vocabulary() {
        for (raw, expected) in [
            (PowerState::On, PowerStatus::On),
            (PowerState::Standby, PowerStatus::Standby),
            (PowerState::Suspend, PowerStatus::Standby),
            (PowerState::Off, PowerStatus::Standby),
            (PowerState::Error, PowerStatus::Error),
            (PowerState::Other(42), PowerStatus::Unknown),
        ] {
            assert_eq!(PowerStatus::from(raw), expected);
        }
    }
}
