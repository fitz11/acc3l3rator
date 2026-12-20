//! Fixed settings. Everything a user is likely to tune (sample rate, range,
//! run length, trigger, LED brightness) is in [`crate::settings`] instead,
//! read from flash at power-up so it can change without a rebuild.

use crate::run::Sample;
use crate::settings::RUN_SAMPLES_MAX;

/// Length of the zeroing window. The car must be still during it.
pub const CALIBRATION_MS: u32 = 1_000;

/// Largest swing on the forward axis (in g) that zeroing accepts as "still".
/// If the car moves more than this, zeroing starts over.
pub const CALIBRATION_STILL_G: f32 = 0.05;

const _: () = assert!(
    crate::storage::SLOT_DATA_CAPACITY >= RUN_SAMPLES_MAX as usize * Sample::SIZE,
    "the longest run does not fit in one flash slot"
);
