"""Offline diagnostic analysis tests; no real control or calibration promotion."""
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from test_apm import readings
from adaptive_power_manager.calibration import synthetic_phase_sample
from adaptive_power_manager.database import Database, utc
from adaptive_power_manager.observer import Observer
from adaptive_power_manager.history_analysis import (
    analyze, historical_analysis, virtual_analysis, STATES, EVENTS,
)


def rows(start=1000,phase=1,target=65,mode="live",duration=120,rate=-.4):
    result=[]
    for t in range(start,start+duration+1):
        r=synthetic_phase_sample(phase,target,t,230)
        r.update(mode=mode,wp=900+(t-start)*rate,ap=6,thermal_reports={"bottom":t,"top":t})
        result.append(r)
    return result


def metadata(phase=1,target=65,source="attempt",seg="a"):
    return {"phase":phase,"target":target,"source":source,"segment_id":seg,
            "attempt_status":"failed"}


class HistoryTests(unittest.TestCase):
    def test_analysis_preserves_command_age_and_observed_trend(self):
        r=analyze([(metadata(),rows(),985)],"history")
        self.assertEqual(r["status"],"limited")
        self.assertFalse(r["eligible_for_live_curve"])
        s=r["segments"][0]
        self.assertEqual(s["age_basis"],"command")
        self.assertEqual(s["first_age_s"],15)
        self.assertEqual(s["last_age_s"],135)
        self.assertEqual(s["raw_w_per_min"],-24)
        self.assertEqual(s["normalized_w_per_min"],-24)
        self.assertEqual(s["bins"][0]["first_age_s"],15)
        self.assertFalse(s["offline_window_checks"]["first_full"]["criteria_met"])
        self.assertEqual(r["summary"]["phases"]["2"]["segments"],0)
        self.assertNotIn(150,{b["age_start_s"] for b in s["bins"]})

    def test_different_sources_and_time_origins_are_not_combined(self):
        r=analyze([(metadata(seg="a"),rows(),985),
                   (metadata(seg="b"),rows(),985),
                   (metadata(seg="c"),rows(),None),
                   (metadata(source="legacy_point",seg="d"),rows(),None)],"history")
        cells=[c for c in r["age_cells"] if c["age_start_s"]==30]
        self.assertEqual(len(cells),3)
        counts={ (c["source"],c["age_basis"]): c["independent_segments"] for c in cells }
        self.assertEqual(counts[("attempt","command")],2)
        self.assertEqual(counts[("attempt","first_vector")],1)
        self.assertEqual(counts[("legacy_point","first_vector")],1)

    def test_no_interpolation_across_gap_or_invalid_vectors(self):
        a=rows(duration=40)
        b=rows(start=1100,duration=40)
        # One bad report and a long gap split data; no artificial coverage.
        a[25]["reports"]["wp"]=a[24]["reports"]["wp"]
        r=analyze([(metadata(),a+b,985)],"history")
        self.assertGreaterEqual(r["summary"]["segments"],3)
        self.assertTrue(all(s["observed_s"]<=40 for s in r["segments"]))
        self.assertTrue(all(s["offline_window_checks"] is None for s in r["segments"]))
        self.assertFalse(any(c["age_start_s"]==60 for c in r["age_cells"]))

    def test_mode_separation_and_empty_data(self):
        report=analyze([(metadata(),rows(mode="simulation"),985)],"history")
        self.assertEqual(report["status"],"no_data")
        self.assertEqual(report["segments"],[])
        self.assertEqual(analyze([(metadata(),rows(),985)],"simulation")["status"],"no_data")

    def test_database_full_attempt_failed_and_legacy_no_duplicate(self):
        with tempfile.TemporaryDirectory() as td:
            db=Database(td);db.initialize()
            with sqlite3.connect(db.calibration) as c:
                for run,mode,start,end in (("live","live",980,1300),("sim","simulation",980,1300)):
                    c.execute("INSERT INTO calibration_runs VALUES(?,?,?,?,?,?,?)",
                              (run,utc(start),utc(end),mode,"failed","test","{}"))
                # Failed target has raw vectors but no accepted point. Another
                # has a full attempt and accepted row; count the attempt once.
                for target,status in ((65,"failed"),(60,"accepted")):
                    c.execute("INSERT INTO calibration_attempts VALUES(?,?,?,?,?,?,?,?)",
                              ("live",1,"coarse",target,status,"failure" if status=="failed" else None,
                               json.dumps({"command_t":985}),json.dumps(rows(target=target))))
                c.execute("INSERT INTO calibration_points VALUES(?,?,?,?,?,?)",
                          ("live",1,"coarse",60,"{}",json.dumps(rows(target=60))))
                c.execute("INSERT INTO calibration_points VALUES(?,?,?,?,?,?)",
                          ("live",2,"coarse",55,"{}",json.dumps(rows(phase=2,target=55))))
                c.execute("INSERT INTO calibration_points VALUES(?,?,?,?,?,?)",
                          ("sim",3,"coarse",75,"{}",json.dumps(rows(phase=3,target=75,mode="simulation"))))
            # Observer evidence during calibration is not counted twice. Real
            # outside-run samples on L3 remain identifiable and separate.
            o=Observer()
            for start in (1000,2000):
                for t in range(start,start+41):
                    upd={"slp3":65,"ilp3":65,"wp3":800-(t-start),"ap3":6}
                    s,d,h,n=o.process(readings(t,upd),t,t)
                    db.observe(s,d,h)
            cal_before=Path(db.calibration).read_bytes()
            obs_before=Path(db.observer).read_bytes()
            report=historical_analysis(db.calibration,db.observer)
            self.assertEqual(Path(db.calibration).read_bytes(),cal_before)
            self.assertEqual(Path(db.observer).read_bytes(),obs_before)
            self.assertEqual(report["summary"]["segments"],4)
            self.assertEqual({s["source"] for s in report["segments"]},{"attempt","legacy_point","observer_events"})
            self.assertEqual(sum(s["attempt_status"]=="failed" for s in report["segments"]),1)
            observers=[s for s in report["segments"] if s["source"]=="observer_events"]
            self.assertEqual(len(observers),1)
            self.assertEqual(observers[0]["phase"],3)
            self.assertGreaterEqual(observers[0]["started_ts"],2000)
            self.assertIsNone(observers[0]["offline_window_checks"])

    def test_simulation_all_phases_profiles_and_range(self):
        r=virtual_analysis()
        self.assertEqual(r["status"],"completed")
        self.assertFalse(r["eligible_for_live_curve"])
        self.assertEqual(r["summary"]["segments"],126)
        self.assertEqual({s["source"] for s in r["segments"]},{"synthetic"})
        self.assertEqual({s["profile"] for s in r["segments"]},{"initial","preconditioned"})
        for p in (1,2,3):
            self.assertEqual(r["summary"]["phases"][str(p)]["targets"],list(range(0,101,5)))
        signs=[r["summary"]["phases"][str(p)]["strongest_observed_trend"]["normalized_w_per_min"]
               for p in (1,2,3)]
        self.assertLess(signs[0],0);self.assertGreater(signs[1],0);self.assertLess(signs[2],0)
        self.assertTrue(any(not s["offline_window_checks"]["last_full"]["criteria_met"]
                            for s in r["segments"] if s["offline_window_checks"]))

    def test_translations(self):
        root=Path(__file__).resolve().parents[1]/"custom_components"/"adaptive_power_manager"
        for p in (root/"strings.json",root/"translations"/"en.json",root/"translations"/"de.json"):
            e=json.loads(p.read_text())["entity"]
            for key in ("drift_history","drift_model"):
                self.assertEqual(set(e["sensor"][key]["state"]),set(STATES))
            self.assertTrue({"drift_history_start","drift_model_simulate"}<=set(e["button"]))
