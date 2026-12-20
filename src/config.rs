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

/// The layout of runs in flash. Bump it whenever that layout changes (the
/// run header, the slot layout, the partition table): the desktop app warns
/// before flashing firmware with a different number, since the runs already
/// on the board may not read back. Release manifests carry it.
pub const STORAGE_FORMAT: u16 = 1;

/// The serial protocol the desktop app relies on: the commands, every line
/// printed (the CSV a `dump` prints too), the state names and the settings
/// keys. Bump it when an app that knows the old number would misread or
/// misdrive this firmware; an app that doesn't know it won't flash it.
/// `tools/protocol.py check` (in the tests and before each release) fails on
/// any change to these until it's recorded, bumped or declared compatible.
pub const PROTOCOL: u16 = 1;
