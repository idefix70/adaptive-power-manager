"""Archived telemetry and purely fictional counterfactuals; no Home Assistant IO."""
from dataclasses import replace
from pathlib import Path
import hashlib
import json
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import test_apm  # package bootstrap for the standard-library suite

from adaptive_power_manager.hardware_pv_dynamics import (
    Case, Tick, ReplayPlan, STRATEGIES, PROFILES, TEST_PROFILES, KEYS,
    _load, compare_dynamics, simulate)
from adaptive_power_manager.hardware_pv_model import PhaseModel, phase_metrics, summarize
from adaptive_power_manager.database import Database


MODEL=PhaseModel.validated(((0,0),(35,100),(45,400),(55,900),(70,1700)),3.)
PLAN=ReplayPlan("variable_steps",(1900.,2000.,2100.),50.)


def simple_case(name="variable_steps"):
    plan=replace(PLAN,profile_name=name)
    # Fictional asynchronous report cadence; no actual hardware data in tests.
    ticks=tuple(Tick(float(t),(t-.2,)*5+(t-.4,t-.3),230.,(t-.2,)*15)
                for t in range(1,plan.duration+1))
    return Case(plan,1,ticks,MODEL,{},(2.,3.),(2.,),(2.,3.),(.95,1.))


def archive(db, *, omit_variable=False, invalid=None):
    """Construct two small deterministic, consistent *fixture* runs."""
    db.initialize()
    for name in PROFILES:
        if name=="variable_steps" and omit_variable:
            continue
        plan=replace(PLAN,profile_name=name)
        variant="measured_feedback" if name=="reference_steps" else "measured_variable"
        run=f"fixture-{name}"
        common={"run_id":run,"mode":"supervised_hardware_test","variant":variant,
                "eligible_for_live_control":False,"eligible_for_live_curve":False}
        energy={"unknown_seconds":0,"dropped_records":0}
        metadata={"profile_name":name,"virtual_caps_w":list(plan.caps),"reserve_w":plan.reserve,
                  "synthetic_phase_seconds":plan.duration,"synthetic_steps":[list(x) for x in TEST_PROFILES[name]],
                  "concurrent_phases":1}
        model={"source":"combined_completed_tests_only","test_only":True,"phases":{
            str(p):{"knots_230v":MODEL.knots,"max_setpoint_pct":MODEL.max_level,"reaction_wait_s":3.}
            for p in (1,2,3)}}
        profile={"fixture":True}
        if invalid=="mismatch" and name=="variable_steps":
            profile["other"]=True
        db.observer_event(0,"hardware_pv_test_started",dict(common,version="0.3.20",plan=metadata,
                          model=model,profile=profile,temperature_limit_c=95.,temperature_margin_c=2.))
        metrics=[]
        for p in (1,2,3):
            rows=[]
            for t in range(0,164):
                level=45. if 12<=t<32 else 0.
                readings={}
                for q in (1,2,3):
                    a=level if q==p else 0.
                    vals=(a,a,400. if a else 0.,400/230 if a else 0.,230.)
                    readings.update({f"{key}{q}":{"value":v,"reported":1000+t-.1,
                                                  "status":"fresh"} for key,v in zip(KEYS,vals)})
                rows.append({"wall":1000+t,"mono":2000+t,"phase":p,
                             "actual_grid_reports":[1000+t-.2,1000+t-.3],
                             "actual_grid_net_w":-500.,"actual_grid_reason":None,
                             "actual_heater_power_w":400. if level else 0.,
                             "readings":readings,"stage":"profile" if t<160 else "shutdown"})
            cmds=[{"phase":p,"percentage":45.,"wall":1010.,"ack_wall":1010.}]
            cmds.extend({"phase":q,"percentage":0.,"wall":1030.,"ack_wall":1030.} for q in (1,2,3))
            cmds.extend({"phase":q,"percentage":0.,"wall":1160.,"ack_wall":1160.} for q in (1,2,3))
            batch=dict(common,phase=p,phase_start_mono=2000.,profile_name=name,
                       completed_phases=list(range(1,p+1)),energy=energy,raw=rows,commands=cmds,
                       transitions=[{"phase":p,"old_pct":0.,"new_pct":45.,"ack_wall":1010.,
                                     "feedback_confirmed_wall":1012.}])
            if invalid=="missing_zero" and name=="variable_steps" and p==2:
                batch["raw"][-2]["readings"]["wp3"]["value"]=100.
            metrics.append(phase_metrics(batch,plan))
            db.observer_event(0,"hardware_pv_test_phase",batch)
        d=dict(common,status="completed",completed_phases=[1,2,3],shutdown={"status":"confirmed"},
               energy=energy,plan=metadata,model=model,comparison={"current":summarize(metrics)})
        if invalid=="failed" and name=="variable_steps":
            d["status"]="failed"
        if invalid=="drop" and name=="variable_steps":
            d["energy"]={"unknown_seconds":1,"dropped_records":0}
        if invalid=="eligible" and name=="variable_steps":
            d["eligible_for_live_curve"]=True
        db.observer_event(0,"hardware_pv_test_result",d)


class DynamicsTests(unittest.TestCase):
    def test_matched_measured_archive_is_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            db=Database(tmp)
            archive(db)
            before=hashlib.sha256(db.observer.read_bytes()).hexdigest()
            result=compare_dynamics(db.observer)
            self.assertEqual(result["status"],"limited")
            self.assertFalse(result["eligible_for_live_control"] or result["eligible_for_live_curve"])
            self.assertEqual(before,hashlib.sha256(db.observer.read_bytes()).hexdigest())
            self.assertEqual(set(result["summary"]["measured_baseline"]),set(PROFILES))
            self.assertEqual(len(result["details"]["trials"]),4)
            self.assertTrue(result["model_not_validated_for_new_commands"])
            self.assertEqual(len(_load(db.observer)),2)
            for s in result["details"]["trials"].values():
                for scenario in s.values():
                    for profile in scenario.values():
                        self.assertEqual(len(profile["phases"]),3)
            with sqlite3.connect(db.calibration) as c:
                self.assertEqual(c.execute("select count(*) from current_live_curve").fetchone()[0],0)

    def test_incomplete_or_unmatched_runs_never_used(self):
        for invalid in ("mismatch","failed","drop","eligible","missing_zero"):
            with self.subTest(invalid=invalid), tempfile.TemporaryDirectory() as tmp:
                db=Database(tmp);archive(db,invalid=invalid)
                self.assertEqual(compare_dynamics(db.observer)["status"],"no_data")
        with tempfile.TemporaryDirectory() as tmp:
            db=Database(tmp);archive(db,omit_variable=True)
            self.assertEqual(compare_dynamics(db.observer)["status"],"no_data")

    def test_bounded_causal_command_trace(self):
        c=simple_case()
        for strategy in STRATEGIES:
            out=simulate(c,strategy,(2.,2.,2.,1.),trace=True)
            self.assertTrue(out["confirmed_zero"])
            self.assertIsNone(out["fault"])
            self.assertLessEqual(out["capture_pct"],100.)
            self.assertGreater(out["capture_pct"],0.)
            last=None
            for event in out["command_trace"]:
                x,t=event["level"],event["t"]
                if x:
                    self.assertGreaterEqual(x,MODEL.first_positive_level)
                    self.assertLessEqual(x,MODEL.max_level)
                    self.assertAlmostEqual(x*2,round(x*2))
                    self.assertLessEqual(MODEL.upper(x,230.),event["usable_w"]+1e-6)
                    if last is not None:
                        match=[v for v in out["confirmation_trace"] if
                               last["t"]<v["t"]<=t and v["level"]==last["level"]]
                        self.assertTrue(match)
                        if last["level"]==0:
                            self.assertLess(match[-1]["t"],t)
                last=event

    def test_no_future_profile_information(self):
        c=simple_case()
        first=simulate(c,STRATEGIES[-1],(2.,2.,2.,.95),trace=True)
        changed=list(TEST_PROFILES["variable_steps"])
        # Exactly identical first 10+15+12+10+14=61 seconds.
        changed[5]=(changed[5][0],.1)
        with patch.dict(TEST_PROFILES,{"variable_steps":tuple(changed)}):
            second=simulate(c,STRATEGIES[-1],(2.,2.,2.,.95),trace=True)
        self.assertEqual([x for x in first["command_trace"] if x["t"]<61],
                         [x for x in second["command_trace"] if x["t"]<61])

    def test_report_loss_latches_and_never_resumes(self):
        for strategy in STRATEGIES:
            out=simulate(simple_case(),strategy,(2.,2.,3.,1.),report_loss=True,trace=True)
            self.assertTrue(out["confirmed_zero"])
            self.assertEqual(out["fault"],"modeled_feedback_stale")
            self.assertFalse(any(c["level"]>0 for c in out["command_trace"] if c["t"]>=52))
            self.assertTrue(any(c["level"]==0 and 52<=c["t"]<66 for c in out["command_trace"]))

    def test_zero_requires_two_new_all_phase_vectors(self):
        c=simple_case()
        # Withhold the other phases' report advances across the zero
        # interruption while single-phase and grid reports keep advancing.
        ticks=tuple(replace(t,all_phase_stamps=(min(t.t-.2,82.),)*15)
                    if 82<=t.t<105 else t for t in c.ticks)
        out=simulate(replace(c,ticks=ticks),STRATEGIES[-1],(2.,2.,2.,1.),trace=True)
        off=[x for x in out["confirmation_trace"] if x["level"]==0]
        self.assertFalse(any(83<x["t"]<105 for x in off))
        self.assertFalse(any(x["level"]>0 and 83<x["t"]<105 for x in out["command_trace"]))


if __name__=="__main__":
    unittest.main()
