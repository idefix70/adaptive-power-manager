"""Accelerated A/B tests using synthetic I/O; no real service calls."""
import unittest
from dataclasses import replace
from unittest.mock import patch
from test_live import TestIO,settings
from adaptive_power_manager.calibration import synthetic_phase_sample
from adaptive_power_manager.cascade import ShadowConfig
from adaptive_power_manager.economic_comparison import Tariffs
from adaptive_power_manager.hardware_pv_adaptive import AdaptiveEvidence,load_adaptive_evidence
from adaptive_power_manager.hardware_pv_model import PhaseModel,ModelEvidence
from adaptive_power_manager.hardware_pv_response import Fit,Shape
from adaptive_power_manager.hardware_pv_test import HardwarePVTest,TestPlan,ADAPTIVE_TEST_POLICIES
from adaptive_power_manager.live_config import LiveProfile
from adaptive_power_manager.live_runner import LiveRunner,LiveFault


def fixture_adaptive():
    curves=tuple(PhaseModel.validated([(0.,0.)]+[(float(x),synthetic_phase_sample(p,x,0,230.)["wp"])
                for x in range(25,81,5)],3.) for p in (1,2,3))
    guard=ModelEvidence("fixture_only","fixture",curves,None)
    fits=tuple(Fit(curve,{"up":2.,"down":2.,"zero":2.},
        {k:{"early":Shape(.5,1.),"typical":Shape(1.,2.),"late":Shape(2.,3.)}
         for k in ("up","down","zero")},(1.,2.,3.),(.98,1.,1.02),{"up":5,"down":0,"zero":5},
         ("fixture_1","fixture_2","fixture_3")) for curve in curves)
    return AdaptiveEvidence(guard,fits,"held_out_fixture")


def build(strategy,fault=None,grid_fault=None):
    io=TestIO(fault)
    profile=LiveProfile.from_data(settings())
    plan=TestPlan.from_settings(ShadowConfig(caps=(1900.,2000.,2100.)),50.,Tariffs(),profile,
                               "variable_steps",strategy)
    def grid(wall):
        stamp=1000000+2*int(io.t/2)
        return (None,(stamp,stamp),{},"grid_invalid") if grid_fault and grid_fault(io) else (-450.,(stamp,stamp),{},None)
    return HardwarePVTest(LiveRunner(io,profile,95.,2.,lambda:False),plan,grid,evidence=fixture_adaptive()),io


class AdaptiveHardwareTests(unittest.IsolatedAsyncioTestCase):
    def test_strict_strategy_selection_and_prior_model_required(self):
        test,io=build("adaptive_750")
        profile=test.runner.profile
        for profile_name,strategy in (("reference_steps","adaptive_750"),("variable_steps","adaptive_999")):
            with self.assertRaisesRegex(LiveFault,"strategy_invalid"):
                TestPlan.from_settings(test.plan.config,50.,Tariffs(),profile,profile_name,strategy)
        with self.assertRaisesRegex(LiveFault,"adaptive_evidence_required"):
            HardwarePVTest(LiveRunner(io,profile,95.,2.,lambda:False),test.plan,lambda t:None,evidence=None)
        with self.assertRaisesRegex(LiveFault,"adaptive_evidence_required"):
            HardwarePVTest(LiveRunner(io,profile,95.,2.,lambda:False),test.plan,lambda t:None,
                           evidence=test.evidence.guard)
        self.assertFalse(io.commands)

    def test_cap_held_power_and_wp_readiness(self):
        for name,(rise,headroom) in ADAPTIVE_TEST_POLICIES.items():
            t,_=build(name);t.phase=1;t.model=t.evidence.phases[0]
            t.level=40.;t.model_ack=10.;t.last_direction="up"
            expected=synthetic_phase_sample(1,40.,0,230.)["wp"]
            # The original 3s modeled wait is retained. A fresh confirmation
            # alone cannot permit a faster increase, nor can a lagging WP.
            self.assertLessEqual(t._model_budget(1200.,expected,230.,12.5,True,12.5),40.)
            self.assertLessEqual(t._model_budget(1200.,0.,230.,14.,True,14.),40.)
            self.assertLessEqual(t._model_budget(1200.,expected,230.,14.,True,10.5),40.)
            self.assertLessEqual(t._model_budget(1200.,expected,230.,14.,False,14.),40.)
            level=t._model_budget(1200.,expected,230.,14.,True,14.)
            self.assertGreater(level,40.)
            self.assertLessEqual(t.model.upper(level,230.),min(1200.,t.model.upper(40.,230.)+rise,
                                  t.model.upper(40.,230.)+headroom*(1200.-expected))+1e-8)
            # Even an unready WP vector must not delay a required reduction.
            self.assertEqual(t._model_budget(0.,expected,230.,11.,False,10.),0.)
            self.assertEqual(t.evidence.clamp(1,100.),80.)
            self.assertEqual(t.evidence.clamp(1,15.),0.)

    async def test_real_mode_fake_io_all_phases_and_caps(self):
        for name,(rise,headroom) in ADAPTIVE_TEST_POLICIES.items():
            t,io=build(name);t.preflight();self.assertFalse(io.commands);t.authorize()
            await t._zero("initial")
            for p in (1,2,3):
                await t.run_phase(p)
                commands=t.io.commands;positive=[c for c in commands if c["percentage"]>0]
                self.assertTrue(positive)
                self.assertTrue(all(c["phase"]==p for c in positive))
                previous=0.;ack=None
                for c in commands:
                    if c["phase"]!=p:continue
                    new=c["percentage"]
                    if new>previous:
                        m=t.evidence.phases[p-1]
                        self.assertLessEqual(m.upper(new,230.)-m.upper(previous,230.),rise+1e-8)
                        self.assertLessEqual(new,t.evidence.support(p)[1])
                        if previous:
                            self.assertGreaterEqual(c["wall"]-ack,m.reaction_s-1e-6)
                    previous=new;ack=c["ack_wall"]
                self.assertFalse(any(io.levels.values()))
                t.io.rows=[];t.io.commands=[];t.transitions=[]
            self.assertTrue(await t.shutdown())
            self.assertEqual(t.completed,[1,2,3])

    async def test_adaptive_fault_uses_old_shutdown_path(self):
        for strategy in ADAPTIVE_TEST_POLICIES:
            for fault,code in (("overload","electrical_limit"),("other","unexpected_active_phase"),
                               ("ambiguous","command_failed")):
                t,io=build(strategy,fault)
                t.preflight();t.authorize()
                with self.assertRaisesRegex(LiveFault,code):
                    await t.run_phase(1)
                before=len(io.commands)
                self.assertEqual(await t.shutdown(),fault!="ambiguous")
                self.assertTrue(all(v==0 for p,v in io.commands[before:]))
            t,io=build(strategy,grid_fault=lambda io:io.t>=30)
            t.preflight();t.authorize()
            with self.assertRaisesRegex(LiveFault,"test_grid_invalid"):
                await t.run_phase(1)
            self.assertTrue(await t.shutdown())


if __name__=="__main__":
    unittest.main()
