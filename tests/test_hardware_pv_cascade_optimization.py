"""Pure synthetic-clock tests; real fixture DBs are never stored in the repository."""
import unittest
from dataclasses import replace
from test_hardware_pv_cascade_live import experiment
from adaptive_power_manager.hardware_pv_cascade_optimization import (
    Case,Cycle,Sample,POLICIES,SCENARIOS,simulate_cycle,_held_out_ratios,_local_ratio,_advanced,StableSurplus)
from adaptive_power_manager.hardware_pv_cascade_live import RISE_W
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

    def _observe(self,gate,t,budget,valid=True,stamp=None):
        stamp=t-.1 if stamp is None else stamp
        return gate.update(float(t),budget,(stamp,)*15,(stamp-.05,stamp-.06),valid)

    def test_adaptive_gate_requires_full_advancing_stability_window(self):
        gate=StableSurplus(50.,3.)
        for t in range(15):
            self.assertFalse(self._observe(gate,t,1000.))
        self.assertTrue(self._observe(gate,15,1000.))
        # One step down disqualifies, including when a fresh pair has not arrived.
        self.assertFalse(self._observe(gate,16,990.,stamp=14.9))
        for t in range(17,32):
            self.assertFalse(self._observe(gate,t,990.))
        self.assertTrue(self._observe(gate,32,990.))
        self.assertFalse(self._observe(gate,33,990.,valid=False))
        self.assertFalse(self._observe(gate,34,990.,stamp=31.9))

    def test_adaptive_gate_never_qualifies_from_duplicate_or_regressing_reports(self):
        gate=StableSurplus(50.,3.)
        for t in range(35):
            self.assertFalse(self._observe(gate,t,1000.,stamp=-.1))
        for t in range(35,51):
            self._observe(gate,t,1000.)
        self.assertTrue(gate.enabled)
        self.assertFalse(self._observe(gate,51,1000.,stamp=48.9))
        self.assertFalse(self._observe(gate,52,0.))

    def test_guarded_gate_remembers_material_downside_and_requalifies(self):
        gate=StableSurplus(50.,3.,True)
        for t in range(30):self.assertFalse(self._observe(gate,t,1000.))
        self.assertTrue(self._observe(gate,30,1000.))
        self.assertFalse(self._observe(gate,31,900.))
        for t in range(32,100):
            self.assertFalse(self._observe(gate,t,900.))
        for t in range(100,111):self._observe(gate,t,900.)
        self.assertTrue(gate.enabled)

    def test_hybrid_commands_use_only_qualified_gate_and_original_max_voltage_ramp(self):
        case,cy=fixture()
        for policy in ("adaptive","adaptive_guarded"):
            with self.subTest(policy=policy):
                r=simulate_cycle(case,cy,policy,"stable_surplus",trace=True)
                self.assertIsNone(r["fault"]);self.assertTrue(r["modeled_final_zero"])
                self.assertGreater(r["adaptive_qualified_s"],0.)
                for c in r["trace"]:
                    if c["new"]>c["old"]:
                        p=c["phase"];upper=case.evidence.phases[p-1].upper
                        approved=case.profile.limits[p].max_voltage_v
                        self.assertLessEqual(upper(c["new"],approved)-upper(c["old"],approved),RISE_W+.001)
                    if c["new"]>0 and c.get("adaptive_voltage"):
                        changes=[g for g in r["gate_trace"] if g["t"]<=c["t"]]
                        self.assertTrue(changes and changes[-1]["qualified"])
                for mode,start in (("surplus_ramp",60),("surplus_fluctuation",20)):
                    baseline=simulate_cycle(case,cy,policy,"recorded",trace=True)["trace"]
                    stress=simulate_cycle(case,cy,policy,mode,trace=True)["trace"]
                    self.assertEqual([x for x in baseline if x["t"]<start],
                                     [x for x in stress if x["t"]<start])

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
