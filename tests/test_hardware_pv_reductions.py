"""Archive comparison and virtual reports; all fixture commands are fictional."""
import hashlib
import tempfile
import unittest
from dataclasses import replace
from test_hardware_pv_response import response_archive, fixture_batch, training_model
from test_hardware_pv_dynamics import MODEL, PLAN, simple_case
from adaptive_power_manager.database import Database
from adaptive_power_manager.hardware_pv_dynamics import _load, STRATEGIES
from adaptive_power_manager.hardware_pv_response import load_runs,fit,_fit_summary,simulate_response
from adaptive_power_manager.hardware_pv_adaptive import normalized
from adaptive_power_manager.hardware_pv_reductions import compare_reductions,MODES,VARIANTS
from adaptive_power_manager.hardware_pv_model import phase_metrics,summarize


def adaptive_archive(db,invalid_peer=False):
    response_archive(db)
    legacy=_load(db.observer)
    old,profile,limit,margin,_,_=legacy[1][1]
    training=[r for r in load_runs(db.observer,legacy) if r.profile=="reference_steps"]
    fits=[fit([r.traces[p-1] for r in training]) for p in (1,2,3)]
    import math
    metadata=normalized(dict(old,adaptive_response={"version":"0.3.22",
        "held_out_variable_run_id":legacy[1][0],"test_only":True,"existing_reaction_wait_is_minimum":True,
        "no_extrapolation":True,"wp_timing_not_physical_switching":True,
        "fit":{str(p):dict(_fit_summary(f),shared_support_pct=(
            math.ceil(2*max(MODEL.first_positive_level,f.curve.first_positive_level))/2.,
            math.floor(2*min(MODEL.max_level,f.curve.max_level))/2.)) for p,f in enumerate(fits,1)}}))
    plan=replace(PLAN,profile_name="variable_steps")
    start_plan={"profile_name":plan.profile_name,"virtual_caps_w":list(plan.caps),
        "reserve_w":plan.reserve,"synthetic_phase_seconds":plan.duration,
        "synthetic_steps":list(map(list,plan.metadata()["synthetic_steps"])),"concurrent_phases":1}
    for name,rise,fraction in (("adaptive_750",750.,.9),("adaptive_1000",1000.,.95)):
        variant="measured_variable_"+name
        run="test-"+name
        common={"run_id":run,"mode":"supervised_hardware_test","variant":variant,
                 "eligible_for_live_control":False,"eligible_for_live_curve":False}
        meta=dict(start_plan,strategy={"name":name,"rise_limit_w":rise,"observed_headroom_fraction":fraction,
            "existing_reaction_wait_is_minimum":True,"wp_response_gate":True})
        db.observer_event(0,"hardware_pv_test_started",dict(common,version="0.3.23",
            plan=meta,model=metadata,profile=profile,temperature_limit_c=limit,temperature_margin_c=margin))
        metrics=[]
        for p in (1,2,3):
            batch=fixture_batch(run,p,plan.profile_name,variant)
            batch["strategy_name"]=name
            metrics.append(phase_metrics(batch,plan))
            db.observer_event(0,"hardware_pv_test_phase",batch)
        d=dict(common,status="failed" if invalid_peer and name=="adaptive_1000" else "completed",
                completed_phases=[1,2,3],shutdown={"status":"confirmed"},energy={"unknown_seconds":0,"dropped_records":0},
                plan=meta,model=metadata,comparison={"current":summarize(metrics)})
        db.observer_event(0,"hardware_pv_test_result",d)


class ReductionTests(unittest.TestCase):
    def test_two_matching_archives_and_crossed_clocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            db=Database(tmp);adaptive_archive(db)
            before=hashlib.sha256(db.observer.read_bytes()).hexdigest()
            r=compare_reductions(db.observer)
            self.assertEqual(r["status"],"limited",r["summary"])
            self.assertEqual(set(r["details"]["trials"]),set(VARIANTS))
            for modes in r["details"]["trials"].values():
                self.assertEqual(set(modes),set(MODES))
                for scenarios in modes.values():
                    for clocks in scenarios.values():
                        self.assertEqual(set(clocks),set(VARIANTS))
            self.assertTrue(r["no_hardware_commands"])
            self.assertFalse(r["eligible_for_live_curve"] or r["eligible_for_live_control"])
            self.assertEqual(before,hashlib.sha256(db.observer.read_bytes()).hexdigest())

    def test_failed_peer_not_accepted(self):
        with tempfile.TemporaryDirectory() as tmp:
            db=Database(tmp);adaptive_archive(db,True)
            r=compare_reductions(db.observer)
            self.assertEqual(r["status"],"no_data")
            self.assertEqual(r["summary"]["reason"],"matching_completed_adaptive_pair_required")

    def test_fault_suppresses_rises_in_every_mode(self):
        f=training_model()
        case=simple_case("variable_steps")
        for mode in MODES:
            r=simulate_response(case,STRATEGIES[2],f,report_loss=True,trace=True,
                                reduction_mode=mode,keep_min_wait=True)
            self.assertTrue(r["confirmed_zero"])
            self.assertIsNotNone(r["fault"])
            self.assertFalse(any(c["level"]>0 for c in r["command_trace"] if c["t"]>=52))
