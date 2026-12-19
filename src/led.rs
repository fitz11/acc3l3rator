//! A single WS2812B status LED, driven by the RMT peripheral.
//!
//! | Pattern                         | Meaning                                    |
//! |---------------------------------|--------------------------------------------|
//! | dim white, steady               | starting up                                |
//! | red, fast blink                 | sensor not answering (check wiring)        |
//! | yellow, breathing               | zeroing: keep the car still                |
//! | orange, fast blink              | moved during zeroing; starting over        |
//! | green, steady                   | armed, waiting for launch                  |
//! | ...with an orange blip every 2 s | armed, storage full: oldest run is replaced |
//! | ...with a red blip every 2 s    | armed, storage missing: run will not save  |
//! | blue, steady                    | recording                                  |
//! | blue, fast blink                | saving to flash: do not unplug             |
//! | white, slow blink               | run saved: safe to unplug                  |
//! | red, steady                     | saving failed                              |

use esp_hal::Async;
use esp_hal::gpio::Level;
use esp_hal::rmt::{Channel, Error, PulseCode, Tx, TxChannelConfig};

use crate::status::{Status, StorageHealth};

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Rgb {
    pub r: u8,
    pub g: u8,
    pub b: u8,
}

impl Rgb {
    pub const OFF: Rgb = Rgb::new(0, 0, 0);
    pub const WHITE: Rgb = Rgb::new(255, 255, 255);
    pub const RED: Rgb = Rgb::new(255, 0, 0);
    pub const ORANGE: Rgb = Rgb::new(255, 80, 0);
    pub const YELLOW: Rgb = Rgb::new(255, 180, 0);
    pub const GREEN: Rgb = Rgb::new(0, 255, 0);
    pub const BLUE: Rgb = Rgb::new(0, 60, 255);

    pub const fn new(r: u8, g: u8, b: u8) -> Self {
        Self { r, g, b }
    }

    /// Scales every channel by `level / 255`.
    pub const fn scale(self, level: u8) -> Self {
        const fn mul(c: u8, level: u8) -> u8 {
            ((c as u16 * level as u16 + 127) / 255) as u8
        }
        Rgb::new(mul(self.r, level), mul(self.g, level), mul(self.b, level))
    }
}

/// On for the first `on_ms` of every `period_ms`.
const fn blink(t_ms: u32, period_ms: u32, on_ms: u32) -> bool {
    t_ms % period_ms < on_ms
}

/// A smooth 0–255–0 ramp over `period_ms`, squared so it looks even to the
/// eye. Never fully dark, so the LED is visibly on.
const fn breathe(t_ms: u32, period_ms: u32) -> u8 {
    let phase = t_ms % period_ms;
    let half = period_ms / 2;
    let tri = if phase < half {
        phase
    } else {
        period_ms - phase
    };
    let lin = tri * 255 / half;
    let level = lin * lin / 255;
    if level < 20 { 20 } else { level as u8 }
}

/// The LED colour for a given state at time `t_ms`, before brightness.
pub fn pattern(status: Status, storage: StorageHealth, t_ms: u32) -> Rgb {
    let on_off = |on: bool, c: Rgb| if on { c } else { Rgb::OFF };
    match status {
        Status::Starting => Rgb::WHITE.scale(60),
        Status::SensorError => on_off(blink(t_ms, 250, 125), Rgb::RED),
        Status::Zeroing { moved: false } => Rgb::YELLOW.scale(breathe(t_ms, 1_000)),
        Status::Zeroing { moved: true } => on_off(blink(t_ms, 200, 100), Rgb::ORANGE),
        Status::Armed => {
            let warning = match storage {
                StorageHealth::Full => Some(Rgb::ORANGE),
                StorageHealth::Missing => Some(Rgb::RED),
                StorageHealth::Ok | StorageHealth::Unknown => None,
            };
            match warning {
                Some(c) if blink(t_ms, 2_000, 150) => c,
                _ => Rgb::GREEN,
            }
        }
        Status::Recording => Rgb::BLUE,
        Status::Saving => on_off(blink(t_ms, 200, 100), Rgb::BLUE),
        Status::Saved { .. } => on_off(blink(t_ms, 1_000, 500), Rgb::WHITE),
        Status::SaveFailed => Rgb::RED,
    }
}

/// WS2812B driver for one LED.
pub struct Ws2812 {
    channel: Channel<'static, Async, Tx>,
}

// Bit timings in ticks of the 80 MHz RMT clock (12.5 ns each).
const T0H: u16 = 32; // 0.40 µs
const T0L: u16 = 68; // 0.85 µs
const T1H: u16 = 64; // 0.80 µs
const T1L: u16 = 36; // 0.45 µs

impl Ws2812 {
    /// RMT clock the timings above assume. Pass it to `Rmt::new`.
    pub const RMT_FREQUENCY_MHZ: u32 = 80;

    /// Channel setup: no divider, line held low between frames (which is
    /// also the WS2812B reset/latch signal).
    pub fn tx_config() -> TxChannelConfig {
        TxChannelConfig::default()
            .with_clk_divider(1)
            .with_idle_output(true)
            .with_idle_output_level(Level::Low)
    }

    pub fn new(channel: Channel<'static, Async, Tx>) -> Self {
        Self { channel }
    }

    /// Sends one colour. The LED latches it once the line has been low for
    /// a few hundred µs, which the gap between calls provides.
    pub async fn set(&mut self, color: Rgb) -> Result<(), Error> {
        let zero = PulseCode::new(Level::High, T0H, Level::Low, T0L);
        let one = PulseCode::new(Level::High, T1H, Level::Low, T1L);

        let mut codes = [PulseCode::end_marker(); 25];
        // WS2812B wants green, red, blue, most significant bit first.
        let bits = (color.g as u32) << 16 | (color.r as u32) << 8 | color.b as u32;
        for (i, code) in codes[..24].iter_mut().enumerate() {
            *code = if bits & (1 << (23 - i)) != 0 {
                one
            } else {
                zero
            };
        }
        self.channel.transmit(&codes).await
    }
}
