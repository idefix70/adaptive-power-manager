"""No hardware: reference extraction and scoped low-power confirmation."""
import unittest
from dataclasses import replace
from test_apm import readings
from test_hardware_pv_cascade_live import experiment
from adaptive_power_manager.hardware_pv_dynamics import _nominal
from adaptive_power_manager.parallel_response import ParallelResponse,reference_from_cycle,observe_under_response
from adaptive_power_manager.live_runner import LiveFault


class ParallelResponseTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_completed_nominal_plateau_supplies_reference(self):
        exp,io=experiment(budget=1000.)
        exp.preflight();await exp.zero();exp.authorize()
        point=await exp.point(0)
        batch={"run_id":"fixture_high","point":point,"raw":exp.io.rows,"commands":exp.io.commands,
            "eligible_for_live_control":False,"eligible_for_live_curve":False}
        ref=reference_from_cycle(batch,exp.dynamic_plan.levels,exp.evidence,exp.runner.profile)
        self.assertIsNotNone(ref)
        self.assertEqual(ref.run_id,"fixture_high")
        self.assertGreaterEqual(ref.vectors,10)
        self.assertEqual(ref.levels,exp.dynamic_plan.levels)
        point["transitions"][0]["confirmation_mode"]="matched_parallel_under_response"
        self.assertIsNone(reference_from_cycle(batch,exp.dynamic_plan.levels,exp.evidence,exp.runner.profile))
        self.assertTrue(await exp.shutdown())

    def scenario(self,*,reference=True,matched=True,power_ratio=.86,responds=True,same_reports=False,
                 wrong_feedback=False,other_wrong=False):
        exp,io=experiment(budget=1000.)
        levels=exp.dynamic_plan.levels
        ref=ParallelResponse("prior",1,levels,(.883,.92,.907),(.89,.924,.91),24,23.)
        if reference:exp.dynamic_plan=replace(exp.dynamic_plan,response=ref)
        p=1;x=levels[0];v=230.
        expected=_nominal(exp.evidence.fits[0].curve,x,v)
        wp=power_ratio*expected;ap=4.
        exp.active={2:levels[1],3:levels[2]} if matched else {2:levels[1]}
        exp.pending={"phase":p,"old":0.,"new":x,"ack":io.wall(),"reason":"rise",
          "deadline":15.,"before_wp":0. if responds else wp,"before_ap":0. if responds else ap,
          "before_vp":v,"under_samples":[],"zeros":0,"stamps":None}
        vals={}
        for q in (1,2,3):
            level=x if q==1 else exp.active.get(q,0.)
            power=_nominal(exp.evidence.fits[q-1].curve,level,v) if level else 0.
            vals.update({f"slp{q}":level,f"ilp{q}":level,f"wp{q}":power,f"ap{q}":4. if level else 0.,f"vp{q}":v})
        vals.update(wp1=wp,ap1=ap,ilp1=0. if wrong_feedback else x)
        if other_wrong:vals["wp2"]*=.5
        for t in range(1,16):
            io.t=t
            report={k:1000001. for k in vals} if same_reports else None
            r=readings(io.wall(),vals,report=report)
            vv={q:exp.runner._phase(r,q,limits=False) for q in (1,2,3)}
            exp._confirm(io.wall(),r,vv)
            if exp.pending is None:
                return exp,t
        self.fail("no decision at deadline")

    def test_scoped_under_response_requires_four_advancing_vectors(self):
        exp,t=self.scenario()
        self.assertGreaterEqual(t,6)
        self.assertLess(t,15)
        self.assertEqual(exp.transitions[-1]["confirmation_mode"],"matched_parallel_under_response")
        self.assertEqual(exp.transitions[-1]["response_diagnostic"]["reference_vectors"],4)
        self.assertEqual(exp.active[1],exp.dynamic_plan.levels[0])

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

    def test_duplicate_regression_and_unstable_values_do_not_confirm(self):
        samples=[]
        args=(1000.,714.,5.4,546.,4.7,700.,690.) # below allowed nominal lower, measured response real
        for t in (1.,1.,1.,1.):
            self.assertFalse(observe_under_response(samples,[t]*15,t,0.,*args))
        self.assertEqual(len(samples),1)
        for t,power in [(2.,715.),(3.,840.),(4.,715.),(5.,840.)]:
            self.assertFalse(observe_under_response(samples,[t]*15,t,0.,1000.,power,5.4,546.,4.7,700.,690.))
        self.assertFalse(observe_under_response(samples,[1.]*15,6.,0.,*args))
