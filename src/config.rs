//! Settings to adjust for a particular car and mounting.

use crate::mpu6050::{AccelRange, Dlpf, GyroRange, MpuConfig};
use crate::run::{Axis, Sample, TriggerMode};

/// Sensor setup.
///
/// - `accel_range`: ±8 g suits almost any car. ±4 g doubles the resolution
///   for cars that stay under about 3.5 g at launch and under braking.
/// - `dlpf`: the 44 Hz filter removes most engine and driveline vibration
///   while keeping launch and shift transients.
/// - `sample_rate_div`: with the filter on, the rate is 1 kHz / (1 + div).
///   4 gives 200 Hz: plenty for a drag pass (the filter passes 44 Hz), and
///   a 1-minute run fits one flash slot.
pub const MPU: MpuConfig = MpuConfig {
    accel_range: AccelRange::G8,
    gyro_range: GyroRange::Dps500,
    dlpf: Dlpf::Hz44,
    sample_rate_div: 4,
};

/// Sample rate implied by [`MPU`].
pub const SAMPLE_RATE_HZ: u32 = MPU.sample_rate_hz();

/// Samples kept per run. 12 000 samples at 200 Hz is 60 seconds, which
/// covers a slow quarter-mile pass, braking and the turn-off. Each sample is
/// 16 bytes, so this buffer takes 192 KB of RAM, and just fits a flash slot
/// (checked below).
pub const RUN_SAMPLES: usize = 12_000;

/// Samples kept from before the trigger (1 second).
pub const PRE_TRIGGER_SAMPLES: usize = SAMPLE_RATE_HZ as usize;

/// The sensor axis that points toward the front of the car. With the
/// horizontal trigger it only labels the `fwd_g` column and the live
/// readout; the desktop app works out the real forward direction itself.
pub const FORWARD_AXIS: Axis = Axis::X;

/// `1` if the forward axis reads positive when the car accelerates forward,
/// `-1` if the sensor is mounted the other way round.
pub const FORWARD_SIGN: i8 = 1;

/// What starts a recording.
///
/// - `TriggerMode::Horizontal`: a push in any horizontal direction. The
///   board can be mounted at any angle, canted or not, because zeroing
///   measures which way is down. Braking, cornering and reversing also
///   count, so power up (or press Restart) at the line, not in the pits.
/// - `TriggerMode::ForwardAxis`: only a forward push along `FORWARD_AXIS`.
///   Ignores braking and reversing, but sees only cos(angle) of the launch
///   when that axis does not point forward: keep it within about 45°.
pub const TRIGGER_MODE: TriggerMode = TriggerMode::Horizontal;

/// Acceleration (in g, after zeroing) that counts toward a launch: the
/// horizontal push, or the forward one, depending on [`TRIGGER_MODE`].
pub const TRIGGER_THRESHOLD_G: f32 = 0.25;

/// How long the threshold must be held before the run is triggered. It
/// rejects bumps and knocks while the car is staged.
pub const TRIGGER_HOLD_MS: u32 = 80;

/// Length of the zeroing window. The car must be still during it.
pub const CALIBRATION_MS: u32 = 1_000;

/// Largest swing on the forward axis (in g) that zeroing accepts as "still".
/// If the car moves more than this, zeroing starts over.
pub const CALIBRATION_STILL_G: f32 = 0.05;

/// Status LED brightness, 0–255. WS2812Bs are very bright at full power;
/// around 100 is easy to see in daylight without dazzling at night.
pub const LED_BRIGHTNESS: u8 = 100;

const _: () = assert!(PRE_TRIGGER_SAMPLES < RUN_SAMPLES);
const _: () = assert!(
    crate::storage::SLOT_DATA_CAPACITY >= RUN_SAMPLES * Sample::SIZE,
    "a run does not fit in one flash slot"
);
