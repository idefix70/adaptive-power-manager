"""Empirical response validation and pure counterfactuals, invented fixtures only."""
from dataclasses import replace
from pathlib import Path
import hashlib
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import test_apm
from test_hardware_pv_dynamics import MODEL, PLAN, simple_case, archive

from adaptive_power_manager.database import Database
from adaptive_power_manager.hardware_pv_dynamics import PROFILES,TEST_PROFILES,STRATEGIES,KEYS,_load,_nominal
from adaptive_power_manager.hardware_pv_model import phase_metrics,summarize
from adaptive_power_manager.hardware_pv_response import (
    _trace,load_runs,observations,fit,Plant,Shape,validate_trace,simulate_response,compare_response)


def fixture_batch(run,p,name,variant,scale=1.):
    # Fictional electrical response: WP changes at 3 s, SLP/ILP at 1 s.
    sequence=[(0.,0.),(12.,35.),(29.,45.),(46.,55.),(63.,0.),
              (75.,45.),(90.,65.),(110.,0.),(125.,55.),(143.,0.),(160.,0.)]
    raw=[]
    for t in range(164):
        valid_level=next((v for a,v in reversed(sequence) if t>=a+1),0.)
        wp_level=next((v for a,v in reversed(sequence) if t>=a+3),0.)
        wp=_nominal(MODEL,wp_level,230.)*scale
        readings={}
        for q in (1,2,3):
            vals=(valid_level,valid_level,wp,wp/230.,230.) if p==q else (0.,0.,0.,0.,230.)
            readings.update({f"{key}{q}":{"value":v,"reported":1000+t-.1,
                                          "status":"fresh"} for key,v in zip(KEYS,vals)})
        raw.append({"wall":1000+t,"mono":2000+t,"phase":p,
                    "actual_grid_reports":[1000+t-.2,1000+t-.3],"actual_grid_net_w":-500.,
                    "actual_grid_reason":None,"actual_heater_power_w":wp,
                    "readings":readings,"stage":"profile" if t<160 else "shutdown"})
    commands=[];transitions=[];previous=0.
    for t,level in sequence:
        phases=(p,) if level>0 else (1,2,3)
        for q in phases:
            commands.append({"phase":q,"percentage":level,"wall":1000+t,"ack_wall":1000+t})
        if level>0:
            transitions.append({"phase":p,"old_pct":previous,"new_pct":level,"ack_wall":1000+t,
                                "feedback_confirmed_wall":1000+t+1})
        previous=level
    return {"run_id":run,"mode":"supervised_hardware_test","variant":variant,
            "eligible_for_live_control":False,"eligible_for_live_curve":False,"phase":p,
            "phase_start_mono":2000.,"profile_name":name,"completed_phases":list(range(1,p+1)),
            "energy":{"unknown_seconds":0,"dropped_records":0},"raw":raw,"commands":commands,
            "transitions":transitions}


def response_archive(db,holdout_scale=1.,invalid_legacy=False):
    db.initialize()
    for version,name in (("0.3.18","reference_steps"),("0.3.19","reference_steps"),
                         ("0.3.20","reference_steps"),("0.3.20","variable_steps")):
        run=f"{version}-{name}";variant="measured_variable" if name=="variable_steps" else "measured_feedback"
        common={"run_id":run,"mode":"supervised_hardware_test","variant":variant,
                "eligible_for_live_control":False,"eligible_for_live_curve":False}
        energy={"unknown_seconds":0,"dropped_records":0}
        plan=replace(PLAN,profile_name=name)
        metadata={"profile_name":name,"virtual_caps_w":list(plan.caps),"reserve_w":plan.reserve,
                  "synthetic_phase_seconds":plan.duration,"synthetic_steps":[list(x) for x in TEST_PROFILES[name]],
                  "concurrent_phases":1}
        model={"source":"combined_completed_tests_only","test_only":True,"phases":{
            str(p):{"knots_230v":MODEL.knots,"max_setpoint_pct":MODEL.max_level,"reaction_wait_s":3.}
            for p in (1,2,3)}}
        db.observer_event(0,"hardware_pv_test_started",dict(common,version=version,plan=metadata,
                          model=model,profile={"fixture":True},temperature_limit_c=95.,temperature_margin_c=2.))
        metrics=[]
        for p in (1,2,3):
            batch=fixture_batch(run,p,name,variant,holdout_scale if name=="variable_steps" else 1.)
            metrics.append(phase_metrics(batch,plan))
            db.observer_event(0,"hardware_pv_test_phase",batch)
        d=dict(common,status="failed" if invalid_legacy and version!="0.3.20" else "completed",
               completed_phases=[1,2,3],shutdown={"status":"confirmed"},energy=energy,
               plan=metadata,model=model,comparison={"current":summarize(metrics)})
        db.observer_event(0,"hardware_pv_test_result",d)


def training_model():
    traces=[_trace(fixture_batch(str(i),1,"reference_steps","measured_feedback")) for i in range(3)]
    return fit(traces)


class ResponseTests(unittest.TestCase):
    def test_report_response_and_confirmation_are_separate(self):
        fit_model=training_model()
        self.assertEqual(fit_model.confirmation[1],1.)
        self.assertGreater(fit_model.shapes["up"]["typical"].settled,1.)
        self.assertEqual(fit_model.counts["down"],0)
        self.assertEqual(fit_model.shapes["down"],fit_model.shapes["zero"])
        trace=_trace(fixture_batch("heldout",1,"reference_steps","measured_feedback"))
        out=validate_trace(trace,fit_model)
        self.assertEqual(out["coverage_pct"],100.)
        self.assertLess(out["empirical"]["mae_w"],out["reference"]["mae_w"])
        self.assertNotIn(trace.run_id,fit_model.run_ids)
        self.assertTrue(any(x.direction=="up" for x in observations(trace)))

    def test_unknown_out_of_support_is_not_extrapolated(self):
        model=training_model()
        plant=Plant(model)
        plant.command(10.,model.curve.max_level+1)
        self.assertIsNone(plant.at(20.))
        plant.command(21.,45.)
        self.assertIsNone(plant.at(21.))
        self.assertIsNotNone(plant.at(30.))
        plant.command(31.,model.curve.first_positive_level-1)
        self.assertIsNone(plant.at(40.))
        plant.command(41.,0.)
        self.assertEqual(plant.at(50.),0.)

    def test_all_folds_train_without_held_out_run_and_archive_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            db=Database(tmp);response_archive(db)
            before=hashlib.sha256(db.observer.read_bytes()).hexdigest()
            report=compare_response(db.observer)
            self.assertEqual(report["status"],"limited")
            self.assertEqual(report["summary"]["run_count"],4)
            self.assertEqual(report["summary"]["regular_scenarios"],9)
            self.assertFalse(report["eligible_for_live_control"] or report["eligible_for_live_curve"])
            self.assertEqual(hashlib.sha256(db.observer.read_bytes()).hexdigest(),before)
            for run,fold in report["details"]["folds"].items():
                for model in fold["fit"].values():
                    self.assertNotIn(run,model["training_run_ids"])
                    self.assertEqual(len(model["training_run_ids"]),3)
            self.assertEqual(len(report["details"]["trials"]["adaptive_1000"]),10)
            # Changing the entire held-out profile changes its scores, not
            # any training parameters used for that fold.
            with tempfile.TemporaryDirectory() as other:
                d2=Database(other);response_archive(d2,holdout_scale=.97)
                changed=compare_response(d2.observer)
                name="0.3.20-variable_steps"
                a=report["details"]["folds"][name];b=changed["details"]["folds"][name]
                self.assertEqual(a["fit"],b["fit"])
                self.assertNotEqual(a["validation"],b["validation"])

    def test_insufficient_completed_archives(self):
        with tempfile.TemporaryDirectory() as tmp:
            db=Database(tmp);response_archive(db,invalid_legacy=True)
            out=compare_response(db.observer)
            self.assertEqual(out["status"],"no_data")
        with tempfile.TemporaryDirectory() as tmp:
            db=Database(tmp);archive(db,omit_variable=True)
            self.assertEqual(compare_response(db.observer)["status"],"no_data")

    def test_invalid_final_off_or_report_gap_rejected(self):
        batch=fixture_batch("r",1,"reference_steps","measured_feedback")
        batch["raw"][-2]["readings"]["wp3"]["value"]=100.
        with self.assertRaises(ValueError):_trace(batch)
        batch=fixture_batch("r",1,"reference_steps","measured_feedback")
        del batch["raw"][50:55]
        with self.assertRaises(ValueError):_trace(batch)

    def test_supported_causal_counterfactual(self):
        c=simple_case();model=training_model()
        for strategy in STRATEGIES:
            result=simulate_response(c,strategy,model,trace=True)
            self.assertTrue(result["confirmed_zero"])
            self.assertIsNone(result["fault"])
            self.assertGreater(result["capture_pct"],0)
            last=None
            for event in result["command_trace"]:
                if event["level"]>0:
                    lo,hi=result["supported_levels"]
                    self.assertTrue(lo<=event["level"]<=hi)
                    self.assertLessEqual(MODEL.upper(event["level"],230.),event["usable_w"]+1e-6)
                    if last is not None:
                        confirmed=[x for x in result["confirmation_trace"] if
                                   last["t"]<x["t"]<=event["t"] and x["level"]==last["level"]]
                        self.assertTrue(confirmed)
                        if last["level"]==0:self.assertLess(confirmed[-1]["t"],event["t"])
                last=event
        first=simulate_response(c,STRATEGIES[-1],model,trace=True)
        changed=list(TEST_PROFILES[c.plan.profile_name]);changed[5]=(changed[5][0],.1)
        with patch.dict(TEST_PROFILES,{c.plan.profile_name:tuple(changed)}):
            second=simulate_response(c,STRATEGIES[-1],model,trace=True)
        self.assertEqual([x for x in first["command_trace"] if x["t"]<61],
                         [x for x in second["command_trace"] if x["t"]<61])

    def test_report_loss_and_zero_vector_gate(self):
        model=training_model();c=simple_case()
        out=simulate_response(c,STRATEGIES[-1],model,"late",power="high",report_loss=True,trace=True)
        self.assertEqual(out["fault"],"modeled_feedback_stale")
        self.assertTrue(out["confirmed_zero"])
        self.assertFalse(any(x["level"]>0 and x["t"]>=52 for x in out["command_trace"]))
        ticks=tuple(replace(t,all_phase_stamps=(min(t.t-.2,82.),)*15)
                    if 82<=t.t<105 else t for t in c.ticks)
        out=simulate_response(replace(c,ticks=ticks),STRATEGIES[-1],model,trace=True)
        self.assertFalse(any(x["level"]==0 and 83<x["t"]<105 for x in out["confirmation_trace"]))
        self.assertFalse(any(x["level"]>0 and 83<x["t"]<105 for x in out["command_trace"]))


if __name__=="__main__":
    unittest.main()
