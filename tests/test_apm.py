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
import unittest.mock

ROOT=Path(__file__).resolve().parents[1]
PACKAGE="adaptive_power_manager"
pkg=types.ModuleType(PACKAGE)
pkg.__path__=[str(ROOT/"custom_components"/PACKAGE)]
sys.modules[PACKAGE]=pkg
from adaptive_power_manager.const import *
from adaptive_power_manager.telemetry import reading, preflight
from adaptive_power_manager.observer import Observer
from adaptive_power_manager.calibration import CalibrationPlanner, SimulatedPlant, Target, SETTLE_S, WINDOW_S
from adaptive_power_manager.calibration_runner import VirtualCalibrationRunner, VirtualPlant, VirtualFault, VirtualAbort, ZERO_ATTEMPTS
from adaptive_power_manager.calibration_core import COARSE, midpoint, assess_probe
from adaptive_power_manager.database import Database

def readings(now,updates=None,report=None,units=None,temperature_max_age=DEFAULT_TEMPERATURE_MAX_AGE):
    vals={}
    for p in PHASES:
        vals.update({f"{k}{p}":(v,u) for k,v,u in
                    [("slp",0,"%"),("ilp",0,"%"),("wp",0,"W"),("ap",0,"A"),
                     ("vp",230,"V"),("rp",0,"VAR"),("lfp",0,None)]})
    vals.update(freq=(50,"Hz"),bottom=(45,"°C"),top=(60,"°C"))
    return {k:reading(k,(updates or {}).get(k,v),(units or {}).get(k,u),
                     (report or {}).get(k,now),now,temperature_max_age=temperature_max_age)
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
        self.assertEqual(preflight(readings(121,report={"top":0}),95,2)[0],"temperature_invalid")
        self.assertEqual(preflight(readings(40,{"slp3":1}),95,2)[0],"not_zero")
        self.assertEqual(preflight(readings(40,units={"slp1":"W"}),95,2)[0],"telemetry_invalid")

    def test_temperature_freshness_separate_and_configurable(self):
        r=readings(46,report={"bottom":0,"top":0,"wp1":0})
        self.assertTrue(r["bottom"].fresh)
        self.assertTrue(r["top"].fresh)
        self.assertEqual(r["wp1"].status,"stale_report")
        self.assertEqual(readings(46,report={"top":0},temperature_max_age=30)["top"].status,"stale_report")
        self.assertTrue(readings(120,report={"top":0})["top"].fresh)
        self.assertFalse(readings(121,report={"top":0})["top"].fresh)
        self.assertTrue(reading("top",60,"°C",121,121,first_after=1).fresh)
        self.assertEqual(reading("top",60,"°C",0,1,first_after=.5).status,"waiting_for_report")
        self.assertEqual(preflight(readings(46,{"top":93},report={"top":0}),95,2)[0],"temperature_high")
        self.assertEqual(preflight(readings(46,{"top":"unavailable"}),95,2)[0],"temperature_invalid")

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
            db.end_simulation("r1",100,"completed","",planner.curves(),planner.quality())
            with sqlite3.connect(db.calibration) as con:
                self.assertEqual(con.execute("select count(*) from calibration_curves").fetchone()[0],3)
                self.assertEqual(con.execute("select count(*) from current_live_curve").fetchone()[0],0)
                self.assertEqual(con.execute("select mode,status from calibration_runs").fetchone(),("simulation","completed"))
                self.assertEqual(con.execute("select count(*) from calibration_points").fetchone()[0],123)
                self.assertEqual(json.loads(con.execute("select details_json from calibration_runs").fetchone()[0])["phases"]["1"]["status"],"checked")

    def _plan_curve(self, fn, error=10, budget=40, spread=0):
        """Use measured synthetic windows, not pre-populated interpolation data."""
        planner=CalibrationPlanner(error_w=error,refine_budget=budget)
        plant=SimulatedPlant()
        targets=[]
        while (target:=planner.next_target()) is not None:
            rows,command=plant.window(target,95,2)
            power=fn(target.phase,target.percentage)
            for i,r in enumerate(rows):
                normalized=power+(spread/2 if i%2 else -spread/2)
                r["wp"]=normalized*(r["vp"]/230)**2
                r["ap"]=max(0,power)/230
            planner.accept(target,rows,command)
            targets.append(target)
        return planner,targets

    def test_linear_steep_no_refinement(self):
        plan,targets=self._plan_curve(lambda p,x:200*x)
        self.assertEqual(len(targets),123)
        for q in plan.quality()["phases"].values():
            self.assertEqual((q["coarse"],q["check"],q["refine"],q["status"]),(21,20,0,"checked"))

    def test_measured_error_refines_any_range(self):
        # Phase-specific knee deliberately away from the top end.
        knees={1:12,2:37,3:82}
        plan,targets=self._plan_curve(lambda p,x: max(0,x-knees[p])*80,error=1)
        for p in PHASES:
            extra=[t.percentage for t in targets if t.phase==p and t.stage=="refine"]
            self.assertTrue(extra)
            self.assertTrue(all(abs(x-knees[p])<=5 for x in extra),extra)
            self.assertEqual(len({t.percentage for t in targets if t.phase==p}),
                             len([t for t in targets if t.phase==p]))
        self.assertEqual(set(plan.curves()),set(PHASES))

    def test_quiet_simulation_stops_early_and_tight_accuracy_refines(self):
        counts=[]
        for error in (10,1):
            planner=CalibrationPlanner(error_w=error)
            plant=SimulatedPlant();count=0
            while (target:=planner.next_target()) is not None:
                rows,command=plant.window(target,95,2)
                planner.accept(target,rows,command);count+=1
            counts.append(count)
            self.assertTrue(planner.done)
            self.assertEqual(set(planner.curves()),set(PHASES))
        self.assertEqual(counts[0],123)
        self.assertGreater(counts[1],counts[0])
        self.assertLessEqual(counts[1],243)

    def test_budget_and_resolution_reported_not_accuracy_guarantee(self):
        fn=lambda p,x: max(0,x-12.1)*90
        plan,_=self._plan_curve(fn,error=1,budget=0)
        self.assertTrue(all(q["budget_limited"]>0 and q["status"]=="limited"
                            for q in plan.quality()["phases"].values()))
        plan,_=self._plan_curve(fn,error=1)
        self.assertTrue(all(q["resolution_limited"]>0 and q["status"]=="limited"
                            for q in plan.quality()["phases"].values()))
        self.assertIsNone(midpoint(1,1.5))
        self.assertEqual(midpoint(0,5),2.5)

    def test_variability_allowance_and_report(self):
        lo=dict(target=0,normalized_w=0,spread_w=8)
        hi=dict(target=5,normalized_w=100,spread_w=8)
        mid=dict(target=2.5,normalized_w=55,spread_w=8)
        check=assess_probe(lo,mid,hi,1)
        self.assertEqual(check["residual_w"],5)
        self.assertEqual(check["effective_error_w"],8)
        self.assertFalse(check["exceeds_tolerance"])
        self.assertTrue(check["noise_limited"])
        plan,_=self._plan_curve(lambda p,x:20*x,error=1,spread=8)
        self.assertTrue(all(q["noise_limited"]==20 and q["refine"]==0 and q["status"]=="limited"
                            for q in plan.quality()["phases"].values()))

    def test_old_db_migrates_preserving_rows(self):
        with tempfile.TemporaryDirectory() as td:
            db=Database(td)
            with sqlite3.connect(db.calibration) as con:
                con.execute("""CREATE TABLE calibration_runs (
                    id TEXT PRIMARY KEY,started_utc TEXT NOT NULL,ended_utc TEXT,
                    mode TEXT NOT NULL,status TEXT NOT NULL,reason TEXT)""")
                con.execute("INSERT INTO calibration_runs VALUES('old','start','end','simulation','completed','')")
            db.initialize();db.initialize()
            db.begin_simulation("new",0,{"version":VERSION})
            db.end_simulation("new",1,"aborted",details={"quality":{"status":"incomplete"}})
            with sqlite3.connect(db.calibration) as con:
                self.assertEqual(con.execute("select status,details_json from calibration_runs where id='old'").fetchone(),("completed","{}"))
                self.assertEqual(json.loads(con.execute("select details_json from calibration_runs where id='new'").fetchone()[0]),{"quality":{"status":"incomplete"}})
                self.assertEqual(con.execute("pragma quick_check").fetchone()[0],"ok")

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

class VirtualRunnerTests(unittest.TestCase):
    def test_normal_point_zero_feedback_settle_and_window(self):
        runner=VirtualCalibrationRunner(95,2)
        rows,command,details=runner.measure(Target(2,50,"coarse"),lambda:False)
        self.assertEqual(len(rows),WINDOW_S+1)
        self.assertEqual(details["feedback_confirmed_t"],command+1)
        self.assertEqual(rows[0]["t"]-details["feedback_confirmed_t"],SETTLE_S)
        self.assertEqual(rows[-1]["t"]-rows[0]["t"],WINDOW_S)
        self.assertTrue(all(r["slp"]==50 and r["ilp"]==50 and r["mode"]=="simulation" for r in rows))
        self.assertEqual(details["shutdown"]["status"],"confirmed")
        self.assertEqual(runner.plant.levels,{1:0,2:0,3:0})
        commands=runner.plant.commands
        self.assertEqual([(p,v) for _,p,v in commands[:3]],[(1,0),(2,0),(3,0)])
        self.assertEqual([(p,v) for _,p,v in commands if v>0],[(2,50)])
        self.assertEqual([(p,v) for _,p,v in commands[-3:]],[(1,0),(2,0),(3,0)])

    def test_manual_abort_during_virtual_measurement(self):
        runner=VirtualCalibrationRunner(95,2)
        with self.assertRaises(VirtualAbort):
            runner.measure(Target(1,50,"coarse"),lambda:runner.plant.clock>=25)
        self.assertTrue(runner.shutdown())
        self.assertFalse(any(runner.plant.levels.values()))

    def test_overtemperature_detected_during_window_and_off_confirmed(self):
        runner=VirtualCalibrationRunner(95,2,"overtemperature")
        with self.assertRaisesRegex(VirtualFault,"overtemperature"):
            runner.measure(Target(1,50,"coarse"),lambda:False)
        self.assertTrue(runner.plant.fault_injected)
        self.assertTrue(runner.shutdown())
        self.assertFalse(any(runner.plant.levels.values()))

    def test_communication_loss_during_window_never_false_off_confirmation(self):
        runner=VirtualCalibrationRunner(95,2,"communication_loss")
        with self.assertRaisesRegex(VirtualFault,"communication_loss"):
            runner.measure(Target(3,50,"coarse"),lambda:False)
        start=len(runner.plant.commands)
        self.assertFalse(runner.shutdown())
        self.assertEqual(runner.shutdown_result["status"],"unconfirmed")
        # Every zero command is still attempted, even if preceding commands fail.
        self.assertEqual([(p,v) for _,p,v in runner.plant.commands[start:]],
                         [(p,0) for _ in range(ZERO_ATTEMPTS) for p in PHASES])
        self.assertEqual(runner.plant.levels[3],50) # virtual loss demonstrated, not claimed safe

    def test_feedback_timeout_and_cleanup(self):
        class NoFeedback(VirtualPlant):
            def sample(self):
                rows=super().sample()
                for r in rows.values(): r["ilp"]=0
                return rows
        runner=VirtualCalibrationRunner(95,2,fixture=NoFeedback())
        with self.assertRaisesRegex(VirtualFault,"feedback_timeout"):
            runner.measure(Target(1,50,"coarse"),lambda:False)
        self.assertTrue(runner.shutdown())
        self.assertFalse(any(runner.plant.levels.values()))

    def test_unexpected_phase_and_limit_abort(self):
        class UnexpectedPhase(VirtualPlant):
            def sample(self):
                rows=super().sample()
                if self.levels[1]>0: rows[2]["slp"]=1
                return rows
        class ExcessPower(VirtualPlant):
            def sample(self):
                rows=super().sample()
                if self.levels[1]>0: rows[1]["wp"]=9999
                return rows
        for fixture,code in ((UnexpectedPhase(),"unexpected_active_phase"),
                             (ExcessPower(),"virtual_electrical_limit")):
            runner=VirtualCalibrationRunner(95,2,fixture=fixture)
            with self.assertRaisesRegex(VirtualFault,code):
                runner.measure(Target(1,50,"coarse"),lambda:False)
            self.assertTrue(runner.shutdown())

    def test_repeated_zero_evidence_is_not_confirmation(self):
        class OldReports(VirtualPlant):
            def sample(self):
                rows=super().sample()
                for r in rows.values():
                    r["reports"]={k:1 for k in r["reports"]}
                return rows
        runner=VirtualCalibrationRunner(95,2,fixture=OldReports())
        with self.assertRaisesRegex(VirtualFault,"shutdown_unconfirmed"):
            runner.measure(Target(1,50,"coarse"),lambda:False)
        self.assertFalse(any(v>0 for _,_,v in runner.plant.commands))

    def test_stuck_virtual_output_never_confirmation(self):
        class StuckOutput(VirtualPlant):
            def command(self,p,value):
                if value==0 and self.levels[p]>0:
                    self.commands.append((self.clock,p,value))
                    return self.clock
                return super().command(p,value)
        runner=VirtualCalibrationRunner(95,2,fixture=StuckOutput())
        with self.assertRaisesRegex(VirtualFault,"shutdown_unconfirmed"):
            runner.measure(Target(1,50,"coarse"),lambda:False)
        self.assertFalse(runner.shutdown())
        self.assertEqual(runner.plant.levels[1],50)
        self.assertEqual(runner.shutdown_result["status"],"unconfirmed")

    def test_invalid_temperature_report_blocks_before_command(self):
        class NoTempReport(VirtualPlant):
            def sample(self):
                rows=super().sample()
                rows[1]["reports"]["top"]=-100
                return rows
        runner=VirtualCalibrationRunner(95,2,fixture=NoTempReport())
        with self.assertRaisesRegex(VirtualFault,"stale_or_invalid_temperature"):
            runner.measure(Target(1,50,"coarse"),lambda:False)
        self.assertFalse(any(v>0 for _,_,v in runner.plant.commands))
        self.assertTrue(runner.shutdown())

    def test_database_rejects_nonvirtual_points_and_unconfirmed_completion(self):
        with tempfile.TemporaryDirectory() as td:
            db=Database(td);db.initialize();db.begin_simulation("r",0)
            with self.assertRaises(ValueError):
                db.simulation_point("r",1,"coarse",0,{},[{"mode":"live"}])
            with self.assertRaises(ValueError):
                db.end_simulation("r",1,"completed",curves={1:[],2:[],3:[]},
                                  details={"virtual_safety":{"shutdown":{"status":"unconfirmed"}}})
            db.end_simulation("r",2,"failed")
            db.begin_simulation("new",3,{"virtual_safety":{"shutdown":{"status":"not_checked"}}})
            with self.assertRaises(ValueError):
                db.end_simulation("new",4,"completed",curves={1:[],2:[],3:[]})
            db.end_simulation("new",5,"failed")
            with sqlite3.connect(db.calibration) as c:
                self.assertEqual(c.execute("select count(*) from calibration_points").fetchone()[0],0)
                self.assertEqual(c.execute("select count(*) from calibration_curves").fetchone()[0],0)
                self.assertEqual(c.execute("select count(*) from current_live_curve").fetchone()[0],0)

def install_fake_ha():
    # Minimal API boundaries only; not a claim about actual Home Assistant execution.
    for name in ("homeassistant","homeassistant.core","homeassistant.helpers",
                 "homeassistant.helpers.event","homeassistant.helpers.update_coordinator"):
        sys.modules[name]=types.ModuleType(name)
    class FakeCoordinator:
        def __init__(self,hass,logger,**kwargs):self.hass=hass;self.data={}
        def async_set_updated_data(self,data):self.data=data
    sys.modules["homeassistant.core"].HomeAssistant=object
    sys.modules["homeassistant.core"].callback=lambda f:f
    sys.modules["homeassistant.helpers.update_coordinator"].DataUpdateCoordinator=FakeCoordinator
    def track(hass,cb,interval):
        hass.tracker=cb
        def unsub():hass.tracker=None
        return unsub
    sys.modules["homeassistant.helpers.event"].async_track_time_interval=track
    def track_state(kind):
        def register(hass,entities,cb):
            hass.cadence_callbacks[kind]=(tuple(entities),cb)
            return lambda:hass.cadence_callbacks.pop(kind,None)
        return register
    sys.modules["homeassistant.helpers.event"].async_track_state_change_event=track_state("changed")
    sys.modules["homeassistant.helpers.event"].async_track_state_report_event=track_state("reported")

class FakeHA:
    def __init__(self,td):
        self.config=types.SimpleNamespace(path=lambda *parts:str(Path(td).joinpath(*parts)))
        self.states={};self.tracker=None;self.cadence_callbacks={}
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
    async def test_offline_analysis_does_not_change_live_guard_or_curves(self):
        # FakeHA rejects every actuator call. All offline buttons are allowed
        # while live calibration is locked without arming/unlocking anything.
        before=self.manager.live.data().copy()
        self.assertTrue(await self.manager.run_drift_analysis("history"))
        self.assertEqual(self.manager.data["drift_analysis"]["history"]["status"],"no_data")
        self.assertTrue(await self.manager.run_drift_analysis("simulation"))
        self.assertEqual(self.manager.data["drift_analysis"]["simulation"]["status"],"completed")
        self.assertTrue(await self.manager.run_drift_analysis("feedback"))
        result=self.manager.data["drift_analysis"]["feedback"]
        self.assertEqual(result["status"],"completed")
        self.assertTrue(result["summary"]["fault_tests_passed"])
        self.assertTrue(await self.manager.run_drift_analysis("cascade"))
        cascade=self.manager.data["drift_analysis"]["cascade"]
        self.assertEqual(cascade["status"],"completed")
        self.assertEqual(cascade["summary"]["start_sequence"],[1,2,3,1])
        self.assertEqual(self.manager.shadow.cascade.lead,1)
        self.assertEqual(self.manager.live.data(),before)
        with sqlite3.connect(self.manager.db.calibration) as con:
            self.assertEqual(con.execute("select count(*) from calibration_runs").fetchone()[0],0)
            self.assertEqual(con.execute("select count(*) from current_live_curve").fetchone()[0],0)
        with sqlite3.connect(self.manager.db.observer) as con:
            reports={k:json.loads(v) for k,v in con.execute(
                "select event_type,details_json from observer_runs where event_type in "
                "('historical_drift_analysis','virtual_drift_analysis','virtual_feedback_test','virtual_cascade_test')")}
            self.assertEqual(reports["historical_drift_analysis"]["status"],"no_data")
            self.assertFalse(reports["virtual_drift_analysis"]["eligible_for_live_curve"])
            self.assertFalse(reports["virtual_feedback_test"]["eligible_for_live_control"])
            self.assertFalse(reports["virtual_feedback_test"]["eligible_for_live_curve"])
            self.assertEqual(reports["virtual_feedback_test"]["mode"],"synthetic_only")
            self.assertFalse(reports["virtual_cascade_test"]["eligible_for_live_control"])
            self.assertEqual(reports["virtual_cascade_test"]["summary"]["next_lead"],2)
    async def test_grid_history_reads_recorder_only_and_keeps_rotation_live_guard_untouched(self):
        from adaptive_power_manager.grid_history import EVENT
        from adaptive_power_manager.cascade import ROTATION_EVENT
        from adaptive_power_manager.shadow import restore_rotation
        await self.manager._db(self.manager.db.observer_event,time.time(),ROTATION_EVENT,
            {"previous_lead":1,"next_lead":2,"rotation_count":1})
        await self.manager.shadow.restore(self.manager)
        self.entry.options={"shadow_enabled":False,"grid_entity":"sensor.grid_power",
            "grid_sign":"export_negative","reserve_entity":"input_number.reserve",
            "history_hours":1,"history_offset_hours":24,"history_hold_s":10,"zero_wait_s":2}
        helper=types.SimpleNamespace(state="50",attributes={"unit_of_measurement":"W"})
        self.hass.states["input_number.reserve"]=helper
        before=self.manager.live.data().copy()
        calls=[]
        fake_recorder=types.ModuleType("homeassistant.components.recorder")
        fake_history=types.SimpleNamespace()
        def get_significant_states(hass,start,end,**kw):
            self.assertEqual(kw["entity_ids"],["sensor.grid_power"])
            self.assertFalse(kw["include_start_time_state"])
            self.assertFalse(kw["significant_changes_only"])
            self.assertFalse(kw["no_attributes"])
            calls.append((start,end))
            t0=int(start.timestamp())+1
            return {"sensor.grid_power":[types.SimpleNamespace(
                last_updated=datetime.fromtimestamp(t0+t,timezone.utc),
                state="-1500" if t<60 else "0",
                attributes={"unit_of_measurement":"W"}) for t in range(180)]}
        fake_history.get_significant_states=get_significant_states
        fake_recorder.history=fake_history
        fake_recorder.get_instance=lambda hass:types.SimpleNamespace(async_add_executor_job=hass.async_add_executor_job)
        with unittest.mock.patch.dict(sys.modules,{"homeassistant.components.recorder":fake_recorder}):
            self.assertTrue(await self.manager.run_drift_analysis("grid_history"))
        result=self.manager.data["drift_analysis"]["grid_history"]
        self.assertEqual(result["status"],"limited")
        self.assertEqual(result["summary"]["current_reserve_w"],50.)
        self.assertEqual(result["summary"]["initial_virtual_lead"],1)
        self.assertEqual(result["summary"]["grid_sign"],"export_negative")
        self.assertGreater(result["summary"]["variants"]["fast"]["modeled_capture_wh"],0.)
        self.assertEqual(result["summary"]["variants"]["fast"]["rotations"],1)
        self.assertEqual(len(calls),1)
        self.assertAlmostEqual(calls[0][1].timestamp(),time.time()-86400-60,delta=5.)
        self.assertEqual(helper.state,"50")
        self.assertEqual(self.manager.live.data(),before)
        self.assertEqual(self.manager.shadow.cascade.lead,2)
        self.assertEqual(await self.manager._db(restore_rotation,self.manager.db),(2,1))
        with sqlite3.connect(self.manager.db.observer) as con:
            d=json.loads(con.execute("select details_json from observer_runs where event_type=?",(EVENT,)).fetchone()[0])
            self.assertFalse(d["eligible_for_live_control"])
            self.assertFalse(d["eligible_for_live_curve"])
            self.assertEqual(d["mode"],"historical_grid_replay")
            self.assertEqual(con.execute("select count(*) from observer_runs where event_type=?",(ROTATION_EVENT,)).fetchone()[0],1)
        with sqlite3.connect(self.manager.db.calibration) as con:
            self.assertEqual(con.execute("select count(*) from calibration_runs").fetchone()[0],0)
            self.assertEqual(con.execute("select count(*) from current_live_curve").fetchone()[0],0)

    async def test_grid_history_expected_error_is_visible_and_recorded(self):
        from adaptive_power_manager.grid_history import EVENT
        self.entry.options={}
        self.assertFalse(await self.manager.run_drift_analysis("grid_history"))
        self.assertEqual(self.manager.data["drift_analysis"]["grid_history"]["error"],"history_grid_not_configured")
        with sqlite3.connect(self.manager.db.observer) as con:
            d=json.loads(con.execute("select details_json from observer_runs where event_type=?",(EVENT,)).fetchone()[0])
            self.assertEqual(d["status"],"failed")
            self.assertEqual(d["error"],"history_grid_not_configured")

    async def test_split_shadow_uses_net_and_blocks_invalid_or_regressed_component(self):
        from adaptive_power_manager.telemetry import preflight
        from adaptive_power_manager.shadow import restore_rotation
        before=self.manager.live.data().copy()
        self.entry.options={"shadow_enabled":True,"grid_entity":"sensor.export",
            "grid_import_entity":"sensor.import","grid_sign":"export_positive",
            "reserve_entity":"input_number.reserve","zero_wait_s":2}
        self.hass.states["input_number.reserve"]=types.SimpleNamespace(
            state="50",attributes={"unit_of_measurement":"W"})
        base=time.time()+2
        async def tick(t,exp,imp,import_stamp=None):
            wall=base+t
            rd=readings(wall)
            self.manager._preflight,_=preflight(rd,95,2)
            self.manager._status="monitoring"
            for entity,value,ts in (("sensor.export",exp,wall),
                    ("sensor.import",imp,wall if import_stamp is None else base+import_stamp)):
                if value is None:
                    self.hass.states.pop(entity,None)
                else:
                    self.hass.states[entity]=types.SimpleNamespace(state=str(value),
                        attributes={"unit_of_measurement":"W"},last_reported=datetime.fromtimestamp(ts,timezone.utc))
            await self.manager.shadow.update(self.manager,rd,wall,float(t))
            return self.manager.shadow.summary
        r=await tick(0,1000,300)
        self.assertEqual((r["grid_net_w"],r["grid_feed_in_w"],r["grid_import_w"],r["usable_surplus_w"]),(700.,1000.,300.,650.))
        for t in range(1,35):
            r=await tick(t,1000,300)
        self.assertTrue(r["cycle_heated"])
        r=await tick(35,0,None)
        self.assertEqual(self.manager.shadow.status,"waiting_for_data")
        self.assertEqual(r["reason"],"grid_import_report_invalid_or_stale")
        self.assertIsNone(r["grid_net_w"])
        self.assertFalse(r["cycle_heated"])
        for t in range(36,60):
            r=await tick(t,0,500)
        self.assertEqual(r["grid_net_w"],-500.)
        self.assertEqual(r["usable_surplus_w"],0.)
        self.assertGreater(r["interval_energy"]["recorded_net_import_wh"],0.)
        self.assertEqual(r["modeled_total_net_import_w"],500.)
        r=await tick(60,600,0,import_stamp=58)
        self.assertEqual(r["reason"],"grid_report_regressed")
        r=await tick(61,600,0,import_stamp=40)
        self.assertEqual(r["reason"],"grid_import_report_invalid_or_stale")
        r=await tick(62,600,-1)
        self.assertEqual(r["reason"],"grid_import_report_invalid_or_stale")
        self.assertEqual(await self.manager._db(restore_rotation,self.manager.db),(1,0))
        self.assertEqual(self.manager.live.data(),before)

    async def test_split_recorder_search_and_manual_replay_no_actuation(self):
        from adaptive_power_manager.grid_history import EVENT as REPLAY_EVENT
        from adaptive_power_manager.grid_search import EVENT as SEARCH_EVENT
        from adaptive_power_manager.shadow import restore_rotation
        self.entry.options={"shadow_enabled":False,"grid_entity":"sensor.export",
            "grid_import_entity":"sensor.import","grid_sign":"export_positive",
            "reserve_entity":"input_number.reserve","history_scan_days":1,"history_hours":1}
        helper=types.SimpleNamespace(state="50",attributes={"unit_of_measurement":"W"})
        self.hass.states["input_number.reserve"]=helper
        before=self.manager.live.data().copy()
        calls=[]
        fake_recorder=types.ModuleType("homeassistant.components.recorder")
        def get_significant_states(hass,start,end,**kw):
            entity=kw["entity_ids"][0]
            self.assertIn(entity,("sensor.export","sensor.import"))
            self.assertFalse(kw["include_start_time_state"])
            calls.append(entity)
            t0=int(start.timestamp())+1
            return {entity:[types.SimpleNamespace(
                last_updated=datetime.fromtimestamp(t0+t,timezone.utc),
                state=str((1500 if t<60 else 0) if entity=="sensor.export" else (100 if t<60 else 300)),
                attributes={"unit_of_measurement":"W"}) for t in range(180)]}
        fake_recorder.history=types.SimpleNamespace(get_significant_states=get_significant_states)
        fake_recorder.get_instance=lambda hass:types.SimpleNamespace(async_add_executor_job=hass.async_add_executor_job)
        with unittest.mock.patch.dict(sys.modules,{"homeassistant.components.recorder":fake_recorder}):
            self.assertTrue(await self.manager.run_drift_analysis("grid_history"))
            self.assertTrue(self.manager.start_grid_search())
            self.assertFalse(self.manager.start_grid_search())
            self.assertTrue(await self.manager._grid_search_task)
        history=self.manager.data["drift_analysis"]["grid_history"]["summary"]
        self.assertEqual(history["grid_source_mode"],"split_export_import")
        self.assertEqual(history["max_reference_export_w"],1400.)
        self.assertEqual(history["min_reference_export_w"],-300.)
        self.assertGreater(history["reference_negative_seconds"],0)
        search=self.manager.data["drift_analysis"]["grid_search"]
        self.assertEqual(search["status"],"limited")
        self.assertEqual(search["summary"]["windows_scanned"],24)
        self.assertEqual(search["summary"]["synthetic_basis"],"paired_net")
        self.assertEqual(set(search["summary"]["synthetic_profiles"]),{"smooth","cloud_steps"})
        self.assertEqual(calls.count("sensor.export"),5)
        self.assertEqual(calls.count("sensor.import"),5)
        self.assertEqual(helper.state,"50")
        self.assertEqual(self.manager.live.data(),before)
        self.assertEqual(await self.manager._db(restore_rotation,self.manager.db),(1,0))
        with sqlite3.connect(self.manager.db.observer) as con:
            for event in (REPLAY_EVENT,SEARCH_EVENT):
                d=json.loads(con.execute("select details_json from observer_runs where event_type=?",(event,)).fetchone()[0])
                self.assertFalse(d["eligible_for_live_control"])
                self.assertFalse(d["eligible_for_live_curve"])
        with sqlite3.connect(self.manager.db.calibration) as con:
            self.assertEqual(con.execute("select count(*) from calibration_runs").fetchone()[0],0)
            self.assertEqual(con.execute("select count(*) from current_live_curve").fetchone()[0],0)

    async def test_grid_cadence_collects_without_shadow_enabled_and_persists(self):
        from adaptive_power_manager.grid_cadence import EVENT
        self.entry.options={"grid_entity":"sensor.export","grid_import_entity":"sensor.import",
                            "grid_sign":"export_positive","shadow_enabled":False}
        before=self.manager.live.data().copy()
        await self.manager._poll(None)
        self.assertEqual(self.manager.grid_cadence.tracker.source_mode,"ha_events")
        self.assertEqual(self.hass.cadence_callbacks["changed"][0],("sensor.export","sensor.import"))
        start=self.manager.grid_cadence.tracker.start
        for i in range(35):
            t=start+1+i*5.2
            for kind,entity,stamp,value in (("reported","sensor.export",t,0),("changed","sensor.import",t+.01,150)):
                d=datetime.fromtimestamp(stamp,timezone.utc)
                state=types.SimpleNamespace(last_reported=d,last_updated=d,state=str(value),
                                            attributes={"unit_of_measurement":"W"})
                event=types.SimpleNamespace(data={"entity_id":entity,"new_state":state,"last_reported":d})
                with unittest.mock.patch("adaptive_power_manager.grid_cadence.time.time",return_value=stamp+.02):
                    self.hass.cadence_callbacks[kind][1](event)
        snap=await self.manager.grid_cadence.publish_if_due(self.manager,t+.1,time.monotonic(),force=True)
        self.assertEqual(snap["status"],"ready")
        self.assertEqual(snap["channels"]["feed_in"]["unchanged_report_events"],35)
        self.assertEqual(snap["paired_progress"]["median_s"],5.2)
        self.assertEqual(self.manager.shadow.status,"disabled")
        self.assertEqual(self.manager.live.data(),before)
        with sqlite3.connect(self.manager.db.observer) as con:
            d=json.loads(con.execute("select details_json from observer_runs where event_type=? order by id desc limit 1",(EVENT,)).fetchone()[0])
            self.assertEqual(d["status"],"ready")
            self.assertFalse(d["eligible_for_live_control"])
        await self.manager.stop()
        self.assertEqual(self.hass.cadence_callbacks,{})
        with sqlite3.connect(self.manager.db.calibration) as con:
            self.assertEqual(con.execute("select count(*) from current_live_curve").fetchone()[0],0)

    async def test_optimization_background_is_read_only(self):
        from adaptive_power_manager.strategy_optimization import (EVENT, Case, synthetic_reference)
        from adaptive_power_manager.shadow import restore_rotation
        before=self.manager.live.data().copy()
        self.entry.options={"grid_entity":"sensor.grid_power","grid_sign":"export_positive",
                            "reserve_entity":"input_number.reserve"}
        helper=types.SimpleNamespace(state="50",attributes={"unit_of_measurement":"W"})
        self.hass.states["input_number.reserve"]=helper
        small=synthetic_reference([0.]*5+[1000.]*45+[0.]*35)
        cases=[Case("training","tuning","synthetic",small),Case("testing","validation","synthetic",small,2,4)]
        with unittest.mock.patch("adaptive_power_manager.strategy_cadence.comparison_cases",return_value=cases), \
             unittest.mock.patch("adaptive_power_manager.strategy_cadence._cadence_cases",return_value=[]):
            self.assertTrue(self.manager.start_grid_search("optimization"))
            self.assertFalse(self.manager.start_grid_search("optimization"))
            self.assertTrue(await self.manager._grid_search_task)
        out=self.manager.data["drift_analysis"]["optimization"]
        self.assertEqual(out["status"],"limited")
        self.assertEqual(out["summary"]["candidate_count"],18)
        self.assertEqual(out["summary"]["algorithm_version"],"0.3.13")
        self.assertEqual(out["summary"]["reserve_w"],50)
        self.assertEqual(out["summary"]["history_status"],"no_previous_search")
        self.assertEqual(helper.state,"50")
        self.assertEqual(self.manager.live.data(),before)
        self.assertEqual(await self.manager._db(restore_rotation,self.manager.db),(1,0))
        with sqlite3.connect(self.manager.db.observer) as con:
            d=json.loads(con.execute("select details_json from observer_runs where event_type=?",(EVENT,)).fetchone()[0])
            self.assertFalse(d["eligible_for_live_control"] or d["eligible_for_live_curve"])
        with sqlite3.connect(self.manager.db.calibration) as con:
            self.assertEqual(con.execute("select count(*) from calibration_runs").fetchone()[0],0)
            self.assertEqual(con.execute("select count(*) from current_live_curve").fetchone()[0],0)

    async def test_closed_loop_background_is_read_only(self):
        from adaptive_power_manager.closed_loop import EVENT, Scenario
        from adaptive_power_manager.shadow import restore_rotation
        before=self.manager.live.data().copy()
        self.entry.options={"grid_entity":"sensor.grid_power","grid_sign":"export_positive",
                            "grid_import_entity":"sensor.grid_import","reserve_entity":"input_number.reserve"}
        helper=types.SimpleNamespace(state="50",attributes={"unit_of_measurement":"W"})
        self.hass.states["input_number.reserve"]=helper
        case=Scenario("small",tuple([0.]*5+[1000.]*25+[0.]*40))
        with unittest.mock.patch("adaptive_power_manager.closed_loop.scenarios",return_value=(case,)):
            self.assertTrue(self.manager.start_grid_search("closed_loop"))
            self.assertFalse(self.manager.start_grid_search("closed_loop"))
            self.assertTrue(await self.manager._grid_search_task)
        out=self.manager.data["drift_analysis"]["closed_loop"]
        self.assertEqual(out["status"],"limited")
        self.assertEqual(out["summary"]["algorithm_version"],"0.3.14")
        self.assertEqual(out["summary"]["reserve_w"],50)
        self.assertEqual(helper.state,"50")
        self.assertEqual(self.manager.live.data(),before)
        self.assertEqual(await self.manager._db(restore_rotation,self.manager.db),(1,0))
        with sqlite3.connect(self.manager.db.observer) as con:
            d=json.loads(con.execute("select details_json from observer_runs where event_type=?",(EVENT,)).fetchone()[0])
            self.assertFalse(d["eligible_for_live_control"] or d["eligible_for_live_curve"])
            self.assertTrue(d["summary"]["invariant_ok"])
        with sqlite3.connect(self.manager.db.calibration) as con:
            self.assertEqual(con.execute("select count(*) from calibration_runs").fetchone()[0],0)
            self.assertEqual(con.execute("select count(*) from current_live_curve").fetchone()[0],0)

    async def test_response_quality_background_is_read_only(self):
        from adaptive_power_manager.response_comparison import EVENT, Scenario
        from adaptive_power_manager.shadow import restore_rotation
        before=self.manager.live.data().copy()
        self.entry.options={"grid_entity":"sensor.grid_power","grid_sign":"export_positive",
                            "grid_import_entity":"sensor.grid_import","reserve_entity":"input_number.reserve"}
        helper=types.SimpleNamespace(state="50",attributes={"unit_of_measurement":"W"})
        self.hass.states["input_number.reserve"]=helper
        case=Scenario("small",tuple([0.]*5+[1000.]*22+[0.]*25))
        with unittest.mock.patch("adaptive_power_manager.response_comparison.quality_cases",return_value=(case,)):
            self.assertTrue(self.manager.start_grid_search("response_quality"))
            self.assertFalse(self.manager.start_grid_search("response_quality"))
            self.assertTrue(await self.manager._grid_search_task)
        out=self.manager.data["drift_analysis"]["response_quality"]
        self.assertEqual(out["status"],"limited")
        self.assertEqual(out["summary"]["algorithm_version"],"0.3.15")
        self.assertEqual(out["summary"]["reserve_w"],50)
        self.assertEqual(helper.state,"50")
        self.assertEqual(self.manager.live.data(),before)
        self.assertEqual(await self.manager._db(restore_rotation,self.manager.db),(1,0))
        with sqlite3.connect(self.manager.db.observer) as con:
            d=json.loads(con.execute("select details_json from observer_runs where event_type=?",(EVENT,)).fetchone()[0])
            self.assertFalse(d["eligible_for_live_control"] or d["eligible_for_live_curve"])
            self.assertTrue(d["summary"]["invariant_ok"])
        with sqlite3.connect(self.manager.db.calibration) as con:
            self.assertEqual(con.execute("select count(*) from calibration_runs").fetchone()[0],0)
            self.assertEqual(con.execute("select count(*) from current_live_curve").fetchone()[0],0)

    async def test_hardware_response_background_is_read_only(self):
        from adaptive_power_manager.hardware_pv_response import EVENT
        before=self.manager.live.data().copy()
        self.assertTrue(self.manager.start_grid_search("hardware_response"))
        self.assertFalse(self.manager.start_grid_search("hardware_response"))
        self.assertTrue(await self.manager._grid_search_task)
        out=self.manager.data["drift_analysis"]["hardware_response"]
        self.assertEqual(out["status"],"no_data")
        self.assertEqual(self.manager.live.data(),before)
        with sqlite3.connect(self.manager.db.observer) as con:
            d=json.loads(con.execute("select details_json from observer_runs where event_type=?",(EVENT,)).fetchone()[0])
            self.assertTrue(d["no_hardware_commands"])
            self.assertFalse(d["eligible_for_live_control"] or d["eligible_for_live_curve"])
        with sqlite3.connect(self.manager.db.calibration) as con:
            self.assertEqual(con.execute("select count(*) from current_live_curve").fetchone()[0],0)

    async def test_hardware_cascade_background_is_read_only(self):
        from adaptive_power_manager.hardware_pv_cascade import EVENT
        before=self.manager.live.data().copy()
        self.assertTrue(self.manager.start_grid_search("hardware_cascade"))
        self.assertFalse(self.manager.start_grid_search("hardware_cascade"))
        self.assertTrue(await self.manager._grid_search_task)
        out=self.manager.data["drift_analysis"]["hardware_cascade"]
        self.assertEqual(out["status"],"no_data")
        self.assertEqual(self.manager.live.data(),before)
        with sqlite3.connect(self.manager.db.observer) as con:
            d=json.loads(con.execute("select details_json from observer_runs where event_type=?",(EVENT,)).fetchone()[0])
            self.assertTrue(d["no_hardware_commands"])
            self.assertFalse(d["eligible_for_live_control"] or d["eligible_for_live_curve"])
        with sqlite3.connect(self.manager.db.calibration) as con:
            self.assertEqual(con.execute("select count(*) from current_live_curve").fetchone()[0],0)

    async def test_dynamic_cascade_optimization_background_is_read_only(self):
        from adaptive_power_manager.hardware_pv_cascade_optimization import EVENT
        before=self.manager.live.data().copy()
        self.assertTrue(self.manager.start_grid_search("hardware_cascade_optimization"))
        self.assertFalse(self.manager.start_grid_search("hardware_cascade_optimization"))
        self.assertTrue(await self.manager._grid_search_task)
        out=self.manager.data["drift_analysis"]["hardware_cascade_optimization"]
        self.assertEqual(out["status"],"no_data")
        self.assertEqual(self.manager.live.data(),before)
        with sqlite3.connect(self.manager.db.observer) as con:
            d=json.loads(con.execute("select details_json from observer_runs where event_type=?",(EVENT,)).fetchone()[0])
            self.assertTrue(d["no_hardware_commands"])
            self.assertFalse(d["eligible_for_live_control"] or d["eligible_for_live_curve"])
        with sqlite3.connect(self.manager.db.calibration) as con:
            self.assertEqual(con.execute("select count(*) from current_live_curve").fetchone()[0],0)

    async def test_hardware_reductions_background_is_read_only(self):
        from adaptive_power_manager.hardware_pv_reductions import EVENT
        before=self.manager.live.data().copy()
        self.assertTrue(self.manager.start_grid_search("hardware_reductions"))
        self.assertFalse(self.manager.start_grid_search("hardware_reductions"))
        self.assertTrue(await self.manager._grid_search_task)
        out=self.manager.data["drift_analysis"]["hardware_reductions"]
        self.assertEqual(out["status"],"no_data")
        self.assertEqual(self.manager.live.data(),before)
        with sqlite3.connect(self.manager.db.observer) as con:
            d=json.loads(con.execute("select details_json from observer_runs where event_type=?",(EVENT,)).fetchone()[0])
            self.assertTrue(d["no_hardware_commands"])
            self.assertFalse(d["eligible_for_live_control"] or d["eligible_for_live_curve"])
        with sqlite3.connect(self.manager.db.calibration) as con:
            self.assertEqual(con.execute("select count(*) from current_live_curve").fetchone()[0],0)

    async def test_hardware_dynamics_background_is_read_only(self):
        from adaptive_power_manager.hardware_pv_dynamics import EVENT
        before=self.manager.live.data().copy()
        self.assertTrue(self.manager.start_grid_search("hardware_dynamics"))
        task=self.manager._grid_search_task
        self.assertIsNotNone(task)
        self.assertFalse(self.manager.start_grid_search("hardware_dynamics"))
        self.assertTrue(await task)
        info=self.manager.data["drift_analysis"]["hardware_dynamics"]
        self.assertEqual(info["status"],"no_data")
        self.assertEqual(self.manager.live.data(),before)
        with sqlite3.connect(self.manager.db.observer) as con:
            d=json.loads(con.execute("select details_json from observer_runs where event_type=?",(EVENT,)).fetchone()[0])
            self.assertTrue(d["no_hardware_commands"])
            self.assertFalse(d["eligible_for_live_control"] or d["eligible_for_live_curve"])
        with sqlite3.connect(self.manager.db.calibration) as con:
            self.assertEqual(con.execute("select count(*) from current_live_curve").fetchone()[0],0)

    async def test_economics_background_is_read_only(self):
        from adaptive_power_manager.economic_comparison import EVENT, Scenario
        from adaptive_power_manager.shadow import restore_rotation
        before=self.manager.live.data().copy()
        self.entry.options={"grid_entity":"sensor.grid_power","grid_sign":"export_positive",
                            "grid_import_entity":"sensor.grid_import","reserve_entity":"input_number.reserve",
                            "economic_import_eur_kwh":.33,"economic_export_eur_kwh":.082}
        helper=types.SimpleNamespace(state="50",attributes={"unit_of_measurement":"W"})
        self.hass.states["input_number.reserve"]=helper
        case=Scenario("small",tuple([0.]*5+[1000.]*22+[0.]*25))
        with unittest.mock.patch("adaptive_power_manager.economic_comparison.economic_cases",return_value=(case,)):
            self.assertTrue(self.manager.start_grid_search("economics"))
            self.assertFalse(self.manager.start_grid_search("economics"))
            self.assertTrue(await self.manager._grid_search_task)
        out=self.manager.data["drift_analysis"]["economics"]
        self.assertEqual(out["status"],"limited")
        self.assertEqual(out["summary"]["algorithm_version"],"0.3.16")
        self.assertEqual(out["summary"]["reserve_w"],50)
        self.assertEqual(out["summary"]["tariffs_eur_kwh"],{"import":.33,"export":.082})
        self.assertEqual(helper.state,"50")
        self.assertEqual(self.manager.live.data(),before)
        self.assertEqual(await self.manager._db(restore_rotation,self.manager.db),(1,0))
        with sqlite3.connect(self.manager.db.observer) as con:
            d=json.loads(con.execute("select details_json from observer_runs where event_type=?",(EVENT,)).fetchone()[0])
            self.assertFalse(d["eligible_for_live_control"] or d["eligible_for_live_curve"])
            self.assertTrue(d["summary"]["invariant_ok"])
        with sqlite3.connect(self.manager.db.calibration) as con:
            self.assertEqual(con.execute("select count(*) from calibration_runs").fetchone()[0],0)
            self.assertEqual(con.execute("select count(*) from current_live_curve").fetchone()[0],0)

    async def test_capture_fast_shadow_read_only_and_independent_rotation(self):
        from adaptive_power_manager.shadow_fast import FastShadowExperiment,restore_fast_rotation,EVENT,SEED,ROTATION
        from adaptive_power_manager.shadow import restore_rotation
        before=self.manager.live.data().copy()
        self.entry.options={"shadow_enabled":True,"grid_entity":"sensor.export",
            "grid_import_entity":"sensor.import","grid_sign":"export_positive",
            "reserve_entity":"input_number.reserve","zero_wait_s":2}
        helper=types.SimpleNamespace(state="50",attributes={"unit_of_measurement":"W"})
        self.hass.states["input_number.reserve"]=helper
        # Exact integer epoch: datetime.fromtimestamp rounds to microseconds;
        # avoid an artificial sub-microsecond future report in the fake.
        base=int(time.time())+3
        async def tick(t,export,import_w=0,heater=0,import_stamp=None):
            wall=base+t
            rd=readings(wall,{"slp1":heater})
            self.manager._preflight,_=preflight(rd,95,2)
            self.manager._status="monitoring"
            for entity,value,ts in (("sensor.export",export,wall),
                    ("sensor.import",import_w,wall if import_stamp is None else base+import_stamp)):
                if value is None:
                    self.hass.states.pop(entity,None)
                else:
                    self.hass.states[entity]=types.SimpleNamespace(state=str(value),
                        attributes={"unit_of_measurement":"W"},last_reported=datetime.fromtimestamp(ts,timezone.utc))
            await self.manager.shadow.update(self.manager,rd,wall,float(t))
            await self.manager.shadow_fast.update(self.manager,self.manager.shadow,wall,float(t))
            self.manager._publish()
            return self.manager.shadow_fast.summary
        for t in range(0,40):
            r=await tick(t,1800)
        self.assertEqual(self.manager.data["shadow_capture_fast"],"active")
        self.assertTrue(r["feedback_is_simulated"])
        self.assertFalse(r["eligible_for_live_control"] or r["eligible_for_live_curve"])
        self.assertGreater(r["comparison_energy"]["legs"]["capture_fast"]["modeled_usable_capture_wh"],0.)
        self.assertEqual(helper.state,"50")
        self.assertEqual(await self.manager._db(restore_rotation,self.manager.db),(1,0))
        self.assertEqual(await self.manager._db(restore_fast_rotation,self.manager.db),(1,0))
        # Invalid real heater telemetry immediately stops virtual experiment,
        # without treating an interruption as a completed heating cycle.
        r=await tick(40,0,heater=10)
        self.assertEqual(self.manager.data["shadow_capture_fast"],"blocked")
        self.assertEqual(sum(r["modeled_output_pct"].values()),0.)
        self.assertEqual(await self.manager._db(restore_fast_rotation,self.manager.db),(1,0))
        for t in range(41,81):
            r=await tick(t,1800)
        for t in range(81,132):
            r=await tick(t,0)
        self.assertEqual(await self.manager._db(restore_fast_rotation,self.manager.db),(2,1))
        self.assertEqual(await self.manager._db(restore_rotation,self.manager.db),(2,1))
        # Restart of new experiment restores its own persisted lead.
        experiment=FastShadowExperiment()
        await experiment.restore(self.manager)
        self.assertEqual((experiment.cascade.lead,experiment.cascade.cycles),(2,1))
        self.manager.shadow_fast=experiment
        await tick(132,1800)
        self.assertEqual(self.manager.shadow_fast.cascade.lead,2)
        r=await tick(133,1800,None)
        self.assertEqual(self.manager.data["shadow_capture_fast"],"waiting_for_data")
        self.assertEqual(sum(r["modeled_output_pct"].values()),0.)
        self.assertEqual(await self.manager._db(restore_fast_rotation,self.manager.db),(2,1))
        self.assertEqual(self.manager.live.data(),before)
        with sqlite3.connect(self.manager.db.observer) as con:
            self.assertEqual(con.execute("select count(*) from observer_runs where event_type=?",(SEED,)).fetchone()[0],1)
            self.assertEqual(con.execute("select count(*) from observer_runs where event_type=?",(ROTATION,)).fetchone()[0],1)
            rows=[json.loads(row[0]) for row in con.execute("select details_json from observer_runs where event_type=?",(EVENT,))]
            self.assertTrue(rows)
            self.assertTrue(all(not r["eligible_for_live_control"] for r in rows))
            vectors=[v for row in rows for v in row.get("paired_vectors",[])]
            self.assertTrue(vectors)
            self.assertTrue(all(v["report_wall"]<=v["poll_wall"] for v in vectors))
            self.assertTrue(all(row.get("dropped_paired_vectors",0)==0 for row in rows))
        with sqlite3.connect(self.manager.db.calibration) as con:
            self.assertEqual(con.execute("select count(*) from calibration_runs").fetchone()[0],0)
            self.assertEqual(con.execute("select count(*) from current_live_curve").fetchone()[0],0)

    async def test_capture_fast_rotation_storage_failure_does_not_change_reference_or_live(self):
        from adaptive_power_manager.shadow_fast import ROTATION,restore_fast_rotation
        from adaptive_power_manager.shadow import restore_rotation
        before=self.manager.live.data().copy()
        self.entry.options={"shadow_enabled":True,"grid_entity":"sensor.grid_power",
            "grid_sign":"export_positive","reserve_entity":"input_number.reserve","zero_wait_s":2}
        self.hass.states["input_number.reserve"]=types.SimpleNamespace(state="50",attributes={"unit_of_measurement":"W"})
        # Exact integer epoch: datetime.fromtimestamp rounds to microseconds;
        # avoid an artificial sub-microsecond future report in the fake.
        base=int(time.time())+3
        async def tick(t,export):
            wall=base+t
            rd=readings(wall)
            self.manager._preflight,_=preflight(rd,95,2)
            self.manager._status="monitoring"
            self.hass.states["sensor.grid_power"]=types.SimpleNamespace(state=str(export),
                attributes={"unit_of_measurement":"W"},last_reported=datetime.fromtimestamp(wall,timezone.utc))
            await self.manager.shadow.update(self.manager,rd,wall,float(t))
            await self.manager.shadow_fast.update(self.manager,self.manager.shadow,wall,float(t))
        for t in range(40):
            await tick(t,1800)
        original=self.manager.db.observer_event
        def fail_only_fast_rotation(ts,event_type,details):
            if event_type==ROTATION:raise OSError("test storage failure")
            return original(ts,event_type,details)
        with unittest.mock.patch.object(self.manager.db,"observer_event",side_effect=fail_only_fast_rotation):
            for t in range(40,95):
                await tick(t,0)
        self.assertEqual(self.manager.shadow_fast.status,"storage_error")
        self.assertEqual(self.manager.shadow_fast.cascade.lead,1)
        self.assertEqual(await self.manager._db(restore_fast_rotation,self.manager.db),(1,0))
        self.assertEqual(await self.manager._db(restore_rotation,self.manager.db),(2,1))
        self.assertEqual(self.manager.live.data(),before)

    async def test_shadow_round_robin_persists_and_never_acts(self):
        from adaptive_power_manager.shadow import restore_rotation, ShadowCascade
        from adaptive_power_manager.telemetry import preflight
        from adaptive_power_manager.cascade import ROTATION_EVENT
        before=self.manager.live.data().copy()
        self.entry.options={"shadow_enabled":True,"grid_entity":"sensor.grid_power",
                            "grid_sign":"export_negative","zero_wait_s":2,
                            "reserve_entity":"input_number.reserve"}
        self.hass.states["input_number.reserve"]=types.SimpleNamespace(
            state="100",attributes={"unit_of_measurement":"W"})
        base=time.time()+1
        async def tick(t,grid,heater=0,stamp=None):
            wall=base+t
            rd=readings(wall,{"slp1":heater})
            self.manager._preflight,_=preflight(rd,95,2)
            self.manager._status="monitoring"
            self.hass.states["sensor.grid_power"]=types.SimpleNamespace(
                state=str(grid),attributes={"unit_of_measurement":"W"},
                last_reported=datetime.fromtimestamp(wall if stamp is None else stamp,timezone.utc))
            await self.manager.shadow.update(self.manager,rd,wall,float(t))
            return self.manager.shadow.summary
        # All HA service calls are forbidden by the test adapter.
        result=await tick(0,-1000)
        self.assertEqual(result["lead_phase"],1)
        self.assertEqual(result["virtual_target_w"],{"1":900.,"2":0.,"3":0.})
        for t in range(1,30):
            await tick(t,-1000)
        self.assertTrue(self.manager.shadow.summary["cycle_heated"])
        for t in range(30,80):
            await tick(t,0)
        self.assertEqual(self.manager.shadow.cascade.lead,2)
        self.assertEqual(await self.manager._db(restore_rotation,self.manager.db),(2,1))
        # Neither stale reports nor a real active heater complete a cycle.
        self.assertEqual((await tick(80,-1000))["virtual_target_w"]["2"],900.)
        await tick(81,0,heater=10)
        for t in range(82,90):
            await tick(t,0)
        self.assertEqual(self.manager.shadow.cascade.lead,2)
        self.assertEqual(self.manager.live.data(),before)
        restarted=ShadowCascade()
        await restarted.restore(self.manager)
        self.assertEqual((restarted.cascade.lead,restarted.cascade.cycles),(2,1))
        self.manager.shadow=restarted
        self.assertEqual((await tick(90,-1000))["virtual_target_w"]["2"],900.)
        for t in range(91,120):
            await tick(t,-1000)
        for t in range(120,180):
            await tick(t,0)
        self.assertEqual(await self.manager._db(restore_rotation,self.manager.db),(3,2))
        # Winter spikes: three cycles with positive targets but no model heat.
        self.hass.states["input_number.reserve"].state="50"
        for start,export in ((180,53.9),(188,56.8),(196,56.8)):
            result=await tick(start,-export)
            self.assertEqual(result["lead_phase"],3)
            self.assertFalse(result["cycle_heated"])
            self.assertGreater(sum(result["virtual_target_w"].values()),0)
            for t in range(start+1,start+8):
                result=await tick(t,0)
            self.assertEqual(result["last_cycle_result"],"no_heat_ignored")
        self.assertEqual(result["ignored_no_heat_cycles"],3)
        self.assertEqual(await self.manager._db(restore_rotation,self.manager.db),(3,2))
        with sqlite3.connect(self.manager.db.observer) as con:
            self.assertEqual(con.execute("select count(*) from observer_runs where event_type=?",(ROTATION_EVENT,)).fetchone()[0],2)
            import json
            events=con.execute("select details_json from observer_runs where event_type=?",(ROTATION_EVENT,)).fetchall()
            self.assertTrue(all(json.loads(e[0])["confirmed_peak_model_w"]>1 for e in events))
        with sqlite3.connect(self.manager.db.calibration) as con:
            self.assertEqual(con.execute("select count(*) from calibration_runs").fetchone()[0],0)
            self.assertEqual(con.execute("select count(*) from current_live_curve").fetchone()[0],0)
    async def test_shadow_reserve_live_changes_legacy_pause_and_no_false_rotations(self):
        from adaptive_power_manager.shadow import restore_rotation
        from adaptive_power_manager.telemetry import preflight
        before=self.manager.live.data().copy()
        # A v0.3.6 configuration that was enabled must NOT silently use 0 W.
        self.entry.options={"shadow_enabled":True,"grid_entity":"sensor.grid_power",
                            "grid_sign":"export_positive","zero_wait_s":2}
        base=time.time()+1
        async def tick(t,export,helper=None,unit="W",keep=False):
            wall=base+t
            rd=readings(wall)
            self.manager._preflight,_=preflight(rd,95,2)
            self.manager._status="monitoring"
            self.hass.states["sensor.grid_power"]=types.SimpleNamespace(
                state=str(export),attributes={"unit_of_measurement":"W"},
                last_reported=datetime.fromtimestamp(wall,timezone.utc))
            if not keep:
                if helper is None:
                    self.hass.states.pop("input_number.reserve",None)
                else:
                    # An intentionally old value is legitimate for a static setting.
                    self.hass.states["input_number.reserve"]=types.SimpleNamespace(
                        state=str(helper),attributes={"unit_of_measurement":unit},
                        last_reported=datetime.fromtimestamp(base-86400,timezone.utc))
            await self.manager.shadow.update(self.manager,rd,wall,float(t))
            return self.manager.shadow.summary

        r=await tick(0,1000,100)
        self.assertEqual(self.manager.shadow.status,"waiting_for_reserve")
        self.assertEqual(r["reason"],"reserve_helper_not_configured")
        self.assertIsNone(r["reserve_w"])
        self.assertEqual(sum(r["virtual_target_w"].values()),0)
        self.entry.options["reserve_entity"]="input_number.reserve"
        # Dark winter: don't activate or change lead below or at the reserve.
        for t,export in enumerate((0,-500,0.2,76.8,100,0),1):
            r=await tick(t,export,100)
            self.assertEqual(r["usable_surplus_w"],0)
            self.assertEqual(sum(r["virtual_target_w"].values()),0)
            self.assertFalse(r["cycle_active"])
            self.assertEqual(r["lead_phase"],1)
        r=await tick(7,1000,100)
        self.assertEqual((r["grid_export_w"],r["available_surplus_w"],r["reserve_w"],r["usable_surplus_w"]),(1000,1000,100,900))
        self.assertEqual(r["virtual_target_w"]["1"],900)
        r=await tick(8,1000,300)
        self.assertEqual(r["virtual_target_w"]["1"],700)
        self.assertEqual(r["reserve_w"],300)
        r=await tick(9,2400,300)
        self.assertEqual(r["virtual_target_w"],{"1":1900.,"2":200.,"3":0.})
        r=await tick(10,2400,500)
        self.assertEqual(r["virtual_target_w"],{"1":1900.,"2":0.,"3":0.})
        # A transiently absent helper interrupts, not a regular zero.
        for t,raw,unit in [(11,None,"W"),(12,"unavailable","W"),(13,-1,"W"),
                           (14,"nan","W"),(15,100,"kW"),(16,100,None)]:
            r=await tick(t,2400,raw,unit)
            self.assertEqual(self.manager.shadow.status,"waiting_for_reserve")
            self.assertFalse(r["cycle_active"])
            self.assertIsNone(r["usable_surplus_w"])
            self.assertEqual(sum(r["virtual_target_w"].values()),0)
        for t in range(17,30):
            r=await tick(t,50,100)
        self.assertEqual(r["lead_phase"],1)
        self.assertEqual(await self.manager._db(restore_rotation,self.manager.db),(1,0))
        # A regular newly active cycle can end at positive raw export when
        # reserve is raised; it still needs model zero and fresh grid reports.
        for t in range(30,75):
            r=await tick(t,500,100)
        self.assertTrue(r["cycle_active"])
        r=await tick(75,500,600)
        self.assertEqual(sum(r["virtual_target_w"].values()),0)
        self.assertEqual(r["lead_phase"],1)
        for t in range(76,155):
            r=await tick(t,500,keep=True)
        self.assertEqual(r["lead_phase"],2)
        self.assertEqual(await self.manager._db(restore_rotation,self.manager.db),(2,1))
        self.assertEqual(r["usable_surplus_w"],0)
        self.assertEqual(r["grid_export_w"],500)
        self.assertEqual(self.manager.live.data(),before)
        with sqlite3.connect(self.manager.db.observer) as con:
            samples=[json.loads(d) for (d,) in con.execute(
                "select details_json from observer_runs where event_type='shadow_cascade_sample'")]
            self.assertTrue(any(x.get("reserve_w")==300 and x.get("usable_surplus_w")==700 for x in samples))
            self.assertTrue(any(x.get("status")=="waiting_for_reserve" for x in samples))
        with sqlite3.connect(self.manager.db.calibration) as con:
            self.assertEqual(con.execute("select count(*) from current_live_curve").fetchone()[0],0)
            self.assertEqual(con.execute("select count(*) from calibration_runs").fetchone()[0],0)
    async def test_real_state_mapping_and_observer(self):
        self.set_states();await self.manager._poll(None)
        self.assertEqual(self.manager.data["electric_fresh"],22)
        self.assertEqual(self.manager.data["thermal_fresh"],2)
        self.assertEqual(self.manager.data["live_calibration"],"locked")
        self.assertEqual(self.manager.data["temperature_max_age_s"],120)
        self.assertEqual(self.manager.data["calibration_error_w"],10)
        other=self.Manager(self.hass,types.SimpleNamespace(data=dict(self.entry.data,temperature_max_age_s=90,calibration_error_w=1)))
        self.assertEqual(other.db.path,self.manager.db.path)
        self.assertEqual(other.temperature_max_age,90)
        self.assertEqual(other.calibration_error_w,1)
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
    async def test_simulation_complete_quality_and_no_physical_calls(self):
        self.assertTrue(await self.manager.start_simulation())
        await asyncio.wait_for(self.manager._sim_task,30)
        self.assertEqual(self.manager.data["calibration_status"],"completed")
        self.assertEqual(self.manager.data["calibration_quality_status"],"checked")
        self.assertEqual(self.manager.data["calibration_count"],123)
        self.assertEqual(self.manager.data["calibration_shutdown"],"confirmed")
        self.assertEqual(self.manager.data["calibration_fault_test_result"],"idle")
        self.assertEqual(self.manager.data["live_calibration"],"locked")
        with sqlite3.connect(self.manager.db.calibration) as con:
            self.assertEqual(con.execute("select count(*) from current_live_curve").fetchone()[0],0)
            details=json.loads(con.execute("select details_json from calibration_runs").fetchone()[0])
            self.assertEqual(details["version"],VERSION)
            self.assertEqual(details["quality"]["status"],"checked")
            self.assertEqual(details["virtual_safety"]["shutdown"]["status"],"confirmed")
            self.assertEqual(details["virtual_safety"]["scenario"],"normal")
            self.assertEqual(con.execute("select count(*) from calibration_points").fetchone()[0],123)
            check=json.loads(con.execute("select summary_json from calibration_points where stage='check' limit 1").fetchone()[0])
            self.assertIn("interpolation_check",check)

    async def test_persistence_failure_still_confirms_virtual_shutdown(self):
        def fail(*args):
            raise OSError("synthetic database failure")
        self.manager.db.simulation_point=fail
        with self.assertLogs("adaptive_power_manager.manager",level="ERROR"):
            self.assertTrue(await self.manager.start_simulation())
            await asyncio.wait_for(self.manager._sim_task,10)
        data=self.manager.data
        self.assertEqual(data["calibration_status"],"failed")
        self.assertEqual(data["calibration_shutdown"],"confirmed")
        self.assertEqual(data["calibration_virtual_safety"]["fault"],"simulation_error")
        with sqlite3.connect(self.manager.db.calibration) as con:
            self.assertEqual(con.execute("select count(*) from calibration_curves").fetchone()[0],0)
            self.assertEqual(con.execute("select status from calibration_runs").fetchone()[0],"failed")

    async def test_virtual_fault_scenarios_store_no_curves(self):
        for scenario,wanted in (("overtemperature","confirmed"),("communication_loss","unconfirmed")):
            self.assertTrue(await self.manager.start_simulation(scenario))
            self.assertFalse(await self.manager.start_simulation("normal"))
            await asyncio.wait_for(self.manager._sim_task,10)
            data=self.manager.data
            self.assertEqual(data["calibration_status"],"failed")
            self.assertEqual(data["calibration_shutdown"],wanted)
            self.assertEqual(data["calibration_fault_test_result"],"passed")
            self.assertEqual(data["calibration_quality_status"],"incomplete")
            self.assertEqual(data["live_calibration"],"locked")
            with sqlite3.connect(self.manager.db.calibration) as con:
                rid=self.manager._sim_run_id
                details=json.loads(con.execute("select details_json from calibration_runs where id=?",(rid,)).fetchone()[0])
                self.assertEqual(details["virtual_safety"]["scenario"],scenario)
                self.assertEqual(details["virtual_safety"]["shutdown"]["status"],wanted)
                self.assertEqual(details["fault_test_result"],"passed")
                self.assertEqual(con.execute("select count(*) from calibration_curves where run_id=?",(rid,)).fetchone()[0],0)
                self.assertEqual(con.execute("select count(*) from current_live_curve").fetchone()[0],0)

    async def test_thermal_reporting_aged_but_electric_checks_unchanged(self):
        self.manager.boot_wall=time.time()-100
        self.set_states()
        now=time.time()
        for key in ("top","bottom","wp1"):
            self.hass.states[self.mapping[key]].last_reported=datetime.fromtimestamp(now-46,timezone.utc)
        await self.manager._poll(None)
        self.assertEqual(self.manager.data["electric_fresh"],21)
        self.assertEqual(self.manager.data["thermal_fresh"],2)
        self.assertEqual(self.manager.data["preflight"],"telemetry_invalid")
        self.manager.temperature_max_age=30
        await self.manager._poll(None)
        self.assertEqual(self.manager.data["thermal_fresh"],0)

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
            self.assertEqual(set(trans["config"]["step"]),{"user","phase2","phase3","context","reconfigure","live_setup"})
            self.assertEqual(set(trans["entity"]["button"]),{"simulation_start","simulation_abort","simulation_overtemperature","simulation_communication_loss","drift_history_start","drift_model_simulate","virtual_feedback_start","virtual_cascade_start","grid_history_start","grid_search_start","optimization_start","closed_loop_start","response_quality_start","economics_start","hardware_dynamics_start","hardware_response_start","hardware_reductions_start","hardware_cascade_start","hardware_cascade_optimization_start","hardware_pv_test_arm","hardware_pv_test_measured_arm","hardware_pv_test_variable_arm","hardware_pv_test_adaptive_750_arm","hardware_pv_test_adaptive_1000_arm","hardware_pv_cascade_live_arm","hardware_pv_cascade_live_high_arm","hardware_pv_full_range_arm","hardware_pv_full_range_start","hardware_pv_extended_arm","hardware_pv_extended_start","live_alarm_ack","hardware_pv_cascade_live_start","hardware_pv_parallel_arm","hardware_pv_parallel_start","hardware_pv_test_start","hardware_pv_test_abort","live_arm","live_start","live_abort","live_recover"})
            self.assertIn("live_alarm",trans["entity"]["binary_sensor"])
            self.assertTrue({"pressure_entity","pressure_max_entity","pressure_max_age_s","hydraulic_confirmed","full_parallel_confirmed"}<=set(trans["options"]["step"]["init"]["data"]))
            self.assertIn("shadow_cascade",trans["entity"]["sensor"])
            self.assertIn("shadow_capture_fast",trans["entity"]["sensor"])
            self.assertIn("virtual_cascade",trans["entity"]["sensor"])
            self.assertIn("grid_history",trans["entity"]["sensor"])
            self.assertIn("grid_search",trans["entity"]["sensor"])
            self.assertIn("optimization",trans["entity"]["sensor"])
            self.assertIn("closed_loop",trans["entity"]["sensor"])
            self.assertIn("response_quality",trans["entity"]["sensor"])
            self.assertIn("economics",trans["entity"]["sensor"])
            self.assertIn("hardware_dynamics",trans["entity"]["sensor"])
            self.assertIn("hardware_response",trans["entity"]["sensor"])
            self.assertIn("hardware_reductions",trans["entity"]["sensor"])
            self.assertIn("hardware_cascade",trans["entity"]["sensor"])
            self.assertIn("hardware_cascade_optimization",trans["entity"]["sensor"])
            self.assertIn("meter_freeze",trans["entity"]["sensor"])
            self.assertTrue({"economic_import_eur_kwh","economic_export_eur_kwh"}<=set(trans["options"]["step"]["init"]["data"]))
            self.assertIn("grid_report_cadence",trans["entity"]["sensor"])
            self.assertIn("grid_import_entity",trans["options"]["step"]["init"]["data"])
            self.assertIn("history_scan_days",trans["options"]["step"]["init"]["data"])
            self.assertTrue({"history_hours","history_offset_hours","history_hold_s"}<=set(trans["options"]["step"]["init"]["data"]))
            self.assertIn("grid_sign",trans["options"]["step"]["init"]["data"])
            self.assertIn("reserve_entity",trans["options"]["step"]["init"]["data"])
            self.assertIn("waiting_for_reserve",trans["entity"]["sensor"]["shadow_cascade"]["state"])
            self.assertEqual(set(trans["entity"]["sensor"]["virtual_feedback"]["state"]),{"idle","running","completed","limited","no_data","failed"})
            self.assertTrue({"temperature_max_age_s","calibration_error_w"}<=set(trans["config"]["step"]["context"]["data"]))
            self.assertTrue({"check","refine"}<=set(trans["entity"]["sensor"]["calibration_stage"]["state"]))
            self.assertEqual(set(trans["entity"]["sensor"]["calibration_quality_status"]["state"]),{"idle","incomplete","checked","limited"})
            self.assertEqual(set(trans["entity"]["sensor"]["calibration_shutdown"]["state"]),{"idle","in_progress","confirmed","unconfirmed"})
        self.assertTrue((ROOT/"hacs.json").exists())
    def test_only_one_gated_actuator_adapter(self):
        self.assertTrue(LIVE_CALIBRATION_SUPPORTED)
        root=ROOT/"custom_components"/PACKAGE
        for p in root.glob("*.py"):
            text=p.read_text()
            if p.name=="live_runner.py":
                self.assertEqual(text.count(".services.async_call("),1)
                self.assertIn('"number","set_value"',text)
            else:
                self.assertNotIn(".services.async_call(",text,p.name)
            self.assertNotIn("modbus.write_register",text,p.name)

if __name__=="__main__":unittest.main(verbosity=2)
