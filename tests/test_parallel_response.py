"""Empirical diagnostics without any hardware access."""
import unittest
from dataclasses import replace
from test_apm import readings
from test_hardware_pv_cascade_live import experiment
from adaptive_power_manager.hardware_pv_dynamics import _nominal
from adaptive_power_manager.parallel_response import Plateau,ResponseModel,observations_from_cycle,observe_under_response
from adaptive_power_manager.live_runner import LiveFault


class ParallelResponseTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_completed_nominal_plateaus_supply_reference(self):
        exp,io=experiment(budget=1000.)
        exp.preflight();await exp.zero();exp.authorize()
        point=await exp.point(0)
        batch={"run_id":"fixture_high","point":point,"raw":exp.io.rows,"commands":exp.io.commands,
            "eligible_for_live_control":False,"eligible_for_live_curve":False}
        refs=observations_from_cycle(batch,exp.evidence,exp.runner.profile)
        self.assertTrue(refs)
        self.assertEqual({o.phase for o in refs},{1,2,3})
        self.assertTrue(all(o.run_id=="fixture_high" and o.vectors>=3 for o in refs))
        self.assertTrue(any(o.active_count==1 for o in refs))
        self.assertTrue(any(o.active_count==3 for o in refs))
        point["transitions"][0]["confirmation_mode"]="empirical_under_response"
        self.assertEqual(observations_from_cycle(batch,exp.evidence,exp.runner.profile),())
        del point["transitions"][0]["confirmation_mode"]
        point["zero_dwell_confirmed"]=False
        self.assertEqual(observations_from_cycle(batch,exp.evidence,exp.runner.profile),())
        self.assertTrue(await exp.shutdown())

    def scenario(self,*,reference=True,matched=True,power_ratio=.86,responds=True,same_reports=False,
                 wrong_feedback=False,other_wrong=False,context=3,target_phase=1):
        exp,io=experiment(budget=1000.)
        p=target_phase;levels=exp.dynamic_plan.levels;x=levels[p-1];v=230.
        expected=_nominal(exp.evidence.fits[p-1].curve,x,v)
        obs=tuple(Plateau(q,levels[q-1] if matched else levels[q-1]-1,
                          .883*_nominal(exp.evidence.fits[q-1].curve,levels[q-1],230.),
                          3,"prior",1,12) for q in (1,2,3))
        if reference:exp.dynamic_plan=replace(exp.dynamic_plan,response=ResponseModel(obs))
        wp=power_ratio*expected;ap=4.
        exp.active={q:levels[q-1] for q in [q for q in (1,2,3) if q!=p][:context-1]}
        exp.pending={"phase":p,"old":0.,"new":x,"ack":io.wall(),"reason":"rise",
          "deadline":15.,"before_wp":0. if responds else wp,"before_ap":0. if responds else ap,
          "before_vp":v,"under_samples":[],"zeros":0,"stamps":None}
        vals={}
        for q in (1,2,3):
            level=x if q==p else exp.active.get(q,0.)
            power=_nominal(exp.evidence.fits[q-1].curve,level,v) if level else 0.
            vals.update({f"slp{q}":level,f"ilp{q}":level,f"wp{q}":power,f"ap{q}":4. if level else 0.,f"vp{q}":v})
        vals.update({f"wp{p}":wp,f"ap{p}":ap,f"ilp{p}":0. if wrong_feedback else x})
        if other_wrong:
            other=next(iter(exp.active));vals[f"wp{other}"]*=.5
        for t in range(1,16):
            io.t=t
            report={k:1000001. for k in vals} if same_reports else None
            r=readings(io.wall(),vals,report=report)
            vv={q:exp.runner._phase(r,q,limits=False) for q in (1,2,3)}
            exp._confirm(io.wall(),r,vv)
            if exp.pending is None:return exp,t
        self.fail("no decision at deadline")

    def test_scoped_under_response_requires_four_advancing_vectors_in_all_contexts(self):
        for p in (1,2,3):
            for count in (1,2,3):
                with self.subTest(p=p,count=count):
                    exp,t=self.scenario(context=count,target_phase=p)
                    self.assertGreaterEqual(t,6);self.assertLess(t,15)
                    self.assertEqual(exp.transitions[-1]["confirmation_mode"],"empirical_under_response")
                    self.assertEqual(exp.transitions[-1]["response_diagnostic"]["reference_vectors"],4)
                    self.assertEqual(exp.active[p],exp.dynamic_plan.levels[p-1])

    def test_absence_or_mismatch_reference_never_relaxes_model(self):
        for kwargs in ({"reference":False},{"matched":False},{"power_ratio":.79},{"power_ratio":1.20},
                       {"other_wrong":True}):
            with self.subTest(kwargs=kwargs),self.assertRaisesRegex(LiveFault,"cascade_power_model_deviation"):
                self.scenario(**kwargs)

    def test_no_physical_change_or_unconfirmed_position_is_not_model_ok(self):
        with self.assertRaisesRegex(LiveFault,"cascade_power_response_unconfirmed"):
            self.scenario(responds=False)
        with self.assertRaisesRegex(LiveFault,"feedback_timeout"):
            self.scenario(wrong_feedback=True)
        with self.assertRaises(LiveFault):
            self.scenario(same_reports=True)

    def test_reference_interpolation_local_not_extrapolated(self):
        m=ResponseModel((Plateau(2,50.,400.,2,"a",1,5),Plateau(2,54.,600.,3,"b",1,5),
                         Plateau(2,65.,900.,1,"b",2,5)))
        self.assertEqual(m.lower(2,52.,230.,580.)["lower_w"],475.)
        self.assertEqual(m.lower(2,52.,230.,700.)["lower_w"],560.)
        self.assertEqual(m.lower(2,52.,240.,580.)["source_bracket_pct"],(50.,54.))
        for phase,x in ((1,52.),(2,49.),(2,56.),(2,66.)):
            self.assertIsNone(m.lower(phase,x,230.,580.))

    def test_duplicate_regression_and_unstable_values_do_not_confirm(self):
        samples=[]
        args=(1000.,714.,5.4,546.,4.7,700.,690.)
        for t in (1.,1.,1.,1.):
            self.assertFalse(observe_under_response(samples,[t]*15,t,0.,*args))
        self.assertEqual(len(samples),1)
        for t,power in [(2.,715.),(3.,840.),(4.,715.),(5.,840.)]:
            self.assertFalse(observe_under_response(samples,[t]*15,t,0.,1000.,power,5.4,546.,4.7,700.,690.))
        self.assertFalse(observe_under_response(samples,[1.]*15,6.,0.,*args))

    def test_downward_change_requires_actual_decrease_in_both_channels(self):
        for ap, success in ((4.,True),(5.,False),(6.,False)):
            samples=[]
            for t in range(1,5):
                result=observe_under_response(samples,[float(t)]*15,t,0.,800.,690.,ap,900.,5.,1000.,680.,"down")
            self.assertEqual(result,success)
