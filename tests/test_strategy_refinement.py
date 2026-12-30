"""Refinement qualification, offline invariants and selection separation."""
from dataclasses import replace
from pathlib import Path
import sys
import json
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
from adaptive_power_manager.strategy_optimization import (BASELINE, Parameters, Case,
    synthetic_reference, run_trial)
from adaptive_power_manager.strategy_refinement import (RiseGate, REFERENCE, PRIOR_AUTOMATIC,
    SPECS, RETENTION, INVARIANTS, comparison_cases, optimize_refined)

CFG=ShadowConfig(sign="export_positive",zero_wait_s=2)
OPTS=ReplayOptions(hours=1,hold_s=10)
RESERVE=50.


class RiseGateTests(unittest.TestCase):
    def test_requires_elapsed_and_advancing_samples(self):
        gate=RiseGate(4,True)
        self.assertEqual(gate.step(0,100,10),(0.,False))
        self.assertEqual(gate.step(0,1000,10),(0.,False))
        self.assertEqual(gate.step(2,200,10),(0.,False))
        self.assertEqual(gate.step(4,300,10),(100,True))
        self.assertEqual(gate.step(4,500,10),(100,False))
        self.assertEqual(gate.step(4,70,10),(70,False))
        self.assertEqual(gate.step(4,600,10),(70,False))
        self.assertEqual(gate.step(6,250,10),(70,True))
        self.assertEqual(gate.step(8,400,10),(70,True))
        self.assertEqual(gate.step(10,300,10),(250,True))

    def test_budget_mode_continues_only_authorized_budget(self):
        gate=RiseGate(2,False)
        self.assertEqual(gate.step(0,200,10),(0.,False))
        self.assertEqual(gate.step(2,400,10),(200,True))
        self.assertEqual(gate.step(2,900,10),(200,True))
        self.assertEqual(gate.step(2,80,10),(80,True))
        self.assertEqual(gate.step(2,900,10),(80,True))

    def test_reset_after_zero_unknown_backward_or_gap(self):
        gate=RiseGate(2,True)
        for fault in ((3,0),(None,500),(1,500),(8,500)):
            gate.reset()
            gate.step(0,500,10)
            self.assertEqual(gate.step(2,500,10),(500,True))
            self.assertEqual(gate.step(*fault,10),(0.,False))
        gate.reset()
        gate.step(0,500,2)
        self.assertEqual(gate.step(3,500,2),(0.,False))
        self.assertEqual(gate.step(4,500,2),(0.,False))
        self.assertEqual(gate.step(5,500,2),(500,True))

    def test_lower_envelope_blocks_short_pulses_then_allows_sustained(self):
        r=synthetic_reference([0.]*5+[1000.]*2+[0.]*10+[4000.]*3+[0.]*20)
        case=Case("pulses","validation","synthetic",r)
        base=run_trial(case,CFG,RESERVE,10,REFERENCE)
        stable=run_trial(case,CFG,RESERVE,10,REFERENCE,RiseGate(4,True))
        self.assertGreater(base["modeled_target_starts"],0)
        self.assertEqual(stable["modeled_target_starts"],0)
        self.assertGreater(stable["stability_budget_limited_seconds"],0)
        self.assertEqual(stable["modeled_heat_wh"],0.)
        self.assertEqual(stable["rotations"],0)
        self.assertGreater(stable["ignored_no_heat_cycles"],0)

    def test_qualified_increase_immediate_reported_import_zero_and_residual(self):
        r=synthetic_reference([0.]*5+[5000.]*80+[-500.]*55)
        for period,delay in ((1,0),(2,4),(3,6)):
            case=Case("sustained","validation","synthetic",r,period,delay)
            for fresh in (False,True):
                row=run_trial(case,CFG,RESERVE,10,REFERENCE,RiseGate(4,fresh))
                self.assertGreater(row["modeled_usable_capture_wh"],0)
                self.assertGreater(row["modeled_extra_import_wh"],0)
                self.assertGreater(row["reported_net_import_seconds"],0)
                self.assertEqual(row["rotations"],1)
                for k in INVARIANTS:
                    self.assertEqual(row[k],0,k)

    def test_overlay_and_pair_holds_do_not_manufacture_confirmation(self):
        r=synthetic_reference([3000.]*9)
        r=replace(r,frames=[replace(f,progress_stamp=0,age_stamp=0) for f in r.frames])
        for kind in ("historical_real","synthetic_history_overlay"):
            row=run_trial(Case("held","regression",kind,r),CFG,RESERVE,10,REFERENCE,RiseGate(2,False))
            self.assertEqual(row["modeled_target_starts"],0)
            self.assertEqual(row["modeled_heat_wh"],0.)

    def test_dip_stability_or_prediction_zero_is_not_cycle_end(self):
        r=synthetic_reference([1400.]*70+[200.]*3+[110.]*40+[600.]*20)
        row=run_trial(Case("no_real_zero","validation","synthetic",r),CFG,RESERVE,10,
                      Parameters(2,4,4),RiseGate(4,True))
        self.assertGreater(row["modeled_heat_wh"],0)
        self.assertEqual(row["rotations"],0)

    def test_missing_reference_excluded_resets_gate_and_rotation(self):
        r=synthetic_reference([3000.]*50+[0.]*50)
        r=replace(r,frames=[replace(f,net=None,segment=0,quality="gap",age_stamp=None,progress_stamp=None)
            if 49<=f.t<53 else replace(f,segment=2) if f.t>=53 else f for f in r.frames])
        row=run_trial(Case("gap","validation","synthetic",r,2,4),CFG,RESERVE,10,REFERENCE,RiseGate(4,True))
        self.assertEqual(row["covered_seconds"],96)
        self.assertGreaterEqual(row["unavailable_controller_input_seconds"],8)
        self.assertEqual(row["rotations"],0)
        self.assertEqual(row["unqualified_command_increase_seconds"],0)


class RefinementSelectionTests(unittest.TestCase):
    def test_profiles_separate_old_regression_new_holdout_and_stress_delays(self):
        hist=Case("history","validation","historical_real",synthetic_reference([0.,100.]))
        cases=comparison_cases(CFG,RESERVE,[hist])
        self.assertEqual(len(SPECS),17)
        self.assertEqual(len({s.name for s in SPECS}),17)
        self.assertEqual(len({c.name for c in cases}),len(cases))
        self.assertEqual(next(c.role for c in cases if c.name=="hard_zero_0s"),"regression")
        self.assertEqual(next(c.role for c in cases if c.name=="history"),"regression")
        new=[c for c in cases if c.role=="validation"]
        self.assertEqual({c.delay for c in new},{0,4,6})
        self.assertTrue(all(c.name.startswith("new_") for c in new))
        self.assertTrue(any(f.net is None for c in new for f in c.ref.frames))

    def test_no_holdout_leakage_and_rejected_automatic_comparator_cannot_win(self):
        r=synthetic_reference([0.,300.,300.,0.])
        cases=[Case("tune","tuning","synthetic",r),Case("fresh_test","validation","synthetic",r),
               Case("old_test","regression","synthetic",r)]
        chosen=next(s for s in SPECS if s.params==REFERENCE and s.dwell_s==2 and not s.fresh_up_only)
        def trial(case,config,reserve,hold,params,gate=None):
            self.assertEqual(reserve,RESERVE)
            if params==PRIOR_AUTOMATIC:
                capture=100.; extra=0.
            elif params==REFERENCE and gate is None:
                capture=100.; extra=10.
            elif params==REFERENCE and gate and gate.dwell_s==2 and not gate.fresh_up_only:
                capture=96.; extra=1. if case.role=="tuning" else 1000.
            else:
                capture=80.; extra=20.
            row=dict(modeled_usable_capture_wh=capture,modeled_extra_import_wh=extra,
                     modeled_heat_wh=capture+extra,modeled_reserve_consumption_wh=0.,
                     peak_modeled_extra_import_w=extra,seconds_modeled_extra_import_above_1w=extra,
                     covered_seconds=4,stability_withheld_target_wh=0.,
                     stability_budget_limited_seconds=0,upward_inhibited_seconds=0,
                     modeled_target_starts=0,reported_net_import_seconds=0)
            return dict(row,**{k:0 for k in INVARIANTS})
        progress=[]
        with patch("adaptive_power_manager.strategy_refinement.comparison_cases",return_value=cases), \
             patch("adaptive_power_manager.strategy_refinement.run_trial",side_effect=trial):
            report=optimize_refined(CFG,RESERVE,OPTS,progress=lambda done,total:progress.append((done,total)))
        s=report["summary"]
        self.assertEqual(s["options_by_retention"]["95"],chosen.name)
        self.assertEqual(s["energy_priority_options_at_reference_peak_by_retention"]["95"],chosen.name)
        self.assertEqual(s["stability_only_options_by_retention"]["95"],chosen.name)
        self.assertIsNone(s["stability_only_options_by_retention"]["100"])
        self.assertEqual(s["options_by_retention"]["98"],REFERENCE.name)
        self.assertNotIn(PRIOR_AUTOMATIC.name,s["options_by_retention"].values())
        self.assertEqual(s["validation_cases_with_higher_import_or_peak"],["fresh_test"])
        self.assertEqual(s["regression_cases_with_higher_import_or_peak"],["old_test"])
        self.assertEqual(progress,[(i,len(SPECS)) for i in range(1,len(SPECS)+1)])
        self.assertEqual(report["status"],"limited")
        self.assertFalse(report["eligible_for_live_control"] or report["eligible_for_live_curve"] or s["automatic_application"])
        self.assertEqual(s["capture_retention_thresholds_pct"],list(RETENTION))
        self.assertLess(len(json.dumps(s,ensure_ascii=False).encode()),13000)
