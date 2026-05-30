#!/usr/bin/env python3
"""
Ebike timed charge script.

Enter your rested pack voltage after a ride; the script estimates how long
to charge to reach TARGET_SOC and cuts power when that time has elapsed.
Taper detection cuts power early if the charger's CV phase is detected
before the timer expires.  Sends Pushover notifications on key events.

Usage:
    python3 ebike_charge_timed.py <pack_voltage>
    e.g. python3 ebike_charge_timed.py 36.5
"""

import asyncio
import sys
import time
from pathlib import Path
from tapo import ApiClient

from common import load_config, ts, fmt_duration, Notifier

# ---------------------------------------------------------------------------
# Battery & charger — edit these to match your setup
# ---------------------------------------------------------------------------
TARGET_SOC   = 0.80   # Charge to this fraction of capacity  (0.80 = 80 %)
CAPACITY_AH  = 16.0   # Pack capacity in amp-hours
CHARGER_AMPS = 2.0    # Charger constant-current (CC) output in amps
CHARGER_EFF  = 0.92   # Charger efficiency: wall watts → pack watts

# Voltage → State of Charge lookup table (open-circuit rested voltage).
#
# Built for a 10S NMC pack (36 V nominal, 42 V full) using LG INR18650-MH1
# cell data as a baseline.  Rows marked "calibrated" have been verified
# against real rested-voltage readings; others are estimates.
# The bottom row (0 % SoC) is still a placeholder — see calibration section
# in README.md for how to measure it.
#
# ── Adapting for a different pack ────────────────────────────────────────
#
#  Different cell count
#      Multiply every voltage by (your_cell_count / 10).
#      Common packs:
#        13S (48 V nominal) → multiply by 1.3   (full: 54.6 V)
#        14S (52 V nominal) → multiply by 1.4   (full: 58.8 V)
#        16S (60 V nominal) → multiply by 1.6   (full: 67.2 V)
#
#  LFP chemistry
#      Replace the table with a flat curve centred around 3.2–3.3 V/cell.
#      LFP has a much flatter discharge curve than NMC; most of the capacity
#      sits between 3.1 V and 3.35 V/cell at rest.
#
#  More accuracy over time
#      Use the post-charge calibration prompt (see README.md) to record
#      rested-voltage deltas and tighten the table over several cycles.
#
# ─────────────────────────────────────────────────────────────────────────
VOLTAGE_SOC_TABLE = [
    (42.0, 1.00),   # estimated  — 4.20 V/cell (fully charged)
    (41.4, 0.95),   # estimated
    (40.8, 0.90),   # estimated
    (40.0, 0.80),   # estimated
    (39.2, 0.74),   # calibrated
    (38.4, 0.65),   # calibrated
    (37.6, 0.56),   # calibrated
    (36.8, 0.49),   # calibrated
    (36.0, 0.41),   # calibrated
    (35.2, 0.32),   # calibrated
    (34.4, 0.22),   # calibrated
    (33.0, 0.00),   # placeholder — ride to BMS cutoff, rest 30+ min, measure & update
]

# ---------------------------------------------------------------------------
# Detection & timing — safe to leave as-is for most setups
# ---------------------------------------------------------------------------
FALLBACK_WATTS    = 70.0  # Cut power if draw drops below this (hard safety net)
SLOPE_DROP        = 3.0   # Watts below peak to start counting toward taper
SLOPE_CONSECUTIVE = 3     # Consecutive readings below trigger to confirm taper
ERROR_ALERT_AFTER = 3     # Consecutive plug errors before sending an alert
POLL_INTERVAL     = 30    # Seconds between power readings
SETTLE_MINUTES    = 15    # Wait after charge ends before prompting for voltage
REMINDER_MINUTES  = 30    # Re-alert via Pushover if calibration prompt unanswered
LOG_DIR           = Path("logs")
# ---------------------------------------------------------------------------

# Derive voltage bounds from the table so range checks stay in sync.
V_MIN = VOLTAGE_SOC_TABLE[-1][0]
V_MAX = VOLTAGE_SOC_TABLE[0][0]

cfg    = load_config()
notify = Notifier(cfg.get("pushover_user_key", ""), cfg.get("pushover_app_token", ""))


def voltage_to_soc(v: float) -> float:
    """Interpolate SoC from open-circuit pack voltage using VOLTAGE_SOC_TABLE."""
    if v >= VOLTAGE_SOC_TABLE[0][0]:
        return VOLTAGE_SOC_TABLE[0][1]
    if v <= VOLTAGE_SOC_TABLE[-1][0]:
        return VOLTAGE_SOC_TABLE[-1][1]
    for i in range(len(VOLTAGE_SOC_TABLE) - 1):
        v_hi, s_hi = VOLTAGE_SOC_TABLE[i]
        v_lo, s_lo = VOLTAGE_SOC_TABLE[i + 1]
        if v_lo <= v <= v_hi:
            t = (v - v_lo) / (v_hi - v_lo)
            return s_lo + t * (s_hi - s_lo)


class SessionLog:
    def __init__(self, voltage, current_soc, target_soc, charge_secs):
        LOG_DIR.mkdir(exist_ok=True)
        self.filename    = LOG_DIR / f"timed_{time.strftime('%Y%m%d_%H%M%S')}.txt"
        self.readings    = []
        self.peak_w      = None
        self.peak_time   = None
        self.start_w     = None
        self.start_ts    = time.strftime("%Y-%m-%d %H:%M:%S")
        self.exit_reason = "unknown"
        self.voltage     = voltage
        self.current_soc = current_soc
        self.target_soc  = target_soc
        self.charge_secs = charge_secs
        print(f"[{ts()}] Session log: {self.filename}")

    def record(self, watts):
        t = time.strftime("%H:%M:%S")
        self.readings.append((t, watts))
        if self.start_w is None:
            self.start_w = watts
        if self.peak_w is None or watts > self.peak_w:
            self.peak_w    = watts
            self.peak_time = t

    def finalize(self):
        end_ts  = time.strftime("%Y-%m-%d %H:%M:%S")
        dur_sec = len(self.readings) * POLL_INTERVAL
        h, m    = divmod(dur_sec // 60, 60)

        lines = [
            "=== Ebike charge session (timed) ===",
            f"Started   : {self.start_ts}",
            f"Ended     : {end_ts}",
            f"Duration  : {h}h {m:02d}m  ({len(self.readings)} readings)",
            f"Exit      : {self.exit_reason}",
            f"Input V   : {self.voltage}V  (est. {self.current_soc*100:.0f}% SoC)",
            f"Target    : {self.target_soc*100:.0f}% SoC",
            f"Planned   : {fmt_duration(self.charge_secs)}",
            f"Peak draw : {self.peak_w:.1f} W at {self.peak_time}" if self.peak_w else "Peak draw : n/a",
        ]
        if hasattr(self, "rested_voltage"):
            lines += [
                f"Rested V  : {self.rested_voltage}V (measured, ~{self.actual_soc*100:.0f}% SoC)",
                f"Predicted : {self.target_soc*100:.0f}%",
                f"Actual    : {self.actual_soc*100:.0f}%",
                f"Delta     : {(self.actual_soc - self.target_soc)*100:+.0f}%",
            ]
        else:
            lines.append("Rested V  : not measured")

        lines += ["", "--- Readings ---"]
        for t, w in self.readings:
            lines.append(f"  {t}  {w:.1f} W")

        self.filename.write_text("\n".join(lines) + "\n")

        print(f"\n--- Session summary ---")
        print(f"  Duration : {h}h {m:02d}m")
        print(f"  Peak     : {self.peak_w:.1f} W at {self.peak_time}" if self.peak_w else "  Peak     : n/a")
        if hasattr(self, "rested_voltage"):
            print(f"  Rested V : {self.rested_voltage}V → actual {self.actual_soc*100:.0f}%"
                  f" (predicted {self.target_soc*100:.0f}%,"
                  f" delta {(self.actual_soc - self.target_soc)*100:+.0f}%)")
        print(f"  Exit     : {self.exit_reason}")
        print(f"  Log      : {self.filename}")


async def post_charge_prompt(log):
    """Wait for voltage to settle, then prompt for a rested-voltage reading."""
    loop = asyncio.get_event_loop()

    print(f"\n[{ts()}] Charge complete. Waiting {SETTLE_MINUTES} min for voltage to settle...")
    for remaining in range(SETTLE_MINUTES, 0, -1):
        print(f"[{ts()}] {remaining} min remaining...", end="\r")
        await asyncio.sleep(60)
    print(f"\n[{ts()}] Ready. Take a multimeter reading of the rested pack voltage.")

    reminder_delay = (REMINDER_MINUTES - SETTLE_MINUTES) * 60

    async def send_reminder():
        await asyncio.sleep(reminder_delay)
        notify.send("⏰ Ebike calibration reminder",
                    "Don't forget to enter your rested voltage reading!")
        print(f"\n[{ts()}] (Reminder sent — prompt still waiting for input)")

    reminder_task = asyncio.ensure_future(send_reminder())

    try:
        while True:
            raw = await loop.run_in_executor(
                None, input, "Enter rested pack voltage (or press Enter to skip): ")
            raw = raw.strip()
            if not raw:
                print(f"[{ts()}] Skipped — no calibration data recorded.")
                break
            try:
                v = float(raw)
                if not V_MIN <= v <= V_MAX:
                    print(f"Voltage out of range ({V_MIN}–{V_MAX}V), try again.")
                    continue
                actual_soc         = voltage_to_soc(v)
                log.rested_voltage = v
                log.actual_soc     = actual_soc
                delta              = (actual_soc - log.target_soc) * 100
                print(f"[{ts()}] Rested voltage: {v}V → ~{actual_soc*100:.0f}% SoC "
                      f"(predicted {log.target_soc*100:.0f}%, delta {delta:+.0f}%)")
                break
            except ValueError:
                print("Invalid input, try again.")
    finally:
        reminder_task.cancel()


async def main():
    if len(sys.argv) != 2:
        print("Usage: python3 ebike_charge_timed.py <pack_voltage>")
        print(f"  e.g. python3 ebike_charge_timed.py 36.5  (range: {V_MIN}–{V_MAX}V)")
        sys.exit(1)
    try:
        voltage = float(sys.argv[1])
    except ValueError:
        print(f"Invalid voltage: {sys.argv[1]}")
        sys.exit(1)
    if not V_MIN <= voltage <= V_MAX:
        print(f"Voltage {voltage}V is outside expected range ({V_MIN}–{V_MAX}V). Check your input.")
        sys.exit(1)

    current_soc = voltage_to_soc(voltage)
    soc_needed  = TARGET_SOC - current_soc
    if soc_needed <= 0:
        print(f"Pack is already at {current_soc*100:.0f}% ({voltage}V) — at or above target. Nothing to do.")
        sys.exit(0)

    ah_needed   = soc_needed * CAPACITY_AH
    charge_secs = (ah_needed / CHARGER_AMPS) / CHARGER_EFF * 3600
    target_time = time.time() + charge_secs

    print(f"\n  Pack voltage : {voltage}V")
    print(f"  Estimated SoC: {current_soc*100:.0f}%")
    print(f"  Target SoC   : {TARGET_SOC*100:.0f}%")
    print(f"  Ah to add    : {ah_needed:.2f} Ah")
    print(f"  Charge time  : {fmt_duration(charge_secs)}")
    print(f"  Cut-off at   : {time.strftime('%H:%M', time.localtime(target_time))}\n")

    confirm = input("Start charging? [y/N] ").strip().lower()
    if confirm != "y":
        print("Aborted.")
        sys.exit(0)

    client               = ApiClient(cfg["email"], cfg["password"])
    log                  = SessionLog(voltage, current_soc, TARGET_SOC, charge_secs)
    below_trigger_count  = 0
    peak_confirmed       = False
    error_count          = 0
    unresponsive_alerted = False

    print(f"\n[{ts()}] Monitoring started. Plug will cut at {time.strftime('%H:%M', time.localtime(target_time))}.")

    try:
        while True:
            try:
                remaining = target_time - time.time()
                if remaining <= 0:
                    device = await client.p110(cfg["ip"])
                    await device.off()
                    log.exit_reason = f"timer elapsed (est. {TARGET_SOC*100:.0f}% SoC)"
                    print(f"[{ts()}] Time elapsed — plug turned off. Estimated SoC: {TARGET_SOC*100:.0f}%.")
                    notify.send("✅ Ebike charge complete",
                                f"Timer elapsed. Estimated SoC: {TARGET_SOC*100:.0f}%."
                                f" Peak draw was {log.peak_w:.1f}W.")
                    await post_charge_prompt(log)
                    break

                device = await client.p110(cfg["ip"])
                watts  = (await device.get_current_power()).current_power
                error_count = 0
                log.record(watts)

                if not peak_confirmed and log.peak_w > log.start_w:
                    peak_confirmed = True
                    print(f"[{ts()}] Peak confirmed at {log.peak_w:.1f}W — taper detection active.")

                trigger_level = (log.peak_w or 0) - SLOPE_DROP

                if watts < trigger_level:
                    below_trigger_count += 1
                else:
                    below_trigger_count = 0

                taper_confirmed = peak_confirmed and below_trigger_count >= SLOPE_CONSECUTIVE

                if taper_confirmed:
                    remaining_fmt = fmt_duration(remaining)
                    msg = (f"Taper detected at {watts:.1f}W with {remaining_fmt} left on timer. "
                           f"Battery was fuller than estimated — cutting now.")
                    print(f"[{ts()}] ⚠️  {msg}")
                    notify.send("⚠️ Ebike timed charge: early taper cut", msg, priority=1)
                    device = await client.p110(cfg["ip"])
                    await device.off()
                    log.exit_reason = (f"taper detected at {watts:.1f}W"
                                       f" (peak: {log.peak_w:.1f}W, {remaining_fmt} early)")
                    await post_charge_prompt(log)
                    break

                if watts < FALLBACK_WATTS:
                    print(f"[{ts()}] {watts:.1f}W — fallback threshold hit. Cutting power...")
                    device = await client.p110(cfg["ip"])
                    await device.off()
                    log.exit_reason = f"fallback cutoff (<{FALLBACK_WATTS}W) at {watts:.1f}W"
                    notify.send("⚠️ Ebike timed charge: fallback cutoff",
                                f"Power dropped to {watts:.1f}W — below fallback threshold. Plug turned off.",
                                priority=1)
                    await post_charge_prompt(log)
                    break

                trigger_note = (f", {below_trigger_count}/{SLOPE_CONSECUTIVE} below trigger"
                                if below_trigger_count and peak_confirmed else "")
                pc_note = " [taper armed]" if peak_confirmed else " [waiting for peak]"
                print(f"[{ts()}] {watts:.1f}W — {fmt_duration(remaining)} remaining.{pc_note}{trigger_note}")

            except KeyboardInterrupt:
                raise
            except Exception as e:
                error_count += 1
                print(f"\n[{ts()}] ERROR ({error_count}): {e} — will retry.")
                if error_count >= ERROR_ALERT_AFTER and not unresponsive_alerted:
                    msg = (f"P110 at {cfg['ip']} is not responding ({error_count} consecutive errors). "
                           f"Cannot confirm plug state — check manually!")
                    print(f"[{ts()}] ⚠️  {msg}")
                    notify.send("⚠️ Ebike charger unresponsive", msg, priority=2)
                    unresponsive_alerted = True

            await asyncio.sleep(POLL_INTERVAL)

    except KeyboardInterrupt:
        log.exit_reason = "aborted by user (Ctrl+C) — plug left ON"
        print(f"\n[{ts()}] Aborted. Plug left ON.")
    finally:
        log.finalize()


if __name__ == "__main__":
    asyncio.run(main())
