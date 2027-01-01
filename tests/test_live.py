"""No hardware connected: accelerated fake live telemetry and HA service adapter."""
import asyncio
import importlib
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import types
import unittest
from test_apm import install_fake_ha, FakeHA, readings, PHASES, Database, reading
from adaptive_power_manager.live_config import LiveProfile,CONFIRMATIONS
from adaptive_power_manager.live_guard import LiveGuard
from adaptive_power_manager.live_runner import LiveRunner,LiveFault,HALiveIO
from adaptive_power_manager.calibration import Target,synthetic_phase_sample
from adaptive_power_manager.measurement import MeasurementTiming,MAX_POINT_S

def settings():
    # Test fixture only, NOT plant limits.
    d={k:True for k in CONFIRMATIONS}
    d.update(watchdog_timeout_s=120,thermal_max_age_s=120,max_run_minutes=480)
    for p in PHASES:
        d.update({f"min_voltage_v{p}":210,f"max_voltage_v{p}":250,
                  f"max_current_a{p}":12,f"max_power_w{p}":2500})
    return d

class TestIO:
    def __init__(self,fault=None):
        self.t=0
        self.levels={p:0. for p in PHASES}
        self.commands=[]
        self.ambiguous_nonzero=False
        self.fault=fault
        self.active_since=None
        self.failed=False

    def wall(self):return 1000000+self.t
    def mono(self):return self.t
    async def sleep(self,s):self.t+=s;await asyncio.sleep(0)
    def validate_commands(self):pass
    async def command(self,p,value):
        self.commands.append((p,value))
        if self.fault=="ambiguous" and value>0:
            self.levels[p]=value
            self.ambiguous_nonzero=True
            raise RuntimeError("fake ambiguous write")
        if self.fault=="comm" and self.failed:
            raise OSError("fake communication loss")
        self.levels[p]=value
        if value>0:self.active_since=self.t
        if not any(self.levels.values()):self.active_since=None
    def read(self):
        w=self.wall()
        if self.active_since is not None and self.t-self.active_since>=20:
            self.failed=True
        vals={}
        for p in PHASES:
            row=synthetic_phase_sample(p,self.levels[p],w,230)
            for k,u in (("slp","%"),("ilp","%"),("wp","W"),("ap","A"),("vp","V")):
                val=row[k]
                if self.fault=="comm" and self.failed: val="unavailable"
                if self.fault=="overload" and self.levels[p]>0 and k=="wp":val=9999
                if self.fault=="other" and self.levels[1]>0 and p==2 and k=="slp":val=1
                elapsed=self.t-self.active_since if self.active_since is not None else 0
                if self.levels[p]>=60 and k=="wp":
                    if self.fault in ("settles","late_limit"):
                        val+=max(0,(90-elapsed)*.6)
                    elif self.fault=="persistent_drift":
                        val+=110-.6*elapsed
                if self.fault=="late_limit" and self.active_since is not None and elapsed>=100 and p==3 and k=="vp":
                    val=251
                stamp=w if self.fault!="stale" else w-30
                vals[f"{k}{p}"]=reading(f"{k}{p}",val,u,stamp,w)
        vals["bottom"]=reading("bottom",45,"°C",w,w)
        vals["top"]=reading("top",93 if self.fault=="thermal" and self.failed else 65,"°C",w,w)
        return w,vals

class LiveUnitTests(unittest.IsolatedAsyncioTestCase):
    def runner(self,fault=None,stop=lambda:False):
        return LiveRunner(TestIO(fault),LiveProfile.from_data(settings()),95,2,stop)
    def test_missing_values_or_confirmations_lock(self):
        for d in ({},dict(settings(),thermal_protection=False),dict(settings(),max_current_a1=float("nan")),dict(settings(),min_voltage_v2=300)):
            with self.assertRaises((ValueError,KeyError)):
                LiveProfile.from_data(d)
    async def test_complete_real_mode_point_with_new_stamps(self):
        r=self.runner()
        r.preflight()
        rows,command,safety=await r.measure(Target(1,50,"coarse"))
        self.assertTrue(all(x["mode"]=="live" for x in rows))
        self.assertGreaterEqual(rows[-1]["t"]-rows[0]["t"],60)
        self.assertGreaterEqual(rows[0]["t"]-command,15)
        self.assertEqual(safety["shutdown"]["status"],"confirmed")
        self.assertEqual([x for x in r.io.commands if x[1]>0],[(1,50)])
        self.assertFalse(any(r.io.levels.values()))
    async def test_faults_off_or_interlocked(self):
        for fault,code,confirmed in (("thermal","temperature_high",True),("comm","invalid_or_stale",False),
                                     ("overload","electrical_limit",True),("other","unexpected_active_phase",True),
                                     ("ambiguous","command_failed",False)):
            r=self.runner(fault)
            with self.assertRaisesRegex(LiveFault,code):
                await r.measure(Target(1,50,"coarse"))
            self.assertEqual(await r.shutdown(),confirmed,fault)
            if confirmed:self.assertFalse(any(r.io.levels.values()))
            if not confirmed:self.assertEqual(r.shutdown_result["status"],"unconfirmed")
    async def test_drifting_point_extends_until_full_stable_window(self):
        r=self.runner("settles")
        r.timing=MeasurementTiming(10)
        rows,command,safety=await r.measure(Target(1,60,"coarse"))
        m=safety["measurement_window"]
        self.assertEqual(m["selection"],"extended_full_window")
        self.assertEqual(m["decision"],"full")
        self.assertGreater(m["additional_settle_s"],0)
        self.assertGreater(m["settling_duration_s"],15)
        self.assertGreaterEqual(m["duration_s"],60)
        self.assertEqual(r.last_attempt["raw"][m["accepted_start_index"]:],rows)
        self.assertGreater(len(r.last_attempt["raw"]),len(rows))
        self.assertTrue(m["full_assessment"]["eligible"])
        self.assertLessEqual(rows[-1]["t"]-command,MAX_POINT_S)
        self.assertEqual([x for x in r.io.commands if x[1]>0],[(1,60)])
        self.assertFalse(any(r.io.levels.values()))

    async def test_persistent_drift_times_out_without_nonzero_retry(self):
        r=self.runner("persistent_drift")
        r.timing=MeasurementTiming(10)
        with self.assertRaisesRegex(LiveFault,"measurement_stability_timeout") as cm:
            await r.measure(Target(1,60,"coarse"))
        d=cm.exception.diagnostic
        self.assertFalse(d["last_full_window"]["eligible"])
        self.assertGreater(d["last_full_window"]["power_spread_w"],20)
        self.assertEqual(d["acquired_vectors"],len(r.last_attempt["raw"]))
        self.assertLessEqual(r.io.t-r.io.active_since,MAX_POINT_S)
        self.assertTrue(await r.shutdown())
        self.assertFalse(any(r.io.levels.values()))
        self.assertEqual([x for x in r.io.commands if x[1]>0],[(1,60)])

    async def test_manual_abort_during_extended_window(self):
        r=self.runner("persistent_drift")
        r.timing=MeasurementTiming(10)
        r.stop_requested=lambda:r.io.active_since is not None and r.io.t-r.io.active_since>=100
        with self.assertRaisesRegex(LiveFault,"manual_abort"):
            await r.measure(Target(1,60,"coarse"))
        self.assertGreater(len(r.last_attempt["raw"]),60)
        self.assertTrue(await r.shutdown())
        self.assertFalse(any(r.io.levels.values()))
        self.assertEqual([x for x in r.io.commands if x[1]>0],[(1,60)])

    async def test_other_phase_limit_still_aborts_during_extended_window(self):
        r=self.runner("late_limit")
        r.timing=MeasurementTiming(10)
        with self.assertRaisesRegex(LiveFault,"electrical_limit: L3 VP=251 V") as cm:
            await r.measure(Target(1,60,"coarse"))
        self.assertEqual(cm.exception.diagnostic,{"phase":3,"source":"vp3","value":251.,
                         "unit":"V","min":210.,"max":250.,"violated":"max"})
        self.assertGreater(len(r.last_attempt["raw"]),60)
        self.assertTrue(await r.shutdown())
        self.assertFalse(any(r.io.levels.values()))

    async def test_stale_before_commands(self):
        r=self.runner("stale")
        with self.assertRaises(LiveFault):
            await r.measure(Target(1,50,"coarse"))
        self.assertFalse(r.io.commands)
    async def test_abort_during_measurement_and_all_zero(self):
        r=self.runner()
        r.stop_requested=lambda:r.io.t>=30
        with self.assertRaisesRegex(LiveFault,"manual_abort"):
            await r.measure(Target(1,50,"coarse"))
        self.assertTrue(await r.shutdown())
        self.assertEqual(r.io.levels,{1:0,2:0,3:0})
    async def test_ha_adapter_commands_exact_entity_and_marks_ambiguity(self):
        calls=[]
        async def service(*args,**kw):
            calls.append((args,kw))
        async def fail(*args,**kw):
            raise OSError("test failure")
        m={f"slp{p}":f"number.test_{p}" for p in PHASES}
        h=types.SimpleNamespace(states={e:types.SimpleNamespace(attributes={"min":0,"max":100,"step":.01,"unit_of_measurement":"%"}) for e in m.values()},
            services=types.SimpleNamespace(async_call=service,has_service=lambda *a:True))
        io=HALiveIO(h,m,0,120)
        io.validate_commands()
        await io.command(2,2.5)
        self.assertEqual(calls,[(("number","set_value",{"entity_id":"number.test_2","value":2.5}),{"blocking":True})])
        h.services.async_call=fail
        with self.assertRaises(OSError):
            await io.command(1,10)
        self.assertTrue(io.ambiguous_nonzero)
    def test_persistent_guard_across_restart_and_mapping(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/"guard.db"
            g=LiveGuard(p);g.initialize();g.reserve("r","one")
            g2=LiveGuard(p);g2.initialize()
            self.assertEqual(g2.get()["state"],"latched")
            with self.assertRaises(RuntimeError):g2.reserve("r2","two")
            with self.assertRaises(RuntimeError):g2.release("r","two")
            self.assertEqual(g2.get()["run_id"],"r")
            g2.release("r","one")
            self.assertIsNone(g2.get())
    def test_live_db_does_not_promote_simulation_or_partial(self):
        with tempfile.TemporaryDirectory() as td:
            db=Database(td);db.initialize()
            db.begin_live("r",0,{})
            with self.assertRaises(ValueError):
                db.live_point("r",1,"coarse",0,{"live_safety":{"shutdown":{"status":"confirmed"}}},[{"mode":"simulation"}])
            with self.assertRaises(ValueError):
                db.end_live("r",1,"completed","",{1:[{}],2:[{}],3:[{}]},{"shutdown":{"status":"confirmed"},"quality":{"status":"checked"}})
            db.end_live("r",2,"failed","",None,{"shutdown":{"status":"unconfirmed"}})
            with sqlite3.connect(db.calibration) as c:
                self.assertEqual(c.execute("select count(*) from current_live_curve").fetchone()[0],0)


    def test_suspect_short_windows_cannot_replace_live_curve(self):
        with tempfile.TemporaryDirectory() as td:
            db=Database(td);db.initialize()
            for run,suspect in (("previous",0),("candidate",1)):
                db.begin_live(run,0,{})
                for p in PHASES:
                    for target in range(0,101,5):
                        db.live_point(run,p,"coarse",target,
                            {"live_safety":{"shutdown":{"status":"confirmed"}}},[{"mode":"live"}])
                # Even an inconsistent outer quality label cannot promote a
                # candidate with a known timing-validation failure.
                db.end_live(run,1,"completed","",{1:[{}],2:[{}],3:[{}]},
                    {"shutdown":{"status":"confirmed"},"quality":{"status":"checked",
                     "measurement_timing":{"suspect_short_points":suspect}}})
            with sqlite3.connect(db.calibration) as c:
                self.assertEqual(c.execute("select run_id from current_live_curve").fetchone()[0],"previous")
                self.assertEqual(c.execute("select count(*) from calibration_curves").fetchone()[0],6)

class LiveControllerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        install_fake_ha()
        self.Manager=importlib.import_module("adaptive_power_manager.manager").Manager
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.hass=FakeHA(self.tmp.name)
        mapping={k:("number." if k.startswith("slp") else "sensor.")+k for k in readings(time.time())}
        self.entry=types.SimpleNamespace(data={"entities":mapping,"temperature_limit_c":95,"temperature_margin_c":2})
        self.manager=self.Manager(self.hass,self.entry)
        await self.manager.start()
    async def asyncTearDown(self):
        await self.manager.stop()
    def enable(self,fault=None):
        self.manager.live.profile=LiveProfile.from_data(settings())
        io=TestIO(fault)
        self.manager.live.runner=lambda:LiveRunner(io,self.manager.live.profile,95,2,
            lambda:self.manager.live.stop_requested or self.manager._closing)
        return io
    def enable_hardware_test(self,fault=None):
        from unittest.mock import patch
        io=self.enable(fault)
        self.entry.options={"grid_entity":"sensor.export","grid_import_entity":"sensor.import",
            "grid_sign":"export_positive","reserve_entity":"input_number.reserve"}
        self.hass.states["input_number.reserve"]=types.SimpleNamespace(state="50",attributes={"unit_of_measurement":"W"})
        def read_grid(hass,config,wall,boot):
            stamp=1000000+2*int(io.t/2)
            return -700.,(stamp,stamp),{"grid_import_w":700.},None
        patcher=patch("adaptive_power_manager.live_controller.read_grid",side_effect=read_grid)
        patcher.start();self.addCleanup(patcher.stop)
        return io
    async def test_adaptive_requires_compatible_archives_no_fallback(self):
        io=self.enable_hardware_test();c=self.manager.live
        self.assertFalse(await c.test_arm_measured("variable_steps","adaptive_750"))
        self.assertIn("archives_required",c.test_error)
        self.assertFalse(c.test_start());self.assertEqual(io.commands,[])
        self.assertIsNone(c.guard.get())

    async def test_adaptive_separate_arm_and_matched_completed_peer(self):
        from unittest.mock import patch
        from test_hardware_pv_adaptive import fixture_adaptive
        io=self.enable_hardware_test();c=self.manager.live
        evidence=fixture_adaptive()
        original=io.command
        async def owned(p,v):
            if v>0:
                self.assertEqual(c.guard.get()["state"],"active")
            await original(p,v)
        io.command=owned
        with patch("adaptive_power_manager.live_controller.load_adaptive_evidence",return_value=evidence):
            self.assertFalse(c.test_start())
            self.assertTrue(await c.test_arm_measured("variable_steps","adaptive_750"),c.test_error)
            self.assertEqual(io.commands,[])
            self.assertFalse(c.start())
            self.assertTrue(c.test_start())
            self.assertFalse(c.test_start())
            await c.task
            self.assertEqual(c.test_status,"completed",c.test_error)
            self.assertEqual(c.test_shutdown,"confirmed")
            self.assertEqual(c.test_details["comparison"]["adaptive_pair"]["status"],"waiting_for_matching_completed_peer")
            first=c.test_details["run_id"];before=len(io.commands)
            self.assertFalse(c.test_start())
            self.assertTrue(await c.test_arm_measured("variable_steps","adaptive_1000"),c.test_error)
            self.assertEqual(len(io.commands),before)
            self.assertTrue(c.test_start())
            await c.task
            self.assertEqual(c.test_status,"completed",c.test_error)
            self.assertFalse(any(io.levels.values()))
            self.assertIsNone(c.guard.get())
            comparison=c.test_details["comparison"]["adaptive_pair"]
            self.assertEqual(comparison["status"],"matched_settings_test_pair")
            self.assertEqual(comparison["comparison"]["adaptive_750"]["run_id"],first)
            self.assertEqual(comparison["comparison"]["adaptive_1000"]["run_id"],c.test_details["run_id"])
            self.assertEqual([x["phase"] for x in comparison["comparison"]["phases"]],[1,2,3])
            self.assertTrue(comparison["not_a_live_recommendation"])
            # Changing the reserve or the frozen strategy while an arm is
            # pending cannot start a real-mode test.
            before=len(io.commands)
            self.assertTrue(await c.test_arm_measured("variable_steps","adaptive_750"))
            self.hass.states["input_number.reserve"].state="100"
            self.assertFalse(c.test_start())
            self.assertEqual(before,len(io.commands))
        with sqlite3.connect(self.manager.db.calibration) as db:
            self.assertEqual(db.execute("select count(*) from current_live_curve").fetchone()[0],0)
        with sqlite3.connect(self.manager.db.observer) as db:
            results=[json.loads(r[0]) for r in db.execute("select details_json from observer_runs "
                     "where event_type='hardware_pv_test_result' order by id")]
            self.assertEqual([r["variant"] for r in results],["measured_variable_adaptive_750","measured_variable_adaptive_1000"])
            self.assertTrue(all(not r["eligible_for_live_control"] and not r["eligible_for_live_curve"] for r in results))
            self.assertEqual(results[0]["model"],results[1]["model"])

    async def test_dynamic_cascade_requires_completed_reference_and_low_before_high(self):
        from unittest.mock import patch
        from test_hardware_pv_adaptive import fixture_adaptive
        io=self.enable_hardware_test();c=self.manager.live
        original=io.command
        async def owned(p,v):
            if v>0:self.assertEqual(c.guard.get()["state"],"active")
            await original(p,v)
        io.command=owned
        with patch("adaptive_power_manager.live_controller.load_adaptive_evidence",return_value=fixture_adaptive()):
            self.assertFalse(await c.test_arm_parallel(750.))
            self.assertIn("parallel_reference_required",c.test_error)
            self.assertFalse(c.test_start_parallel(dynamic=True))
            self.assertFalse(io.commands)
            self.assertTrue(await c.test_arm_parallel(),c.test_error)
            self.assertFalse(c.test_start_parallel(dynamic=True))
            self.assertTrue(c.test_start_parallel());await c.task
            self.assertEqual(c.test_status,"completed",c.test_error)
            prior=len(io.commands)
            self.assertFalse(await c.test_arm_parallel(1000.))
            self.assertIn("lower_tier_required",c.test_error)
            self.assertEqual(len(io.commands),prior)
            self.assertTrue(await c.test_arm_parallel(750.),c.test_error)
            self.assertFalse(c.test_start_parallel());self.assertFalse(c.test_start());self.assertFalse(c.start())
            self.assertEqual(len(io.commands),prior)
            self.assertTrue(c.test_start_parallel(dynamic=True));await c.task
            self.assertEqual(c.test_status,"completed",c.test_error)
            self.assertTrue(c.test_details["comparison"]["coverage_passed"])
            self.assertEqual(c.test_details["completed_cycles"],4)
            self.assertEqual(c.test_shutdown,"confirmed")
            self.assertIsNone(c.guard.get())
            prior=len(io.commands)
            self.assertTrue(await c.test_arm_parallel(1000.),c.test_error)
            self.assertEqual(len(io.commands),prior)
            self.assertTrue(c.test_start_parallel(dynamic=True));await c.task
            self.assertEqual(c.test_status,"completed",c.test_error)
            self.assertTrue(c.test_details["comparison"]["coverage_passed"])
            self.assertFalse(any(io.levels.values()))
            self.assertIsNone(c.guard.get())
            # The completed nominal high test supplies the narrow reference
            # for a subsequent explicitly armed retry, without writing.
            prior=len(io.commands)
            self.assertTrue(await c.test_arm_parallel(1000.),c.test_error)
            self.assertIsNotNone(c.test_plan.response)
            self.assertEqual(len(io.commands),prior)
            c.test_abort()
        with sqlite3.connect(self.manager.db.observer) as db:
            rows=[(k,json.loads(v)) for k,v in db.execute("select event_type,details_json from observer_runs "
                    "where event_type like 'hardware_cascade_live_%' order by id")]
            self.assertEqual([k for k,v in rows],
                (["hardware_cascade_live_started"]+["hardware_cascade_live_cycle"]*4+["hardware_cascade_live_result"])*2)
            self.assertTrue(all(not v["eligible_for_live_control"] and not v["eligible_for_live_curve"] for k,v in rows))
            self.assertEqual(rows[6][1]["plan"]["low_dynamic_reference_run_id"],rows[0][1]["run_id"])

    async def test_dynamic_fault_latches_and_blocks_higher_tier(self):
        from unittest.mock import patch
        from test_hardware_pv_adaptive import fixture_adaptive
        io=self.enable_hardware_test();c=self.manager.live
        with patch("adaptive_power_manager.live_controller.load_adaptive_evidence",return_value=fixture_adaptive()):
            self.assertTrue(await c.test_arm_parallel())
            self.assertTrue(c.test_start_parallel());await c.task
            io.fault="overload"
            self.assertTrue(await c.test_arm_parallel(750.),c.test_error)
            self.assertTrue(c.test_start_parallel(dynamic=True));await c.task
            self.assertEqual(c.test_status,"failed")
            self.assertIn("electrical_limit",c.test_error)
            self.assertEqual(c.test_shutdown,"confirmed")
            self.assertEqual(c.guard.get()["state"],"latched")
            self.assertFalse(await c.test_arm_parallel(1000.))
            self.assertFalse(await c.test_arm_parallel(750.))
            self.assertFalse(any(io.levels.values()))

    async def test_parallel_separate_arm_and_persisted_points(self):
        from unittest.mock import patch
        from test_hardware_pv_adaptive import fixture_adaptive
        io=self.enable_hardware_test();c=self.manager.live
        original=io.command
        async def owned(p,v):
            if v>0:
                self.assertEqual(c.guard.get()["state"],"active")
            await original(p,v)
        io.command=owned
        with patch("adaptive_power_manager.live_controller.load_adaptive_evidence",return_value=fixture_adaptive()):
            self.assertFalse(c.test_start_parallel())
            self.assertTrue(await c.test_arm_parallel(),c.test_error)
            self.assertFalse(io.commands)
            self.assertFalse(c.start())
            self.assertFalse(c.test_start())
            self.assertTrue(c.test_start_parallel())
            self.assertFalse(c.test_start_parallel())
            await c.task
            self.assertEqual(c.test_status,"completed",c.test_error)
            self.assertEqual(c.test_details["completed_combinations"],7)
            self.assertEqual(c.test_shutdown,"confirmed")
            self.assertIsNone(c.guard.get())
            self.assertFalse(any(io.levels.values()))
        with sqlite3.connect(self.manager.db.observer) as db:
            rows=[(k,json.loads(v)) for k,v in db.execute("select event_type,details_json from observer_runs "
                    "where event_type like 'hardware_parallel_test_%' order by id")]
            self.assertEqual([k for k,v in rows],["hardware_parallel_test_started"]+
                ["hardware_parallel_test_point"]*7+["hardware_parallel_test_result"])
            self.assertTrue(all(not v["eligible_for_live_control"] and not v["eligible_for_live_curve"] for k,v in rows))

    async def test_parallel_fault_latches_and_blocks_restart(self):
        from unittest.mock import patch
        from test_hardware_pv_adaptive import fixture_adaptive
        io=self.enable_hardware_test("overload");c=self.manager.live
        with patch("adaptive_power_manager.live_controller.load_adaptive_evidence",return_value=fixture_adaptive()):
            self.assertTrue(await c.test_arm_parallel(),c.test_error)
            self.assertTrue(c.test_start_parallel())
            await c.task
            self.assertEqual(c.test_status,"failed")
            self.assertIn("electrical_limit",c.test_error)
            self.assertEqual(c.test_shutdown,"confirmed")
            self.assertEqual(c.guard.get()["state"],"latched")
            self.assertFalse(await c.test_arm_parallel())
            self.assertFalse(c.test_arm())
            self.assertFalse(c.test_start_parallel())

    async def test_hardware_test_separate_authorization_owned_and_logged(self):
        io=self.enable_hardware_test()
        c=self.manager.live
        self.assertFalse(c.test_start())
        self.assertTrue(c.arm());self.assertFalse(c.test_start())
        self.assertTrue(c.test_arm());self.assertFalse(c.start())
        self.assertEqual(io.commands,[])
        original=io.command
        async def owned_command(p,v):
            if v>0:
                self.assertEqual(c.marker["state"],"active")
                self.assertEqual(c.guard.get()["run_id"],c.marker["run_id"])
            await original(p,v)
        io.command=owned_command
        self.assertTrue(c.test_start());self.assertFalse(c.test_start())
        self.assertFalse(await self.manager.start_simulation())
        await asyncio.wait_for(c.task,20)
        self.assertEqual(c.test_status,"completed",c.test_error)
        self.assertEqual(c.test_details["completed_phases"],[1,2,3])
        self.assertEqual(c.test_shutdown,"confirmed")
        self.assertIsNone(c.guard.get())
        self.assertFalse(any(io.levels.values()))
        with sqlite3.connect(self.manager.db.observer) as db:
            rows=[(k,json.loads(v)) for k,v in db.execute("select event_type,details_json from observer_runs where event_type like 'hardware_pv_test_%' order by rowid")]
            self.assertEqual([k for k,v in rows],["hardware_pv_test_started"]+["hardware_pv_test_phase"]*3+["hardware_pv_test_result"])
            self.assertEqual([v["phase"] for k,v in rows[1:4]],[1,2,3])
            self.assertTrue(all(not v["eligible_for_live_curve"] and not v["eligible_for_live_control"] for k,v in rows))
            self.assertEqual(rows[-1][1]["shutdown"]["status"],"confirmed")
        with sqlite3.connect(self.manager.db.calibration) as db:
            self.assertEqual(db.execute("select count(*) from current_live_curve").fetchone()[0],0)
            self.assertEqual(db.execute("select count(*) from calibration_runs").fetchone()[0],0)
    async def test_hardware_test_fault_latches_and_blocks_both_modes(self):
        io=self.enable_hardware_test("overload");c=self.manager.live
        self.assertTrue(c.test_arm());self.assertTrue(c.test_start())
        await asyncio.wait_for(c.task,20)
        self.assertEqual(c.test_status,"failed")
        self.assertIn("electrical_limit",c.test_error)
        self.assertEqual(c.test_shutdown,"confirmed")
        self.assertFalse(any(io.levels.values()))
        self.assertEqual(c.guard.get()["state"],"latched")
        self.assertFalse(c.test_arm());self.assertFalse(c.arm())
        self.assertFalse(c.test_start());self.assertFalse(c.start())
    async def test_hardware_test_changed_reserve_after_arm_never_writes(self):
        io=self.enable_hardware_test();c=self.manager.live
        self.assertTrue(c.test_arm())
        self.hass.states["input_number.reserve"].state="100"
        self.assertFalse(c.test_start())
        self.assertFalse(io.commands)
        self.assertIsNone(c.guard.get())

    async def test_measured_hardware_arm_requires_evidence_no_silent_fallback(self):
        io=self.enable_hardware_test();c=self.manager.live
        self.assertFalse(await c.test_arm_measured())
        self.assertEqual(c.test_error,"test_no_valid_measured_model")
        self.assertFalse(c.test_start());self.assertEqual(io.commands,[])
        self.assertIsNone(c.guard.get())

    async def test_measured_hardware_uses_reference_and_compares_without_promotion(self):
        io=self.enable_hardware_test();c=self.manager.live
        self.assertTrue(c.test_arm());self.assertTrue(c.test_start());await c.task
        self.assertEqual(c.test_status,"completed",c.test_error)
        first=c.test_details["run_id"];before=len(io.commands)
        self.assertTrue(await c.test_arm_measured(),c.test_error)
        self.assertEqual(len(io.commands),before)
        self.assertEqual(c.test_details["model"]["source"],"completed_reference_test_only")
        self.assertEqual(c.test_details["model"]["run_id"],first)
        self.assertFalse(c.start())
        self.assertTrue(c.test_start());await c.task
        self.assertEqual(c.test_status,"completed",c.test_error)
        self.assertEqual(c.test_shutdown,"confirmed")
        self.assertIsNone(c.guard.get())
        self.assertTrue(c.test_details["comparison"]["matched"])
        self.assertEqual(c.test_details["comparison"]["reference"]["run_id"],first)
        self.assertFalse(any(io.levels.values()))
        with sqlite3.connect(self.manager.db.calibration) as db:
            self.assertEqual(db.execute("select count(*) from current_live_curve").fetchone()[0],0)
            self.assertEqual(db.execute("select count(*) from calibration_runs").fetchone()[0],0)
        with sqlite3.connect(self.manager.db.observer) as db:
            result=json.loads(db.execute("select details_json from observer_runs where event_type='hardware_pv_test_result' order by id desc limit 1").fetchone()[0])
            self.assertEqual(result["variant"],"measured_feedback")
            self.assertTrue(result["comparison"]["matched"])
            self.assertFalse(result["eligible_for_live_control"] or result["eligible_for_live_curve"])

    async def test_measured_hardware_uses_selected_real_calibration_if_available(self):
        io=self.enable_hardware_test();c=self.manager.live
        self.assertTrue(c.arm());self.assertTrue(c.start());await asyncio.wait_for(c.task,20)
        self.assertEqual(c.status,"completed",c.error)
        before=len(io.commands)
        self.assertTrue(await c.test_arm_measured(),c.test_error)
        self.assertEqual(len(io.commands),before)
        self.assertEqual(c.test_details["model"]["source"],"selected_live_calibration")
        self.assertIsNone(c.test_details["model"]["baseline_run_id"])
        c.test_abort();self.assertFalse(c.test_start())

    async def test_measured_arming_abort_while_loading_never_arms(self):
        from unittest.mock import patch
        io=self.enable_hardware_test();c=self.manager.live
        original=self.manager._db;entered=asyncio.Event();resume=asyncio.Event()
        from adaptive_power_manager.hardware_pv_model import load_evidence
        async def hold(func,*args):
            if func is load_evidence:
                entered.set();await resume.wait()
                return object() # not accessed after cancellation
            return await original(func,*args)
        with patch.object(self.manager,"_db",side_effect=hold):
            task=asyncio.create_task(c.test_arm_measured());await asyncio.wait_for(entered.wait(),2)
            self.assertFalse(c.arm());self.assertFalse(c.test_arm());self.assertFalse(c.test_start())
            c.test_abort();resume.set();self.assertFalse(await task)
        self.assertEqual(io.commands,[]);self.assertIsNone(c.guard.get())

    async def test_combined_and_variable_hardware_profiles_isolated_and_compared(self):
        io=self.enable_hardware_test();c=self.manager.live
        self.assertTrue(c.test_arm());self.assertTrue(c.test_start());await c.task
        reference=c.test_details["run_id"]
        self.assertTrue(await c.test_arm_measured());self.assertTrue(c.test_start());await c.task
        prior=c.test_details["run_id"]
        self.assertEqual(c.test_status,"completed",c.test_error)
        before=len(io.commands)
        self.assertTrue(await c.test_arm_measured(),c.test_error)
        self.assertEqual(len(io.commands),before)
        model=c.test_details["model"]
        self.assertEqual(model["source"],"combined_completed_tests_only")
        self.assertEqual(model["source_run_ids"],(reference,prior))
        self.assertTrue(c.test_start());await c.task
        self.assertEqual(c.test_status,"completed",c.test_error)
        comparison=c.test_details["comparison"]
        self.assertTrue(comparison["matched"] and comparison["matched_previous_measured"])
        self.assertEqual(comparison["previous_measured"]["run_id"],prior)
        self.assertNotIn("steps",comparison["current"]["phases"][0])
        before=len(io.commands)
        self.assertTrue(await c.test_arm_measured("variable_steps"),c.test_error)
        self.assertEqual(len(io.commands),before)
        self.assertEqual(c.test_details["model"]["source_run_ids"],(reference,prior))
        self.assertTrue(c.test_start());await c.task
        self.assertEqual(c.test_status,"completed",c.test_error)
        self.assertEqual(c.test_shutdown,"confirmed")
        self.assertIsNone(c.guard.get());self.assertFalse(any(io.levels.values()))
        comparison=c.test_details["comparison"]
        self.assertFalse(comparison["matched"] or comparison["matched_previous_measured"])
        self.assertEqual(comparison["current"]["profile_name"],"variable_steps")
        self.assertIsNone(comparison["reference"])
        self.assertTrue(comparison["current"]["complete"])
        with sqlite3.connect(self.manager.db.observer) as db:
            r=json.loads(db.execute("select details_json from observer_runs where event_type='hardware_pv_test_result' order by id desc limit 1").fetchone()[0])
            self.assertEqual(r["variant"],"measured_variable")
            self.assertEqual(len(r["comparison"]["current"]["phases"][0]["steps"]),13)
            self.assertFalse(r["eligible_for_live_control"] or r["eligible_for_live_curve"])
        with sqlite3.connect(self.manager.db.calibration) as db:
            self.assertEqual(db.execute("select count(*) from current_live_curve").fetchone()[0],0)

    async def test_locked_default_arm_does_not_write(self):
        c=self.manager.live
        self.assertFalse(c.arm());self.assertFalse(c.start())
        io=self.enable()
        self.assertFalse(c.start())
        self.assertTrue(c.arm())
        self.assertEqual(io.commands,[])
        c.armed_until=time.monotonic()-1
        self.assertFalse(c.start())
        self.assertEqual(io.commands,[])
    async def test_full_real_mode_flow_and_atomic_publication(self):
        io=self.enable()
        c=self.manager.live
        self.assertTrue(c.arm());self.assertTrue(c.start())
        self.assertFalse(c.start())
        self.assertFalse(await self.manager.start_simulation())
        await asyncio.wait_for(c.task,20)
        self.assertEqual(c.status,"completed",c.error)
        self.assertEqual(c.count,123)
        self.assertEqual(c.shutdown,"confirmed")
        self.assertIsNone(c.guard.get())
        self.assertFalse(any(io.levels.values()))
        with sqlite3.connect(self.manager.db.calibration) as db:
            self.assertEqual(db.execute("select count(*) from current_live_curve").fetchone()[0],1)
            self.assertEqual(db.execute("select mode,status from calibration_runs").fetchone(),("live","completed"))
            self.assertEqual(db.execute("select count(*) from calibration_points").fetchone()[0],123)
            details=json.loads(db.execute("select details_json from calibration_runs").fetchone()[0])
            timing=details["quality"]["measurement_timing"]
            self.assertGreater(timing["short_points"],0)
            self.assertGreater(timing["full_points"],0)
            self.assertEqual(timing["short_points"]+timing["full_points"],123)
            self.assertEqual(timing["suspect_short_points"],0)
            raw=json.loads(db.execute("select raw_json from calibration_points limit 1").fetchone()[0])
            self.assertTrue(all(r["mode"]=="live" for r in raw))
    async def test_failed_unstable_point_persists_all_rejected_raw_vectors(self):
        io=self.enable("persistent_drift")
        c=self.manager.live
        self.assertTrue(c.arm());self.assertTrue(c.start())
        await asyncio.wait_for(c.task,20)
        self.assertEqual(c.status,"failed")
        self.assertIn("measurement_stability_timeout",c.error)
        self.assertEqual(c.shutdown,"confirmed")
        self.assertEqual(c.guard.get()["state"],"latched")
        self.assertFalse(any(io.levels.values()))
        with sqlite3.connect(self.manager.db.calibration) as db:
            attempt=db.execute("select phase,target,status,reason,details_json,raw_json from calibration_attempts where status='failed'").fetchone()
            self.assertEqual(attempt[:3],(1,60.,"failed"))
            self.assertIn("measurement_stability_timeout",attempt[3])
            d=json.loads(attempt[4]);raw=json.loads(attempt[5])
            self.assertGreater(len(raw),60)
            self.assertEqual(d["acquired_vectors"],len(raw))
            self.assertFalse(d["last_full_window"]["eligible"])
            self.assertEqual(d["shutdown"]["status"],"confirmed")
            self.assertEqual(db.execute("select count(*) from calibration_points where target=60").fetchone()[0],0)
            self.assertEqual(db.execute("select count(*) from calibration_attempts where status='accepted'").fetchone()[0],12)
            self.assertEqual(db.execute("select count(*) from current_live_curve").fetchone()[0],0)

    async def test_real_fault_latched_no_curve_and_recovery_only_zero(self):
        io=self.enable("comm");c=self.manager.live
        self.assertTrue(c.arm());self.assertTrue(c.start())
        with self.assertLogs("adaptive_power_manager.live_controller",level="CRITICAL"):
            await asyncio.wait_for(c.task,10)
        self.assertEqual(c.shutdown,"unconfirmed")
        self.assertEqual(c.guard.get()["state"],"latched")
        self.assertFalse(c.arm());self.assertFalse(c.start())
        with sqlite3.connect(self.manager.db.calibration) as db:
            self.assertEqual(db.execute("select count(*) from current_live_curve").fetchone()[0],0)
            self.assertEqual(db.execute("select count(*) from calibration_curves").fetchone()[0],0)
        # Simulated operator has inspected hardware and restored communications.
        recovered_io=self.enable()
        self.assertTrue(c.recover())
        await asyncio.wait_for(c.task,10)
        self.assertTrue(all(v==0 for p,v in recovered_io.commands))
        self.assertIsNone(c.guard.get())
        self.assertEqual(c.armed_until,0)
    async def test_restart_with_marker_only_zero_no_auto_clear(self):
        c=self.manager.live
        c.guard.reserve("previous",c.fingerprint)
        io=self.enable()
        await c.setup()
        self.assertTrue(c.busy)
        await asyncio.wait_for(c.task,10)
        self.assertTrue(io.commands)
        self.assertTrue(all(v==0 for p,v in io.commands))
        self.assertEqual(c.guard.get()["state"],"latched")
        self.assertFalse(c.arm())
