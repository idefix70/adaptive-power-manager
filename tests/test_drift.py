"""Pure passive drift tests; no service calls or devices."""
import json
import sqlite3
import tempfile
import unittest

from test_apm import readings
from adaptive_power_manager.drift import DriftMonitor, STATES
from adaptive_power_manager.observer import Observer
from adaptive_power_manager.database import Database


def active(p, wp, slp=60, ilp=None, vp=230):
    return {f"slp{p}":slp, f"ilp{p}":slp if ilp is None else ilp,
            f"wp{p}":wp, f"ap{p}":3, f"vp{p}":vp}


class DriftTests(unittest.TestCase):
    def test_idle_without_diagnostic_samples(self):
        monitor=DriftMonitor()
        for t in range(121):
            self.assertEqual(monitor.process(readings(t),t,t),[])
        self.assertTrue(all(x["status"]=="idle" and x["current"] is None
                            for x in monitor.data().values()))

    def test_three_independent_directions(self):
        monitor=DriftMonitor()
        for t in range(181):
            updates=active(1,900-t/3)|active(2,400+t/2)|active(3,700)
            monitor.process(readings(t,updates),t,t)
        one,two,three=(monitor.data()[str(p)] for p in (1,2,3))
        self.assertEqual((one["status"],two["status"],three["status"]),
                         ("falling","rising","no_clear_trend"))
        self.assertAlmostEqual(one["current"]["normalized_w_per_min"],-20,places=1)
        self.assertAlmostEqual(two["current"]["raw_w_per_min"],30,places=1)
        self.assertAlmostEqual(three["current"]["normalized_w_per_min"],0,places=1)
        self.assertGreater(one["current"]["observed_s"],150)
        self.assertEqual(one["current"]["reference_voltage_v"],230)
        self.assertLessEqual(len(monitor.phases[1].rows),61)
        self.assertLessEqual(len(monitor.phases[1].baseline),15)

    def test_voltage_normalization_is_diagnostic_and_not_raw_power(self):
        monitor=DriftMonitor()
        for t in range(181):
            voltage=240-t/15
            power=900*(voltage/230)**2
            monitor.process(readings(t,active(2,power,vp=voltage)),t,t)
        data=monitor.data()["2"]["current"]
        self.assertEqual(data["status"],"no_clear_trend")
        self.assertEqual(data["normalized_w_per_min"],0)
        self.assertLess(data["raw_w_per_min"],0)

    def test_command_change_and_zero_close_without_reusing_previous_slope(self):
        monitor=DriftMonitor()
        for t in range(90):
            monitor.process(readings(t,active(1,900-t/2)),t,t)
        self.assertEqual(monitor.data()["1"]["status"],"falling")
        # A change of exactly one hundredth of a percentage point starts anew.
        events=monitor.process(readings(90,active(1,600,slp=60.01)),90,90)
        self.assertEqual(len(events),1)
        self.assertEqual(events[0]["details"]["end_reason"],"command_change")
        self.assertEqual(events[0]["details"]["status"],"falling")
        self.assertIsNone(monitor.data()["1"]["current"])
        self.assertEqual(monitor.data()["1"]["status"],"collecting")
        for t in range(91,170):
            monitor.process(readings(t,active(1,600,slp=60.01)),t,t)
        self.assertEqual(monitor.data()["1"]["status"],"no_clear_trend")
        events=monitor.process(readings(170),170,170)
        self.assertEqual(events[0]["details"]["end_reason"],"zero_command")
        self.assertIsNone(monitor.data()["1"]["current"])
        self.assertEqual(monitor.data()["1"]["status"],"idle")

    def test_gap_and_repeated_reports_cannot_become_stable(self):
        monitor=DriftMonitor()
        for t in range(90):
            monitor.process(readings(t,active(1,900-t/2)),t,t)
        # Repeated reports (even if other phases advance) do not extend the window.
        n=monitor.phases[1].count
        for t in range(90,100):
            monitor.process(readings(t,active(1,850),report={f"{k}1":89 for k in ("slp","ilp","wp","ap","vp")}),t,t)
        self.assertEqual(monitor.phases[1].count,n)
        events=monitor.process(readings(100,active(1,850),report={"wp1":89}),100,100)
        self.assertEqual(events[0]["details"]["end_reason"],"invalid_data")
        self.assertEqual(monitor.data()["1"]["status"],"invalid_data")
        self.assertIsNone(monitor.data()["1"]["current"])
        monitor.process(readings(101,active(1,849)),101,101)
        self.assertEqual(monitor.data()["1"]["status"],"collecting")
        self.assertEqual(monitor.phases[1].count,0)

    def test_skew_mismatch_and_stale_temperature(self):
        monitor=DriftMonitor()
        for t in range(100):
            monitor.process(readings(t,active(1,300),report={"wp1":t-3}),t,t)
        self.assertEqual(monitor.phases[1].count,0)
        monitor.process(readings(100,active(1,300,ilp=59)),100,100)
        self.assertEqual(monitor.data()["1"]["status"],"waiting_feedback")
        for t in range(101,200):
            monitor.process(readings(t,active(1,500-t/2)|{"bottom":"unavailable"}),t,t)
        data=monitor.data()["1"]["current"]
        self.assertEqual(data["status"],"falling")
        self.assertIsNone(data["latest_buffer_bottom_c"])
        self.assertEqual(data["latest_buffer_top_c"],60)

    def test_no_hardware_specific_target_and_requested_threshold(self):
        monitor=DriftMonitor(1)
        for t in range(100):
            monitor.process(readings(t,active(3,120-t/10,slp=12)),t,t)
        self.assertEqual(monitor.data()["3"]["status"],"falling")
        self.assertEqual(monitor.data()["3"]["current"]["trend_threshold_w"],1)
        self.assertEqual(monitor.data()["3"]["current"]["slp"],12)

    def test_new_data_after_gap_does_not_bridge_downtime(self):
        monitor=DriftMonitor()
        for t in range(90):
            monitor.process(readings(t,active(2,600-t/2)),t,t)
        events=monitor.process(readings(120,active(2,400)),120,120)
        self.assertEqual(events[0]["details"]["end_reason"],"report_gap")
        self.assertEqual(monitor.data()["2"]["status"],"collecting")
        self.assertIsNone(monitor.data()["2"]["current"])
        self.assertEqual(monitor.phases[2].count,0)

    def test_persistence_in_existing_db_and_no_idle_repetition(self):
        o=Observer()
        with tempfile.TemporaryDirectory() as td:
            db=Database(td);db.initialize()
            for t in range(181):
                vals=active(3,850-t/2) if t<100 else {}
                s,d,h,n=o.process(readings(t,vals),t,t)
                db.observe(s,d,h)
            with sqlite3.connect(db.observer) as con:
                records=con.execute("select details_json from diagnostic_events where source_key='drift_l3' and event_type='drift_segment_end'").fetchall()
                self.assertEqual(len(records),1)
                self.assertEqual(json.loads(records[0][0])["status"],"falling")
                beats=[json.loads(r[0]) for r in con.execute("select details_json from observer_runs where event_type='heartbeat' order by id")]
                self.assertEqual(beats[-1]["phase_drift"]["3"],{"status":"idle","current":None})
                self.assertEqual(con.execute("pragma quick_check").fetchone()[0],"ok")
            self.assertEqual(n["phase_drift"]["3"]["last_segment"]["end_reason"],"zero_command")

    def test_translations(self):
        from pathlib import Path
        root=Path(__file__).resolve().parents[1]/"custom_components"/"adaptive_power_manager"
        for path in [root/"strings.json",root/"translations"/"de.json",root/"translations"/"en.json"]:
            sensors=json.loads(path.read_text())["entity"]["sensor"]
            for p in (1,2,3):
                self.assertEqual(set(sensors[f"drift_l{p}"]["state"]),set(STATES))
