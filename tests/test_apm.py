"""Standard-library tests, including a simulated HA adapter. No real heaters."""
import asyncio
from datetime import datetime, timezone
import importlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import types
import unittest

ROOT=Path(__file__).resolve().parents[1]
PACKAGE="adaptive_power_manager"
pkg=types.ModuleType(PACKAGE)
pkg.__path__=[str(ROOT/"custom_components"/PACKAGE)]
sys.modules[PACKAGE]=pkg
from adaptive_power_manager.const import *
from adaptive_power_manager.telemetry import reading, preflight
from adaptive_power_manager.observer import Observer
from adaptive_power_manager.calibration import CalibrationPlanner, SimulatedPlant
from adaptive_power_manager.calibration_core import COARSE, refine
from adaptive_power_manager.database import Database

def readings(now,updates=None,report=None,units=None):
    vals={}
    for p in PHASES:
        vals.update({f"{k}{p}":(v,u) for k,v,u in
                    [("slp",0,"%"),("ilp",0,"%"),("wp",0,"W"),("ap",0,"A"),
                     ("vp",230,"V"),("rp",0,"VAR"),("lfp",0,None)]})
    vals.update(freq=(50,"Hz"),bottom=(45,"°C"),top=(60,"°C"))
    return {k:reading(k,(updates or {}).get(k,v),(units or {}).get(k,u),
                     (report or {}).get(k,now),now)
            for k,(v,u) in vals.items()}

class ObserverTests(unittest.TestCase):
    def test_idle_22_electric_2_temp_and_no_samples(self):
        o=Observer()
        total=0; heartbeats=0
        for t in range(121):
            s,d,h,n=o.process(readings(t),t,t)
            total+=len(s); heartbeats+=bool(h)
        self.assertEqual(total,0)
        self.assertEqual(heartbeats,3)
        self.assertEqual((n["electric_fresh"],n["thermal_fresh"]),(22,2))

    def test_exact_and_cumulative_thresholds_and_off(self):
        o=Observer()
        def step(t,updates):return o.process(readings(t,updates),t,t)[0]
        self.assertEqual(step(1,{"slp1":5})[0]["reason"],"activation")
        self.assertFalse(step(2,{"slp1":5.005}))
        self.assertEqual(step(3,{"slp1":5.01})[0]["reason"],"value_change")
        self.assertEqual(step(4,{"slp1":5.01,"wp1":1})[0]["reason"],"value_change")
        self.assertEqual(step(5,{})[0]["reason"],"off")
        self.assertFalse(step(6,{}))

    def test_phase_independent(self):
        o=Observer()
        s,d,h,n=o.process(readings(1,{"slp2":7}),1,1)
        self.assertEqual([x["phase"] for x in s],[2])
        self.assertEqual(s[0]["delta"],15)

    def test_stability_one_time_with_fresh_reports(self):
        o=Observer()
        saved=[]
        for t in range(150):
            saved+=o.process(readings(t,{"slp1":40,"ilp1":40,"wp1":200,"ap1":1}),t,t)[0]
        self.assertEqual([x["reason"] for x in saved],["activation","stable"])

    def test_repeated_states_not_stability(self):
        o=Observer()
        saved=[]
        for t in range(150):
            saved+=o.process(readings(t,{"slp1":40,"ilp1":40,"wp1":200,"ap1":1},
                            {k:0 for k in ("slp1","ilp1","wp1","ap1")}),t,t)[0]
        self.assertEqual([x["reason"] for x in saved],["activation"])

    def test_invalid_temp_does_not_block_electric(self):
        o=Observer()
        s,d,h,n=o.process(readings(1,{"slp1":5,"top":"unavailable"}),1,1)
        self.assertEqual(len(s),1);self.assertIsNone(s[0]["top"]);self.assertIsNone(s[0]["delta"])
        self.assertEqual(n["thermal_fresh"],1)
        self.assertTrue(any(x["key"]=="top" and x["kind"]=="unavailable" for x in d))

    def test_stale_and_recovery(self):
        o=Observer()
        o.process(readings(1),1,1)
        s,d,h,n=o.process(readings(20,report={"vp1":0}),20,20)
        self.assertTrue(any(x["key"]=="vp1" and x["kind"]=="stale_report" for x in d))
        s,d,h,n=o.process(readings(21),21,21)
        self.assertTrue(any(x["key"]=="vp1" and x["kind"]=="recovered" for x in d))

    def test_temperature_and_freshness_preflight(self):
        self.assertEqual(preflight(readings(40),95,2)[0],"telemetry_ok")
        self.assertEqual(preflight(readings(40,{"top":93}),95,2)[0],"temperature_high")
        self.assertEqual(preflight(readings(40,report={"top":0}),95,2)[0],"temperature_invalid")
        self.assertEqual(preflight(readings(40,{"slp3":1}),95,2)[0],"not_zero")
        self.assertEqual(preflight(readings(40,units={"slp1":"W"}),95,2)[0],"telemetry_invalid")

    def test_invalid_source_and_poststartup(self):
        self.assertEqual(reading("wp1","nan","W",10,10).status,"invalid_value")
        self.assertEqual(reading("wp1",0,"W",11,10,12).status,"waiting_for_report")
        self.assertEqual(reading("top",90,"°F",10,10).status,"invalid_unit")
        self.assertEqual(reading("wp1",0,"W",20,10).status,"future_report")

    def test_db_observe_and_restart(self):
        with tempfile.TemporaryDirectory() as td:
            db=Database(td);db.initialize()
            s,d,h,_=Observer().process(readings(1,{"slp1":10}),1,1)
            db.observe(s,d,h)
            db.initialize()
            with sqlite3.connect(db.observer) as con:
                self.assertEqual(con.execute("select count(*) from phase_samples").fetchone()[0],1)
                self.assertEqual(con.execute("pragma quick_check").fetchone()[0],"ok")

class CalibrationTests(unittest.TestCase):
    def test_full_three_phases_adaptive_and_atomic(self):
        with tempfile.TemporaryDirectory() as td:
            db=Database(td);db.initialize();db.begin_simulation("r1",0)
            planner=CalibrationPlanner();plant=SimulatedPlant()
            coarse=[];extra=[]
            while (target:=planner.next_target()) is not None:
                rows,command=plant.window(target,95,2)
                point=planner.accept(target,rows,command)
                db.simulation_point("r1",target.phase,target.stage,target.percentage,point,rows)
                (coarse if target.stage=="coarse" else extra).append((target.phase,target.percentage))
            plant.off()
            self.assertEqual(coarse,[(p,float(s)) for p in PHASES for s in COARSE])
            self.assertTrue(extra);self.assertTrue(all(v==0 for v in plant.levels.values()))
            db.end_simulation("r1",100,"completed","",planner.curves())
            with sqlite3.connect(db.calibration) as con:
                self.assertEqual(con.execute("select count(*) from calibration_curves").fetchone()[0],3)
                self.assertEqual(con.execute("select count(*) from current_live_curve").fetchone()[0],0)
                self.assertEqual(con.execute("select mode,status from calibration_runs").fetchone(),("simulation","completed"))

    def test_refine_no_fixed_range(self):
        pts=[dict(target=i,normalized_w=i*20,spread_w=1) for i in COARSE]
        self.assertEqual(refine(pts,1,40,10),[])
        for p in pts:p["normalized_w"]=max(0,p["target"]-25)*25
        self.assertTrue(any(20<i<30 for i in refine(pts,1,40,10)))

    def test_repeated_measurement_rejected(self):
        plan=CalibrationPlanner();plant=SimulatedPlant();target=plan.next_target()
        rows,command=plant.window(target,95,2)
        rows[1]["reports"]=rows[0]["reports"].copy()
        with self.assertRaises(ValueError):plan.accept(target,rows,command)

    def test_invalid_feedback_and_temperature(self):
        plan=CalibrationPlanner();plant=SimulatedPlant();target=plan.next_target()
        rows,command=plant.window(target,95,2);rows[0]["ilp"]=50
        with self.assertRaises(ValueError):plan.accept(target,rows,command)
        with self.assertRaises(ValueError):plant.window(target,60,2)

    def test_interrupted_simulation(self):
        with tempfile.TemporaryDirectory() as td:
            db=Database(td);db.initialize()
            db.begin_simulation("r",1);db.initialize()
            with sqlite3.connect(db.calibration) as con:
                self.assertEqual(con.execute("select status from calibration_runs").fetchone()[0],"interrupted")
                self.assertEqual(con.execute("select count(*) from current_live_curve").fetchone()[0],0)

    def test_partial_curve_cannot_publish(self):
        with tempfile.TemporaryDirectory() as td:
            db=Database(td);db.initialize();db.begin_simulation("r",1)
            with self.assertRaises(ValueError):db.end_simulation("r",2,"completed","",{1:[]})
            db.end_simulation("r",2,"aborted")
            with sqlite3.connect(db.calibration) as con:
                self.assertEqual(con.execute("select count(*) from calibration_curves").fetchone()[0],0)

def install_fake_ha():
    # Minimal API boundaries only; not a claim about actual Home Assistant execution.
    for name in ("homeassistant","homeassistant.core","homeassistant.helpers",
                 "homeassistant.helpers.event","homeassistant.helpers.update_coordinator"):
        sys.modules[name]=types.ModuleType(name)
    class FakeCoordinator:
        def __init__(self,hass,logger,**kwargs):self.hass=hass;self.data={}
        def async_set_updated_data(self,data):self.data=data
    sys.modules["homeassistant.core"].HomeAssistant=object
    sys.modules["homeassistant.helpers.update_coordinator"].DataUpdateCoordinator=FakeCoordinator
    def track(hass,cb,interval):
        hass.tracker=cb
        def unsub():hass.tracker=None
        return unsub
    sys.modules["homeassistant.helpers.event"].async_track_time_interval=track

class FakeHA:
    def __init__(self,td):
        self.config=types.SimpleNamespace(path=lambda *parts:str(Path(td).joinpath(*parts)))
        self.states={};self.tracker=None
        self.services=types.SimpleNamespace(async_call=self.forbidden)
    async def forbidden(self,*a,**kw):
        raise AssertionError("Physical service must never be called")
    async def async_add_executor_job(self,func,*args):return await asyncio.to_thread(func,*args)
    def async_create_task(self,coro,**kw):return asyncio.create_task(coro)

class AdapterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        install_fake_ha()
        self.Manager=importlib.import_module("adaptive_power_manager.manager").Manager
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.hass=FakeHA(self.tmp.name)
        self.mapping={k:f"sensor.synthetic_{k}" for k in readings(time.time())}
        self.entry=types.SimpleNamespace(data={"entities":self.mapping,"temperature_limit_c":95,"temperature_margin_c":2})
        self.manager=self.Manager(self.hass,self.entry)
        await self.manager.start()
    async def asyncTearDown(self):
        await self.manager.stop()
    def set_states(self,updates=None):
        for k,r in readings(time.time(),updates).items():
            self.hass.states[self.mapping[k]]=types.SimpleNamespace(state=str(r.value),attributes={"unit_of_measurement":r.unit},
                last_reported=datetime.fromtimestamp(r.reported,timezone.utc))
    async def test_real_state_mapping_and_observer(self):
        self.set_states();await self.manager._poll(None)
        self.assertEqual(self.manager.data["electric_fresh"],22)
        self.assertEqual(self.manager.data["thermal_fresh"],2)
        self.assertEqual(self.manager.data["live_calibration"],"locked")
        self.set_states({"slp3":10});await self.manager._poll(None)
        self.assertEqual(self.manager.data["stored_phase_samples"],1)
    async def test_simulation_cancel_and_no_physical_calls(self):
        self.assertTrue(await self.manager.start_simulation())
        self.assertFalse(await self.manager.start_simulation())
        await asyncio.sleep(.075)
        await self.manager.abort_simulation()
        await self.manager._sim_task
        self.assertEqual(self.manager.data["calibration_status"],"aborted")
        with sqlite3.connect(self.manager.db.calibration) as con:
            self.assertEqual(con.execute("select count(*) from current_live_curve").fetchone()[0],0)
    async def test_same_mapping_db_path_and_changed_mapping(self):
        other=self.Manager(self.hass,self.entry)
        self.assertEqual(other.db.path,self.manager.db.path)
        new=dict(self.mapping);new["wp1"]="sensor.different"
        entry=types.SimpleNamespace(data=dict(self.entry.data,entities=new))
        self.assertNotEqual(self.Manager(self.hass,entry).db.path,self.manager.db.path)

class PackageTests(unittest.TestCase):
    def test_metadata_and_translations(self):
        root=ROOT/"custom_components"/PACKAGE
        manifest=json.loads((root/"manifest.json").read_text())
        self.assertEqual(manifest["domain"],PACKAGE)
        self.assertTrue(manifest["config_flow"])
        self.assertEqual(manifest["version"],VERSION)
        for lang in ("de","en"):
            trans=json.loads((root/"translations"/f"{lang}.json").read_text())
            self.assertEqual(set(trans["config"]["step"]),{"user","phase2","phase3","context","reconfigure"})
            self.assertEqual(set(trans["entity"]["button"]),{"simulation_start","simulation_abort"})
        self.assertTrue((ROOT/"hacs.json").exists())
    def test_no_physical_service_path(self):
        self.assertFalse(LIVE_CALIBRATION_SUPPORTED)
        root=ROOT/"custom_components"/PACKAGE
        for p in root.glob("*.py"):
            text=p.read_text()
            self.assertNotIn(".services.async_call(",text,p.name)
            self.assertNotIn("number.set_value",text,p.name)
            self.assertNotIn("number/set_value",text,p.name)

if __name__=="__main__":unittest.main(verbosity=2)
