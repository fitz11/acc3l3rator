# acc3l3rator: wheel, driveshaft and engine RPM

Design notes · 2026-12-20 · Status: exploration, not scheduled

## Summary

Add wheel speed, driveshaft speed and engine RPM to the logger with sensors that do not touch the car's electronics: Hall-effect sensors reading magnets or an existing toothed ring, and an inductive clamp on a spark plug wire. It costs one thin cable per sensor, about 8–10 m for all three, and the effect on performance is negligible as long as everything is fastened properly.

**Goals**

- Ground speed, driven-wheel speed and engine RPM, logged on the same clock as the accelerometer.
- No connection to the car's wiring, ECU or 12 V system.
- Enough resolution at launch, where the interesting data is.

**Non-goals**

- OBD-II. It updates at roughly 10–20 Hz with lag, too slow for a drag pass.
- Tapping the ABS sensors or the tach wire. Both work, but both connect to the car's electronics.

## What to measure

The three signals are most useful together:

| Signal | Tells you |
| --- | --- |
| Undriven wheel | True ground speed |
| Driveshaft or driven wheel | Speed including tire slip |
| Engine | RPM |

The ratios between them show tire spin and clutch or converter slip directly. The accelerometer alone can't separate those.

### Wheel speed

A Hall sensor on the knuckle or upright, pointed at magnets on the hub or wheel.

- Mount the sensor on a part that moves with the wheel, like the knuckle or caliper bracket, not on the body. Then suspension travel and steering can't change the gap. Aim for a 2–5 mm gap with neodymium magnets.
- One magnet gives one pulse per revolution. At 150 mph that's about 30 Hz, which is fine. At launch it's about 1 Hz, which is useless. Use 4–8 magnets spaced evenly around the hub, or use a gear-tooth Hall sensor (Allegro ATS series, Honeywell GT101) that reads the car's ABS tone ring or the brake rotor's cooling vanes. A tone ring gives 40–50 pulses per revolution with no magnets at all.

### Driveshaft speed (rear-drive cars)

Two magnets on the driveshaft, 180° apart, held with a hose clamp, and a sensor on the tunnel or a crossmember. The driveshaft spins faster than the wheels by the final-drive ratio, so it gives better resolution than a wheel with the same number of magnets.

### Engine RPM

- **Inductive clamp** around one spark plug wire, the same idea as a timing light pickup. Easiest option: no wiring into the car and no contact with anything. On a 4-stroke you get one pulse every 2 crank revolutions (about 67 Hz at 8000 rpm), or one per revolution with wasted-spark ignition.
- **Coil-on-plug engines** have no plug wires. Options there are a pickup loop taped around one coil's harness (noisier), or a magnet or reflective tape on the crank pulley read by a Hall or IR sensor.

## Wiring

- **Per sensor:** a 3-conductor shielded cable (5 V, GND, signal), about 2–4 m. The front wheel cable runs through the wheel well, along the frame, and through a firewall grommet or the door seal. The driveshaft and engine cables are shorter.
- **Routing:** zip-tie every 15–20 cm. Put a weatherproof connector (e.g. Deutsch DT) at the logger box so it unplugs.
- **Power:** Hall sensors draw about 5–10 mA each. The existing USB power bank is enough, and nothing connects to the car's 12 V.
- **Signal conditioning:** most Hall sensors have open-collector outputs. Pull the signal up to 3.3 V, not 5 V, so the 5 V sensor supply can't reach the ESP32. Add a small RC filter against ignition noise.

### Pins

The firmware already uses D2 (INT), D3 (LED), D4 (SDA) and D5 (SCL). Of the free pins:

| Pin | GPIO | Use for a sensor? |
| --- | --- | --- |
| D1 | GPIO3 | Yes |
| D6 | GPIO21 | Yes (UART0 TX, unused: the console is on USB) |
| D7 | GPIO20 | Yes (UART0 RX, unused) |
| D10 | GPIO10 | Yes |
| D0 | GPIO2 | Strapping pin. Works with a pull-up, but prefer the others |
| D8 | GPIO8 | Strapping pin. Same |
| D9 | GPIO9 | No. Held low at boot it enters download mode, which happens if a magnet sits in front of the sensor at power-up |

### Wireless alternative

Each sensor could run on its own small battery-powered ESP32 and send data with ESP-NOW. That avoids passing cables through the firewall, but the nodes' clocks have to be kept in sync with the logger and the batteries sit in a hot wheel well. Cables are simpler for a first version.

## Firmware

The ESP32-C3 has no hardware pulse counter (PCNT), unlike the original ESP32. Use GPIO edge interrupts and timestamp each edge, then compute RPM from the time between pulses. That gives good resolution even at low pulse rates, and a few kHz of interrupts in total is easy for it.

### Storage

A sample is 16 bytes today (`t_us`, accel ×3, gyro ×3), and a run is 10,000 samples at 250 Hz: 160,000 bytes in a slot that holds 192,512. Adding three `u16` RPM channels makes a sample 22 bytes, or 220,000 bytes per run, which no longer fits. Options:

1. **Replace the gyro with the RPM channels.** The sample stays 16 bytes and nothing else changes. Gyro data is of little use on a straight pass.
2. **24-byte samples and shorter runs.** 8,000 samples (32 s) × 24 bytes = 192,000 bytes, which just fits.
3. **Bigger slots.** The flash is 4 MB and `runlog` ends at 0x290000, so there is room to grow it. Changing the partition table invalidates runs already stored.
4. **Log pulse timestamps** as a separate stream instead of a value per sample. Keeps full resolution but needs a second record format.

Option 1 is the smallest change.

## Effect on performance and safety

- **Mass:** a few grams of magnets. Negligible.
- **Balance:** one 5 g magnet on a wheel is like a small wheel weight. Space magnets evenly around the circle so they cancel. This matters more on the driveshaft, so always use pairs there.
- **Retention is the real risk.** At 150 mph a magnet on the hub sees about 800 g, so a 5 g magnet pulls with about 40 N. On a driveshaft it's closer to 2000 g. Glue alone isn't enough: use a clamp, a pocketed holder, or a bolt-on trigger wheel.
- **Heat:** standard N-grade neodymium starts losing strength around 80 °C, and brakes after a pass get much hotter. Use high-temperature grades (SH/UH) or samarium-cobalt near the brakes, or read the tone ring and skip wheel magnets entirely.
- **Loose wires** are the most likely way this ends badly: a cable that sags into the driveshaft or onto the exhaust. Secure every cable.
- **Electrical:** with its own power and no connection to the car's wiring, the logger can't affect the car's electronics. The inductive clamp is passive.
- **Rules:** some classes restrict data recorders. Check the class rules before racing with it.

## Suggested first step

An inductive RPM clamp and one Hall sensor reading an undriven wheel's tone ring. That's two cables, no magnets, and it shows how much RPM is lost at launch and when the tires break loose.
