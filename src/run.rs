//! Recording logic: samples, launch detection and the stored run format.
//!
//! Nothing here touches hardware, so it can be reasoned about (and later
//! tested on the host) on its own.

/// A sensor axis.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Axis {
    X = 0,
    Y = 1,
    Z = 2,
}

impl Axis {
    pub const fn index(self) -> usize {
        self as usize
    }

    pub const fn name(self) -> &'static str {
        match self {
            Axis::X => "x",
            Axis::Y => "y",
            Axis::Z => "z",
        }
    }

    pub const fn from_index(i: u8) -> Option<Axis> {
        match i {
            0 => Some(Axis::X),
            1 => Some(Axis::Y),
            2 => Some(Axis::Z),
            _ => None,
        }
    }
}

/// One stored sample, in raw sensor counts.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Sample {
    /// While recording: the low 32 bits of the boot clock, in µs.
    /// After [`Recorder::finish`]: µs relative to the trigger (negative
    /// before launch).
    pub t_us: i32,
    pub accel: [i16; 3],
    pub gyro: [i16; 3],
}

impl Sample {
    pub const SIZE: usize = 16;

    pub const ZERO: Sample = Sample {
        t_us: 0,
        accel: [0; 3],
        gyro: [0; 3],
    };

    pub fn to_bytes(&self) -> [u8; Self::SIZE] {
        let mut b = [0u8; Self::SIZE];
        b[0..4].copy_from_slice(&self.t_us.to_le_bytes());
        for i in 0..3 {
            b[4 + 2 * i..6 + 2 * i].copy_from_slice(&self.accel[i].to_le_bytes());
            b[10 + 2 * i..12 + 2 * i].copy_from_slice(&self.gyro[i].to_le_bytes());
        }
        b
    }

    pub fn from_bytes(b: &[u8; Self::SIZE]) -> Self {
        let i16_at = |i: usize| i16::from_le_bytes([b[i], b[i + 1]]);
        Sample {
            t_us: i32::from_le_bytes([b[0], b[1], b[2], b[3]]),
            accel: [i16_at(4), i16_at(6), i16_at(8)],
            gyro: [i16_at(10), i16_at(12), i16_at(14)],
        }
    }
}

/// What counts as a launch.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum TriggerMode {
    /// A push in any horizontal direction. Works with the board mounted at
    /// any angle, because "down" is the at-rest reading taken while zeroing.
    /// Braking, cornering and reversing count too.
    Horizontal,
    /// A forward push along the configured forward axis only. Ignores
    /// braking and reversing, but sees only part of the launch when that
    /// axis does not point forward.
    ForwardAxis,
}

impl TriggerMode {
    pub const fn name(self) -> &'static str {
        match self {
            TriggerMode::Horizontal => "horizontal",
            TriggerMode::ForwardAxis => "forward",
        }
    }

    const fn code(self) -> u8 {
        match self {
            TriggerMode::Horizontal => 1,
            TriggerMode::ForwardAxis => 2,
        }
    }

    const fn from_code(code: u8) -> Option<Self> {
        match code {
            1 => Some(TriggerMode::Horizontal),
            2 => Some(TriggerMode::ForwardAxis),
            _ => None,
        }
    }
}

/// Settings for launch detection, in raw counts and samples.
#[derive(Clone, Copy, Debug)]
pub struct Trigger {
    pub mode: TriggerMode,
    pub axis: Axis,
    /// `1` or `-1`.
    pub sign: i8,
    pub threshold: i32,
    pub hold_samples: u32,
}

impl Trigger {
    /// Signed forward acceleration of `s`, with the zero offset removed.
    pub fn forward(&self, s: &Sample, bias: &[i16; 3]) -> i32 {
        let i = self.axis.index();
        self.sign as i32 * (s.accel[i] as i32 - bias[i] as i32)
    }

    /// Whether `s` pushes hard enough to count toward a launch.
    pub fn pushes(&self, s: &Sample, bias: &[i16; 3]) -> bool {
        match self.mode {
            TriggerMode::ForwardAxis => self.forward(s, bias) > self.threshold,
            TriggerMode::Horizontal => {
                let t = self.threshold.max(0) as u64;
                horizontal_sq(&s.accel, bias) > t * t
            }
        }
    }
}

/// The squared size of the horizontal part of `accel`, in counts², with the
/// at-rest reading `bias` removed.
///
/// At rest the sensor reads +1 g straight up, so `bias` gives the vertical.
/// For `d = accel - bias`, the horizontal part `h` satisfies
/// `|d × bias| = |h| |bias|`, so `|h|² = |d × bias|² / |bias|²`. Integer
/// maths throughout: the ESP32-C3 has no FPU. Returns 0 if `bias` is zero.
pub fn horizontal_sq(accel: &[i16; 3], bias: &[i16; 3]) -> u64 {
    let b = bias.map(|v| v as i64);
    let d = [0, 1, 2].map(|i| accel[i] as i64 - b[i]);
    // Each component is under 2^33 in size, so its square can pass u64 on
    // extreme readings: saturate, which still reads as a hard push.
    let cross = [
        d[1] * b[2] - d[2] * b[1],
        d[2] * b[0] - d[0] * b[2],
        d[0] * b[1] - d[1] * b[0],
    ];
    let cross_sq = cross
        .iter()
        .fold(0u64, |acc, c| acc.saturating_add(c.unsigned_abs().saturating_mul(c.unsigned_abs())));
    let bias_sq = b.iter().map(|v| (v * v) as u64).sum::<u64>();
    cross_sq.checked_div(bias_sq).unwrap_or(0)
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Phase {
    /// Filling the pre-trigger ring buffer and waiting for a launch.
    Armed,
    /// Launch detected at absolute sample number `trigger`.
    Recording {
        trigger: u32,
    },
    Done {
        trigger: u32,
    },
}

/// Captures one run into a fixed buffer.
///
/// While armed, the buffer is used as a ring so the moments before launch
/// are kept. Once launch is detected, recording continues until the buffer
/// holds `pre_trigger` samples before the trigger and the rest after it.
pub struct Recorder {
    buf: &'static mut [Sample],
    pre_trigger: usize,
    trigger: Trigger,
    bias: [i16; 3],
    /// Total samples pushed (absolute sample number of the next one).
    count: u32,
    /// Consecutive samples above the trigger threshold.
    above: u32,
    phase: Phase,
    expected_period_us: u32,
    last_t: Option<i32>,
    gaps: u32,
}

/// A finished run: samples in time order with times relative to launch.
pub struct Capture {
    pub samples: &'static [Sample],
    pub trigger_index: u32,
    pub bias: [i16; 3],
    /// Times the gap between samples was over 1.5 periods after launch,
    /// meaning at least one sample was missed.
    pub gaps: u32,
}

impl Recorder {
    pub fn new(
        buf: &'static mut [Sample],
        pre_trigger: usize,
        trigger: Trigger,
        bias: [i16; 3],
        sample_rate_hz: u32,
    ) -> Self {
        assert!(pre_trigger < buf.len());
        Self {
            buf,
            pre_trigger,
            trigger,
            bias,
            count: 0,
            above: 0,
            phase: Phase::Armed,
            expected_period_us: 1_000_000 / sample_rate_hz,
            last_t: None,
            gaps: 0,
        }
    }

    pub fn is_triggered(&self) -> bool {
        !matches!(self.phase, Phase::Armed)
    }

    pub fn is_done(&self) -> bool {
        matches!(self.phase, Phase::Done { .. })
    }

    /// Adds a sample. Returns `true` once the run is complete.
    pub fn push(&mut self, s: Sample) -> bool {
        if self.is_done() {
            return true;
        }

        let n = self.buf.len() as u32;
        self.buf[(self.count % n) as usize] = s;

        if let Some(last) = self.last_t {
            let dt = s.t_us.wrapping_sub(last) as u32;
            if self.is_triggered() && dt > self.expected_period_us * 3 / 2 {
                self.gaps += 1;
            }
        }
        self.last_t = Some(s.t_us);

        match self.phase {
            Phase::Armed => {
                if self.trigger.pushes(&s, &self.bias) {
                    self.above += 1;
                } else {
                    self.above = 0;
                }
                if self.above >= self.trigger.hold_samples {
                    // The run starts where the sustained push began.
                    let trigger = self.count + 1 - self.above;
                    self.phase = Phase::Recording { trigger };
                }
            }
            Phase::Recording { .. } | Phase::Done { .. } => {}
        }

        self.count += 1;

        if let Phase::Recording { trigger } = self.phase {
            let after = (self.buf.len() - self.pre_trigger) as u32;
            if self.count - trigger >= after {
                self.phase = Phase::Done { trigger };
            }
        }

        self.is_done()
    }

    /// Puts the samples in time order and makes times relative to launch.
    ///
    /// # Panics
    ///
    /// If the run is not complete.
    pub fn finish(self) -> Capture {
        let Phase::Done { trigger } = self.phase else {
            panic!("Recorder::finish called before the run completed");
        };

        let n = self.buf.len() as u32;
        let valid = self.count.min(n);
        let first = self.count - valid;
        if self.count > n {
            self.buf.rotate_left((self.count % n) as usize);
        }
        let samples = &mut self.buf[..valid as usize];

        let trigger_index = trigger - first;
        let t0 = samples[trigger_index as usize].t_us;
        for s in samples.iter_mut() {
            s.t_us = s.t_us.wrapping_sub(t0);
        }

        Capture {
            samples,
            trigger_index,
            bias: self.bias,
            gaps: self.gaps,
        }
    }
}

/// The header stored at the start of each run slot in flash.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct RunHeader {
    /// Counts up from 1 across all runs ever stored.
    pub run_id: u32,
    pub sample_rate_hz: u16,
    pub sample_count: u32,
    pub trigger_index: u32,
    pub accel_lsb_per_g: u16,
    pub gyro_lsb_per_dps_x10: u16,
    pub forward_axis: Axis,
    pub forward_sign: i8,
    pub bias: [i16; 3],
    pub gaps: u32,
    /// FNV-1a hash of the sample bytes, to detect a damaged run.
    pub data_hash: u32,
    /// The trigger settings the run was recorded with. `None` and zeros in
    /// runs saved before they were recorded.
    pub trigger_mode: Option<TriggerMode>,
    pub trigger_threshold_mg: u16,
    pub trigger_hold_ms: u16,
}

impl RunHeader {
    pub const SIZE: usize = 64;
    const MAGIC: [u8; 4] = *b"DRG1";
    const VERSION: u16 = 1;

    pub fn to_bytes(&self) -> [u8; Self::SIZE] {
        let mut b = [0u8; Self::SIZE];
        b[0..4].copy_from_slice(&Self::MAGIC);
        b[4..6].copy_from_slice(&Self::VERSION.to_le_bytes());
        b[6..8].copy_from_slice(&self.sample_rate_hz.to_le_bytes());
        b[8..12].copy_from_slice(&self.run_id.to_le_bytes());
        b[12..16].copy_from_slice(&self.sample_count.to_le_bytes());
        b[16..20].copy_from_slice(&self.trigger_index.to_le_bytes());
        b[20..22].copy_from_slice(&self.accel_lsb_per_g.to_le_bytes());
        b[22..24].copy_from_slice(&self.gyro_lsb_per_dps_x10.to_le_bytes());
        b[24] = self.forward_axis as u8;
        b[25] = self.forward_sign as u8;
        for i in 0..3 {
            b[26 + 2 * i..28 + 2 * i].copy_from_slice(&self.bias[i].to_le_bytes());
        }
        b[32..36].copy_from_slice(&self.gaps.to_le_bytes());
        b[36..40].copy_from_slice(&self.data_hash.to_le_bytes());
        // Bytes 40..60 were zero before these existed, which reads as "not
        // recorded", so older runs still parse.
        b[40] = self.trigger_mode.map_or(0, TriggerMode::code);
        b[42..44].copy_from_slice(&self.trigger_threshold_mg.to_le_bytes());
        b[44..46].copy_from_slice(&self.trigger_hold_ms.to_le_bytes());
        let hash = fnv1a(FNV_INIT, &b[..60]);
        b[60..64].copy_from_slice(&hash.to_le_bytes());
        b
    }

    /// Parses a header. Returns `None` for an empty or damaged slot.
    pub fn from_bytes(b: &[u8; Self::SIZE]) -> Option<Self> {
        let u16_at = |i: usize| u16::from_le_bytes([b[i], b[i + 1]]);
        let u32_at = |i: usize| u32::from_le_bytes([b[i], b[i + 1], b[i + 2], b[i + 3]]);

        if b[0..4] != Self::MAGIC || u16_at(4) != Self::VERSION {
            return None;
        }
        if u32_at(60) != fnv1a(FNV_INIT, &b[..60]) {
            return None;
        }
        Some(RunHeader {
            sample_rate_hz: u16_at(6),
            run_id: u32_at(8),
            sample_count: u32_at(12),
            trigger_index: u32_at(16),
            accel_lsb_per_g: u16_at(20),
            gyro_lsb_per_dps_x10: u16_at(22),
            forward_axis: Axis::from_index(b[24])?,
            forward_sign: b[25] as i8,
            bias: [u16_at(26) as i16, u16_at(28) as i16, u16_at(30) as i16],
            gaps: u32_at(32),
            data_hash: u32_at(36),
            trigger_mode: TriggerMode::from_code(b[40]),
            trigger_threshold_mg: u16_at(42),
            trigger_hold_ms: u16_at(44),
        })
    }

    /// Run length after launch, in seconds.
    pub fn seconds_after_launch(&self) -> f32 {
        (self.sample_count - self.trigger_index) as f32 / self.sample_rate_hz as f32
    }
}

pub const FNV_INIT: u32 = 0x811c_9dc5;

/// 32-bit FNV-1a, continued from `hash` so it can run over data in chunks.
pub fn fnv1a(mut hash: u32, bytes: &[u8]) -> u32 {
    for &b in bytes {
        hash ^= b as u32;
        hash = hash.wrapping_mul(0x0100_0193);
    }
    hash
}
