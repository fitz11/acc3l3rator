//! The logger's state, shared by the tasks and shown on the status LED.

/// What the logger is doing.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Status {
    /// Booting and setting up the sensor.
    Starting,
    /// The sensor is not answering. Retrying.
    SensorError,
    /// Measuring the at-rest reading. `moved` is set when the last attempt
    /// was spoiled by movement and zeroing started over.
    Zeroing { moved: bool },
    /// Waiting for launch.
    Armed,
    /// Launch detected; capturing the run.
    Recording,
    /// The run is complete and being written to flash. Do not unplug.
    Saving,
    /// The run is in flash. Safe to unplug.
    Saved { run_id: u32 },
    /// The run could not be saved.
    SaveFailed,
}

/// Whether there is room for the next run.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum StorageHealth {
    /// Not checked yet.
    Unknown,
    /// At least one slot is free.
    Ok,
    /// Every slot holds a run; the next run replaces the oldest.
    Full,
    /// The run partition is missing, so runs cannot be saved.
    Missing,
}
