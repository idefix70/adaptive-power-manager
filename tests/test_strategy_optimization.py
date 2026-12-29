"""Offline strategies use causal reported samples and one frozen reserve."""
from pathlib import Path
import sys
import types
import unittest
from dataclasses import replace
from unittest.mock import patch

PACKAGE="adaptive_power_manager"
if PACKAGE not in sys.modules:
    pkg=types.ModuleType(PACKAGE)
    pkg.__path__=[str(Path(__file__).resolve().parents[1]/"custom_components"/PACKAGE)]
    sys.modules[PACKAGE]=pkg

from adaptive_power_manager.cascade import ShadowConfig
from adaptive_power_manager.grid_history import (ReplayOptions, replay_reference, Frame, Reference, HistoryError)
from adaptive_power_manager.strategy_optimization import (BASELINE, CANDIDATES, Parameters,
    Trend, Case, synthetic_reference, synthetic_cases, run_trial, optimize, limit_targets, history_cases)

CFG=ShadowConfig(sign="export_positive",zero_wait_s=2)
OPTS=ReplayOptions(hours=1,hold_s=10)
RESERVE=50.

class OptimizationTests(unittest.TestCase):
    def test_trend_is_causal_and_held_sample_does_not_change_it(self):
        trend=Trend()
        p=Parameters(3,1.5,4)
        trend.observe(0,1000)
        self.assertEqual(trend.budget(950,p),950)
        trend.observe(2,800)
        self.assertEqual(trend.budget(750,p),450)
        trend.observe(2,7000)
        self.assertEqual(trend.budget(750,p),450)
        self.assertLessEqual(trend.budget(150,p),150)
        self.assertEqual(trend.budget(150,p),0)
        trend.observe(3,800)
        self.assertGreater(trend.budget(750,p),450)
        trend.observe(1,800)
        self.assertEqual(trend.budget(750,p),750)
        self.assertLess(trend.up_rate(100,100,6000,p),trend.up_rate(1000,0,6000,p))

    def test_prediction_preserves_order_and_hysteresis(self):
        self.assertEqual(limit_targets((1000,1200,1500),(3,1,2),1600,1,25),(100,0,1500))
        self.assertEqual(limit_targets((1000,1200,1500),(3,1,2),1510,1,25),(0,0,1500))
        self.assertEqual(limit_targets((1000,1200,1500),(3,1,2),0,1,25),(0,0,0))

    def test_baseline_matches_previous_replay_with_and_without_delay_and_gaps(self):
        ref=synthetic_reference([0.]*10+[2400.]*80+[300.]*30+[0.]*50+[4400.]*35+[0.]*60)
        frames=[replace(f,net=None,segment=0,quality="gap",age_stamp=None,progress_stamp=None)
                if 30<=i<35 else replace(f,segment=2) if i>=35 else f for i,f in enumerate(ref.frames)]
        ref=replace(ref,frames=frames)
        old=replay_reference(ref,CFG,RESERVE,OPTS)["summary"]["variants"]
        for period,delay,key in ((1,0,"fast"),(2,4,"fast_delayed")):
            new=run_trial(Case(key,"validation","historical_real",ref,period,delay),CFG,RESERVE,10,BASELINE)
            for metric in ("modeled_usable_capture_wh","modeled_extra_import_wh",
                           "modeled_reserve_consumption_wh","peak_modeled_extra_import_w",
                           "seconds_modeled_extra_import_above_1w","rotations","interrupted_cycles",
                           "unavailable_controller_input_seconds"):
                self.assertAlmostEqual(new[metric],old[key][metric],delta=.001, msg=metric)

    def test_prediction_does_not_rotate_while_observed_budget_is_positive(self):
        ref=synthetic_reference([1400.]*70+[200.]+[200.]*3+[110.]*40)
        r=run_trial(Case("dip","validation","synthetic",ref),CFG,RESERVE,10,Parameters(5,4,4))
        self.assertGreater(r["prediction_withheld_target_wh"],0)
        self.assertEqual(r["rotations"],0)

    def test_gap_excluded_but_delayed_input_counted(self):
        ref=synthetic_reference([2000.]*40+[0.]*40)
        ref=replace(ref,frames=[Frame(f.t,None,None,None,0,"gap",None,None)
                    if 35<=f.t<39 else replace(f,segment=2) if f.t>=39 else f for f in ref.frames])
        r=run_trial(Case("gap","validation","synthetic",ref,2,4),CFG,RESERVE,10,BASELINE)
        self.assertEqual(r["covered_seconds"],76)
        self.assertGreaterEqual(r["unavailable_controller_input_seconds"],8)
        self.assertEqual(r["rotations"],0)

    def test_candidates_and_selection_are_tuning_only(self):
        self.assertEqual(len(set(CANDIDATES)),12)
        cases=synthetic_cases(CFG,RESERVE)
        self.assertEqual(len(cases),12)
        self.assertEqual({c.role for c in cases},{"tuning","validation"})
        # Use a cheap mock to prove selection ignores the holdout, even
        # when validation strongly favors another parameter.
        def trial(case,config,reserve,hold,params):
            self.assertEqual(reserve,RESERVE)
            capture=100 if params==BASELINE else 96
            extra=10 if params==BASELINE else 1 if case.role=="tuning" else 1000
            return dict(modeled_usable_capture_wh=capture,modeled_extra_import_wh=extra,
                        modeled_heat_wh=capture+extra,modeled_reserve_consumption_wh=0,
                        peak_modeled_extra_import_w=extra,seconds_modeled_extra_import_above_1w=extra,
                        covered_seconds=10)
        with patch("adaptive_power_manager.strategy_optimization.run_trial",side_effect=trial):
            report=optimize(CFG,RESERVE,OPTS)
        s=report["summary"]
        self.assertEqual(s["reserve_w"],RESERVE)
        self.assertNotEqual(s["illustrative_selection_95_pct"],BASELINE.name)
        self.assertEqual(s["options_by_retention"]["98"],BASELINE.name)
        self.assertEqual(len(s["validation_cases_with_higher_import_or_peak"]),6)
        self.assertFalse(s["automatic_application"])
        self.assertEqual(report["status"],"limited")
        self.assertFalse(report["eligible_for_live_control"] or report["eligible_for_live_curve"])


class HistoryCasesTests(unittest.IsolatedAsyncioTestCase):
    async def test_history_direction_overlay_is_never_real(self):
        cfg=replace(CFG,grid_entity="sensor.export",import_entity="sensor.import")
        prev={"synthetic_basis":"import_pattern_only","synthetic_selected_window":{
            "period_start_utc":"2026-12-26T16:00:00+00:00","period_end_utc":"2026-12-26T17:00:00+00:00"}}
        class HA:
            async def async_add_executor_job(self,fn,*args):
                return fn(*args)
        async def records(hass,entity,start,end,is_closing):
            self.assertEqual(entity,"sensor.import")
            return [(start+i,200 if i!=2 else -50,"W") for i in range(5)]
        with patch("adaptive_power_manager.strategy_optimization.recorder_records",side_effect=records):
            cases,status=await history_cases(HA(),cfg,OPTS,prev)
        self.assertEqual(status,"available")
        self.assertEqual(len(cases),4)
        self.assertTrue(all(c.role=="validation" and c.source=="synthetic_history_overlay" for c in cases))
        self.assertTrue(all(c.ref.frames[2].net is None for c in cases))
        self.assertTrue(all(c.ref.metadata["synthetic_basis"]=="import_pattern_only" for c in cases))
        with patch("adaptive_power_manager.strategy_optimization.recorder_records",side_effect=HistoryError("unavailable")):
            cases,status=await history_cases(HA(),cfg,OPTS,prev)
        self.assertEqual(cases,[])
        self.assertTrue(status.startswith("partial:"))
