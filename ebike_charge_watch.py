#!/usr/bin/env python3
"""
Ebike charge watcher — runs 24/7 as a background service.

Polls the Tapo P110 at low frequency when idle, switches to high frequency
when a charge is detected, then cuts power and logs the session when the
charger's CV taper phase is detected.  No user interaction required.

Pair with ebike_charge_timed.py when you want SoC-based timing instead.
"""

import asyncio
import time
from collections import deque
from pathlib import Path
from tapo import ApiClient

from common import load_config, ts, Notifier

# ---------------------------------------------------------------------------
# Charger behaviour — set ACTIVATE_WATTS to just below your charger's idle draw
# ---------------------------------------------------------------------------
ACTIVATE_WATTS = 80.0   # Minimum watts to consider a charge active
FALLBACK_WATTS = 70.0   # Cut power if draw drops below this (hard safety net)

# ---------------------------------------------------------------------------
# Detection & timing — safe to leave as-is for most setups
# ---------------------------------------------------------------------------
ACTIVATE_AFTER    = 2     # Consecutive readings >= ACTIVATE_WATTS to go active
SLOPE_DROP        = 3.0   # Watts below peak to start counting toward taper
SLOPE_CONSECUTIVE = 3     # Consecutive readings below trigger to confirm taper
COD_WINDOW        = 6     # Readings to watch for click-of-death
COD_CROSSINGS     = 3     # High↔low transitions in window to trigger alert
COD_HIGH          = 50.0  # Watts above this counts as "high" for COD detection
COD_LOW           = 5.0   # Watts below this counts as "low" for COD detection
ERROR_ALERT_AFTER = 3     # Plug errors during active session before alert
POLL_IDLE         = 300   # Seconds between reads when idle (5 min)
POLL_ACTIVE       = 30    # Seconds between reads when charging
LOG_DIR           = Path("logs")
# ---------------------------------------------------------------------------

cfg    = load_config()
notify = Notifier(cfg.get("pushover_user_key", ""), cfg.get("pushover_app_token", ""))


def check_cod(window) -> bool:
    """Return True if rapid high↔low power cycling is detected in the window."""
    states = []
    for w in window:
        if w >= COD_HIGH:
            states.append("high")
        elif w <= COD_LOW:
            states.append("low")
    crossings = sum(1 for i in range(1, len(states)) if states[i] != states[i - 1])
    return crossings >= COD_CROSSINGS


class SessionLog:
    def __init__(self):
        LOG_DIR.mkdir(exist_ok=True)
        self.filename    = LOG_DIR / f"watch_{time.strftime('%Y%m%d_%H%M%S')}.txt"
        self.readings    = []
        self.peak_w      = None
        self.peak_time   = None
        self.start_ts    = time.strftime("%Y-%m-%d %H:%M:%S")
        self.start_w     = None
        self.exit_reason = "unknown"
        print(f"[{ts()}] Session started — log: {self.filename}")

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
        dur_sec = len(self.readings) * POLL_ACTIVE
        h, m    = divmod(dur_sec // 60, 60)

        lines = [
            "=== Ebike charge session (watcher) ===",
            f"Started   : {self.start_ts}",
            f"Ended     : {end_ts}",
            f"Duration  : {h}h {m:02d}m  ({len(self.readings)} readings)",
            f"Exit      : {self.exit_reason}",
            f"First draw: {self.start_w:.1f} W" if self.start_w is not None else "First draw: n/a",
            f"Peak draw : {self.peak_w:.1f} W at {self.peak_time}" if self.peak_w else "Peak draw : n/a",
            f"Triggers  : slope -{SLOPE_DROP}W sustained {SLOPE_CONSECUTIVE} readings,"
            f" fallback <{FALLBACK_WATTS}W",
            "",
            "--- Readings ---",
        ]
        for t, w in self.readings:
            lines.append(f"  {t}  {w:.1f} W")

        self.filename.write_text("\n".join(lines) + "\n")

        print(f"\n--- Session summary ---")
        print(f"  Duration : {h}h {m:02d}m")
        print(f"  First    : {self.start_w:.1f} W" if self.start_w is not None else "  First    : n/a")
        print(f"  Peak     : {self.peak_w:.1f} W at {self.peak_time}" if self.peak_w else "  Peak     : n/a")
        print(f"  Exit     : {self.exit_reason}\n")


async def main():
    print(f"[{ts()}] Ebike charge watcher starting.")
    print(f"[{ts()}] Idle poll: {POLL_IDLE}s  Active poll: {POLL_ACTIVE}s")
    print(f"[{ts()}] Watching {cfg['ip']}. Press Ctrl+C to stop.\n")

    client               = ApiClient(cfg["email"], cfg["password"])
    log                  = None
    high_count           = 0
    active               = False
    below_trigger_count  = 0
    peak_confirmed       = False
    cod_window           = deque(maxlen=COD_WINDOW)
    cod_alerted          = False
    error_count          = 0
    unresponsive_alerted = False

    try:
        while True:
            poll_interval = POLL_ACTIVE if active else POLL_IDLE
            try:
                device = await client.p110(cfg["ip"])
                watts  = (await device.get_current_power()).current_power
                above  = watts >= ACTIVATE_WATTS

                error_count          = 0
                unresponsive_alerted = False
                cod_window.append(watts)

                if not cod_alerted and check_cod(cod_window):
                    msg = (f"Rapid power cycling detected on P110 ({cfg['ip']})! "
                           f"Possible relay failure. Check immediately.")
                    print(f"[{ts()}] ⚠️  CLICK OF DEATH DETECTED — {msg}")
                    notify.send("⚠️ Ebike charger alert", msg, priority=2)
                    cod_alerted = True

                if not active:
                    if above:
                        high_count += 1
                        if high_count >= ACTIVATE_AFTER:
                            active              = True
                            below_trigger_count = 0
                            log                 = SessionLog()
                            log.record(watts)
                            print(f"[{ts()}] {watts:.1f}W — ACTIVE, watching for taper.")
                        else:
                            print(f"[{ts()}] {watts:.1f}W — warming up ({high_count}/{ACTIVATE_AFTER}).")
                    else:
                        high_count = 0
                        print(f"[{ts()}] {watts:.1f}W — idle.")
                else:
                    if watts == 0.0:
                        print(f"[{ts()}] 0.0W — plug cut externally. Deactivating.")
                        log.exit_reason = "plug cut externally (0W reading)"
                        log.finalize()
                        log                  = None
                        active               = False
                        high_count           = 0
                        below_trigger_count  = 0
                        peak_confirmed       = False
                        await asyncio.sleep(poll_interval)
                        continue

                    log.record(watts)
                    drop_from_peak = (log.peak_w or 0) - watts
                    trigger_level  = (log.peak_w or 0) - SLOPE_DROP

                    if not peak_confirmed and log.peak_w > log.start_w:
                        peak_confirmed = True
                        print(f"[{ts()}] Peak confirmed at {log.peak_w:.1f}W — taper detection active.")

                    if watts < trigger_level:
                        below_trigger_count += 1
                    else:
                        below_trigger_count = 0

                    taper_confirmed = peak_confirmed and below_trigger_count >= SLOPE_CONSECUTIVE
                    fallback_hit    = watts < FALLBACK_WATTS

                    if taper_confirmed or fallback_hit:
                        reason = "taper detected" if taper_confirmed else f"fallback (<{FALLBACK_WATTS}W)"
                        print(f"[{ts()}] {watts:.1f}W — {reason}. Cutting power...")
                        device = await client.p110(cfg["ip"])
                        await device.off()
                        log.exit_reason = f"{reason} at {watts:.1f}W (peak: {log.peak_w:.1f}W)"
                        log.finalize()
                        notify.send("✅ Ebike charge complete",
                                    f"{reason} at {watts:.1f}W. Peak was {log.peak_w:.1f}W.")
                        log                  = None
                        active               = False
                        high_count           = 0
                        below_trigger_count  = 0
                        peak_confirmed       = False
                        print(f"[{ts()}] Plug off. Back to idle (poll every {POLL_IDLE}s).")
                    else:
                        trigger_note = (f", {below_trigger_count}/{SLOPE_CONSECUTIVE} below trigger"
                                        if below_trigger_count else "")
                        print(f"[{ts()}] {watts:.1f}W — active."
                              f"  [peak: {log.peak_w:.1f}W, -{drop_from_peak:.1f}W{trigger_note}]")

            except KeyboardInterrupt:
                raise
            except Exception as e:
                error_count += 1
                print(f"\n[{ts()}] ERROR ({error_count}): {e} — will retry.")
                if active and error_count >= ERROR_ALERT_AFTER and not unresponsive_alerted:
                    msg = (f"P110 at {cfg['ip']} is not responding ({error_count} consecutive errors) "
                           f"during an active charge session. Cannot confirm plug state — check manually!")
                    print(f"[{ts()}] ⚠️  {msg}")
                    notify.send("⚠️ Ebike charger unresponsive", msg, priority=2)
                    unresponsive_alerted = True

            await asyncio.sleep(poll_interval)

    except KeyboardInterrupt:
        print(f"\n[{ts()}] Shutting down.")
        if log:
            log.exit_reason = "script stopped (Ctrl+C) during active session"
            log.finalize()


if __name__ == "__main__":
    asyncio.run(main())
