"""Offline-only checks for feedback-gated increases, response variation, and reports."""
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
from adaptive_power_manager.closed_loop import simulate, Timing, Scenario, INVARIANTS
from adaptive_power_manager.response_policy import FeedbackPolicy, RESPONSE_MODELS, QUALITY_STRATEGIES, nominal_watts
from adaptive_power_manager.response_comparison import compare_response_quality, quality_cases, CANDIDATES, EVENT
from adaptive_power_manager.virtual_feedback import nominal_level, nominal_power

CFG=ShadowConfig(grid_entity="sensor.export",import_entity="sensor.import",sign="export_positive",zero_wait_s=5)
CAPS=CFG.caps
TIMING=Timing("2s",(2.,))


def levels_for(w):
    return [nominal_level(1,w/CAPS[0]*nominal_power(1,100)),0.,0.]


class PolicyTests(unittest.TestCase):
    def test_wait_for_new_reports_pending_and_duplicate_reserve_error(self):
        p=FeedbackPolicy("confirmed_steps")
        old=[0.,0.,0.]
        budget,up=p.budget(0,0,1000,old,old,old,950,0,2,CAPS,50)
        self.assertTrue(up)
        self.assertGreater(budget,100)
        new=levels_for(budget)
        p.command(0,old,new,old,CAPS)
        # Repeated observation is not a new authorization.
        b,up=p.budget(.2,0,1000,old,new,old,950,0,2,CAPS,50)
        self.assertFalse(up)
        self.assertLessEqual(b,sum(nominal_watts(CAPS,new))+1e-6)
        # No response and applied level from the earlier command: still wait.
        b,up=p.budget(2,2,1000,old,new,old,950,0,2,CAPS,50)
        self.assertFalse(up)
        self.assertIsNotNone(p.pending)
        # A distinct report with enough physical model response permits a step.
        seen=[budget*.75,0.,0.]
        b,up=p.budget(4,4,1000-sum(seen),seen,new,new,950,0,2,CAPS,50)
        self.assertTrue(up)
        self.assertEqual(p.confirmed_rises,1)
        # A shortfall must trigger one reduction, not subtract again on every tick.
        b,up=p.budget(6,6,40,[budget,0,0],new,new,budget-10,0,2,CAPS,50)
        self.assertFalse(up); self.assertLess(b,budget)
        lower=levels_for(b)
        hold,up=p.budget(6.2,6,40,[budget,0,0],lower,new,budget-10,0,2,CAPS,50)
        self.assertFalse(up)
        self.assertAlmostEqual(hold,b,places=3)

    def test_delayed_report_cannot_raise(self):
        p=FeedbackPolicy("reserve_brake")
        old=[0.,0.,0.]
        b,up=p.budget(9,0,2000,old,old,old,1950,0,2,CAPS,50)
        self.assertFalse(up); self.assertEqual(b,0.)
        self.assertEqual(p.late_rise_blocks,1)

    def test_uncertainty_is_causal_extra_margin_not_helper(self):
        p=FeedbackPolicy("reserve_brake_uncertainty")
        z=[0.,0.,0.]
        p.budget(0,0,4000,z,z,z,3950,0,2,CAPS,50)
        first=p.max_margin_w
        p.budget(2,2,2000,z,z,z,1950,0,2,CAPS,50)
        self.assertGreater(p.max_margin_w,first)
        self.assertLessEqual(p.max_margin_w,1950*.25)


class QualityTests(unittest.TestCase):
    def test_constant_surplus_all_response_profiles_without_import_new_candidates(self):
        case=next(c for c in quality_cases(CFG,50) if c.name=="constant_surplus")
        for model in RESPONSE_MODELS:
            for strategy in QUALITY_STRATEGIES:
                with self.subTest(model=model,strategy=strategy):
                    r=simulate(CFG,50,TIMING,case,strategy,response=model,trace=True)
                    self.assertTrue(r["invariant_ok"])
                    self.assertEqual(r["steady_positive_extra_import_wh"],0.)
                    self.assertEqual(r["modeled_extra_import_wh"],0.)
                    self.assertGreater(r["modeled_usable_capture_wh"],0.)
                    self.assertEqual(r["rise_without_new_feedback_ticks"],0)
                    self.assertGreater(r["feedback_policy"]["confirmed_rises"],0)

    def test_faults_and_rotation_not_from_loss(self):
        for cfg in (CFG,ShadowConfig(grid_entity="sensor.net",sign="export_positive",zero_wait_s=5)):
            for case in quality_cases(cfg,50):
                if case.name not in ("rotating_plateaus","heater_feedback_dropout","import_or_net_dropout"):
                    continue
                for strategy in QUALITY_STRATEGIES:
                    with self.subTest(case=case.name,strategy=strategy,split=bool(cfg.import_entity)):
                        r=simulate(cfg,50,TIMING,case,strategy,response="instant",trace=True)
                        self.assertTrue(r["invariant_ok"])
                        self.assertTrue(all(r[k]==0 for k in INVARIANTS))
                        self.assertEqual(r["rise_without_new_feedback_ticks"],0)
                        if case.missing:
                            for row in r["trace"]:
                                if not row["valid"] or row["reported_import"]:
                                    self.assertEqual(row["levels_pct"],[0.,0.,0.])
                            self.assertGreater(r["unavailable_input_seconds"],10)
                            self.assertTrue(all(x["t_s"]>case.gap[1] for x in r["rotations"]))
                        else:
                            self.assertEqual([x["next_phase"] for x in r["rotations"]],[2,3,1,2])

    def test_report_and_progress_separate_models_and_timing(self):
        case=Scenario("small",tuple([0.]*5+[1000.]*30+[0.]*20))
        progress=[]
        with patch("adaptive_power_manager.response_comparison.quality_cases",return_value=(case,)):
            report=compare_response_quality(CFG,50,{},lambda d,n:progress.append((d,n)))
        self.assertEqual(report["mode"],EVENT)
        self.assertEqual(report["status"],"limited")
        self.assertFalse(report["eligible_for_live_control"])
        self.assertFalse(report["eligible_for_live_curve"])
        self.assertEqual(set(report["summary"]["response_model_comparison"]),set(RESPONSE_MODELS))
        self.assertEqual(set(report["summary"]["timing_comparison"]),{"1s","2s","3s","6s"})
        self.assertEqual(set(report["summary"]["timing_comparison"]["2s"]),set(CANDIDATES))
        self.assertEqual(progress[-1],(72,72))
        self.assertTrue(report["summary"]["invariant_ok"])
        self.assertNotIn("selected_parameters",report["summary"])


if __name__=="__main__":
    unittest.main()
