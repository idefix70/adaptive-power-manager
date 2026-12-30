"""Adaptive timing learns causal report progress without relaxing freshness."""
from dataclasses import replace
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

from adaptive_power_manager.cascade import ShadowConfig
from adaptive_power_manager.grid_history import ReplayOptions
from adaptive_power_manager.strategy_optimization import Case, synthetic_reference, run_trial
from adaptive_power_manager.strategy_refinement import REFERENCE, RiseGate, INVARIANTS
from adaptive_power_manager.strategy_cadence import (SPECS, AdaptiveRiseGate, report_frames,
    _cadence_cases, optimize_cadence)

CFG=ShadowConfig(grid_entity="sensor.export",import_entity="sensor.import",sign="export_positive",zero_wait_s=2)
OPTS=ReplayOptions(hours=1,hold_s=10)
RESERVE=50.


class AdaptiveGateTests(unittest.TestCase):
    def test_slow_actual_reports_qualify_not_the_five_second_fixed_gate(self):
        adaptive=AdaptiveRiseGate(2,False)
        fixed=RiseGate(2,False)
        for i in range(12):
            t=5.3*i
            a,allow=adaptive.step(t,1000,10)
            f,_=fixed.step(t,1000,10)
            self.assertEqual(f,0)
            if i>=1:
                self.assertEqual(a,1000)
                self.assertTrue(allow)
        d=adaptive.diagnostics()
        self.assertEqual(d["median_interval_s"],5.3)
        self.assertLessEqual(d["effective_gap_max_s"],10)
        self.assertEqual(d["gap_resets"],0)
        self.assertGreater(d["effective_dwell_max_s"],2)

    def test_zero_teaches_timing_but_does_not_confirm_positive_budget(self):
        gate=AdaptiveRiseGate(2,True)
        for t in (0,5,10,15,20,25,30):
            self.assertEqual(gate.step(t,0,10),(0.,False))
        self.assertEqual(gate.diagnostics()["median_interval_s"],5)
        self.assertEqual(gate.step(35,1000,10),(0.,False))
        self.assertEqual(gate.step(35,5000,10),(0.,False))
        self.assertEqual(gate.step(40,1500,10),(1000,True))
        self.assertEqual(gate.step(40,2500,10),(1000,False))
        self.assertEqual(gate.step(40,200,10),(200,False))
        gate.reset()
        self.assertEqual(gate.step(45,2000,10),(0.,False))

    def test_new_long_gap_does_not_retroactively_validate_itself(self):
        gate=AdaptiveRiseGate(2,False)
        for t in range(8):
            gate.step(t,1000,10)
        self.assertEqual(gate.step(12,1000,10),(0.,False))
        self.assertGreater(gate.diagnostics()["gap_resets"],0)
        self.assertEqual(gate.step(23,1000,60),(0.,False))
        self.assertEqual(gate.diagnostics()["gaps_beyond_absolute_bound"],1)
        self.assertLessEqual(gate.diagnostics()["effective_gap_max_s"],10)
        for t in (28,33,38,43,48,53,58,63):
            budget,_=gate.step(t,1000,10)
        self.assertGreater(budget,0)

    def test_report_frames_hold_independent_channels_and_have_causal_timestamps(self):
        truth=synthetic_reference([100.,200.,300.,-400.,-500.,-600.,700.,800.])
        frames=report_frames(truth,(3,),(4,))
        self.assertIsNone(frames[0].net)
        # Feed-in updated at 0, import first updated at 1. The source does
        # not know the later truth from t=2; a single source cannot refresh both.
        self.assertEqual(frames[2].net,100.)
        self.assertEqual(frames[2].age_stamp,0)
        self.assertEqual(frames[3].net,0.)
        self.assertEqual(frames[3].progress_stamp,0)
        self.assertEqual(frames[5].net,-600.)
        self.assertEqual(frames[5].progress_stamp,3)
        self.assertTrue(all(f.age_stamp is None or f.age_stamp<=f.t for f in frames))

    def test_sustained_slow_report_model_capture_and_missing_data_invariants(self):
        truth=synthetic_reference([0.]*15+[3000.]*180+[-150.]*60)
        frames=report_frames(truth,(5,6),(5,6),gaps_a=((90,105),))
        case=Case("slow","validation","synthetic",truth,1,0,"nominal",frames)
        fixed=run_trial(case,CFG,RESERVE,10,REFERENCE,RiseGate(2,False))
        adaptive=run_trial(case,CFG,RESERVE,10,REFERENCE,AdaptiveRiseGate(2,False))
        self.assertGreater(adaptive["modeled_usable_capture_wh"],fixed["modeled_usable_capture_wh"])
        self.assertGreater(adaptive["unavailable_controller_input_seconds"],0)
        self.assertGreater(adaptive["modeled_extra_import_wh"],0) # model inertia, not zero-import guarantee
        self.assertLessEqual(adaptive["adaptive_confirmation"]["effective_gap_max_s"],10)
        self.assertTrue(all(adaptive[k]==0 for k in INVARIANTS))

    def test_actual_cadence_only_as_new_fictional_validation_profile(self):
        source={"status":"ready","source_mode":"ha_events","eligible_for_cadence_matched_model":True,
                "channels":{"feed_in":{"valid_report_intervals":{"median_s":5.3,"p95_s":5.8,"window_count":60}},
                            "import":{"valid_report_intervals":{"median_s":2.1,"p95_s":2.8,"window_count":60}}},
                "paired_progress":{"median_s":5.3,"p95_s":6.,"window_count":60}}
        cases=_cadence_cases(CFG,RESERVE,source)
        matched=[c for c in cases if c.name.startswith("cadence_measured_pattern")]
        self.assertEqual(len(matched),3)
        self.assertTrue(all(c.role=="validation" and c.source=="synthetic" for c in matched))
        self.assertEqual(matched[0].report_model["feed_or_net_intervals_s"],[5,5,6,5,6])
        self.assertNotEqual(matched[0].reported_frames,matched[0].ref.frames)
        source["eligible_for_cadence_matched_model"]=False
        self.assertFalse(any(c.name.startswith("cadence_measured_pattern") for c in _cadence_cases(CFG,RESERVE,source)))

    def test_report_schema_bound_and_no_auto_application(self):
        truth=synthetic_reference([0.]*5+[1000.]*50+[0.]*30)
        cases=[Case("tune","tuning","synthetic",truth),
               Case("check","validation","synthetic",truth,2,4)]
        self.assertEqual(len(SPECS),18)
        self.assertEqual(len({s.name for s in SPECS}),18)
        with patch("adaptive_power_manager.strategy_cadence.comparison_cases",return_value=cases), \
             patch("adaptive_power_manager.strategy_cadence._cadence_cases",return_value=[]):
            r=optimize_cadence(CFG,RESERVE,replace(OPTS,hold_s=60))
        s=r["summary"]
        self.assertEqual(r["schema"],3)
        self.assertEqual(s["algorithm_version"],"0.3.13")
        self.assertEqual(s["controller_hold_s"],10)
        self.assertEqual(s["hold_s"],60)
        self.assertFalse(r["eligible_for_live_control"] or s["automatic_application"])
        self.assertTrue(all(v["invariant_ok"] for v in r["candidates"].values()))
        self.assertTrue(all(v["parameters"]["selectable"] is False for n,v in r["candidates"].items() if "_stable" in n and "_adaptive" not in n))
