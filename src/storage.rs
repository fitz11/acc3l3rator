//! Stores runs in the `runlog` flash partition so they survive power-off.
//!
//! The partition is split into fixed-size slots, one run per slot. Each slot
//! starts with a [`RunHeader`] sector followed by the samples. A new run goes
//! into an empty slot, or replaces the oldest run when all slots are full.
//!
//! The header is written last, so a run cut short by a power loss leaves an
//! empty slot instead of a damaged one.

use esp_bootloader_esp_idf::partitions::{self, PARTITION_TABLE_MAX_LEN};
use esp_storage::FlashStorage;

use crate::run::{Capture, FNV_INIT, RunHeader, Sample, fnv1a};

pub const PARTITION_LABEL: &str = "runlog";
pub const SLOT_SIZE: u32 = 0x3_0000;
const SECTOR: u32 = FlashStorage::SECTOR_SIZE;
/// Bytes of sample data a slot can hold (everything after the header sector).
pub const SLOT_DATA_CAPACITY: usize = (SLOT_SIZE - SECTOR) as usize;

/// Size of the scratch buffer [`RunStore`] needs.
pub const SCRATCH_SIZE: usize = SECTOR as usize;
const SAMPLES_PER_CHUNK: usize = SCRATCH_SIZE / Sample::SIZE;

#[derive(Debug)]
pub enum StoreError {
    PartitionTable(partitions::Error),
    /// No partition with the label asked for: the firmware was flashed
    /// without (this version of) `partitions.csv`.
    NoPartition,
    /// The partition is smaller than one slot.
    TooSmall,
    Flash,
    /// The run does not fit in a slot.
    RunTooLong,
}

/// Reads the start of the partition labelled `label` (up to the scratch
/// buffer's size) into `scratch`, and returns how many bytes it read.
pub fn read_partition_start(
    flash: &mut FlashStorage<'static>,
    scratch: &mut [u8; SCRATCH_SIZE],
    label: &str,
) -> Result<usize, StoreError> {
    let table = partitions::read_partition_table(flash, &mut scratch[..PARTITION_TABLE_MAX_LEN])
        .map_err(StoreError::PartitionTable)?;
    let entry = table
        .iter()
        .find(|p| p.label_as_str() == label)
        .ok_or(StoreError::NoPartition)?;
    let (offset, len) = (entry.offset(), (entry.len() as usize).min(SCRATCH_SIZE));
    flash
        .read(offset, &mut scratch[..len])
        .map_err(|_| StoreError::Flash)?;
    Ok(len)
}

/// A stored run and where it lives.
#[derive(Clone, Copy, Debug)]
pub struct StoredRun {
    pub slot: u32,
    pub header: RunHeader,
}

pub struct RunStore {
    flash: FlashStorage<'static>,
    base: u32,
    slots: u32,
    scratch: &'static mut [u8; SCRATCH_SIZE],
}

impl RunStore {
    pub fn open(
        mut flash: FlashStorage<'static>,
        scratch: &'static mut [u8; SCRATCH_SIZE],
    ) -> Result<Self, StoreError> {
        // Borrow the scratch buffer for the partition table; it is small
        // enough to fit.
        const _: () = assert!(PARTITION_TABLE_MAX_LEN <= SCRATCH_SIZE);
        let table =
            partitions::read_partition_table(&mut flash, &mut scratch[..PARTITION_TABLE_MAX_LEN])
                .map_err(StoreError::PartitionTable)?;
        let entry = table
            .iter()
            .find(|p| p.label_as_str() == PARTITION_LABEL)
            .ok_or(StoreError::NoPartition)?;

        let slots = entry.len() / SLOT_SIZE;
        if slots == 0 {
            return Err(StoreError::TooSmall);
        }

        Ok(Self {
            base: entry.offset(),
            slots,
            flash,
            scratch,
        })
    }

    pub fn slot_count(&self) -> u32 {
        self.slots
    }

    fn slot_base(&self, slot: u32) -> u32 {
        self.base + slot * SLOT_SIZE
    }

    pub fn read_header(&mut self, slot: u32) -> Result<Option<RunHeader>, StoreError> {
        let mut b = [0u8; RunHeader::SIZE];
        self.flash
            .read(self.slot_base(slot), &mut b)
            .map_err(|_| StoreError::Flash)?;
        Ok(RunHeader::from_bytes(&b))
    }

    /// Calls `f` for every stored run, in slot order.
    pub fn for_each_run(&mut self, mut f: impl FnMut(StoredRun)) -> Result<(), StoreError> {
        for slot in 0..self.slots {
            if let Some(header) = self.read_header(slot)? {
                f(StoredRun { slot, header });
            }
        }
        Ok(())
    }

    /// Finds a run by id, or the newest run when `run_id` is `None`.
    pub fn find(&mut self, run_id: Option<u32>) -> Result<Option<StoredRun>, StoreError> {
        let mut best: Option<StoredRun> = None;
        self.for_each_run(|run| {
            let pick = match run_id {
                Some(id) => run.header.run_id == id,
                None => best.is_none_or(|b| run.header.run_id > b.header.run_id),
            };
            if pick {
                best = Some(run);
            }
        })?;
        Ok(best)
    }

    /// Saves a run and returns where it went.
    pub fn save(
        &mut self,
        capture: &Capture,
        header_template: RunHeader,
    ) -> Result<StoredRun, StoreError> {
        if capture.samples.len() * Sample::SIZE > SLOT_DATA_CAPACITY {
            return Err(StoreError::RunTooLong);
        }

        // Pick an empty slot, otherwise the one with the oldest run.
        let mut target: Option<(u32, Option<u32>)> = None;
        let mut newest_id = 0;
        for slot in 0..self.slots {
            let id = self.read_header(slot)?.map(|h| h.run_id);
            newest_id = newest_id.max(id.unwrap_or(0));
            let better = match (target, id) {
                (None, _) => true,
                (Some((_, Some(_))), None) => true,
                (Some((_, Some(old))), Some(id)) => id < old,
                (Some((_, None)), _) => false,
            };
            if better {
                target = Some((slot, id));
            }
        }
        let slot = target.map_or(0, |(slot, _)| slot);
        let base = self.slot_base(slot);

        // Invalidate the slot first so a power loss mid-write leaves it empty.
        self.flash
            .write(base, &[0u8; RunHeader::SIZE])
            .map_err(|_| StoreError::Flash)?;

        let mut hash = FNV_INIT;
        let mut offset = base + SECTOR;
        for chunk in capture.samples.chunks(SAMPLES_PER_CHUNK) {
            let bytes = &mut self.scratch[..chunk.len() * Sample::SIZE];
            for (dst, s) in bytes
                .as_chunks_mut::<{ Sample::SIZE }>()
                .0
                .iter_mut()
                .zip(chunk)
            {
                *dst = s.to_bytes();
            }
            hash = fnv1a(hash, bytes);
            self.flash
                .write(offset, bytes)
                .map_err(|_| StoreError::Flash)?;
            offset += bytes.len() as u32;
        }

        let header = RunHeader {
            run_id: newest_id + 1,
            sample_count: capture.samples.len() as u32,
            trigger_index: capture.trigger_index,
            bias: capture.bias,
            gaps: capture.gaps,
            data_hash: hash,
            ..header_template
        };
        self.flash
            .write(base, &header.to_bytes())
            .map_err(|_| StoreError::Flash)?;

        Ok(StoredRun { slot, header })
    }

    /// Reads a stored run's samples in chunks, calling `f` for each sample
    /// in order. Returns whether the data matches the hash in the header.
    pub fn read_samples(
        &mut self,
        run: &StoredRun,
        mut f: impl FnMut(&Sample),
    ) -> Result<bool, StoreError> {
        let total = run.header.sample_count as usize;
        let mut offset = self.slot_base(run.slot) + SECTOR;
        let mut hash = FNV_INIT;
        let mut done = 0;
        while done < total {
            let n = (total - done).min(SAMPLES_PER_CHUNK);
            let bytes = &mut self.scratch[..n * Sample::SIZE];
            self.flash
                .read(offset, bytes)
                .map_err(|_| StoreError::Flash)?;
            hash = fnv1a(hash, bytes);
            for raw in bytes.as_chunks::<{ Sample::SIZE }>().0 {
                f(&Sample::from_bytes(raw));
            }
            offset += bytes.len() as u32;
            done += n;
        }
        Ok(hash == run.header.data_hash)
    }

    /// Deletes every stored run.
    pub fn erase_all(&mut self) -> Result<(), StoreError> {
        for slot in 0..self.slots {
            if self.read_header(slot)?.is_some() {
                let base = self.slot_base(slot);
                self.flash
                    .write(base, &[0u8; RunHeader::SIZE])
                    .map_err(|_| StoreError::Flash)?;
            }
        }
        Ok(())
    }
}
