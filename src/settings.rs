//! Settings that can be changed without rebuilding the firmware.
//!
//! They live as text in the `config` flash partition, one `key=value` per
//! line, `#` starting a comment:
//!
//! ```text
//! sample_rate_hz=200
//! accel_range_g=8
//! trigger_threshold_g=0.25
//! ```
//!
//! The desktop app writes them (or `espflash write-bin <config offset>
//! acc3l3rator.config`). At power-up the firmware reads them; anything
//! missing, unknown, or out of range falls back to its default with a
//! warning, so a bad file can't stop the logger from working.
//!
//! Nothing here touches hardware, so it can be tested on the host.

use crate::mpu6050::{AccelRange, Dlpf, GyroRange, MpuConfig};
use crate::run::{Axis, TriggerMode};

/// Label of the flash partition that holds the settings text.
pub const PARTITION_LABEL: &str = "config";
/// Most settings text read from the partition.
pub const MAX_LEN: usize = 4096;

/// Samples the run buffer (and one flash slot) can hold: the most
/// `run_samples` can be.
pub const RUN_SAMPLES_MAX: u32 = 12_000;
pub const RUN_SAMPLES_MIN: u32 = 1_000;
/// Rates the sensor can run at with its 44 Hz filter: 1 kHz divided by a
/// whole number, at least twice the filter's bandwidth, and slow enough
/// that sampling never falls behind.
pub const SAMPLE_RATES: [u32; 4] = [100, 125, 200, 250];
pub const ACCEL_RANGES_G: [u32; 4] = [2, 4, 8, 16];
pub const TRIGGER_THRESHOLD_MIN_G: f32 = 0.05;
pub const TRIGGER_THRESHOLD_MAX_G: f32 = 2.0;
pub const TRIGGER_HOLD_MS_MIN: u32 = 10;
pub const TRIGGER_HOLD_MS_MAX: u32 = 1_000;
/// Dimmer than this and the status LED is hard to read in daylight.
pub const LED_BRIGHTNESS_MIN: u8 = 10;

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Settings {
    /// One of [`SAMPLE_RATES`].
    pub sample_rate_hz: u32,
    pub accel_range: AccelRange,
    /// Samples per run, before and after launch together.
    pub run_samples: u32,
    /// Samples kept from before launch, at most half the run.
    pub pre_trigger_samples: u32,
    pub trigger_mode: TriggerMode,
    /// At most half the accelerometer range.
    pub trigger_threshold_g: f32,
    pub trigger_hold_ms: u32,
    pub forward_axis: Axis,
    /// `1` or `-1`.
    pub forward_sign: i8,
    pub led_brightness: u8,
}

impl Settings {
    pub const DEFAULT: Settings = Settings {
        sample_rate_hz: 200,
        accel_range: AccelRange::G8,
        run_samples: RUN_SAMPLES_MAX,
        pre_trigger_samples: 200,
        trigger_mode: TriggerMode::Horizontal,
        trigger_threshold_g: 0.25,
        trigger_hold_ms: 80,
        forward_axis: Axis::X,
        forward_sign: 1,
        led_brightness: 100,
    };

    /// The sensor setup for these settings. The gyro range and the 44 Hz
    /// filter are fixed: the filter removes engine and driveline vibration
    /// while keeping launch and shift transients.
    pub fn mpu(&self) -> MpuConfig {
        MpuConfig {
            accel_range: self.accel_range,
            gyro_range: GyroRange::Dps500,
            dlpf: Dlpf::Hz44,
            sample_rate_div: (1_000 / self.sample_rate_hz - 1) as u8,
        }
    }

    pub fn accel_range_g(&self) -> u32 {
        range_g(self.accel_range)
    }

    /// Samples in `ms` milliseconds at this rate, at least one.
    pub fn ms_to_samples(&self, ms: u32) -> u32 {
        (ms * self.sample_rate_hz).div_ceil(1000).max(1)
    }

    /// Reads settings text. Starts from the defaults; each valid line
    /// replaces one. `report` hears about every line that was not used, and
    /// about values that were changed to fit the others. Stops at the first
    /// 0x00 or 0xFF byte (erased flash).
    pub fn parse(bytes: &[u8], mut report: impl FnMut(Issue<'_>)) -> (Settings, u32) {
        let end = bytes.iter().position(|&b| b == 0x00 || b == 0xFF).unwrap_or(bytes.len());
        // Control characters mean leftover binary data (an earlier
        // partition's), not a settings file.
        let text = core::str::from_utf8(&bytes[..end])
            .ok()
            .filter(|t| !t.chars().any(|c| c.is_control() && !matches!(c, '\t' | '\r' | '\n')));
        let Some(text) = text else {
            report(Issue::NotText);
            return (Settings::DEFAULT, 0);
        };
        let mut s = Settings::DEFAULT;
        let mut pre_set = false;
        let mut applied = 0;
        for line in text.lines() {
            let line = line.split('#').next().unwrap_or("").trim();
            if line.is_empty() {
                continue;
            }
            let Some((key, value)) = line.split_once('=') else {
                report(Issue::NotKeyValue(line));
                continue;
            };
            let (key, value) = (key.trim(), value.trim());
            match s.apply(key, value) {
                Ok(()) => {
                    applied += 1;
                    pre_set |= key == "pre_trigger_samples";
                }
                Err(why) => report(Issue::BadValue { key, value, why }),
            }
        }
        // Values that depend on others.
        if !pre_set {
            s.pre_trigger_samples = s.sample_rate_hz; // 1 s, at whatever rate
        }
        if s.pre_trigger_samples > s.run_samples / 2 {
            s.pre_trigger_samples = s.run_samples / 2;
            report(Issue::Adjusted("pre_trigger_samples", "at most half of run_samples"));
        }
        if s.trigger_threshold_g > s.accel_range_g() as f32 / 2.0 {
            s.trigger_threshold_g = Settings::DEFAULT.trigger_threshold_g;
            report(Issue::Adjusted("trigger_threshold_g", "at most half of accel_range_g; using 0.25"));
        }
        (s, applied)
    }

    fn apply(&mut self, key: &str, value: &str) -> Result<(), &'static str> {
        match key {
            "sample_rate_hz" => {
                let v = int(value)?;
                if !SAMPLE_RATES.contains(&v) {
                    return Err("must be 100, 125, 200 or 250");
                }
                self.sample_rate_hz = v;
            }
            "accel_range_g" => {
                self.accel_range = match int(value)? {
                    2 => AccelRange::G2,
                    4 => AccelRange::G4,
                    8 => AccelRange::G8,
                    16 => AccelRange::G16,
                    _ => return Err("must be 2, 4, 8 or 16"),
                };
            }
            "run_samples" => {
                let v = int(value)?;
                if !(RUN_SAMPLES_MIN..=RUN_SAMPLES_MAX).contains(&v) {
                    return Err("must be 1000 to 12000");
                }
                self.run_samples = v;
            }
            "pre_trigger_samples" => self.pre_trigger_samples = int(value)?,
            "trigger_mode" => {
                self.trigger_mode = match value {
                    "horizontal" => TriggerMode::Horizontal,
                    "forward" => TriggerMode::ForwardAxis,
                    _ => return Err("must be horizontal or forward"),
                };
            }
            "trigger_threshold_g" => {
                let v: f32 = value.parse().map_err(|_| "not a number")?;
                if !(TRIGGER_THRESHOLD_MIN_G..=TRIGGER_THRESHOLD_MAX_G).contains(&v) {
                    return Err("must be 0.05 to 2.0");
                }
                self.trigger_threshold_g = v;
            }
            "trigger_hold_ms" => {
                let v = int(value)?;
                if !(TRIGGER_HOLD_MS_MIN..=TRIGGER_HOLD_MS_MAX).contains(&v) {
                    return Err("must be 10 to 1000");
                }
                self.trigger_hold_ms = v;
            }
            "forward_axis" => {
                let (sign, axis) = value.split_at_checked(1).ok_or("must be like +x or -z")?;
                self.forward_sign = match sign {
                    "+" => 1,
                    "-" => -1,
                    _ => return Err("must be like +x or -z"),
                };
                self.forward_axis = match axis {
                    "x" => Axis::X,
                    "y" => Axis::Y,
                    "z" => Axis::Z,
                    _ => return Err("must be like +x or -z"),
                };
            }
            "led_brightness" => {
                let v = int(value)?;
                if !(LED_BRIGHTNESS_MIN as u32..=255).contains(&v) {
                    return Err("must be 10 to 255");
                }
                self.led_brightness = v as u8;
            }
            _ => return Err("unknown setting"),
        }
        Ok(())
    }
}

fn int(value: &str) -> Result<u32, &'static str> {
    value.parse().map_err(|_| "not a whole number")
}

pub fn range_g(range: AccelRange) -> u32 {
    match range {
        AccelRange::G2 => 2,
        AccelRange::G4 => 4,
        AccelRange::G8 => 8,
        AccelRange::G16 => 16,
    }
}

/// A settings line that was not used as written.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Issue<'a> {
    /// The partition doesn't hold text (never written, or other data).
    NotText,
    NotKeyValue(&'a str),
    BadValue {
        key: &'a str,
        value: &'a str,
        why: &'static str,
    },
    /// A valid value changed to fit the other settings.
    Adjusted(&'static str, &'static str),
}
