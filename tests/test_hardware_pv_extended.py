"""Model checks with synthetic data, not physical equipment."""
from dataclasses import replace
from statistics import median
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from test_live import TestIO,reading
from test_hardware_pv_cascade_optimization import fixture
from test_hardware_pv_full_range import CFG
from adaptive_power_manager.hardware_pv_extended import (
    ExtendedModel,DirectionPoint,ExtendedTest,make_plan,_verify_vectors,LEADS)
from adaptive_power_manager.hardware_pv_dynamics import _nominal
from adaptive_power_manager.hardware_pv_test import TestPlan
from adaptive_power_manager.cascade import ShadowConfig
from adaptive_power_manager.live_runner import LiveRunner,LiveFault
from adaptive_power_manager.shadow_guarded import load_shadow_evidence

def model_fixture():
    case,_=fixture()
    from adaptive_power_manager.calibration import synthetic_phase_sample
    points=[]
    for p in (1,2,3):
        curve=[]
        for x in range(60,101,5):
            w=synthetic_phase_sample(p,x,0,230.)["wp"]
            curve.append(DirectionPoint(float(x),(w,w),(.90*w,.90*w) if x<100 else ()))
        points.append(tuple(curve))
    m=ExtendedModel("synthetic_full_range",tuple(points),case.evidence,tuple(a[-1].up[0] for a in points))
    base=replace(case.plan.base,caps=(2200.,)*3)
    return m,case,make_plan(base,case.profile,CFG,m,case)

class DirectionIO(TestIO):
    def __init__(self,m,direction_scale=None,mode=None):
        super().__init__(mode)
        self.m=m;self.directions={p:"up" for p in (1,2,3)}
        self.scale=direction_scale
    async def command(self,p,x):
        self.directions[p]="up" if x>self.levels[p] else "down"
        await super().command(p,x)
    def read(self):
        wall,rows=super().read()
        for p,x in self.levels.items():
            a=self.m.point(p,x)
            if a and self.fault!="overload":
                w=median(a.up if self.directions[p]=="up" or not a.down else a.down)
                w+=.2*(int(self.t)%3-1)
                if self.scale is not None:w*=self.scale
                rows[f"wp{p}"]=reading(f"wp{p}",w,"W",wall,wall)
                rows[f"ap{p}"]=reading(f"ap{p}",w/230.,"A",wall,wall)
        return wall,rows

def experiment(mode=None,scale=None):
    m,case,plan=model_fixture()
    io=DirectionIO(m,scale,mode)
    def grid(wall):
        stamp=1000000+2*int(io.t/2)
        return (-450.,(stamp,stamp),{},None)
    t=ExtendedTest(LiveRunner(io,case.profile,95.,2.,lambda:False),
        plan,grid,lambda:True,lambda d:None,case.evidence)
    return t,io

class ExtendedTests(unittest.IsolatedAsyncioTestCase):
    def test_exact_upper_support_and_direction_model(self):
        model,case,plan=model_fixture()
        for p in (1,2,3):
            self.assertEqual(model.knots(p)[-1],100.)
            self.assertNotIn(97.5,model.knots(p))
            with self.assertRaises(ValueError):model.upper(p,97.5,230.)
            self.assertGreater(model.band(p,65,230.,"up")[2],model.band(p,65,230.,"down")[2])
            self.assertLessEqual(model.upper(p,plan.levels[p-1],case.profile.limits[p].max_voltage_v),2200.)
            self.assertGreater(plan.levels[p-1],case.plan.levels[p-1])
        new=make_plan(replace(plan.base,caps=(1900.,2000.,2100.)),case.profile,CFG,model,case)
        self.assertTrue(all(x<=y for x,y in zip(new.levels,plan.levels)))
        self.assertEqual(new.extended.reference_run,plan.extended.reference_run)
        self.assertIn("phase_points",plan.metadata()["model"])
        self.assertNotIn("phase_points",plan.status_metadata()["model"])
        self.assertEqual(plan.status_metadata()["target_pct"],plan.metadata()["target_pct"])
        with self.assertRaises(LiveFault):make_plan(plan.base,case.profile,replace(CFG,hydraulic_confirmed=False),model,case)

    def test_shadow_virtual_caps_change_without_invalidating_archive(self):
        _,case,_=model_fixture()
        archive=(None,(None,(None,None,95.,2.)))
        with patch("adaptive_power_manager.shadow_guarded._load",return_value=archive),patch(
            "adaptive_power_manager.shadow_guarded.load_cases",return_value=(case,case)):
            db=SimpleNamespace(observer=None,calibration=None)
            high=load_shadow_evidence(db,case.profile,95.,2.,(2200.,)*3)
            self.assertEqual(high.plan.levels,case.plan.levels)
            reduced=load_shadow_evidence(db,case.profile,95.,2.,(750.,)*3)
            self.assertTrue(all(x<=y for x,y in zip(reduced.plan.levels,case.plan.levels)))
            self.assertTrue(all(x<=750. for x in reduced.plan.upper_w))

    async def test_complete_rotating_dynamic_test_and_zero(self):
        t,io=experiment()
        t.preflight();self.assertFalse(io.commands)
        await t.zero()
        for i,p in enumerate(LEADS):
            t.authorize()
            cy=await t.point(i)
            self.assertEqual(cy["first_phase"],p)
            self.assertFalse(any(io.levels.values()))
            t.io.rows=[];t.io.commands=[]
        self.assertTrue(await t.shutdown())
        self.assertTrue(t.comparison()["coverage_passed"],str(t.comparison())[:500])
        self.assertLess(io.t,900.)
        levels={p:0. for p in (1,2,3)}
        for p,x in io.commands:
            self.assertLessEqual(x,t.dynamic_plan.levels[p-1])
            if x>levels[p]:self.assertLessEqual(t._upper(p,x)-t._upper(p,levels[p]),750.000001)
            levels[p]=x
        self.assertGreater(sum(t.comparison()["extended_phase_coverage"].values()),2)

    async def test_pressure_fault_and_zero(self):
        t,io=experiment()
        def pressure():
            if io.t>=40:raise LiveFault("pressure_high")
        io.check_pressure=pressure
        t.preflight();await t.zero();t.authorize()
        with self.assertRaisesRegex(LiveFault,"pressure_high"):await t.point(0)
        n=len(io.commands);self.assertTrue(await t.shutdown())
        self.assertTrue(all(x==0 for _,x in io.commands[n:]))

    async def test_measured_context_mismatch_fails(self):
        t,io=experiment(scale=.50)
        t.preflight();await t.zero();t.authorize()
        with self.assertRaisesRegex(LiveFault,"extended_response_unconfirmed"):await t.point(0)
        self.assertTrue(await t.shutdown())
        self.assertFalse(any(io.levels.values()))
        self.assertFalse(t.comparison()["coverage_passed"])

    async def test_not_armed_no_commands(self):
        t,io=experiment()
        with self.assertRaises(LiveFault):await t.point(0)
        self.assertFalse(io.commands)

    async def test_full_archive_is_verified_against_raw_and_tamper_rejected(self):
        from pathlib import Path
        import tempfile
        import sqlite3
        import json
        from test_hardware_pv_full_range import full
        from adaptive_power_manager.hardware_pv_extended import validated_model
        from adaptive_power_manager.hardware_pv_full_range import START_EVENT,POINT_EVENT,RESULT_EVENT
        from adaptive_power_manager.database import Database
        t,io=full()
        io.last_pressure={**CFG.metadata(),"status":"ok","pressure_bar":1.5,"maximum_bar":3.,"cutoff_bar":2.8}
        t.preflight();await t.zero();t.authorize()
        pt=await t.point(0)
        run="full_fixture";plan=t.full_plan;case,_=fixture()
        start={"run_id":run,"version":"0.3.33","model":t.evidence.metadata(),
            "plan":plan.metadata(),"profile":t.runner.profile.metadata(),"temperature_limit_c":95.,
            "temperature_margin_c":2.,"eligible_for_live_control":False,"eligible_for_live_curve":False}
        batch={"run_id":run,"point":pt,"energy":t.io.energy(),"raw":list(t.io.rows),
            "commands":list(t.io.commands),"shutdown":dict(t.runner.shutdown_result),
            "eligible_for_live_control":False,"eligible_for_live_curve":False}
        t.io.rows=[];t.io.commands=[]
        self.assertTrue(await t.shutdown())
        result={"run_id":run,"status":"completed","plan":plan.metadata(),"comparison":t.comparison(),
            "energy":t.io.energy(),"raw":t.io.rows,"commands":t.io.commands,"shutdown":t.runner.shutdown_result,
            "eligible_for_live_control":False,"eligible_for_live_curve":False}
        with tempfile.TemporaryDirectory() as tmp:
            db=Database(str(Path(tmp)/"data"));db.initialize()
            for i,(event,payload) in enumerate(((START_EVENT,start),(POINT_EVENT,batch),(RESULT_EVENT,result))):
                db.observer_event(100.+i,event,payload)
            with patch("adaptive_power_manager.hardware_pv_extended._load",return_value=(None,(None,(None,None,95.,2.)))),patch(
                "adaptive_power_manager.hardware_pv_extended.load_cases",return_value=(case,case)):
                model,_=validated_model(db,case.profile,95.,2.)
                self.assertEqual(model.reference_run,run)
                self.assertTrue(all(x[-1].level==100 for x in model.phases))
                # Preserve the claimed point result but remove supporting
                # raw rows. A completed flag alone must not supply a model.
                batch["raw"]=[r for r in batch["raw"] if r["stage"]!="full_range_step"]
                with sqlite3.connect(db.observer) as con:
                    con.execute("UPDATE observer_runs SET details_json=? WHERE event_type=?",(json.dumps(batch),POINT_EVENT))
                with self.assertRaisesRegex(LiveFault,"verified_full_range_archive_required"):
                    validated_model(db,case.profile,95.,2.)

    async def test_extended_controller_owns_guard_and_has_distinct_arm(self):
        import asyncio
        import tempfile
        from pathlib import Path
        from test_apm import install_fake_ha
        install_fake_ha()
        from adaptive_power_manager.live_controller import LiveController
        from adaptive_power_manager.hardware_pv_extended import START_EVENT,RESULT_EVENT
        from adaptive_power_manager.database import Database
        for fail in (False,True):
            with self.subTest(fail=fail),tempfile.TemporaryDirectory() as tmp:
                t,io=experiment()
                plan=t.dynamic_plan;case,_=fixture()
                db=Database(str(Path(tmp)/"data"));db.initialize()
                events=[]
                async def db_call(f,*a):return f(*a)
                def observer_event(w,event,details):
                    events.append((event,details));db.observer_event(w,event,details)
                manager=SimpleNamespace(hass=SimpleNamespace(config=SimpleNamespace(path=lambda *a:str(Path(tmp).joinpath(*a))),
                        async_create_task=lambda coro,**kw:asyncio.create_task(coro)),
                    entry=SimpleNamespace(data={}),db=SimpleNamespace(observer_event=observer_event),
                    mapping={},limit=95.,margin=2.,temperature_max_age=120,boot_wall=0.,
                    _sim_task=None,_closing=False,_status="monitoring",_publish=lambda:None,_db=db_call)
                c=LiveController(manager,"fixture")
                c.profile=case.profile
                await c.setup()
                c.pressure_config=lambda:CFG
                c.pressure_check=lambda expected=None:{"status":"ok"}
                def pressure():
                    if fail and io.t>=40:raise LiveFault("pressure_high")
                io.check_pressure=pressure
                orig=io.command
                async def command(p,x):
                    if x>0:
                        assert c.guard.get()["state"]=="active"
                    await orig(p,x)
                io.command=command
                c.runner=lambda:LiveRunner(io,case.profile,95.,2.,lambda:c.stop_requested)
                with patch("adaptive_power_manager.live_controller.prepare_test",return_value=plan.base),patch(
                    "adaptive_power_manager.live_controller.prepare_extended",return_value=(plan,case.evidence)),patch(
                    "adaptive_power_manager.live_controller.read_grid",side_effect=lambda hass,config,wall,boot:t.io.grid_reader(wall)):
                    self.assertFalse(c.test_start_full(extended=True))
                    self.assertTrue(await c.test_arm_full(extended=True))
                    self.assertFalse(io.commands)
                    self.assertFalse(c.test_start_full())
                    self.assertFalse(c.test_start_parallel(dynamic=True))
                    self.assertTrue(c.test_start_full(extended=True))
                    await c.task
                self.assertEqual(events[0][0],START_EVENT)
                self.assertEqual(events[-1][0],RESULT_EVENT)
                self.assertEqual(c.test_shutdown,"confirmed")
                self.assertFalse(any(io.levels.values()))
                if fail:
                    self.assertEqual(c.test_status,"failed")
                    self.assertEqual(c.guard.get()["state"],"latched")
                    self.assertEqual(c.guard.get_alarm()["code"],"pressure_high")
                else:
                    self.assertEqual(c.test_status,"completed")
                    self.assertTrue(events[-1][1]["comparison"]["coverage_passed"])
                    self.assertIsNone(c.guard.get())
                    self.assertIsNone(c.guard.get_alarm())
