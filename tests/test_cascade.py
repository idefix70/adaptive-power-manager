"""Pure allocation, model, input validation and persistent rotation tests."""
import json
from pathlib import Path
import tempfile
import sys
import types
import unittest

PACKAGE = "adaptive_power_manager"
if PACKAGE not in sys.modules:
    pkg = types.ModuleType(PACKAGE)
    pkg.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components" / PACKAGE)]
    sys.modules[PACKAGE] = pkg

from adaptive_power_manager.cascade import (
    Cascade, ShadowConfig, DEFAULT_CAPS, ZERO, Model, grid_export, virtual_cascade_test,
    ROTATION_EVENT, reserve_w, usable_surplus, power_components,
    response_comparison, BASELINE_RESPONSE, FAST_RESPONSE
)
from adaptive_power_manager.database import Database
from adaptive_power_manager.shadow import restore_rotation


class CascadeTests(unittest.TestCase):
    def test_fill_one_phase_then_next_and_reverse(self):
        c=Cascade(lead=2)
        caps=(1700.,2300.,1500.)
        self.assertEqual(c.order,(2,3,1))
        self.assertEqual(c.step(1000,caps,0,False)[0],(0.,1000.,0.))
        self.assertEqual(c.step(2500,caps,1,False)[0],(0.,2300.,200.))
        self.assertEqual(c.step(4100,caps,2,False)[0],(300.,2300.,1500.))
        self.assertEqual(c.step(9999,caps,3,False)[0],caps)
        self.assertEqual(c.step(2700,caps,4,False)[0],(0.,2300.,400.))
        self.assertEqual(c.step(1200,caps,5,False)[0],(0.,1200.,0.))

    def test_hysteresis_never_overallocates(self):
        c=Cascade()
        caps=(100.,200.,300.)
        self.assertEqual(c.step(124,caps,1,False,hysteresis=25)[0],(100.,0.,0.))
        self.assertEqual(c.step(125,caps,2,False,hysteresis=25)[0],(100.,25.,0.))
        self.assertEqual(c.step(106,caps,3,False,hysteresis=25)[0],(100.,6.,0.))
        self.assertEqual(c.step(100,caps,4,False,hysteresis=25)[0],(100.,0.,0.))
        self.assertEqual(c.step(106,caps,5,False,hysteresis=25)[0],(100.,0.,0.))
        self.assertEqual(c.step(.1,caps,6,False,hysteresis=25)[0],(.1,0.,0.))

    def test_rotation_exactly_once_and_confirmed_zero(self):
        c=Cascade()
        for i in range(4):
            t=i*30
            self.assertEqual(c.lead,i%3+1)
            c.step(500,DEFAULT_CAPS,t,False,wait=5)
            c.record_power((100.,100.,100.),(30.,30.,30.))
            self.assertEqual(c.step(0,DEFAULT_CAPS,t+1,False,wait=5),(ZERO,False))
            self.assertFalse(c.step(0,DEFAULT_CAPS,t+10,True,wait=5)[1])
            self.assertFalse(c.step(0,DEFAULT_CAPS,t+10,True,wait=5)[1]) # duplicate
            self.assertFalse(c.step(0,DEFAULT_CAPS,t+14,True,wait=5)[1])
            self.assertTrue(c.step(0,DEFAULT_CAPS,t+15,True,wait=5)[1])
            self.assertFalse(c.step(0,DEFAULT_CAPS,t+25,True,wait=5)[1])
        self.assertEqual((c.lead,c.cycles),(2,4))

    def test_short_zero_gap_fault_and_restart_do_not_rotate(self):
        c=Cascade(3)
        c.step(600,DEFAULT_CAPS,1,False,wait=5)
        c.record_power((100.,0.,0.),(30.,0.,0.))
        self.assertTrue(c.cycle_heated)
        c.step(0,DEFAULT_CAPS,2,True,wait=5)
        c.step(1,DEFAULT_CAPS,3,True,wait=5)
        self.assertFalse(c.step(0,DEFAULT_CAPS,10,True,wait=5)[1])
        self.assertEqual(c.step(None,DEFAULT_CAPS,11,True,wait=5),(ZERO,False))
        self.assertFalse(c.step(0,DEFAULT_CAPS,50,True,wait=5)[1])
        self.assertFalse(Cascade(c.lead,c.cycles).step(0,DEFAULT_CAPS,100,True,wait=0)[1])
        self.assertEqual(c.lead,3)

    def test_tiny_cycles_do_not_rotate_or_inherit_heat(self):
        c=Cascade()
        for i,budget in enumerate((3.9,6.8,6.8)):
            t=i*10
            c.step(budget,DEFAULT_CAPS,t,True,wait=2)
            c.record_power((1.,0.,0.),(4.,0.,0.))
            c.record_power((10.,0.,0.),ZERO)  # residual tail, no command
            c.record_power((float("nan"),None,0.),(4.,4.,0.))
            self.assertFalse(c.cycle_heated)
            c.step(0,DEFAULT_CAPS,t+1,True,wait=2)
            self.assertFalse(c.step(0,DEFAULT_CAPS,t+3,True,wait=2)[1])
            self.assertFalse(c.active)
        self.assertEqual((c.lead,c.cycles,c.ignored_no_heat_cycles),(1,0,3))
        self.assertEqual(c.last_cycle_result,"no_heat_ignored")
        c.record_power((500.,0.,0.),(50.,0.,0.)) # no active cycle
        c.step(500,DEFAULT_CAPS,31,False,wait=0)
        self.assertFalse(c.cycle_heated)
        c.record_power((1.01,0.,0.),(5.,0.,0.))
        self.assertTrue(c.cycle_heated)
        c.interrupt()
        c.step(500,DEFAULT_CAPS,32,False,wait=0)
        self.assertFalse(c.cycle_heated)
        c.record_power((2.,0.,0.),(5.,0.,0.))
        self.assertTrue(c.step(0,DEFAULT_CAPS,33,True,wait=0)[1])
        self.assertEqual((c.lead,c.cycles),(2,1))
        self.assertEqual(c.last_completed_peak_w,2.)

    def test_response_comparison_same_plant_and_grid(self):
        report=response_comparison()
        self.assertEqual(set(report["summary"]),{"abrupt","gradual","flicker","abrupt_delayed"})
        for name,result in report["summary"].items():
            baseline,fast=result["baseline"],result["fast_reduction"]
            for key in ("export_wh","usable_surplus_wh","duration_s"):
                self.assertEqual(baseline[key],fast[key])
            self.assertGreater(baseline["modeled_extra_import_wh"],fast["modeled_extra_import_wh"])
            self.assertGreater(fast["modeled_extra_import_wh"],0.)
            for trace in report["trace"][name].values():
                for tick in trace:
                    self.assertLessEqual(sum(tick["virtual_target_w"]),tick["usable_reported_w"]+1e-6)
                    self.assertTrue(all(0<=v<=100 for v in tick["modeled_output_pct"]))
        self.assertGreater(report["summary"]["abrupt_delayed"]["fast_reduction"]["modeled_extra_import_wh"],
                           report["summary"]["abrupt"]["fast_reduction"]["modeled_extra_import_wh"])
        self.assertLess(report["summary"]["flicker"]["modeled_usable_capture_change_wh"],0.)
        old,new=Model(strategy=BASELINE_RESPONSE),Model(strategy=FAST_RESPONSE)
        for t in range(50):
            self.assertEqual(old.step((800.,0.,0.),t),new.step((800.,0.,0.),t))
        for t in range(50,80):
            self.assertEqual(old.step(ZERO,t),new.step(ZERO,t))
        json.dumps(report,allow_nan=False)

    def test_invalid_and_stale_grid_not_zero(self):
        for raw,unit,stamp in [("unavailable","W",100),("nan","W",100),(3,"kWh",100),(1,"W",50),
                                (1,"W",110),(1,"W",90),(1,None,100)]:
            self.assertIsNone(grid_export(raw,unit,stamp,100,90,"export_negative"))
        self.assertEqual(grid_export(-1.3,"kW",100,100,90,"export_negative"),1300.)
        self.assertEqual(grid_export(-1.3,"kW",100,100,90,"export_positive"),-1300.)
        self.assertEqual(grid_export(0,"W",100,100,90,"export_positive"),0.)

    def test_option_validation_and_defaults(self):
        cfg=ShadowConfig.from_options({})
        self.assertFalse(cfg.enabled)
        self.assertEqual(cfg.caps,DEFAULT_CAPS)
        self.assertEqual(cfg.zero_wait_s,15)
        self.assertEqual(cfg.reserve_entity,"")
        self.assertEqual(ShadowConfig.from_options({"shadow_enabled":True,"grid_entity":"sensor.grid",
            "grid_sign":"export_positive","reserve_entity":"input_number.test"}).reserve_entity,"input_number.test")
        for options in ({"shadow_enabled":True},{"virtual_cap_w1":float("nan")},
                        {"zero_wait_s":-1},{"grid_entity":"number.bad"},
                        {"cascade_hysteresis_w":float("inf")},{"grid_sign":"wrong"},
                        {"reserve_entity":"number.bad"},{"reserve_entity":"input_number."}):
            with self.assertRaises(ValueError):
                ShadowConfig.from_options(options)

    def test_reserve_validation_and_budget(self):
        self.assertEqual(reserve_w("100","W"),100.)
        self.assertEqual(reserve_w("0","W"),0.)
        for raw,unit in [(None,"W"),("unavailable","W"),("nan","W"),("inf","W"),
                         ("-1","W"),("10","kWh"),("10",None),(True,"W")]:
            self.assertIsNone(reserve_w(raw,unit))
        for export,reserve,expected in [(100,100,0),(-100,100,0),(76.8,100,0),
                                        (1100,100,1000),(1100,0,1100),(1100,1200,0)]:
            self.assertEqual(usable_surplus(export,reserve),expected)
        for export,reserve in [(None,100),(100,None),(100,-1),(100,float("nan"))]:
            self.assertIsNone(usable_surplus(export,reserve))

    def test_reserve_power_accounting_distinguishes_erosion_from_import(self):
        p=power_components(1000,100,950)
        self.assertEqual((p["usable_surplus_w"],p["modeled_capture_w"],p["modeled_usable_capture_w"],
                         p["modeled_reserve_consumption_w"],p["modeled_extra_import_w"]),(900,950,900,50,0))
        p=power_components(1000,100,1100)
        self.assertEqual((p["modeled_reserve_consumption_w"],p["modeled_extra_import_w"]),(100,100))
        p=power_components(-200,100,20)
        self.assertEqual((p["modeled_capture_w"],p["modeled_extra_import_w"]),(0,20))

    def test_model_virtual_bounds_and_zero(self):
        model=Model((1100.,1500.,1800.))
        for t in range(100):
            model.step((400.,1500.,0.),t)
            self.assertTrue(all(0<=v<=100 for v in model.levels))
        self.assertAlmostEqual(model.plants[0].power,400.,delta=5)
        for t in range(100,160):
            model.step(ZERO,t)
        self.assertTrue(model.confirmed_zero())

    def test_synthetic_report_and_no_rotation_at_short_dips(self):
        for wait in (0,15,600):
            r=virtual_cascade_test(wait)
            self.assertEqual(r["status"],"completed")
            self.assertFalse(r["eligible_for_live_control"])
            self.assertFalse(r["eligible_for_live_curve"])
            self.assertEqual(r["summary"]["start_sequence"],[1,2,3,1])
            self.assertTrue(all(r["summary"]["checks"].values()))
            for tick in r["trace"]:
                self.assertEqual(tick["surplus_w"],usable_surplus(tick["grid_export_w"],tick["reserve_w"]))
                self.assertLessEqual(sum(tick["target_w"]),tick["surplus_w"]+1e-6)
                non_full=[x for x in tick["order"] if 0<tick["target_w"][x-1]<tick["model_cap_w"][x-1]-1e-6]
                self.assertLessEqual(len(non_full),1)
            json.dumps(r,allow_nan=False)

    def test_persistence_only_from_shadow_rotation_events(self):
        with tempfile.TemporaryDirectory() as td:
            db=Database(td);db.initialize()
            self.assertEqual(restore_rotation(db),(1,0))
            db.observer_event(1,"virtual_cascade_test",{"next_lead":3,"rotation_count":5})
            self.assertEqual(restore_rotation(db),(1,0))
            db.observer_event(2,ROTATION_EVENT,{"next_lead":2,"rotation_count":1})
            db.initialize()
            self.assertEqual(restore_rotation(db),(2,1))
            db.observer_event(3,ROTATION_EVENT,{"next_lead":3,"rotation_count":2})
            self.assertEqual(restore_rotation(db),(3,2))
            db.observer_event(4,ROTATION_EVENT,{"next_lead":3,"rotation_count":3})
            with self.assertRaises(ValueError):
                restore_rotation(db)
