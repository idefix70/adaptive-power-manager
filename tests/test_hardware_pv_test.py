"""Accelerated test of real-mode code paths using fake I/O only; no actuators."""
import asyncio
import unittest
from test_live import TestIO,settings
from adaptive_power_manager.cascade import ShadowConfig
from adaptive_power_manager.economic_comparison import Tariffs
from adaptive_power_manager.live_config import LiveProfile
from adaptive_power_manager.live_runner import LiveRunner,LiveFault
from adaptive_power_manager.hardware_pv_test import HardwarePVTest,TestPlan,ENERGY_LIMIT_WH


def create(fault=None,stop=lambda:False,grid_fault=None):
    io=TestIO(fault)
    profile=LiveProfile.from_data(settings())
    cfg=ShadowConfig(grid_entity="sensor.export",import_entity="sensor.import",sign="export_positive",
                     reserve_entity="input_number.reserve",caps=(1900.,2000.,2100.))
    plan=TestPlan.from_settings(cfg,50.,Tariffs(),profile)
    def grid(wall):
        if grid_fault and grid_fault(io):
            return None,(wall,wall),{},"grid_invalid"
        # Deliberately negative actual net power. This separately authorized
        # test uses real WP with a fictional gross, not the actual grid sign.
        stamp=1000000+2*int(io.t/2)
        return -700.,(stamp,stamp),{"grid_import_w":700.},None
    return HardwarePVTest(LiveRunner(io,profile,95,2,stop),plan,grid),io


class HardwarePVTests(unittest.IsolatedAsyncioTestCase):
    def test_budget_is_ceiling_not_consumption_target(self):
        test,_=create()
        meta=test.plan.metadata()
        self.assertEqual(meta["energy_ceiling_wh"],10000.)
        self.assertLess(meta["planned_upper_wh"],ENERGY_LIMIT_WH)
        self.assertEqual(meta["concurrent_phases"],1)
        self.assertTrue(meta["physical_energy_cap_not_guaranteed"])

    def test_inadequate_duration_or_envelope_blocks(self):
        d=settings();d["max_run_minutes"]=1
        test,_=create()
        with self.assertRaisesRegex(LiveFault,"duration_too_short"):
            TestPlan.from_settings(test.plan.config,50.,Tariffs(),LiveProfile.from_data(d))
        d=settings();d["max_power_w1"]=1e6
        with self.assertRaisesRegex(LiveFault,"energy_envelope_too_large"):
            TestPlan.from_settings(test.plan.config,50.,Tariffs(),LiveProfile.from_data(d))

    async def test_preflight_has_no_commands_and_nonzero_requires_authorization(self):
        test,io=create()
        test.preflight()
        self.assertEqual(io.commands,[])
        test.io.phase=1
        with self.assertRaisesRegex(LiveFault,"not_authorized"):
            await test.io.command(1,10.)
        self.assertEqual(io.commands,[])

    async def test_all_phases_in_sequence_with_real_feedback_and_import(self):
        test,io=create()
        test.preflight()
        test.authorize()
        await test._zero("initial")
        all_commands=[]
        for p in (1,2,3):
            start=len(io.commands)
            await test.run_phase(p)
            batch=io.commands[start:]
            nonzero=[(phase,v) for phase,v in batch if v>0]
            self.assertTrue(nonzero)
            self.assertTrue(all(phase==p for phase,v in nonzero))
            self.assertFalse(any(io.levels.values()))
            self.assertTrue(test.runner.shutdown_result["status"]=="confirmed")
            all_commands.extend(nonzero)
        self.assertEqual(test.completed,[1,2,3])
        self.assertTrue(await test.shutdown())
        self.assertGreater(test.io.energy_wh,0)
        self.assertLess(test.io.energy_wh,ENERGY_LIMIT_WH)
        self.assertTrue(all(r["actual_grid_net_w"]==-700. for r in test.io.rows))
        self.assertTrue(test.transitions)
        self.assertEqual(test.io.energy()["dropped_records"],0)
        self.assertLess(test.io.energy()["estimated_cost_if_all_grid_eur"],3.3)

    async def test_thermal_limit_overload_and_external_phase_stop(self):
        for fault,code in (("overload","electrical_limit"),("other","unexpected_active_phase"),("thermal","temperature_high")):
            with self.subTest(fault=fault):
                test,io=create(fault=fault)
                test.preflight();test.authorize()
                if fault=="thermal":
                    # Temperature becomes high immediately when energized.
                    original=io.read
                    def read():
                        w,r=original()
                        if any(io.levels.values()):
                            from adaptive_power_manager.telemetry import reading
                            r["top"]=reading("top",93,"°C",w,w)
                        return w,r
                    io.read=read
                with self.assertRaisesRegex(LiveFault,code):
                    await test.run_phase(1)
                self.assertTrue(await test.shutdown())
                self.assertFalse(any(io.levels.values()))

    async def test_actual_grid_loss_stops_no_nonzero_retry(self):
        test,io=create(grid_fault=lambda io:io.t>=25.)
        test.preflight();test.authorize()
        with self.assertRaisesRegex(LiveFault,"test_grid_invalid"):
            await test.run_phase(1)
        self.assertTrue(await test.shutdown())
        self.assertFalse(any(io.levels.values()))

    async def test_ambiguous_nonzero_keeps_shutdown_unconfirmed(self):
        test,io=create(fault="ambiguous")
        test.preflight();test.authorize()
        with self.assertRaisesRegex(LiveFault,"command_failed"):
            await test.run_phase(1)
        self.assertFalse(await test.shutdown())
        self.assertEqual(test.runner.shutdown_result["reason"],"ambiguous_nonzero_write")

    async def test_manual_abort_stops_and_more_commands_are_zero(self):
        test,io=create()
        test.runner.stop_requested=lambda:io.t>=40
        test.preflight();test.authorize()
        with self.assertRaisesRegex(LiveFault,"manual_abort"):
            await test.run_phase(1)
        before=len(io.commands)
        self.assertTrue(await test.shutdown())
        self.assertTrue(all(v==0 for p,v in io.commands[before:]))

    async def test_settings_change_aborts(self):
        test,io=create()
        test.settings_ok=lambda:io.t<25
        test.preflight();test.authorize()
        with self.assertRaisesRegex(LiveFault,"test_settings_changed"):
            await test.run_phase(1)
        self.assertTrue(await test.shutdown())


if __name__=="__main__":
    unittest.main()
