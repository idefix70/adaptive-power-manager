"""Accelerated synthetic-only hardware-interface tests."""
import unittest
from test_hardware_pv_adaptive import build
from adaptive_power_manager.hardware_pv_cascade_live import DynamicPlan,DynamicCascadeTest,LEADS
from adaptive_power_manager.hardware_pv_parallel import ParallelPlan
from adaptive_power_manager.live_runner import LiveRunner,LiveFault

def experiment(fault=None,grid_fault=None,budget=750.):
    old,io=build("adaptive_750",fault,grid_fault)
    parallel=ParallelPlan.from_evidence(old.plan,old.runner.profile,old.evidence,budget)
    plan=DynamicPlan(parallel,"fake_reference",tuple(old.evidence.phases[p-1].upper(
        parallel.levels[p-1],old.runner.profile.limits[p].max_voltage_v) for p in (1,2,3)))
    r=LiveRunner(io,old.runner.profile,95.,2.,lambda:False)
    return DynamicCascadeTest(r,plan,old.io.grid_reader,lambda:True,lambda data:None,old.evidence),io

class DynamicCascadeTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_mode_fake_io_rotation_reductions_and_ceiling(self):
        for budget in (750.,1000.):
            e,io=experiment(budget=budget)
            e.preflight();self.assertFalse(io.commands)
            await e.zero()
            for i,lead in enumerate(LEADS):
                e.authorize();start=len(io.commands)
                result=await e.point(i)
                positive=[(p,x) for p,x in io.commands[start:] if x>0]
                self.assertEqual(positive[0][0],lead)
                self.assertTrue(all(x<=e.dynamic_plan.levels[p-1] for p,x in positive))
                self.assertFalse(any(io.levels.values()))
                self.assertFalse(e.io.permitted)
                self.assertTrue(result["zero_dwell_confirmed"])
                self.assertEqual(result["metrics"]["unknown_s"],0)
                e.io.rows=[];e.io.commands=[]
            self.assertTrue(await e.shutdown())
            self.assertTrue(e.comparison()["coverage_passed"],e.comparison())
            self.assertEqual(e.rotations,[{"previous":1,"next":2},{"previous":2,"next":3},{"previous":3,"next":1}])

    async def test_not_armed_no_commands(self):
        e,io=experiment()
        with self.assertRaisesRegex(LiveFault,"not_authorized"):
            await e.point(0)
        self.assertEqual(io.commands,[])

    async def test_fault_before_any_next_positive_and_all_off(self):
        for fault,code in (("overload","electrical_limit"),("other","unexpected_active_phase"),
                           ("thermal","temperature_high"),("comm","invalid_or_stale"),("ambiguous","ambiguous")):
            e,io=experiment(fault)
            e.preflight();await e.zero();e.authorize()
            with self.assertRaisesRegex(Exception,code):
                await e.point(0)
            before=len(io.commands)
            self.assertEqual(await e.shutdown(),fault not in ("ambiguous","comm"))
            self.assertTrue(all(x==0 for p,x in io.commands[before:]))
            self.assertFalse(e.rotations)

    async def test_grid_loss_immediate_fault(self):
        e,io=experiment(grid_fault=lambda io:io.t>=15)
        e.preflight();await e.zero();e.authorize()
        with self.assertRaisesRegex(LiveFault,"test_grid_invalid"):
            await e.point(0)
        self.assertLess(io.t,60)
        self.assertTrue(await e.shutdown())

    async def test_abort_does_not_rotate_or_restart(self):
        e,io=experiment()
        e.runner.stop_requested=lambda:io.t>=65
        e.preflight();await e.zero();e.authorize()
        with self.assertRaisesRegex(LiveFault,"manual_abort"):
            await e.point(0)
        before=len(io.commands)
        self.assertTrue(await e.shutdown())
        self.assertTrue(all(x==0 for p,x in io.commands[before:]))
        self.assertFalse(e.rotations)
