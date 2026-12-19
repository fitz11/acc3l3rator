//! A minimal async driver for the InvenSense MPU-6050.
//!
//! It sets the sensor up to sample at a fixed rate and to raise its INT pin
//! when each sample is ready. INT stays high until the sample is read, so a
//! task that is briefly busy cannot miss the signal.

use embedded_hal_async::delay::DelayNs;
use embedded_hal_async::i2c::I2c;

/// I²C address with AD0 low (the GY-521 default).
pub const ADDRESS_AD0_LOW: u8 = 0x68;
/// I²C address with AD0 tied to 3.3 V.
pub const ADDRESS_AD0_HIGH: u8 = 0x69;

/// The `WHO_AM_I` value of a genuine MPU-6050. Clone chips often report
/// something else and still work, so this is only reported, not enforced.
pub const GENUINE_WHO_AM_I: u8 = 0x68;

mod reg {
    pub const SMPLRT_DIV: u8 = 0x19;
    pub const CONFIG: u8 = 0x1A;
    pub const GYRO_CONFIG: u8 = 0x1B;
    pub const ACCEL_CONFIG: u8 = 0x1C;
    pub const INT_PIN_CFG: u8 = 0x37;
    pub const INT_ENABLE: u8 = 0x38;
    pub const ACCEL_XOUT_H: u8 = 0x3B;
    pub const PWR_MGMT_1: u8 = 0x6B;
    pub const WHO_AM_I: u8 = 0x75;
}

/// Accelerometer full-scale range.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum AccelRange {
    G2 = 0,
    G4 = 1,
    G8 = 2,
    G16 = 3,
}

impl AccelRange {
    /// Raw counts per 1 g.
    pub const fn lsb_per_g(self) -> u16 {
        16_384 >> (self as u16)
    }
}

/// Gyroscope full-scale range.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum GyroRange {
    Dps250 = 0,
    Dps500 = 1,
    Dps1000 = 2,
    Dps2000 = 3,
}

impl GyroRange {
    /// Raw counts per 1 °/s, times ten (the datasheet values are 131, 65.5,
    /// 32.8 and 16.4).
    pub const fn lsb_per_dps_x10(self) -> u16 {
        match self {
            GyroRange::Dps250 => 1310,
            GyroRange::Dps500 => 655,
            GyroRange::Dps1000 => 328,
            GyroRange::Dps2000 => 164,
        }
    }
}

/// Digital low-pass filter setting, named by its accelerometer bandwidth.
///
/// The unfiltered setting is left out on purpose: it changes the gyro output
/// rate to 8 kHz, which would break [`MpuConfig::sample_rate_hz`].
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Dlpf {
    Hz184 = 1,
    Hz94 = 2,
    Hz44 = 3,
    Hz21 = 4,
    Hz10 = 5,
    Hz5 = 6,
}

#[derive(Clone, Copy, Debug)]
pub struct MpuConfig {
    pub accel_range: AccelRange,
    pub gyro_range: GyroRange,
    pub dlpf: Dlpf,
    /// Sample rate = 1 kHz / (1 + `sample_rate_div`).
    pub sample_rate_div: u8,
}

impl MpuConfig {
    pub const fn sample_rate_hz(&self) -> u32 {
        1_000 / (1 + self.sample_rate_div as u32)
    }
}

/// One reading, in raw sensor counts.
#[derive(Clone, Copy, Debug, Default)]
pub struct RawReading {
    pub accel: [i16; 3],
    pub gyro: [i16; 3],
    pub temp: i16,
}

#[derive(Debug)]
pub enum Error<E> {
    I2c(E),
    /// `WHO_AM_I` read back as 0x00 or 0xFF: nothing answered on the bus.
    NotDetected(u8),
}

impl<E> From<E> for Error<E> {
    fn from(e: E) -> Self {
        Error::I2c(e)
    }
}

pub struct Mpu6050<I> {
    i2c: I,
    address: u8,
}

impl<I: I2c> Mpu6050<I> {
    pub fn new(i2c: I, address: u8) -> Self {
        Self { i2c, address }
    }

    pub async fn who_am_i(&mut self) -> Result<u8, I::Error> {
        let mut buf = [0u8; 1];
        self.i2c
            .write_read(self.address, &[reg::WHO_AM_I], &mut buf)
            .await?;
        Ok(buf[0])
    }

    /// Resets and configures the sensor. Returns its `WHO_AM_I` value.
    pub async fn init(
        &mut self,
        config: &MpuConfig,
        delay: &mut impl DelayNs,
    ) -> Result<u8, Error<I::Error>> {
        let who = self.who_am_i().await?;
        if who == 0x00 || who == 0xFF {
            return Err(Error::NotDetected(who));
        }

        // Reset every register, then wake up using the X gyro's PLL as the
        // clock (more stable than the internal oscillator).
        self.write(reg::PWR_MGMT_1, 0x80).await?;
        delay.delay_ms(100).await;
        self.write(reg::PWR_MGMT_1, 0x01).await?;
        delay.delay_ms(10).await;

        self.write(reg::SMPLRT_DIV, config.sample_rate_div).await?;
        self.write(reg::CONFIG, config.dlpf as u8).await?;
        self.write(reg::GYRO_CONFIG, (config.gyro_range as u8) << 3)
            .await?;
        self.write(reg::ACCEL_CONFIG, (config.accel_range as u8) << 3)
            .await?;

        // INT: active high, push-pull, held high until any register read.
        self.write(reg::INT_PIN_CFG, 0b0011_0000).await?;
        // Raise INT when a new sample is ready.
        self.write(reg::INT_ENABLE, 0x01).await?;

        Ok(who)
    }

    /// Reads the latest accelerometer, temperature and gyro values in one
    /// burst. This also clears the data-ready interrupt.
    pub async fn read(&mut self) -> Result<RawReading, I::Error> {
        let mut b = [0u8; 14];
        self.i2c
            .write_read(self.address, &[reg::ACCEL_XOUT_H], &mut b)
            .await?;
        let word = |i: usize| i16::from_be_bytes([b[i], b[i + 1]]);
        Ok(RawReading {
            accel: [word(0), word(2), word(4)],
            temp: word(6),
            gyro: [word(8), word(10), word(12)],
        })
    }

    async fn write(&mut self, register: u8, value: u8) -> Result<(), I::Error> {
        self.i2c.write(self.address, &[register, value]).await
    }
}
