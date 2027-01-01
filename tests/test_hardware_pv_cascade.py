"""Pure rotating parallel simulation with invented training/test archives."""
import tempfile
import hashlib
import unittest
from test_hardware_pv_reductions import adaptive_archive
from adaptive_power_manager.database import Database
from adaptive_power_manager.hardware_pv_cascade import evidence,profiles,simulate,compare_cascade,_grid_cadence,MODES
from adaptive_power_manager.hardware_pv_test import ADAPTIVE_TEST_POLICIES

class CascadeComparisonTests(unittest.TestCase):
    def test_matched_archives_rotation_and_three_parallel_states(self):
        with tempfile.TemporaryDirectory() as tmp:
            db=Database(tmp);adaptive_archive(db)
            before=hashlib.sha256(db.observer.read_bytes()).hexdigest()
            ev=evidence(db.observer)
            profile=profiles(ev.caps,ev.reserve)["rotating_plateaus"]
            for name in ADAPTIVE_TEST_POLICIES:
                r=simulate(ev,profile,name,"typical",trace=True)
                self.assertIsNone(r["fault"])
                self.assertTrue(r["final_zero_confirmed"])
                self.assertEqual(r["maximum_concurrent"],3)
                for n in (1,2,3):self.assertGreater(r["simultaneous_seconds"][str(n)],0)
                self.assertEqual([x["next"] for x in r["rotations"]],[2,3,1])
                self.assertAlmostEqual(sum(r["phase_heater_wh"].values()),r["heater_wh"],places=3)
                self.assertAlmostEqual(sum(r["simultaneous_seconds"].values()),len(profile),places=3)
                rises=[x for x in r["commands"] if x["new"]>x["old"]]
                self.assertTrue(rises)
                self.assertTrue(all(x["grid_net_w"]>ev.reserve for x in rises))
                self.assertTrue(all(a["learned_grid_stamp"]<b["learned_grid_stamp"]
                                    for a,b in zip(rises,rises[1:])))
                for x in rises:
                    p=x["phase"]-1
                    self.assertLessEqual(x["new"],min(ev.guards[p].max_level,ev.fits[p].curve.max_level))
                for rotation in r["rotations"][:-1]:
                    first=next(x for x in rises if x["t"]>rotation["t"])
                    self.assertEqual(first["phase"],rotation["next"])
            result=compare_cascade(db.observer)
            self.assertEqual(result["status"],"limited")
            self.assertFalse(result["eligible_for_live_control"] or result["eligible_for_live_curve"])
            self.assertFalse(result["summary"]["parallel_model_validated"])
            self.assertTrue(result["no_hardware_commands"])
            self.assertEqual(before,hashlib.sha256(db.observer.read_bytes()).hexdigest())

    def test_loss_latches_and_zeros_without_reactivation(self):
        with tempfile.TemporaryDirectory() as tmp:
            db=Database(tmp);adaptive_archive(db)
            ev=evidence(db.observer)
            case=profiles(ev.caps,ev.reserve)["rotating_plateaus"]
            for mode in ("grid_loss","meter_loss"):
                r=simulate(ev,case,"adaptive_1000",mode,trace=True)
                self.assertIsNotNone(r["fault"])
                self.assertTrue(r["final_zero_confirmed"])
                self.assertFalse(r["rotations"])
                self.assertFalse(any(c["new"]>0 for c in r["commands"] if c["t"]>=130))

    def test_ready_cadence_needs_matching_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            db=Database(tmp);adaptive_archive(db)
            def cadence(sig,period,status="ready"):
                db.observer_event(0,"grid_report_cadence",{"source_signature":sig,
                   "status":status,"eligible_for_cadence_matched_model":status=="ready",
                   "paired_progress":{"median_s":period,"p95_s":period+.1,
                                      "interval_count":39,"gaps_over_10s":0}})
            cadence("correct",3.);cadence("other",1.)
            self.assertEqual(_grid_cadence(db.observer,"correct"),((3.,3.1),"correct"))
            self.assertIsNone(_grid_cadence(db.observer,"absent"))
            ev=evidence(db.observer,"correct")
            self.assertEqual(ev.grid_s,(3.,3.1))
            self.assertEqual(ev.grid_timing_source,"recorded_grid_cadence")
            ev=evidence(db.observer,"absent")
            self.assertEqual(ev.grid_timing_source,"hardware_test_report_clock")

    def test_missing_peer_is_not_replaced_by_synthetic_fixture(self):
        with tempfile.TemporaryDirectory() as tmp:
            db=Database(tmp);adaptive_archive(db,True)
            result=compare_cascade(db.observer)
            self.assertEqual(result["status"],"no_data")
            self.assertEqual(result["summary"]["reason"],"matching_completed_adaptive_pair_required")
