"""HA report-cadence timing with independent source stamps and bounded stats."""
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

PACKAGE="adaptive_power_manager"
if PACKAGE not in sys.modules:
    pkg=types.ModuleType(PACKAGE)
    pkg.__path__=[str(Path(__file__).resolve().parents[1]/"custom_components"/PACKAGE)]
    sys.modules[PACKAGE]=pkg

from adaptive_power_manager.grid_cadence import (CadenceTracker, GridCadenceMonitor, IntervalStats,
    MIN_INTERVALS, WINDOW, percentile)


class CadenceTests(unittest.TestCase):
    def test_independent_unchanged_and_changed_reports_and_pair_readiness(self):
        tr=CadenceTracker(("feed_in","import"),0.,"ha_events")
        for i in range(35):
            t=1+5.3*i
            tr.report("feed_in",t,True,"reported",t)
            tr.report("import",t+.2,True,"changed",t+.2)
        s=tr.snapshot(t+.2)
        self.assertEqual(s["status"],"ready")
        self.assertTrue(s["eligible_for_cadence_matched_model"])
        self.assertEqual(s["channels"]["feed_in"]["unchanged_report_events"],35)
        self.assertEqual(s["channels"]["import"]["changed_events"],35)
        self.assertEqual(s["channels"]["feed_in"]["all_report_intervals"]["median_s"],5.3)
        self.assertEqual(s["paired_progress"]["median_s"],5.3)
        count=s["paired_progress"]["report_count"]
        tr.report("feed_in",t+1,True,"changed",t+1)
        self.assertEqual(tr.snapshot(t+1)["paired_progress"]["report_count"],count)
        tr.report("feed_in",t+1,True,"reported",t+1.1)
        self.assertEqual(tr.snapshot(t+1.1)["channels"]["feed_in"]["duplicate_events"],1)
        self.assertEqual(tr.snapshot(t+12)["status"],"waiting_for_data")
        self.assertFalse(tr.snapshot(t+12)["eligible_for_cadence_matched_model"])

    def test_invalid_backward_and_future_reports_do_not_pair(self):
        tr=CadenceTracker(("feed_in","import"),100.,"ha_events")
        tr.report("feed_in",101,True,"changed",101)
        tr.report("import",101.1,True,"reported",101.1)
        tr.report("feed_in",102,False,"changed",102)
        tr.report("import",102.1,True,"reported",102.1)
        s=tr.snapshot(102.1)
        self.assertEqual(s["status"],"waiting_for_data")
        self.assertEqual(s["channels"]["feed_in"]["invalid_reports"],1)
        self.assertEqual(s["paired_progress"]["report_count"],1)
        tr.report("feed_in",101.5,True,"reported",103)
        tr.report("feed_in",200,True,"reported",103)
        s=tr.snapshot(103)
        self.assertEqual(s["channels"]["feed_in"]["regressed_timestamps"],1)
        self.assertEqual(s["channels"]["feed_in"]["invalid_timestamps"],1)
        self.assertEqual(s["paired_progress"]["report_count"],1)
        tr.report("feed_in",104,True,"reported",104)
        s=tr.snapshot(104)
        self.assertEqual(s["paired_progress"]["report_count"],2)
        self.assertEqual(s["paired_progress"]["interval_count"],0) # no interval spanning invalid gap

    def test_bounded_interval_window_and_polling_is_not_full_event_evidence(self):
        s=IntervalStats()
        for i in range(WINDOW+40):
            s.add(7.)
        s.add(12.)
        self.assertEqual(s.summary()["window_count"],WINDOW)
        self.assertEqual(s.summary()["interval_count"],WINDOW+41)
        self.assertEqual(s.summary()["gaps_over_10s"],1)
        self.assertEqual(s.summary()["max_since_start_s"],12.)
        tr=CadenceTracker(("net",),0.,"poll_last_reported")
        for i in range(MIN_INTERVALS+5):
            t=1+5*i
            tr.report("net",t,True,"poll",t)
            tr.report("net",t,True,"poll",t+1)
        s=tr.snapshot(t+1)
        self.assertEqual(s["status"],"limited")
        self.assertFalse(s["eligible_for_cadence_matched_model"])
        self.assertEqual(s["channels"]["net"]["reports"],MIN_INTERVALS+5)
        self.assertEqual(s["channels"]["net"]["duplicate_events"],0)
        self.assertEqual(percentile([1.,2.,3.],.95),2.9)


class EventAdapterTests(unittest.TestCase):
    def test_exact_filtered_helper_subscription_and_immutable_report_timestamp(self):
        core=types.ModuleType("homeassistant.core")
        core.callback=lambda f:f
        helper=types.ModuleType("homeassistant.helpers.event")
        registrations={}
        def register(kind):
            def track(hass,ids,cb):
                self.assertIsInstance(ids,tuple)
                registrations[kind]=(ids,cb)
                return lambda:registrations.pop(kind,None)
            return track
        helper.async_track_state_change_event=register("changed")
        helper.async_track_state_report_event=register("reported")
        ha=types.SimpleNamespace(states={})
        options={"grid_entity":"sensor.export","grid_import_entity":"sensor.import","grid_sign":"export_positive"}
        m=GridCadenceMonitor(ha)
        with patch.dict(sys.modules,{"homeassistant.core":core,"homeassistant.helpers.event":helper}):
            m.configure(options,[],100.)
            self.assertEqual(m.tracker.source_mode,"ha_events")
            self.assertEqual(set(registrations),{"changed","reported"})
            self.assertEqual(registrations["reported"][0],("sensor.export","sensor.import"))
            def event(kind,entity,t,raw="0",mutable_later=None):
                ts=datetime.fromtimestamp(t,timezone.utc)
                later=datetime.fromtimestamp(mutable_later or t,timezone.utc)
                state=types.SimpleNamespace(last_reported=later,last_updated=ts,state=raw,
                                           attributes={"unit_of_measurement":"W"})
                event=types.SimpleNamespace(data={"entity_id":entity,"new_state":state,"last_reported":ts})
                with patch("adaptive_power_manager.grid_cadence.time.time",return_value=t+.1):
                    registrations[kind][1](event)
            event("reported","sensor.export",101,mutable_later=105)
            event("changed","sensor.import",101.1,raw="500")
            event("reported","sensor.unrelated",102)
            event("reported","sensor.export",106,mutable_later=110)
            event("reported","sensor.import",106.1,raw="500")
            s=m.snapshot(106.2)
            self.assertEqual(s["channels"]["feed_in"]["last_age_s"],.2)
            self.assertEqual(s["channels"]["feed_in"]["all_report_intervals"]["median_s"],5.)
            self.assertEqual(s["channels"]["feed_in"]["reports"],2)
            self.assertEqual(s["paired_progress"]["report_count"],2)
            old_cb=registrations["reported"][1]
            m.configure({"grid_entity":"sensor.other","grid_sign":"export_positive"},[],110.)
            self.assertEqual(registrations["reported"][0],("sensor.other",))
            old_cb(types.SimpleNamespace(data={"entity_id":"sensor.other"}))
            self.assertEqual(m.tracker.channels["net"].reports,0)
            m.close()
            self.assertEqual(registrations,{})
