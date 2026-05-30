# Tapo P110 Ebike Charge Monitor

A pair of Python scripts that use a TP-Link Tapo P110 smart plug to monitor
and automatically cut power when an ebike battery finishes charging.

Designed to protect lithium packs from overcharging, support partial charges
to extend long-term battery health, and build a calibrated voltage → SoC
model over time through real-world measurements.

---

## Scripts

| Script | Purpose |
|--------|---------|
| `ebike_charge_timed.py` | **Timed charge.** Enter your rested pack voltage after a ride; the script estimates how long to charge to hit a target SoC and cuts power at that time. Includes early-cut taper detection and a post-charge calibration prompt. |
| `ebike_charge_watch.py` | **Always-on watcher.** Runs as a systemd service, detects when charging starts, and cuts power when the charger's CV taper is detected. No user interaction required. |

Use the **timed script** when you want precision (e.g. always charge to 80%).
Use the **watcher** when you want a set-and-forget guardian that just cuts power when the charger naturally finishes.

---

## Hardware

- TP-Link Tapo P110 smart plug (power monitoring is required — the P100/P105 will not work)
- Raspberry Pi or any always-on Linux box on the same LAN
- Any lithium ebike battery (see [Battery configuration](#battery-configuration) for adapting to your pack)

---

## Installation

```bash
pip install tapo
```

Clone the repo and create your config file:

```bash
git clone https://github.com/hexus/Tapo-ebike-charge-watch.git
cd Tapo-ebike-charge-watch
cp config.example.txt config.txt
nano config.txt        # fill in your plug IP and Tapo credentials
```

`config.txt` is git-ignored — your credentials will never be committed.

---

## Configuration

### `config.txt`

| Key | Description |
|-----|-------------|
| `ip` | Local IP address of the Tapo P110 |
| `email` | Tapo account email (same as the Tapo mobile app) |
| `password` | Tapo account password |
| `pushover_user_key` | Pushover user key — leave blank to disable notifications |
| `pushover_app_token` | Pushover app token — leave blank to disable notifications |

### Battery configuration (`ebike_charge_timed.py`)

Edit the constants near the top of the file:

```python
TARGET_SOC   = 0.80   # Charge to 80% (recommended for longevity)
CAPACITY_AH  = 16.0   # Your pack capacity in Ah
CHARGER_AMPS = 2.0    # Your charger's CC-phase output in amps
CHARGER_EFF  = 0.92   # Charger efficiency (wall watts → pack watts)
```

The script uses these values to calculate charge time:

```
time = (capacity_Ah × SoC_needed) / (charger_amps × efficiency)
```

---

## Voltage → SoC table

The `VOLTAGE_SOC_TABLE` in `ebike_charge_timed.py` is the heart of the timed
script. It maps **rested open-circuit pack voltage** to **state of charge**,
so the script knows how depleted the battery is before it calculates how long
to charge.

The table ships calibrated for a **10S NMC pack** (36 V nominal, 42 V full)
using LG INR18650-MH1 cell data as a baseline. Several entries have been
verified against real rested-voltage measurements; others are estimates.

### Adapting for a different pack

**Different cell count** — multiply every voltage in the table by
`your_cell_count / 10`. Common pack voltages:

| Pack | Multiplier | Full charge | Empty (est.) |
|------|-----------|-------------|--------------|
| 10S (36 V) | 1.0 | 42.0 V | 33.0 V |
| 13S (48 V) | 1.3 | 54.6 V | 42.9 V |
| 14S (52 V) | 1.4 | 58.8 V | 46.2 V |
| 16S (60 V) | 1.6 | 67.2 V | 52.8 V |

Also update the `CAPACITY_AH` constant to match your pack.

**LFP (lithium iron phosphate) chemistry** — replace the table with a flat
curve centred around 3.2–3.3 V/cell. LFP holds a near-constant voltage for
most of its range, so the curve is much flatter than NMC and the voltage-based
SoC estimate will be less precise overall. LFP packs charge to 3.65 V/cell
(e.g. 58.4 V for a 16S pack) and cut off around 2.5 V/cell.

### Calibration workflow

The timed script has a built-in calibration loop after every charge:

1. The script waits for the pack voltage to settle (default: 15 minutes)
2. It prompts you to enter a rested multimeter reading from the battery terminals
3. It looks up the actual SoC from the table, compares it to the prediction,
   and logs the delta

```
Enter rested pack voltage (or press Enter to skip): 39.8
[14:32:01] Rested voltage: 39.8V → ~79% SoC (predicted 80%, delta -1%)
```

Use these deltas over several charge cycles to tighten the table entries —
particularly the lower half of the curve, which is harder to estimate from
datasheet figures alone. The session logs in `logs/timed_*.txt` record every
reading alongside the prediction for reference.

---

## How it works

### Taper detection

Li-ion chargers operate in two phases:

- **CC (constant current)** — full rated current flows; pack voltage rises
- **CV (constant voltage)** — voltage is held at the cell's peak; current
  (and therefore wall watts) tapers off as the pack approaches full

The scripts detect the CV phase by watching wall watts from the P110. Once
wattage has risen to a confirmed peak and then fallen more than `SLOPE_DROP`
watts for `SLOPE_CONSECUTIVE` consecutive readings, the plug is cut.

This is the primary cutoff method for the watcher, and acts as an early-exit
safety net for the timed script (in case the battery was fuller than estimated).

### Fallback cutoff

If wall watts drop below `FALLBACK_WATTS` without a clean taper — e.g. due
to a tripped breaker, charger fault, or the plug being physically switched off
— the scripts cut power and send a Pushover alert.

### Click-of-death detection (watcher only)

The watcher monitors for rapid on/off power cycling on the P110, which can
indicate relay wear in the smart plug itself. If more than `COD_CROSSINGS`
high↔low watt transitions are detected within a `COD_WINDOW`-reading window,
a priority-2 Pushover alert is sent immediately.

### Unresponsive plug alerts

Both scripts send a priority-2 Pushover alert (with retry) if the plug fails
to respond for `ERROR_ALERT_AFTER` consecutive reads during an active session —
so you're notified even if you can't confirm the plug state remotely.

---

## Running as a systemd service (watcher)

```bash
# Edit WorkingDirectory and ExecStart to match your install path, then:
sudo cp ebike-charge-watch.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now ebike-charge-watch

# Follow live output
journalctl -u ebike-charge-watch -f
```

The service restarts automatically on failure (60 s delay) and waits for
network availability before starting.

---

## Session logs

Both scripts write timestamped logs to `logs/` (git-ignored):

| File | Contents |
|------|----------|
| `logs/timed_YYYYMMDD_HHMMSS.txt` | Start/end time, SoC estimate, planned vs actual duration, per-reading wattage, calibration delta if entered |
| `logs/watch_YYYYMMDD_HHMMSS.txt` | Start/end time, first and peak draw, per-reading wattage, exit reason |

---

## Requirements

- Python 3.8+
- [`tapo`](https://github.com/mihai-dinculescu/tapo) — async Tapo API client
- Pushover account (optional) — for mobile notifications
