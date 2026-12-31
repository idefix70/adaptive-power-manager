"""No hardware: bounded experimental evidence and measured-model test loop."""
import asyncio
import unittest
from test_live import TestIO,settings
from adaptive_power_manager.cascade import ShadowConfig
from adaptive_power_manager.economic_comparison import Tariffs
from adaptive_power_manager.live_config import LiveProfile
from adaptive_power_manager.live_runner import LiveRunner,LiveFault
from adaptive_power_manager.hardware_pv_test import HardwarePVTest,TestPlan
from adaptive_power_manager.hardware_pv_model import PhaseModel,ModelEvidence,phase_metrics,summarize,_merge_models
from adaptive_power_manager.telemetry import reading


def plant_power(level):
    # Invented nonlinear plant, NOT a reconstruction of user hardware.
    return min(2200.,.9*max(0.,level-30.)**2)


class NonlinearPlant(TestIO):
    def read(self):
        wall,r=super().read()
        for p in (1,2,3):
            value=plant_power(self.levels[p])
            r[f"wp{p}"]=reading(f"wp{p}",value,"W",wall,wall)
            r[f"ap{p}"]=reading(f"ap{p}",value/230.,"A",wall,wall)
        return wall,r


def build(measured,grid_fault=None):
    io=NonlinearPlant()
    plan=TestPlan.from_settings(ShadowConfig(caps=(1900.,2000.,2100.)),50.,Tariffs(),LiveProfile.from_data(settings()))
    models=tuple(PhaseModel.validated([(x,plant_power(x)) for x in (0.,36.,44.,54.,68.+p)],3.) for p in (1,2,3))
    evidence=ModelEvidence("fixture_only","fixture",models,None) if measured else None
    def grid(w):
        stamp=1000000+2*int(io.t/2)
        return (None,(stamp,stamp),{},"grid_invalid") if grid_fault and grid_fault(io) else (-450.,(stamp,stamp),{},None)
    return HardwarePVTest(LiveRunner(io,LiveProfile.from_data(settings()),95.,2.,lambda:False),plan,grid,evidence=evidence),io


class MeasuredModelTests(unittest.IsolatedAsyncioTestCase):
    def test_bounded_inverse_and_down_quantization(self):
        m=PhaseModel.validated(((0,0),(35,100),(50,500),(70,1400)),3.)
        self.assertEqual(m.level(50,230),0.)
        self.assertEqual(m.level(10000,230),70.)
        with self.assertRaises(ValueError):m.upper(71,230)
        for budget in (120.,370.,500.,800.,1100.,1400.):
            x=m.level(budget,240.)
            self.assertLessEqual(m.upper(x,240.),budget+1e-8)
            self.assertEqual(x*2,round(x*2))
        with self.assertRaises(ValueError):PhaseModel.validated(((0,0),(30,100),(50,90),(70,600)))

    def test_merge_retains_maximum_at_shared_knots_and_range(self):
        a=PhaseModel.validated(((0,0),(35,100),(50,500),(70,1400)),3.)
        b=PhaseModel.validated(((0,0),(40,200),(50,480),(60,900),(70,1340)),2.)
        merged=_merge_models(a,b)
        self.assertEqual(merged.max_level,70.)
        self.assertEqual(dict(merged.knots)[50.],500.)
        self.assertEqual(dict(merged.knots)[70.],1400.)
        self.assertEqual(dict(merged.knots)[40.],200.)
        self.assertEqual(merged.reaction_s,3.)
        with self.assertRaises(ValueError):
            _merge_models(a,PhaseModel.validated(((0,0),(40,200),(50,400),(75,1600)),2.))
        with self.assertRaises(ValueError):
            _merge_models(a,PhaseModel.validated(((0,0),(40,200),(55,220),(70,1400)),2.))

    async def test_variable_profile_is_bounded_and_step_evidence_is_separate(self):
        from dataclasses import replace
        test,io=build(True)
        plan=replace(test.plan,profile_name="variable_steps")
        self.assertEqual(plan.phase_seconds,160)
        self.assertLess(max(v for t,v in plan.steps),.8)
        self.assertEqual(plan.gross(1,85),0.)
        test.plan=plan;test.io.plan=plan
        test.preflight();test.authorize();await test.run_phase(1)
        metrics=phase_metrics({"phase":1,"phase_start_mono":test.phase_start,
            "raw":test.io.rows,"transitions":test.transitions},plan)
        self.assertEqual(len(metrics["steps"]),len(plan.steps))
        self.assertAlmostEqual(sum(x["usable_wh"] for x in metrics["steps"]),metrics["usable_wh"],places=3)
        self.assertTrue(any(x["direction"]=="down" and x["usable_w"]==0 for x in metrics["steps"]))
        self.assertTrue(all(v<=test.evidence.phases[0].max_level for p,v in io.commands if p==1))
        self.assertTrue(await test.shutdown());self.assertFalse(any(io.levels.values()))

    async def run_trial(self,measured):
        test,io=build(measured);test.preflight();test.authorize();await test._zero("initial")
        rows=[]
        for phase in (1,2,3):
            n=len(io.commands);await test.run_phase(phase)
            self.assertFalse(any(io.levels.values()))
            commands=[(p,v) for p,v in io.commands[n:] if v>0]
            self.assertTrue(commands)
            self.assertTrue(all(p==phase for p,v in commands))
            if measured:
                self.assertTrue(all(v<=test.evidence.phases[phase-1].max_level for p,v in commands))
            rows.append(phase_metrics({"phase":phase,"phase_start_mono":test.phase_start,
                "raw":test.io.rows,"transitions":test.transitions},test.plan))
            test.io.rows=[];test.io.commands=[];test.transitions=[]
        self.assertTrue(await test.shutdown())
        return summarize(rows)

    async def test_measured_model_improves_mismatched_fictional_plant(self):
        ref=await self.run_trial(False);measured=await self.run_trial(True)
        self.assertTrue(ref["complete"] and measured["complete"])
        self.assertGreater(measured["capture_pct"],ref["capture_pct"]+5.)
        self.assertEqual(measured["usable_wh"],ref["usable_wh"])
        # Hypothetical comparisons are not claims about actual PV or hardware.
        self.assertTrue(measured["estimates_not_actual_pv"])

    async def test_lost_actual_grid_aborts_measured_mode(self):
        test,io=build(True,lambda io:io.t>=30.)
        test.preflight();test.authorize()
        with self.assertRaisesRegex(LiveFault,"test_grid_invalid"):
            await test.run_phase(1)
        n=len(io.commands);self.assertTrue(await test.shutdown())
        self.assertTrue(all(v==0 for p,v in io.commands[n:]))

    async def test_model_does_not_authorize_before_fully_fresh_feedback(self):
        test,io=build(True);test.preflight();test.authorize();await test.run_phase(1)
        commands=[c for c in test.io.commands if c["percentage"]>0]
        self.assertGreater(len(commands),1)
        # Every nonzero command has the existing serialized feedback receipt.
        self.assertEqual(len(commands),len(test.transitions))
        # Consecutive positive increases with no intervening zero are spaced
        # by the model's post-ack wait. Down/zero are not delayed by it.
        previous=None
        for command in test.io.commands:
            if command["percentage"]==0:previous=None;continue
            if previous and command["percentage"]>previous["percentage"]:
                self.assertGreaterEqual(command["wall"]-previous["ack_wall"],3.-1e-6)
            previous=command
