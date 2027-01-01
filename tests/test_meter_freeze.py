"""Passive whole-meter repeat diagnostics, invented telemetry only."""
import unittest
from test_apm import readings
from adaptive_power_manager.meter_freeze import MeterFreezeMonitor, KEYS
from adaptive_power_manager.observer import Observer

class MeterFreezeTests(unittest.TestCase):
    def test_exact_fresh_group_once_and_recovery(self):
        monitor=MeterFreezeMonitor()
        events=[]
        for t in range(50):
            events+=monitor.process(readings(t,{"wp2":1209.,"ap2":7.02}),t,t)
        self.assertEqual([x["kind"] for x in events],["meter_group_unchanged"])
        self.assertEqual(events[0]["details"]["duration_s"],15.)
        self.assertEqual(monitor.status,"suspected")
        self.assertEqual(monitor.incidents,1)
        events=monitor.process(readings(50),50,50)
        self.assertEqual(events[0]["kind"],"meter_group_changed")
        self.assertEqual(events[0]["details"]["duration_s"],49.)
        self.assertEqual(monitor.status,"monitoring")

    def test_idle_unchanged_also_diagnostic_not_guard(self):
        observer=Observer();events=[]
        for t in range(31):
            s,d,h,n=observer.process(readings(t),t,t)
            self.assertFalse(s)
            events+=d
        self.assertEqual(n["meter_freeze"],"suspected")
        self.assertTrue(n["meter_freeze_details"]["diagnostic_only"])
        self.assertEqual(sum(d["kind"]=="meter_group_unchanged" for d in events),1)

    def test_changing_one_voltage_does_not_trigger(self):
        monitor=MeterFreezeMonitor()
        for t in range(60):
            self.assertFalse(monitor.process(readings(t,{"vp3":230.+.1*(t//4%2)}),t,t))
        self.assertEqual(monitor.incidents,0)

    def test_duplicate_partial_and_gap_not_evidence(self):
        monitor=MeterFreezeMonitor()
        for t in range(30):
            # One channel has only stale/duplicate report stamps.
            d=monitor.process(readings(t,report={"vp1":0}),t,t)
            self.assertFalse(d)
        self.assertEqual(monitor.incidents,0)
        for t in range(30,46):
            monitor.process(readings(t),t,t)
        self.assertEqual(monitor.status,"suspected")
        d=monitor.process(readings(46,{"vp1":"unavailable"}),46,46)
        self.assertEqual(d[0]["kind"],"meter_group_interrupted")
        self.assertEqual(monitor.status,"unavailable")
        self.assertFalse(monitor.process(readings(90),90,90))
        self.assertEqual(monitor.incidents,1)

    def test_no_counting_poll_gap_or_regression(self):
        monitor=MeterFreezeMonitor()
        for t in range(12):
            monitor.process(readings(t),t,t)
        self.assertFalse(monitor.process(readings(30),30,30))
        self.assertEqual(monitor.incidents,0)
        for t in range(31,46):
            monitor.process(readings(t),t,t)
        self.assertEqual(monitor.status,"suspected")
        d=monitor.process(readings(46,report={k:44 for k in KEYS}),46,46)
        self.assertEqual(d[0]["kind"],"meter_group_interrupted")
        self.assertEqual(monitor.incidents,1)
