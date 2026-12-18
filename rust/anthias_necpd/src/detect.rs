//! Find the UART that links a Compute Module to the display around it.
//!
//! Sharp/NEC displays with a Raspberry Pi Compute Module slot wire the
//! module's GPIO 14/15 (UART0 TX/RX) to the display's control input
//! (the CM3 and CM4 setup guides agree on this). Which Linux tty that is
//! depends on the module and the boot config:
//!
//! - **CM1**: the PL011, `/dev/ttyAMA0`.
//! - **CM3/CM3+** (P/V xx4 displays): the mini UART, `/dev/ttyS0`, which
//!   needs `enable_uart=1`, `dtoverlay=uart1` and `core_freq=250` so its
//!   baud rate does not follow the core clock.
//! - **CM4** (M/MA/ME/P xx1/xx5 displays): `enable_uart=1`; GPIO 14/15 is
//!   the mini UART (`ttyS0`) on modules with wireless (the PL011 goes to
//!   Bluetooth) and the PL011 (`ttyAMA0`) without, or with `disable-bt`.
//!
//! Rather than guess from the model, this follows the device tree: the
//! firmware points the `serial0` alias at whichever UART drives GPIO
//! 14/15, and each tty in `/sys/class/tty` links back to its device-tree
//! node, so matching the two names the device. The model only picks a
//! fallback when the alias cannot be read. The guides mention no I2C/DDC
//! link to the display, so there is nothing to detect there.

use std::fs;
use std::path::{Path, PathBuf};

/// A Raspberry Pi Compute Module generation.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ComputeModule {
    Cm1,
    Cm3,
    Cm4,
    /// A newer module neither guide covers (e.g. CM5).
    Other(u8),
}

impl ComputeModule {
    /// From `/proc/device-tree/model`, e.g. "Raspberry Pi Compute Module
    /// 4 Rev 1.0" or "Raspberry Pi Compute Module 3 Plus Rev 1.0".
    #[must_use]
    pub fn from_model(model: &str) -> Option<Self> {
        let rest = model.split("Compute Module").nth(1)?;
        let generation = rest
            .split_whitespace()
            .next()
            .and_then(|w| w.parse::<u8>().ok());
        Some(match generation {
            None | Some(1) => ComputeModule::Cm1,
            Some(3) => ComputeModule::Cm3,
            Some(4) => ComputeModule::Cm4,
            Some(n) => ComputeModule::Other(n),
        })
    }

    #[must_use]
    pub fn name(self) -> String {
        match self {
            ComputeModule::Cm1 => "CM1".into(),
            ComputeModule::Cm3 => "CM3".into(),
            ComputeModule::Cm4 => "CM4".into(),
            ComputeModule::Other(n) => format!("CM{n}"),
        }
    }

    /// The tty a setup guide names for this module, used only when the
    /// device tree cannot be read.
    #[must_use]
    pub fn default_tty(self) -> Option<&'static str> {
        match self {
            ComputeModule::Cm1 => Some("ttyAMA0"),
            ComputeModule::Cm3 => Some("ttyS0"),
            // Either UART, depending on the module variant: no safe guess,
            // and sending NEC frames to the Bluetooth chip is not harmless.
            ComputeModule::Cm4 | ComputeModule::Other(_) => None,
        }
    }
}

/// What was found.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Detection {
    /// The device-tree model string, if readable.
    pub model: Option<String>,
    pub compute_module: Option<ComputeModule>,
    /// The tty wired to GPIO 14/15, when it exists.
    pub serial_port: Option<PathBuf>,
    /// How `serial_port` was chosen: `"device-tree"`, `"serial0"` or
    /// `"model-default"`.
    pub method: Option<&'static str>,
    /// Boot configuration problems worth telling the operator about.
    pub warnings: Vec<String>,
}

fn read_trimmed(path: &Path) -> Option<String> {
    let raw = fs::read(path).ok()?;
    let end = raw.iter().position(|&b| b == 0).unwrap_or(raw.len());
    let s = String::from_utf8_lossy(&raw[..end]).trim().to_string();
    (!s.is_empty()).then_some(s)
}

/// Detect against the real filesystem.
#[must_use]
pub fn detect() -> Detection {
    detect_in(Path::new("/"))
}

/// Detect with every path below `root` (for tests).
#[must_use]
pub fn detect_in(root: &Path) -> Detection {
    let model = read_trimmed(&root.join("proc/device-tree/model"));
    let compute_module = model.as_deref().and_then(ComputeModule::from_model);
    if compute_module.is_none() {
        return Detection {
            model,
            compute_module,
            serial_port: None,
            method: None,
            warnings: Vec::new(),
        };
    }
    let mut warnings = Vec::new();

    let mut found = uart_from_device_tree(root).map(|p| (p, "device-tree"));
    if found.is_none() {
        let serial0 = root.join("dev/serial0");
        if serial0.exists() {
            found = Some((serial0, "serial0"));
        }
    }
    if found.is_none()
        && let Some(tty) = compute_module.and_then(ComputeModule::default_tty)
    {
        let path = root.join("dev").join(tty);
        if path.exists() {
            found = Some((path, "model-default"));
        }
    }

    if let Some(cmdline) = read_trimmed(&root.join("proc/cmdline")) {
        let tty = found
            .as_ref()
            .and_then(|(p, _)| p.file_name())
            .map(|n| n.to_string_lossy().into_owned());
        for arg in cmdline.split_whitespace() {
            let Some(console) = arg.strip_prefix("console=") else {
                continue;
            };
            let device = console.split(',').next().unwrap_or_default();
            if device == "serial0" || Some(device) == tty.as_deref() {
                warnings.push(format!(
                    "the kernel console is on the display's UART ({arg} in cmdline.txt); \
                     remove it, as the setup guides require"
                ));
            }
        }
    }
    if found.is_none() {
        warnings.push(
            "no UART on GPIO 14/15: add enable_uart=1 to config.txt \
             (CM3 also needs dtoverlay=uart1 and core_freq=250)"
                .into(),
        );
    }

    let (serial_port, method) = match found {
        Some((path, method)) => (Some(path), Some(method)),
        None => (None, None),
    };
    Detection {
        model,
        compute_module,
        serial_port,
        method,
        warnings,
    }
}

/// The `/dev` node of the tty whose device-tree node is `serial0`.
fn uart_from_device_tree(root: &Path) -> Option<PathBuf> {
    let alias = read_trimmed(&root.join("proc/device-tree/aliases/serial0"))?;
    let alias = alias.trim_start_matches('/');
    for entry in fs::read_dir(root.join("sys/class/tty")).ok()?.flatten() {
        let Ok(node) = fs::read_link(entry.path().join("device/of_node")) else {
            continue;
        };
        // The link is relative (../../../firmware/devicetree/base/soc/...);
        // compare its tail with the alias path.
        let node = node.to_string_lossy().into_owned();
        let Some((_, tail)) = node.split_once("devicetree/base/") else {
            continue;
        };
        if tail.trim_end_matches('/') == alias {
            let dev = root.join("dev").join(entry.file_name());
            if dev.exists() {
                return Some(dev);
            }
        }
    }
    None
}

#[cfg(test)]
mod tests {
    use std::os::unix::fs::symlink;

    use super::*;

    #[test]
    fn parses_models() {
        assert_eq!(
            ComputeModule::from_model("Raspberry Pi Compute Module 4 Rev 1.0"),
            Some(ComputeModule::Cm4)
        );
        assert_eq!(
            ComputeModule::from_model("Raspberry Pi Compute Module 3 Plus Rev 1.0"),
            Some(ComputeModule::Cm3)
        );
        assert_eq!(
            ComputeModule::from_model("Raspberry Pi Compute Module Rev 1.0"),
            Some(ComputeModule::Cm1)
        );
        assert_eq!(
            ComputeModule::from_model("Raspberry Pi Compute Module 5 Rev 1.0"),
            Some(ComputeModule::Other(5))
        );
        assert_eq!(
            ComputeModule::from_model("Raspberry Pi 4 Model B Rev 1.4"),
            None
        );
    }

    fn board(
        model: &str,
        alias: Option<&str>,
        ttys: &[(&str, &str)],
        cmdline: &str,
    ) -> tempfile::TempDir {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        fs::create_dir_all(root.join("proc/device-tree/aliases")).unwrap();
        fs::create_dir_all(root.join("dev")).unwrap();
        fs::write(root.join("proc/device-tree/model"), format!("{model}\0")).unwrap();
        fs::write(root.join("proc/cmdline"), cmdline).unwrap();
        if let Some(alias) = alias {
            fs::write(
                root.join("proc/device-tree/aliases/serial0"),
                format!("{alias}\0"),
            )
            .unwrap();
        }
        for (tty, node) in ttys {
            let dev = root.join("sys/class/tty").join(tty).join("device");
            fs::create_dir_all(&dev).unwrap();
            symlink(
                format!("../../../../firmware/devicetree/base{node}"),
                dev.join("of_node"),
            )
            .unwrap();
            fs::write(root.join("dev").join(tty), "").unwrap();
        }
        dir
    }

    #[test]
    fn cm4_with_wireless_uses_the_mini_uart() {
        let dir = board(
            "Raspberry Pi Compute Module 4 Rev 1.0",
            Some("/soc/serial@7e215040"),
            &[
                ("ttyAMA0", "/soc/serial@7e201000"),
                ("ttyS0", "/soc/serial@7e215040"),
            ],
            "console=tty1 root=/dev/mmcblk0p2",
        );
        let d = detect_in(dir.path());
        assert_eq!(d.compute_module, Some(ComputeModule::Cm4));
        assert_eq!(d.serial_port, Some(dir.path().join("dev/ttyS0")));
        assert_eq!(d.method, Some("device-tree"));
        assert_eq!(d.warnings, Vec::<String>::new());
    }

    #[test]
    fn cm4_without_bluetooth_uses_the_pl011() {
        let dir = board(
            "Raspberry Pi Compute Module 4 Rev 1.0",
            Some("/soc/serial@7e201000"),
            &[
                ("ttyAMA0", "/soc/serial@7e201000"),
                ("ttyS0", "/soc/serial@7e215040"),
            ],
            "",
        );
        assert_eq!(
            detect_in(dir.path()).serial_port,
            Some(dir.path().join("dev/ttyAMA0"))
        );
    }

    #[test]
    fn cm3_falls_back_to_the_guide_default() {
        let dir = board(
            "Raspberry Pi Compute Module 3 Plus Rev 1.0",
            None,
            &[("ttyS0", "/x")],
            "",
        );
        let d = detect_in(dir.path());
        assert_eq!(d.serial_port, Some(dir.path().join("dev/ttyS0")));
        assert_eq!(d.method, Some("model-default"));
    }

    #[test]
    fn cm4_without_alias_does_not_guess() {
        let dir = board(
            "Raspberry Pi Compute Module 4 Rev 1.0",
            None,
            &[("ttyAMA0", "/x")],
            "",
        );
        let d = detect_in(dir.path());
        assert_eq!(d.serial_port, None);
        assert_eq!(d.warnings.len(), 1);
    }

    #[test]
    fn warns_about_a_console_on_the_uart() {
        let dir = board(
            "Raspberry Pi Compute Module 3 Rev 1.0",
            Some("/soc/serial@7e215040"),
            &[("ttyS0", "/soc/serial@7e215040")],
            "console=serial0,115200 console=tty1",
        );
        let d = detect_in(dir.path());
        assert_eq!(d.warnings.len(), 1);
        assert!(d.warnings[0].contains("console=serial0,115200"));
    }

    #[test]
    fn not_a_compute_module() {
        let dir = board(
            "Raspberry Pi 4 Model B Rev 1.4",
            Some("/soc/serial@7e215040"),
            &[("ttyS0", "/soc/serial@7e215040")],
            "console=serial0,115200",
        );
        symlink("ttyS0", dir.path().join("dev/serial0")).unwrap();
        let d = detect_in(dir.path());
        assert_eq!(d.compute_module, None);
        assert_eq!(d.serial_port, None);
        assert_eq!(d.warnings, Vec::<String>::new());
    }
}
