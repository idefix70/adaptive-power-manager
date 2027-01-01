"""Pure synthetic-clock tests; real fixture DBs are never stored in the repository."""
import unittest
from dataclasses import replace
from test_hardware_pv_cascade_live import experiment
from adaptive_power_manager.hardware_pv_cascade_optimization import (
    Case,Cycle,Sample,POLICIES,SCENARIOS,simulate_cycle,_held_out_ratios,_local_ratio,_advanced)
from adaptive_power_manager.hardware_pv_cascade_live import RISE_W,HEADROOM
from adaptive_power_manager.hardware_pv_dynamics import _nominal
from adaptive_power_manager.parallel_response import Plateau


def fixture():
    e,_=experiment(budget=1000.)
    samples=tuple(Sample(float(t),e.dynamic_plan.gross(0,t), (230.,)*3,
        (t-.1,)*3,(t-.1,)*15,(t-.15,t-.16),0.) for t in range(226))
    cycle=Cycle(1,samples,{})
    return Case(1000.,"synthetic",e.dynamic_plan,e.runner.profile,e.evidence,(cycle,)),cycle


class CascadeOptimizationTests(unittest.TestCase):
    def test_comparison_preserves_limits_sequential_order_and_final_zero(self):
        case,cy=fixture()
        for policy in POLICIES:
            with self.subTest(policy=policy):
                r=simulate_cycle(case,cy,policy,"recorded",trace=True)
                self.assertIsNone(r["fault"]);self.assertTrue(r["modeled_final_zero"])
                self.assertEqual(r["first_phase"],1)
                for c in r["trace"]:
                    if c["new"]:
                        self.assertLessEqual(c["new"],case.plan.levels[c["phase"]-1])
                        self.assertEqual(case.evidence.clamp(c["phase"],c["new"]),c["new"])
                    if c["new"]>c["old"]:
                        self.assertLessEqual(c["phase"],3)
                        # No direct jump past the unchanged approved planning
                        # ramp at the lowest possible planning voltage in the fixture.
                        upper=case.evidence.phases[c["phase"]-1].upper
                        self.assertLessEqual(upper(c["new"],230.)-upper(c["old"],230.),RISE_W+.001)
                for a in r["zero_trace"]:
                    nxt=next((x for x in r["trace"] if x["t"]>a["confirmed_at"] and x["new"]>0),None)
                    if nxt:
                        self.assertGreater(nxt["t"],a["confirmed_at"])
                        self.assertGreaterEqual(nxt["t"]-a["last_zero_command"],
                            max(g.reaction_s for g in case.evidence.phases)-.001)
        original=simulate_cycle(case,cy,"baseline","recorded")
        faster=simulate_cycle(case,cy,"restart","recorded")
        self.assertLessEqual(faster["off_while_available_s"],original["off_while_available_s"])

    def test_synthetic_fault_latches_and_disallows_further_positive_requests(self):
        case,cy=fixture()
        for policy in POLICIES:
            for scenario in ("meter_loss","grid_loss","voltage_limit"):
                with self.subTest(policy=policy,scenario=scenario):
                    r=simulate_cycle(case,cy,policy,scenario,trace=True)
                    self.assertIsNotNone(r["fault"])
                    fault_at=next(c["t"] for c in r["trace"] if c["reason"]=="fault")
                    self.assertFalse(any(c["new"]>0 and c["t"]>=fault_at for c in r["trace"]))
                    self.assertTrue(r["modeled_final_zero"])

    def test_voltage_stress_cannot_affect_earlier_decisions(self):
        case,cy=fixture()
        for policy in POLICIES:
            a=simulate_cycle(case,cy,policy,"recorded",trace=True)["trace"]
            b=simulate_cycle(case,cy,policy,"voltage_rise",trace=True)["trace"]
            self.assertEqual([x for x in a if x["t"]<75],[x for x in b if x["t"]<75])

    def test_duplicate_or_regressing_reports_never_advance(self):
        self.assertFalse(_advanced((1.,1.),(1.,1.)))
        self.assertFalse(_advanced((1.0001,2.),(1.,1.)))
        self.assertFalse(_advanced((.5,2.),(1.,1.)))
        self.assertTrue(_advanced((2.,2.),(1.,1.)))

    def test_plateau_model_never_trains_on_evaluated_cycle_or_extrapolates(self):
        case,cy=fixture()
        p=1;x=case.plan.levels[0]
        expected=_nominal(case.evidence.fits[0].curve,x,230.)
        evaluated=replace(cy,plateaus=(Plateau(p,x,expected*.80,1,"same",1,5),))
        other=replace(cy,lead=2,plateaus=(Plateau(p,x,expected*.95,1,"other",2,5),))
        case=replace(case,cycles=(evaluated,other))
        ratios=_held_out_ratios(case,evaluated)
        self.assertAlmostEqual(ratios[(0,x)],.95)
        self.assertEqual(_local_ratio(ratios,0,x+1),1.)
        self.assertEqual(_local_ratio(ratios,1,x),1.)
