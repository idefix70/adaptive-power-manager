"""Accelerated tests exclusively with fake I/O."""
import unittest
from test_hardware_pv_adaptive import build
from adaptive_power_manager.hardware_pv_parallel import ParallelPlan,ParallelTest,COMBINATIONS
from adaptive_power_manager.live_runner import LiveRunner,LiveFault
from adaptive_power_manager.meter_freeze import MeterFreezeMonitor
from test_apm import readings

def experiment(fault=None,grid_fault=None):
    old,io=build("adaptive_750",fault,grid_fault)
    plan=ParallelPlan.from_evidence(old.plan,old.runner.profile,old.evidence)
    runner=LiveRunner(io,old.runner.profile,95.,2.,lambda:False)
    return ParallelTest(runner,plan,old.io.grid_reader,lambda:True,lambda data:None,old.evidence),io

class ParallelTests(unittest.IsolatedAsyncioTestCase):
    async def test_complete_combinations_same_setpoints_zero_between(self):
        exp,io=experiment()
        exp.preflight()
        self.assertFalse(io.commands)
        await exp.zero()
        for combo in COMBINATIONS:
            exp.authorize()
            start=len(io.commands)
            row=await exp.point(combo)
            self.assertEqual([p for p,v in io.commands[start:] if v>0],list(combo))
            for p,v in io.commands[start:]:
                if v>0:self.assertEqual(v,exp.parallel_plan.levels[p-1])
            self.assertGreaterEqual(row["vectors"],10)
            self.assertFalse(any(io.levels.values()))
            self.assertFalse(exp.io.permitted)
        self.assertTrue(await exp.shutdown())
        self.assertTrue(exp.comparison()["complete"])
        self.assertEqual(len(exp.comparison()["comparisons"]),4)

    async def test_unauthorized_cannot_command(self):
        exp,io=experiment()
        with self.assertRaisesRegex(LiveFault,"not_authorized"):
            await exp.point((1,))
        self.assertFalse(io.commands)

    async def test_original_faults_stop_early_and_zero(self):
        for fault,code in (("overload","electrical_limit"),("other","unexpected_active_phase"),
                           ("thermal","temperature_high"),("ambiguous","ambiguous")):
            exp,io=experiment(fault)
            exp.preflight()
            await exp.zero()
            exp.authorize()
            with self.assertRaisesRegex(Exception,code):
                await exp.point((1,2))
            before=len(io.commands)
            self.assertEqual(await exp.shutdown(),fault!="ambiguous")
            self.assertTrue(all(v==0 for p,v in io.commands[before:]))
            self.assertEqual(len([v for p,v in io.commands if p==2 and v>0]),0 if fault!="thermal" else 1)

    def test_freeze_time_59_vs_60_and_reset(self):
        monitor=MeterFreezeMonitor(minimum_seconds=60.)
        for t in range(60):
            self.assertFalse(monitor.process(readings(t,{"wp1":700,"ap1":4}),t,t))
        event=monitor.process(readings(60,{"wp1":700,"ap1":4}),60,60)
        self.assertEqual(event[0]["details"]["duration_s"],60.)
        self.assertEqual(monitor.status,"suspected")
        monitor=MeterFreezeMonitor(minimum_seconds=60.)
        for t in range(100):
            self.assertFalse(monitor.process(readings(t,{"vp3":230.+.1*(t//30%2)}),t,t))

    def test_active_freeze_guard_only_at_full_minute(self):
        exp,io=experiment()
        # A controlled identical, freshly reported vector, not stale or an
        # actual hardware measurement; all feedback and limits valid.
        p=1
        level=exp.parallel_plan.levels[0]
        exp.active[p]=level
        io.levels[p]=level
        _,fixed=io.read()
        values={k:r.value for k,r in fixed.items()}
        for t in range(61):
            io.t=t
            io.read=lambda: (io.wall(),readings(io.wall(),values))
            if t<60:
                exp._checked()
            else:
                with self.assertRaisesRegex(LiveFault,"meter_group_unchanged_60s"):
                    exp._checked()

    def test_existing_single_phase_also_waits_full_minute(self):
        exp,io=build("adaptive_750")
        exp.phase=1;exp.level=45.
        io.levels[1]=45.
        _,fixed=io.read()
        values={k:r.value for k,r in fixed.items()}
        for t in range(61):
            io.t=t
            r=readings(io.wall(),values)
            if t<60:
                exp._guard(r,io.wall())
            else:
                with self.assertRaisesRegex(LiveFault,"meter_group_unchanged_60s"):
                    exp._guard(r,io.wall())

    def test_stale_data_not_granted_minute(self):
        exp,io=experiment()
        exp.active[1]=exp.parallel_plan.levels[0]
        io.levels[1]=exp.parallel_plan.levels[0]
        io.t=11
        _,fixed=io.read()
        values={k:r.value for k,r in fixed.items()}
        io.read=lambda: (io.wall(),readings(io.wall(),values,report={"vp1":io.wall()-11}))
        with self.assertRaisesRegex(LiveFault,"invalid_or_stale_telemetry"):
            exp._checked()
