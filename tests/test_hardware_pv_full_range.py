"""Accelerated synthetic-only verification; no HA services or physical I/O."""
import asyncio
import tempfile
from unittest.mock import patch
import unittest
from datetime import datetime,timezone
from pathlib import Path
from types import SimpleNamespace
from dataclasses import replace
from test_hardware_pv_cascade_optimization import fixture
from test_hardware_pv_adaptive import build
from adaptive_power_manager.hardware_pv_full_range import FullRangeTest,plan_from_case,STEP_PP
from adaptive_power_manager.pressure import PressureConfig,inspect_pressure
from adaptive_power_manager.live_runner import LiveRunner,LiveFault
from adaptive_power_manager.live_guard import LiveGuard

CFG=PressureConfig("sensor.pressure","input_number.maximum",120,True,True)
def full(fault=None):
    case,_=fixture()
    old,io=build("adaptive_750",fault)
    plan=plan_from_case(case,case.plan.base,case.profile,CFG)
    t=FullRangeTest(LiveRunner(io,case.profile,95.,2.,lambda:False),plan,old.io.grid_reader,lambda:True,lambda data:None,case.evidence)
    return t,io

class PressureTests(unittest.TestCase):
    def setUp(self):
        self.wall=1000.;self.boot=800.
        self.hass=SimpleNamespace(states={})
        self.reading("sensor.pressure",2.7,"bar",999.)
        self.reading("input_number.maximum",3.,"bar",1.)
    def reading(self,e,value,unit,stamp):
        self.hass.states[e]=SimpleNamespace(state=str(value),attributes={"unit_of_measurement":unit},
            last_reported=datetime.fromtimestamp(stamp,timezone.utc))
    def info(self,cfg=CFG):
        return inspect_pressure(self.hass,cfg,self.wall,self.boot)
    def test_exact_threshold_and_live_max(self):
        self.assertEqual(self.info()["status"],"ok")
        self.reading("sensor.pressure",2.8,"bar",999.)
        self.assertEqual(self.info()["status"],"pressure_high")
        self.assertEqual(self.info()["cutoff_bar"],2.8)
        self.reading("input_number.maximum",3.1,"bar",1.)
        self.assertEqual(self.info()["status"],"ok")
    def test_invalid_freshness_unit_and_numeric(self):
        for v,unit,t in [(2.7,"bar",700.),(2.7,"bar",1001.),(2.7,"Pa",999.),("unavailable","bar",999.),
                ("nan","bar",999.),(0,"bar",999.)]:
            self.reading("sensor.pressure",v,unit,t)
            self.assertEqual(self.info()["status"],"invalid_pressure_data")
        self.reading("sensor.pressure",2.,"bar",999.)
        self.reading("sensor.limit",3.,"bar",1.)
        self.assertEqual(self.info(replace(CFG,maximum_entity="sensor.limit"))["status"],"invalid_pressure_data")
    def test_partial_or_duplicate_config_invalid(self):
        self.assertFalse(PressureConfig.from_options({}).configured)
        for opts in ({"pressure_entity":"sensor.pressure"},
                     {"pressure_entity":"sensor.pressure","pressure_max_entity":"sensor.pressure"}):
            with self.assertRaises(ValueError):PressureConfig.from_options(opts)
    def test_persistent_alarm_and_interlock(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"guard.db"
            g=LiveGuard(path);g.initialize();self.assertIsNone(g.get_alarm())
            g.reserve("run","map");g.set_alarm({"code":"pressure_high"})
            fresh=LiveGuard(path);fresh.initialize()
            self.assertEqual(fresh.get_alarm(),{"code":"pressure_high"})
            with self.assertRaises(RuntimeError):fresh.clear_alarm()
            fresh.release("run","map");fresh.clear_alarm();self.assertIsNone(fresh.get_alarm())

class FullRangeTests(unittest.IsolatedAsyncioTestCase):
    async def test_complete_real_mode_fake_io(self):
        t,io=full()
        t.preflight();self.assertEqual(io.commands,[])
        await t.zero();t.authorize()
        point=await t.point(0)
        self.assertTrue(t.comparison()["coverage_passed"])
        self.assertEqual(point["step_count"],t.total_steps)
        self.assertGreater(point["full_hold"]["total_wp_median_w"],0.)
        state={p:0. for p in (1,2,3)};triple=False
        for p,x in io.commands:
            if x>state[p] and state[p]>=t.full_plan.anchors[p-1]:
                self.assertLessEqual(x-state[p],STEP_PP)
            state[p]=x
            if all(y==100. for y in state.values()):triple=True
        self.assertTrue(triple)
        self.assertFalse(any(io.levels.values()))
        self.assertTrue(await t.shutdown())
        self.assertLess(t.io.energy_wh,10000.)
    async def test_pressure_guard_stops_positive_commands_but_not_zero(self):
        t,io=full()
        def pressure():
            if io.t>=40:raise LiveFault("pressure_high",diagnostic={"pressure_bar":2.8,"maximum_bar":3.})
        io.check_pressure=pressure
        t.preflight();await t.zero();t.authorize()
        with self.assertRaisesRegex(LiveFault,"pressure_high"):await t.point(0)
        count=len(io.commands)
        self.assertTrue(await t.shutdown())
        self.assertTrue(all(x==0 for _,x in io.commands[count:]))
        self.assertFalse(any(io.levels.values()))
        self.assertFalse(t.comparison()["coverage_passed"])
    async def test_electrical_limit_remains_active(self):
        t,io=full("overload")
        t.preflight();await t.zero();t.authorize()
        with self.assertRaisesRegex(LiveFault,"electrical_limit"):await t.point(0)
        count=len(io.commands);self.assertTrue(await t.shutdown())
        self.assertTrue(all(x==0 for _,x in io.commands[count:]))
    async def test_manual_abort_and_not_armed(self):
        t,io=full()
        with self.assertRaisesRegex(LiveFault,"not_authorized"):await t.point(0)
        self.assertFalse(io.commands)
        t.preflight();await t.zero();t.authorize();t.runner.stop_requested=lambda:io.t>=40
        with self.assertRaisesRegex(LiveFault,"manual_abort"):await t.point(0)
        self.assertTrue(await t.shutdown())
        self.assertFalse(t.comparison()["coverage_passed"])
    def test_missing_confirmations_block_plan(self):
        case,_=fixture()
        for cfg in (replace(CFG,hydraulic_confirmed=False),replace(CFG,full_parallel_confirmed=False),PressureConfig()):
            with self.assertRaisesRegex(LiveFault,"approved_profile_and_pressure_required"):
                plan_from_case(case,case.plan.base,case.profile,cfg)


class FullControllerTests(unittest.IsolatedAsyncioTestCase):
    async def test_arm_start_ownership_archive_and_fault_alarm(self):
        # Exercise the actual controller paths with synthetic time/device IO,
        # real SQLite persistence and no HA actuator API.
        from test_apm import install_fake_ha
        install_fake_ha()
        from adaptive_power_manager.live_controller import LiveController
        from adaptive_power_manager.hardware_pv_full_range import START_EVENT,POINT_EVENT,RESULT_EVENT
        from adaptive_power_manager.database import Database
        for fail in (False,True):
            with self.subTest(fail=fail),tempfile.TemporaryDirectory() as tmp:
                case,_=fixture();old,io=build("adaptive_750")
                plan=plan_from_case(case,case.plan.base,case.profile,CFG)
                events=[]
                db=Database(str(Path(tmp)/"data"));db.initialize()
                async def db_call(f,*a):return f(*a)
                def observer_event(w,event,details):
                    events.append((event,details))
                    db.observer_event(w,event,details)
                manager=SimpleNamespace(hass=SimpleNamespace(config=SimpleNamespace(path=lambda *a:str(Path(tmp).joinpath(*a))),
                        async_create_task=lambda coro,**kw:asyncio.create_task(coro)),
                    entry=SimpleNamespace(data={}),db=SimpleNamespace(observer_event=observer_event),
                    mapping={},limit=95.,margin=2.,temperature_max_age=120,boot_wall=0.,
                    _sim_task=None,_closing=False,_status="monitoring",_publish=lambda:None,_db=db_call)
                c=LiveController(manager,"fixture")
                c.profile=case.profile
                await c.setup()
                # Profile/configuration and archive loaders are isolated from
                # actual devices; verify controller, ownership and result.
                c.pressure_config=lambda:CFG
                c.pressure_check=lambda expected=None:{"status":"ok"}
                def pressure():
                    if fail and io.t>=40:raise LiveFault("pressure_high",diagnostic={"pressure_bar":2.8})
                io.check_pressure=pressure
                orig=io.command
                async def command(p,x):
                    if x>0:
                        assert c.guard.get()["state"]=="active"
                    await orig(p,x)
                io.command=command
                c.runner=lambda:LiveRunner(io,case.profile,95.,2.,lambda:c.stop_requested)
                with patch("adaptive_power_manager.live_controller.prepare_test",return_value=plan.base),patch(
                    "adaptive_power_manager.live_controller.prepare_full_range",return_value=(plan,case.evidence)),patch(
                    "adaptive_power_manager.live_controller.read_grid",side_effect=lambda hass,config,wall,boot:old.io.grid_reader(wall)):
                    self.assertFalse(c.test_start_full())
                    self.assertTrue(await c.test_arm_full())
                    self.assertFalse(io.commands)
                    self.assertFalse(c.test_start_parallel(dynamic=True))
                    self.assertTrue(c.test_start_full())
                    await c.task
                self.assertFalse(any(io.levels.values()))
                self.assertEqual(c.test_shutdown,"confirmed")
                self.assertEqual(events[0][0],START_EVENT)
                self.assertEqual(events[-1][0],RESULT_EVENT)
                if fail:
                    self.assertEqual(c.test_status,"failed")
                    self.assertEqual(c.guard.get()["state"],"latched")
                    self.assertEqual(c.guard.get_alarm()["code"],"pressure_high")
                    self.assertTrue(c.data()["live_alarm"])
                    self.assertFalse(await c.acknowledge_alarm())
                else:
                    self.assertEqual(c.test_status,"completed")
                    self.assertIn(POINT_EVENT,[e for e,d in events])
                    self.assertTrue(events[-1][1]["comparison"]["coverage_passed"])
                    self.assertIsNone(c.guard.get())
                    self.assertIsNone(c.guard.get_alarm())
