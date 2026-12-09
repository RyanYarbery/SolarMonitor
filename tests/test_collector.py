import unittest

import collector
from tests.helpers import ROOT  # noqa: F401


def inv(inverter_id, mode="B", fault="00", **kw):
    base = {
        "inverter_id": inverter_id,
        "pv_watts": 1000.0,
        "output_watts": 400.0,
        "grid_voltage": 0.0,
        "battery_voltage": 52.0,
        "battery_soc": 80.0,
        "battery_charge_amps": 10.0,
        "battery_discharge_amps": 0.0,
        "reported_total_output_watts": 800.0,
        "mode": mode,
        "fault_code": fault,
    }
    base.update(kw)
    return base


class SystemSampleTests(unittest.TestCase):
    def test_totals(self):
        s = collector.build_system_sample(
            [inv(1), inv(2, battery_charge_amps=0, battery_discharge_amps=5)]
        )
        self.assertEqual(s["total_pv_watts"], 2000.0)
        self.assertEqual(s["total_load_watts"], 800.0)  # sum of per-unit output_watts
        self.assertAlmostEqual(s["battery_watts"], 10 * 52 - 5 * 52)
        self.assertIsNone(s["grid_watts"])
        self.assertFalse(s["any_fault"])

    def test_load_ignores_reported_total(self):
        # Since 2026-12-04 the firmware's total field reads ~half the real
        # load while the units share 50/50. Load must be the per-unit sum.
        s = collector.build_system_sample(
            [
                inv(1, output_watts=1500.0, reported_total_output_watts=1500.0),
                inv(2, output_watts=1500.0, reported_total_output_watts=1520.0),
            ]
        )
        self.assertEqual(s["total_load_watts"], 3000.0)

    def test_load_without_reported_total(self):
        s = collector.build_system_sample(
            [
                inv(1, output_watts=300.0, reported_total_output_watts=None),
                inv(2, output_watts=250.0, reported_total_output_watts=None),
            ]
        )
        self.assertEqual(s["total_load_watts"], 550.0)

    def test_fault_flag(self):
        self.assertTrue(collector.build_system_sample([inv(1), inv(2, fault="07")])["any_fault"])


class StateTrackerTests(unittest.TestCase):
    def test_first_cycle_emits_nothing(self):
        t = collector.StateTracker()
        self.assertEqual(t.events_for([inv(1), inv(2)]), [])

    def test_mode_change_and_fault(self):
        t = collector.StateTracker()
        t.events_for([inv(1), inv(2)])
        events = t.events_for([inv(1, mode="F", fault="02"), inv(2)])
        types = sorted(e[0] for e in events)
        self.assertEqual(types, ["fault", "mode_change"])
        self.assertTrue(all(e[3] == 1 for e in events))
        # back to normal
        events = t.events_for([inv(1), inv(2)])
        self.assertEqual(sorted(e[0] for e in events), ["fault_cleared", "mode_change"])
        # steady state
        self.assertEqual(t.events_for([inv(1), inv(2)]), [])


if __name__ == "__main__":
    unittest.main()


class StubLink:
    """Answers the collector's queries from canned frames; no hardware."""

    def __init__(self, same_unit=False):
        import eg4
        from tests.test_eg4 import QPGS0, QPIGS, QPIGS2

        # Unit 1 outputs 370 W, unit 2 450 W. The firmware "total" reports
        # only one unit's share (370 W), as it has since 2026-12-04, so the
        # old averaged-total formula (370) and the per-unit sum (820) differ.
        unit1 = dict(eg4.parse_qpgs(QPGS0, 0), total_output_watts=370)
        if same_unit:
            # Both queries answered by the same physical unit (same serial).
            unit2 = dict(unit1)
        else:
            unit2 = dict(unit1, parallel_id=2, serial_number="12345678909999", output_watts=450)
        self.parallel = [unit1, unit2]
        self.status = eg4.parse_qpigs(QPIGS)
        self.pv2 = eg4.parse_qpigs2(QPIGS2)

    def get_all_parallel_status(self):
        return self.parallel

    def get_status(self):
        return self.status

    def get_pv2_status(self):
        return self.pv2

    def close(self):
        pass


class SequenceLink:
    """Plays one StubLink per collector cycle, in order."""

    port, baud = "stub", 2400

    def __init__(self, cycles):
        self.cycles = list(cycles)
        self.current = None

    def get_all_parallel_status(self):
        self.current = self.cycles.pop(0)
        return self.current.get_all_parallel_status()

    def get_status(self):
        return self.current.get_status()

    def get_pv2_status(self):
        return self.current.get_pv2_status()

    def close(self):
        pass


class CollectorCycleTests(unittest.TestCase):
    def setUp(self):
        from tests.helpers import fresh_db

        self.conn, self.path = fresh_db()

    def tearDown(self):
        from tests.helpers import cleanup_db

        self.conn.close()
        cleanup_db(self.path)

    def test_one_cycle_writes_rows_and_live_file(self):
        import json
        import tempfile
        from pathlib import Path

        import settings
        from timeutil import now_utc, to_iso

        live_path = Path(tempfile.mkdtemp()) / "run" / "latest.json"
        readings = collector.read_inverters(StubLink())
        self.assertEqual(len(readings), 2)
        self.assertEqual(readings[0]["pv_quality"], "measured")
        self.assertEqual(readings[0]["pv_watts"], 412 + 385)  # QPIGS + QPIGS2
        self.assertEqual(readings[1]["pv_quality"], "estimated")
        self.assertEqual(readings[0]["inverter_temperature_c"], 35)

        system = collector.build_system_sample(readings)
        ts = to_iso(now_utc())
        conn = collector.connect_db()
        try:
            with conn:
                collector.insert_inverter_samples(conn, ts, readings)
                collector.insert_system_sample(conn, ts, system)
                collector.record_event(conn, ts, "test", "hello", "info", 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM inverter_samples").fetchone()[0], 2)
            row = conn.execute(
                "SELECT mode, fault_code, status FROM inverter_samples WHERE inverter_id=1"
            ).fetchone()
            self.assertEqual(tuple(row), ("B", "00", "eg4_serial_parallel:B:pv_measured"))
            self.assertEqual(
                conn.execute("SELECT grid_watts FROM system_samples").fetchone()[0], None
            )
            # Persisted load is the per-unit sum, not the firmware total (370).
            self.assertEqual(
                conn.execute("SELECT total_load_watts FROM system_samples").fetchone()[0], 820
            )
        finally:
            conn.close()

        writer = collector.LiveWriter(live_path)  # parent dir is created on demand
        writer.write(ts, system, readings)
        data = json.loads(live_path.read_text())
        self.assertEqual(data["timestamp"], ts)
        self.assertEqual(data["load_watts"], 820)
        self.assertEqual(data["inverters"][0]["reported_total_output_watts"], 370)
        self.assertEqual(data["inverters"][1]["pv_quality"], "estimated")
        self.assertFalse(data["any_fault"])
        self.assertIsNone(data["battery_soc_source"])  # unknown until detected
        system["battery_soc_source"] = "voltage"
        writer.write(ts, system, readings)
        self.assertEqual(json.loads(live_path.read_text())["battery_soc_source"], "voltage")
        settings.LIVE_PATH = settings.LIVE_PATH  # untouched

    def test_duplicate_serial_cycle_is_skipped(self):
        """Same serial from QPGS0 and QPGS1: a bad read, nothing stored.

        Runs main() for two duplicate cycles and one good one. The bad cycles
        write no rows, no events and no latest.json, and do not raise; the
        good cycle writes both units and the full per-unit sum (820 W).
        """
        import contextlib
        import io
        import json
        import tempfile
        from pathlib import Path
        from unittest import mock

        readings = None
        with self.assertRaises(collector.DuplicateUnitsError) as caught:
            readings = collector.read_inverters(StubLink(same_unit=True))
        self.assertIsNone(readings)
        self.assertEqual(caught.exception.serials, ("12345678901234",))

        live_path = Path(tempfile.mkdtemp()) / "latest.json"
        link = SequenceLink([StubLink(same_unit=True), StubLink(same_unit=True), StubLink()])
        snapshots = []

        def end_of_cycle(_started):
            conn = collector.connect_db()
            try:
                snapshots.append(
                    {
                        table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                        for table in ("inverter_samples", "system_samples", "events")
                    }
                    | {"live": live_path.exists()}
                )
            finally:
                conn.close()
            if len(snapshots) == 3:
                raise KeyboardInterrupt

        real_writer = collector.LiveWriter
        out = io.StringIO()
        with (
            mock.patch.object(collector, "EG4Serial", return_value=link),
            mock.patch.object(collector, "LiveWriter", lambda: real_writer(live_path)),
            mock.patch.object(collector, "_sleep_remaining", end_of_cycle),
            mock.patch.object(collector, "dispatch_alert", lambda *a, **k: None),
            contextlib.redirect_stdout(out),
        ):
            collector.main()  # the KeyboardInterrupt ends it cleanly

        empty = {"inverter_samples": 0, "system_samples": 0, "events": 0, "live": False}
        self.assertEqual(snapshots[0], empty)
        self.assertEqual(snapshots[1], empty)
        self.assertEqual(snapshots[2]["inverter_samples"], 2)
        self.assertEqual(snapshots[2]["system_samples"], 1)
        self.assertTrue(snapshots[2]["live"])

        log = out.getvalue()
        self.assertEqual(log.count("WARNING: skipping cycles"), 1)  # once, not per cycle
        self.assertIn("12345678901234", log)
        self.assertEqual(log.count("distinct units again"), 1)

        ids = [r[0] for r in self.conn.execute("SELECT inverter_id FROM inverter_samples")]
        self.assertEqual(sorted(ids), [1, 2])
        self.assertEqual(
            self.conn.execute("SELECT total_load_watts FROM system_samples").fetchone()[0], 820
        )
        self.assertEqual(json.loads(live_path.read_text())["load_watts"], 820)

    def test_readings_without_serial_are_all_counted(self):
        # No serial (None or blank) is never a duplicate.
        collector.check_distinct_units(
            [{"serial_number": None}, {"serial_number": None}, {"serial_number": " "}]
        )
        s = collector.build_system_sample([inv(1, serial_number=None), inv(2, serial_number=None)])
        self.assertEqual(s["total_load_watts"], 800.0)
        self.assertEqual(s["inverter_count"], 2)


class GridTrackerTests(unittest.TestCase):
    def test_initial_state_is_silent_then_transitions(self):
        t = collector.GridTracker(on_volts=100, off_volts=80)
        self.assertIsNone(t.update(0.0))  # learns "absent"
        self.assertFalse(t.present)
        self.assertIsNone(t.update(50.0))  # noise below threshold
        self.assertEqual(t.update(118.0), "on")
        self.assertIsNone(t.update(90.0))  # sagging but still on (hysteresis)
        self.assertEqual(t.update(0.0), "off")
        self.assertIsNone(t.update(None))

    def test_starts_present_when_grid_already_on(self):
        t = collector.GridTracker()
        self.assertIsNone(t.update(120.0))
        self.assertTrue(t.present)
        self.assertEqual(t.update(0.0), "off")

    def test_seeded_present_clears_when_ac_gone_after_restart(self):
        t = collector.GridTracker(present=True)
        self.assertEqual(t.update(0.0), "off")

    def test_seeded_present_stays_quiet_when_ac_still_on(self):
        t = collector.GridTracker(present=True)
        self.assertIsNone(t.update(121.0))

    def test_system_sample_carries_grid_voltage(self):
        s = collector.build_system_sample([inv(1, grid_voltage=0.0), inv(2, grid_voltage=119.5)])
        self.assertEqual(s["grid_voltage"], 119.5)


class LowSocTrackerTests(unittest.TestCase):
    def test_hysteresis(self):
        t = collector.LowSocTracker(20, clear_margin=5)
        self.assertIsNone(t.update(50))
        self.assertEqual(t.update(19), "low")
        self.assertIsNone(t.update(18))
        self.assertIsNone(t.update(22))  # not yet above threshold + margin
        self.assertEqual(t.update(25), "recovered")
        self.assertIsNone(t.update(None))

    def test_seeded_low_does_not_refire_after_restart(self):
        t = collector.LowSocTracker(20, clear_margin=5, low=True)
        self.assertIsNone(t.update(10))
        self.assertEqual(t.update(26), "recovered")


def feed(detector, points, hold=3):
    """Feed (voltage, soc) pairs, each held for `hold` cycles; return the changes."""
    changes = []
    for v, soc in points:
        for _ in range(hold):
            change = detector.update(v, soc)
            if change:
                changes.append(change)
    return changes


# Load steps of +/-0.6 V. BMS SOC drifts by at most a point; the voltage
# estimate moves 10 %/V with every step.
BMS_STEPS = [(53.0 + (0.6 if i % 2 else 0.0), 80.0 - i * 0.1) for i in range(20)]
VOLTAGE_STEPS = [
    (53.0 + (0.6 if i % 2 else 0.0), 78.0 + (6.0 if i % 2 else 0.0)) for i in range(20)
]


class SocSourceDetectorTests(unittest.TestCase):
    def test_bms_on_startup_is_silent(self):
        d = collector.SocSourceDetector(lag=2)
        self.assertEqual(feed(d, BMS_STEPS), [])
        self.assertEqual(d.source, "bms")

    def test_detects_loss_and_return_of_bms(self):
        d = collector.SocSourceDetector(lag=2)
        feed(d, BMS_STEPS)
        self.assertEqual(feed(d, VOLTAGE_STEPS), ["voltage"])
        self.assertEqual(d.source, "voltage")
        self.assertEqual(feed(d, BMS_STEPS), ["bms"])

    def test_voltage_estimate_on_startup_is_reported(self):
        d = collector.SocSourceDetector(lag=2)
        self.assertEqual(feed(d, VOLTAGE_STEPS), ["voltage"])

    def test_seeded_state_does_not_refire_after_restart(self):
        d = collector.SocSourceDetector("voltage", lag=2)
        self.assertEqual(feed(d, VOLTAGE_STEPS), [])

    def test_soc_updating_one_cycle_late_still_reads_as_voltage(self):
        # The inverter reports the new voltage one cycle before the SOC that
        # goes with it; the first sample of each step carries the old SOC.
        d = collector.SocSourceDetector(lag=3)
        samples = []
        for v, soc in VOLTAGE_STEPS:
            stale = samples[-1][1] if samples else soc
            samples += [(v, stale), (v, soc), (v, soc), (v, soc)]
        self.assertEqual(feed(d, samples, hold=1), ["voltage"])

    def test_quiet_battery_keeps_state(self):
        d = collector.SocSourceDetector("voltage", lag=2)
        self.assertEqual(feed(d, [(52.0, 70.0)] * 50), [])
        self.assertEqual(d.source, "voltage")
        self.assertIsNone(d.update(None, 70.0))

    def test_per_string_values_recorded(self):
        readings = collector.read_inverters(StubLink())
        self.assertEqual(readings[0]["pv1_watts"], 412)
        self.assertEqual(readings[0]["pv2_watts"], 385)
        self.assertAlmostEqual(readings[1]["pv1_watts"], 334.5 * 1.2)
