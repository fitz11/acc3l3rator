//! Drag-run accelerometer logger for the Seeed XIAO ESP32C3 + MPU-6050.
//!
//! On power-up it zeroes the sensor, arms, and records one run when it sees
//! a sustained launch. The run is saved to flash, so the board can be
//! unplugged and read later over USB with the `dump` command.
//!
//! Wiring: SDA → D4/GPIO6, SCL → D5/GPIO7, INT → D2/GPIO4, VCC → 5V.
//! Status LED (WS2812B): DIN → D3/GPIO5. See `led.rs` for what it shows.

#![no_std]
#![no_main]
#![deny(
    clippy::mem_forget,
    reason = "mem::forget is generally not safe to do with esp_hal types, especially those \
    holding buffers for the duration of a data transfer."
)]
#![deny(clippy::large_stack_frames)]

use core::cell::Cell;

use acc3l3rator::config;
use acc3l3rator::led::{self, Ws2812};
use acc3l3rator::mpu6050::{self, Mpu6050};
use acc3l3rator::run::{Capture, Recorder, RunHeader, Sample, Trigger, horizontal_sq};
use acc3l3rator::status::{Status, StorageHealth};
use acc3l3rator::storage::{RunStore, SCRATCH_SIZE, StoredRun};
use critical_section::Mutex;
use embassy_executor::Spawner;
use embassy_futures::select::{Either3, select3};
use embassy_sync::blocking_mutex::raw::CriticalSectionRawMutex;
use embassy_sync::signal::Signal;
use embassy_time::{Delay, Duration, Instant, Ticker, Timer, with_timeout};
use embedded_io_async::Read;
use esp_hal::Async;
use esp_hal::clock::CpuClock;
use esp_hal::gpio::{Input, InputConfig, Pull};
use esp_hal::i2c::master::{Config as I2cConfig, I2c};
use esp_hal::rmt::{Rmt, TxChannelCreator};
use esp_hal::time::Rate;
use esp_hal::timer::timg::TimerGroup;
use esp_hal::usb::usb_serial_jtag::UsbSerialJtag;
use esp_println::{print, println};
use esp_storage::FlashStorage;
use static_cell::ConstStaticCell;

#[panic_handler]
fn panic(info: &core::panic::PanicInfo) -> ! {
    println!("PANIC: {info}");
    loop {}
}

extern crate alloc;

// This creates a default app-descriptor required by the esp-idf bootloader.
// For more information see: <https://docs.espressif.com/projects/esp-idf/en/stable/esp32/api-reference/system/app_image_format.html#application-description>
esp_bootloader_esp_idf::esp_app_desc!();

static STATUS: Mutex<Cell<Status>> = Mutex::new(Cell::new(Status::Starting));
static STORAGE: Mutex<Cell<StorageHealth>> = Mutex::new(Cell::new(StorageHealth::Unknown));
static LATEST: Mutex<Cell<Option<Sample>>> = Mutex::new(Cell::new(None));
static BIAS: Mutex<Cell<[i16; 3]>> = Mutex::new(Cell::new([0; 3]));

/// The sampler hands a finished run to the main task through this.
static CAPTURE_DONE: Signal<CriticalSectionRawMutex, Capture> = Signal::new();

static RUN_BUFFER: ConstStaticCell<[Sample; config::RUN_SAMPLES]> =
    ConstStaticCell::new([Sample::ZERO; config::RUN_SAMPLES]);
static FLASH_SCRATCH: ConstStaticCell<[u8; SCRATCH_SIZE]> = ConstStaticCell::new([0; SCRATCH_SIZE]);

fn set<T: Copy>(cell: &Mutex<Cell<T>>, value: T) {
    critical_section::with(|cs| cell.borrow(cs).set(value));
}

fn get<T: Copy>(cell: &Mutex<Cell<T>>) -> T {
    critical_section::with(|cs| cell.borrow(cs).get())
}

const LSB_PER_G: f32 = config::MPU.accel_range.lsb_per_g() as f32;
const LSB_PER_DPS: f32 = config::MPU.gyro_range.lsb_per_dps_x10() as f32 / 10.0;

const fn ms_to_samples(ms: u32) -> u32 {
    let n = (ms * config::SAMPLE_RATE_HZ).div_ceil(1000);
    if n == 0 { 1 } else { n }
}

#[allow(
    clippy::large_stack_frames,
    reason = "it's not unusual to allocate larger buffers etc. in main"
)]
#[esp_rtos::main]
async fn main(spawner: Spawner) -> ! {
    let config = esp_hal::Config::default().with_cpu_clock(CpuClock::max());
    let peripherals = esp_hal::init(config);

    esp_alloc::heap_allocator!(#[esp_hal::ram(reclaimed)] size: 66320);

    let timg0 = TimerGroup::new(peripherals.TIMG0);
    esp_rtos::start(timg0.timer0, peripherals.FROM_CPU_INTR0);

    println!();
    println!("acc3l3rator {}", env!("CARGO_PKG_VERSION"));

    // Status LED first, so it shows something from the start.
    let rmt = Rmt::new(peripherals.RMT, Rate::from_mhz(Ws2812::RMT_FREQUENCY_MHZ))
        .expect("valid RMT clock")
        .into_async();
    let led_channel = rmt
        .channel0
        .configure_tx(&Ws2812::tx_config())
        .expect("valid RMT channel config")
        .with_pin(peripherals.GPIO5);
    spawner.spawn(status_led(Ws2812::new(led_channel)).expect("LED task not already running"));

    let i2c = I2c::new(
        peripherals.I2C0,
        I2cConfig::default().with_frequency(Rate::from_khz(400)),
    )
    .expect("valid I2C config")
    .with_sda(peripherals.GPIO6)
    .with_scl(peripherals.GPIO7)
    .into_async();
    let imu = Mpu6050::new(i2c, mpu6050::ADDRESS_AD0_LOW);
    let int_pin = Input::new(
        peripherals.GPIO4,
        InputConfig::default().with_pull(Pull::Down),
    );

    spawner.spawn(
        sampler(
            Sensor {
                imu,
                int_pin,
                int_warned: false,
            },
            RUN_BUFFER.take(),
        )
        .expect("sampler task not already running"),
    );

    let mut store = match RunStore::open(FlashStorage::new(peripherals.FLASH), FLASH_SCRATCH.take())
    {
        Ok(store) => Some(store),
        Err(e) => {
            println!(
                "ERROR: run storage unavailable ({e:?}). Runs will not be saved. \
                 Flash with `cargo run --release` so partitions.csv is used."
            );
            None
        }
    };
    match store.as_mut() {
        Some(store) => {
            list_runs(store);
            update_storage_health(store);
        }
        None => set(&STORAGE, StorageHealth::Missing),
    }
    println!("Type `help` for commands.");

    let usb = UsbSerialJtag::new(peripherals.USB_DEVICE).into_async();
    let (mut rx, _tx) = usb.split();
    let mut console = Console::new();

    loop {
        let live = console.live;
        let tick = async move {
            if live {
                Timer::after_millis(100).await
            } else {
                core::future::pending().await
            }
        };
        let mut buf = [0u8; 64];
        match select3(CAPTURE_DONE.wait(), rx.read(&mut buf), tick).await {
            Either3::First(capture) => save_capture(&mut store, &capture),
            Either3::Second(Ok(n)) => console.feed(&buf[..n], &mut store),
            Either3::Second(Err(_)) => {}
            Either3::Third(()) => print_live(),
        }
    }
}

// ---------------------------------------------------------------------------
// Sampling

type Imu = Mpu6050<I2c<'static, Async>>;

struct Sensor {
    imu: Imu,
    int_pin: Input<'static>,
    int_warned: bool,
}

impl Sensor {
    /// Waits for the next sample. Retries forever if the bus fails.
    async fn next(&mut self) -> Sample {
        loop {
            // INT goes high when a sample is ready and stays high until it
            // is read. The timeout keeps things running (at a poorer timing)
            // if the INT wire is missing.
            let ready =
                with_timeout(Duration::from_millis(100), self.int_pin.wait_for_high()).await;
            if ready.is_err() && !self.int_warned {
                println!("WARNING: no data-ready signal on INT (D2/GPIO4). Check the INT wire.");
                self.int_warned = true;
            }
            let t_us = Instant::now().as_micros() as u32 as i32;
            match self.imu.read().await {
                Ok(r) => {
                    let s = Sample {
                        t_us,
                        accel: r.accel,
                        gyro: r.gyro,
                    };
                    set(&LATEST, Some(s));
                    return s;
                }
                Err(e) => {
                    println!("ERROR: sensor read failed: {e:?}");
                    Timer::after_millis(100).await;
                }
            }
        }
    }
}

#[embassy_executor::task]
async fn sampler(mut sensor: Sensor, buf: &'static mut [Sample; config::RUN_SAMPLES]) {
    loop {
        match sensor.imu.init(&config::MPU, &mut Delay).await {
            Ok(who) => {
                report_sensor_found(who);
                break;
            }
            Err(e) => {
                set(&STATUS, Status::SensorError);
                println!("ERROR: sensor not responding ({e:?}). Check wiring; retrying in 2 s.");
                Timer::after_secs(2).await;
            }
        }
    }

    let trigger = Trigger {
        mode: config::TRIGGER_MODE,
        axis: config::FORWARD_AXIS,
        sign: config::FORWARD_SIGN,
        threshold: (config::TRIGGER_THRESHOLD_G * LSB_PER_G) as i32,
        hold_samples: ms_to_samples(config::TRIGGER_HOLD_MS),
    };

    let bias = zero(&mut sensor, &trigger).await;
    set(&BIAS, bias);

    let mut recorder = Recorder::new(
        buf,
        config::PRE_TRIGGER_SAMPLES,
        trigger,
        bias,
        config::SAMPLE_RATE_HZ,
    );
    set(&STATUS, Status::Armed);
    println!("Armed. Waiting for launch.");

    loop {
        let sample = sensor.next().await;
        let was_triggered = recorder.is_triggered();
        if recorder.push(sample) {
            break;
        }
        if !was_triggered && recorder.is_triggered() {
            set(&STATUS, Status::Recording);
            println!("Launch detected. Recording.");
        }
    }

    set(&STATUS, Status::Saving);
    println!("Recording complete. Saving.");
    CAPTURE_DONE.signal(recorder.finish());

    // One run per power-up, so the drive back cannot overwrite it. Keep
    // reading so `live` still works.
    loop {
        sensor.next().await;
    }
}

#[inline(never)]
fn report_sensor_found(who: u8) {
    let note = if who == mpu6050::GENUINE_WHO_AM_I {
        ""
    } else {
        " (not a genuine MPU-6050 ID; probably a clone, carrying on)"
    };
    println!(
        "Sensor found: WHO_AM_I=0x{who:02x}{note}. {} Hz, ±{} g.",
        config::SAMPLE_RATE_HZ,
        32_768 / config::MPU.accel_range.lsb_per_g() as u32,
    );
}

/// Measures the at-rest reading of each axis. Starts over if the car moves.
async fn zero(sensor: &mut Sensor, trigger: &Trigger) -> [i16; 3] {
    set(&STATUS, Status::Zeroing { moved: false });
    let n = ms_to_samples(config::CALIBRATION_MS);
    let max_swing = (config::CALIBRATION_STILL_G * LSB_PER_G) as i32;
    let axis = trigger.axis.index();

    loop {
        println!(
            "Zeroing. Keep the car still for {} ms.",
            config::CALIBRATION_MS
        );
        let mut sum = [0i32; 3];
        let (mut lo, mut hi) = (i32::MAX, i32::MIN);
        for _ in 0..n {
            let s = sensor.next().await;
            for (acc, &v) in sum.iter_mut().zip(&s.accel) {
                *acc += v as i32;
            }
            lo = lo.min(s.accel[axis] as i32);
            hi = hi.max(s.accel[axis] as i32);
        }
        if hi - lo > max_swing {
            println!(
                "Moved during zeroing (swing {:.3} g). Trying again.",
                (hi - lo) as f32 / LSB_PER_G
            );
            set(&STATUS, Status::Zeroing { moved: true });
            continue;
        }
        let bias = sum.map(|total| (total / n as i32) as i16);
        report_zeroed(&bias);
        return bias;
    }
}

#[inline(never)]
fn report_zeroed(bias: &[i16; 3]) {
    println!(
        "Zeroed: x={:.3} g, y={:.3} g, z={:.3} g at rest.",
        bias[0] as f32 / LSB_PER_G,
        bias[1] as f32 / LSB_PER_G,
        bias[2] as f32 / LSB_PER_G,
    );
}

// ---------------------------------------------------------------------------
// Status LED

#[embassy_executor::task]
async fn status_led(mut led: Ws2812) {
    let start = Instant::now();
    let mut ticker = Ticker::every(Duration::from_millis(20));
    let mut shown: Option<led::Rgb> = None;
    let mut since_sent = 0u32;
    let mut warned = false;
    loop {
        let t_ms = start.elapsed().as_millis() as u32;
        let color = led::pattern(get(&STATUS), get(&STORAGE), t_ms).scale(config::LED_BRIGHTNESS);
        // Send on change, and once a second anyway in case electrical noise
        // corrupted the last frame.
        since_sent += 1;
        if shown != Some(color) || since_sent >= 50 {
            match led.set(color).await {
                Ok(()) => shown = Some(color),
                Err(e) if !warned => {
                    println!("WARNING: status LED write failed: {e:?}");
                    warned = true;
                }
                Err(_) => {}
            }
            since_sent = 0;
        }
        ticker.next().await;
    }
}

// ---------------------------------------------------------------------------
// Saving and reading runs

fn save_capture(store: &mut Option<RunStore>, capture: &Capture) {
    let Some(store) = store.as_mut() else {
        println!("ERROR: run captured but storage is unavailable; it was not saved.");
        set(&STATUS, Status::SaveFailed);
        return;
    };
    let template = RunHeader {
        run_id: 0,
        sample_rate_hz: config::SAMPLE_RATE_HZ as u16,
        sample_count: 0,
        trigger_index: 0,
        accel_lsb_per_g: config::MPU.accel_range.lsb_per_g(),
        gyro_lsb_per_dps_x10: config::MPU.gyro_range.lsb_per_dps_x10(),
        forward_axis: config::FORWARD_AXIS,
        forward_sign: config::FORWARD_SIGN,
        bias: [0; 3],
        gaps: 0,
        data_hash: 0,
    };
    match store.save(capture, template) {
        Ok(run) => {
            println!(
                "Saved run {} ({} samples, {} missed-sample gaps).",
                run.header.run_id, run.header.sample_count, run.header.gaps
            );
            set(
                &STATUS,
                Status::Saved {
                    run_id: run.header.run_id,
                },
            );
            update_storage_health(store);
        }
        Err(e) => {
            println!("ERROR: saving the run failed: {e:?}");
            set(&STATUS, Status::SaveFailed);
        }
    }
}

/// Records whether the next run has a free slot, for the LED.
fn update_storage_health(store: &mut RunStore) {
    let mut used = 0;
    let health = match store.for_each_run(|_| used += 1) {
        Ok(()) if used >= store.slot_count() => StorageHealth::Full,
        Ok(()) => StorageHealth::Ok,
        Err(_) => StorageHealth::Missing,
    };
    set(&STORAGE, health);
}

fn list_runs(store: &mut RunStore) {
    let mut used = 0;
    let result = store.for_each_run(|run| {
        used += 1;
        let h = run.header;
        println!(
            "  run {:>3}: {:.1} s after launch, {} Hz, {} gaps (slot {})",
            h.run_id,
            h.seconds_after_launch(),
            h.sample_rate_hz,
            h.gaps,
            run.slot
        );
    });
    match result {
        Ok(()) => println!("{used} of {} run slots used.", store.slot_count()),
        Err(e) => println!("ERROR: reading runs failed: {e:?}"),
    }
}

/// Prints a run as CSV between `=== BEGIN RUN n` and `=== END RUN n` lines.
fn dump_run(store: &mut RunStore, run_id: Option<u32>) {
    let run: StoredRun = match store.find(run_id) {
        Ok(Some(run)) => run,
        Ok(None) => {
            println!("ERROR: no such run.");
            return;
        }
        Err(e) => {
            println!("ERROR: reading runs failed: {e:?}");
            return;
        }
    };

    let h = run.header;
    print_csv_header(&h);
    let result = store.read_samples(&run, |s| print_csv_row(&h, s));
    match result {
        Ok(ok) => println!(
            "=== END RUN {} checksum={}",
            h.run_id,
            if ok { "ok" } else { "BAD" }
        ),
        Err(e) => println!("=== END RUN {} error={e:?}", h.run_id),
    }
}

/// Prints the CSV's header: `# key=value` lines in sections, then the
/// column names that start the data.
///
/// - `[config]`: how the firmware was set up when this run was recorded,
///   taken from the run's own header in flash, not from the firmware
///   running now.
/// - `[run]`: facts about this recording.
/// - `[data]`: the samples follow.
///
/// Readers should ignore keys and sections they don't know, so more can be
/// added. Bump `format` for changes an old reader would get wrong.
#[inline(never)]
fn print_csv_header(h: &RunHeader) {
    let per_g = h.accel_lsb_per_g as f32;
    println!("=== BEGIN RUN {}", h.run_id);
    println!("# acc3l3rator run format=2");
    println!("# [config]");
    println!("# sample_rate_hz={}", h.sample_rate_hz);
    println!("# [run]");
    println!("# run_id={}", h.run_id);
    println!("# samples={}", h.sample_count);
    println!("# trigger_index={}", h.trigger_index);
    println!(
        "# forward_axis={}{}",
        if h.forward_sign < 0 { "-" } else { "+" },
        h.forward_axis.name()
    );
    println!(
        "# bias_g={:.4},{:.4},{:.4}",
        h.bias[0] as f32 / per_g,
        h.bias[1] as f32 / per_g,
        h.bias[2] as f32 / per_g,
    );
    println!("# gaps={}", h.gaps);
    println!("# [data]");
    println!("t_s,ax_g,ay_g,az_g,gx_dps,gy_dps,gz_dps,fwd_g");
}

#[inline(never)]
fn print_csv_row(h: &RunHeader, s: &Sample) {
    let per_g = h.accel_lsb_per_g as f32;
    let per_dps = h.gyro_lsb_per_dps_x10 as f32 / 10.0;
    let fwd = h.forward_axis.index();
    let fwd_g = h.forward_sign as f32 * (s.accel[fwd] as f32 - h.bias[fwd] as f32) / per_g;
    println!(
        "{:.4},{:.4},{:.4},{:.4},{:.2},{:.2},{:.2},{:.4}",
        s.t_us as f32 / 1e6,
        s.accel[0] as f32 / per_g,
        s.accel[1] as f32 / per_g,
        s.accel[2] as f32 / per_g,
        s.gyro[0] as f32 / per_dps,
        s.gyro[1] as f32 / per_dps,
        s.gyro[2] as f32 / per_dps,
        fwd_g,
    );
}

fn print_live() {
    let Some(s) = get(&LATEST) else { return };
    let bias = get(&BIAS);
    let fwd = config::FORWARD_AXIS.index();
    let fwd_g =
        config::FORWARD_SIGN as f32 * (s.accel[fwd] as i32 - bias[fwd] as i32) as f32 / LSB_PER_G;
    let horiz_g = horizontal_sq(&s.accel, &bias).isqrt() as f32 / LSB_PER_G;
    println!(
        "fwd {:+.3} g | accel x {:+.3} y {:+.3} z {:+.3} g | gyro x {:+.1} y {:+.1} z {:+.1} dps \
         | horiz {:.3} g",
        fwd_g,
        s.accel[0] as f32 / LSB_PER_G,
        s.accel[1] as f32 / LSB_PER_G,
        s.accel[2] as f32 / LSB_PER_G,
        s.gyro[0] as f32 / LSB_PER_DPS,
        s.gyro[1] as f32 / LSB_PER_DPS,
        s.gyro[2] as f32 / LSB_PER_DPS,
        horiz_g,
    );
}

#[inline(never)]
fn print_status() {
    println!("Status: {:?}, storage: {:?}", get(&STATUS), get(&STORAGE));
    println!(
        "Sample rate {} Hz, forward axis {}{}, trigger {} g {} for {} ms.",
        config::SAMPLE_RATE_HZ,
        if config::FORWARD_SIGN < 0 { "-" } else { "+" },
        config::FORWARD_AXIS.name(),
        config::TRIGGER_THRESHOLD_G,
        config::TRIGGER_MODE.name(),
        config::TRIGGER_HOLD_MS,
    );
}

// ---------------------------------------------------------------------------
// Serial console

const HELP: &str = "\
Commands:
  status        what the logger is doing
  list          stored runs
  dump [id]     print a run as CSV (newest if no id)
  live          toggle a 10 Hz readout of the sensor
  erase yes     delete every stored run
  help          this text";

struct Console {
    line: [u8; 64],
    len: usize,
    live: bool,
}

impl Console {
    const fn new() -> Self {
        Self {
            line: [0; 64],
            len: 0,
            live: false,
        }
    }

    fn feed(&mut self, bytes: &[u8], store: &mut Option<RunStore>) {
        for &b in bytes {
            match b {
                b'\r' | b'\n' if self.len > 0 => {
                    println!();
                    let len = core::mem::take(&mut self.len);
                    let line = self.line;
                    self.run(&line[..len], store);
                }
                // Backspace / delete
                0x08 | 0x7f if self.len > 0 => {
                    self.len -= 1;
                    print!("\x08 \x08");
                }
                b if (b.is_ascii_graphic() || b == b' ') && self.len < self.line.len() => {
                    self.line[self.len] = b;
                    self.len += 1;
                    print!("{}", b as char);
                }
                _ => {}
            }
        }
    }

    fn run(&mut self, line: &[u8], store: &mut Option<RunStore>) {
        let Ok(line) = core::str::from_utf8(line) else {
            return;
        };
        let mut words = line.split_ascii_whitespace();
        let cmd = words.next().unwrap_or("");
        let arg = words.next();

        if matches!(cmd, "list" | "dump" | "erase") && store.is_none() {
            println!("ERROR: run storage is unavailable.");
            return;
        }

        match (cmd, arg) {
            ("help", _) => println!("{HELP}"),
            ("status", _) => print_status(),
            ("list", _) => list_runs(store.as_mut().unwrap()),
            ("dump", None) => dump_run(store.as_mut().unwrap(), None),
            ("dump", Some(id)) => match id.parse() {
                Ok(id) => dump_run(store.as_mut().unwrap(), Some(id)),
                Err(_) => println!("ERROR: `{id}` is not a run id."),
            },
            ("live", _) => {
                self.live = !self.live;
                println!("Live readout {}.", if self.live { "on" } else { "off" });
            }
            ("erase", Some("yes")) => match store.as_mut().unwrap().erase_all() {
                Ok(()) => println!("All runs erased."),
                Err(e) => println!("ERROR: erase failed: {e:?}"),
            },
            ("erase", _) => println!("This deletes every stored run. Type `erase yes` to confirm."),
            _ => println!("Unknown command `{cmd}`. Type `help`."),
        }
    }
}
