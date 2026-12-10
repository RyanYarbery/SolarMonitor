# Decisions

Why things are the way they are. Read this before changing anything that looks deliberate. Reverse an entry only with a newer word from Ryan, a new fact that breaks its premise, a safety problem or a broken build, and record the reversal here.

## 2026-11-30: Dashboard uses the Ops look (Pine colours)

- 2026-11-30, Ryan: "Please apply that style to the solar monitor". **What:** both pages (`/`, `/days`) restyled to the approved Ops look: black page, #141414 tiles with a 1px #3a3a3a edge, mono numerals, labels and tabs, Pine series colours (solar #39ff7a, load #c58cff, battery #ff9a3d), Ops status colours, a 6px glow on marks only (text never glows), and the selected tab as a well fill with an accent underline. Look only: data, routes, wording, layout order and behaviour are unchanged. **Why:** Ryan approved the Ops mockup of this dashboard (branch `mattd/ops-mockup-7`) and its 2026-11-30 colour update. **Replaces:** the old dark-grey look (#111 page, amber, blue and green series). **Revisit if:** Ryan says otherwise.

## 2026-11-19: Battery SOC comes from the BMS via the inverters; no software charge counter

**Who decided:** Ryan, from two choices offered in session. He picked "Restore BMS link + detector" after his first pick, "Software charge counter", was tested and failed (below).

**Problem:** Ryan reported "The monitor isn't tracking battery level properly."

**What the data showed** (raw samples 2026-11-12 to 2026-11-19, pulled from the Pi):
- Until 2026-11-14T03:34Z (19:34 PT on Nov 13), the inverters reported the BMS's SOC. It fell smoothly while the voltage was flat and didn't jump with load.
- At that moment it snapped onto a straight line in voltage, SOC ≈ 10 × (V − 45.2), and has followed it since. It jumps 8 to 15 points with every load or charge step, flickers to a false 100% while charging, and read 0% at 45 V this morning. The switch came during AC-input on/off events (a generator start) and two manual collector restarts, so the BMS comms cable or the battery-type setting most likely changed then.
- An amp-hour counter on the inverters' current readings (whole amps per unit, idle draw left out) was replayed against the 42 hours of real BMS SOC. Untuned, it was 27 points off after one night. With the best constant correction (−2.5 A) it was still 13 to 16 points off, and the bank went 7 days without a full charge to reset it.

**Decided:**
- Ryan restores the BMS link at the inverters: the comms cable and the battery type setting.
- The collector detects which source the SOC is coming from (`SocSourceDetector` in `collector.py`), raises a `soc_estimated` alert when it becomes a voltage estimate, and the dashboard labels the % "Voltage estimate".
- `system_samples.battery_soc` keeps whatever the inverters report. No software SOC replaces it.
- `battery_capacity_kwh` is set to 20.48 (4 × EG4 LifePower4, 48 V 100 Ah; Ryan's answer).

**Replaces:** nothing in code. Before this, the inverters' SOC was shown without any check of where it came from.

**Revisit if:** the inverters can't talk to these batteries' BMS at all; a current sensor (shunt) with sub-amp resolution is added; or the BMS is read directly over RS485 (`battery_samples` is the table reserved for that).

## 2026-11-19: Alert trackers restore their state from `alert_state` on startup

**Who decided:** decided in session, Ryan to confirm (it was included in the option he picked).

**Why:** the Pi loses power when the bank reaches the inverters' low-voltage cutoff. A fresh `LowSocTracker` started with `low=False` on every reboot, so "Battery low" fired again after each one and the earlier alert was never cleared. On 2026-11-19 that left two open alerts and no recovery. `SocSourceDetector` is seeded the same way. `GridTracker` is seeded with `present=True` while the `grid_present` alert is active, so AC that went away during a restart is reported as off. On 2026-11-19 "Utility power on" had stayed active from 05:12 with 0 V at the input. It is not seeded when the alert is inactive, so a first start stays silent as before.

**Revisit if:** the Pi gets power that survives the inverters shutting down; then a reboot no longer coincides with low battery.

## 2026-12-09: House load is the sum of per-unit output

**Who decided:** Ryan: "yes build the fix and backfill the history".

**Decided:** `build_system_sample()` in `collector.py` sets `total_load_watts` to the sum of each inverter's own `output_watts`. Each unit's QPGS "total output" value is still read (as `reported_total_output_watts` in the per-cycle reading and in `latest.json`'s per-inverter block) but is not stored in the database, and the load no longer uses it. Both units' outputs are always counted; there is no check on the QPGS serial.

2026-12-09 15:33 PST: a serial-based duplicate check (db7ac9b) was deployed and rolled back: both units report the same QPGS serial 96342210107805, so serial cannot tell them apart; the check was removed. Revisit only with a field that really differs per unit.

**Why:** since 2026-12-04, when the two units started sharing load exactly 50/50, the firmware's total field has read about 0.5× the real load. Each unit's own `output_watts` is right: PV + battery discharge (DC) = unit 1 + unit 2 `output_watts` plus 3 to 10% conversion losses. Before Dec 4 the total field matched the per-unit sum within 1%. (Data check: `reports/load-vs-battery-gap-2026-12-09.md`.)

**Replaces:** averaging the two QPGS replies' `total_output_watts` (the per-unit sum was only a fallback when no total was reported).

**History:** samples since 2026-12-04 13:10 PST are being backfilled separately; this change only fixes new samples.

**Revisit if:** a firmware update makes the total field reliable again, or a clamp-meter reading of the house load disagrees with the per-unit sum.
