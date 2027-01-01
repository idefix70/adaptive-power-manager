"""Frozen experimental evidence and matched *supervised* A/B test reporting.

Read-only archive loaders; no hardware service calls, no production curve or
strategy selection. Real command/guard ownership stays in HardwarePVTest.
"""
from dataclasses import dataclass,replace
from statistics import median
import json
import math

from .const import PHASES
from .hardware_pv_test import ADAPTIVE_TEST_POLICIES
from .hardware_pv_model import load_evidence,phase_metrics,summarize,valid_energy,number
from .hardware_pv_dynamics import _load,_nominal,_test_only
from .hardware_pv_response import load_runs,fit,_fit_summary


def normalized(value):
    return json.loads(json.dumps(value,allow_nan=False))


def variant_name(plan,evidence):
    if plan.strategy_name!="default":
        return "measured_variable_"+plan.strategy_name
    return ("measured_variable" if plan.profile_name=="variable_steps" else "measured_feedback") if evidence else "reference_nominal"


@dataclass(frozen=True)
class AdaptiveEvidence:
    guard: object
    fits: tuple
    held_out_run: str
    adaptive_test_only=True

    @property
    def phases(self):
        return self.guard.phases

    @property
    def baseline(self):
        return self.guard.baseline

    @property
    def previous_measured(self):
        return self.guard.previous_measured

    def support(self,phase):
        g=self.phases[phase-1];f=self.fits[phase-1].curve
        lo=math.ceil(2*max(g.first_positive_level,f.first_positive_level))/2.
        hi=math.floor(2*min(g.max_level,f.max_level))/2.
        if not 0<lo<=hi<=100:
            raise ValueError("no shared positive test support")
        return lo,hi

    def clamp(self,phase,level):
        lo,hi=self.support(phase)
        if level<lo:
            return 0.
        return min(hi,math.floor(level*2)/2.)

    def wp_ready(self,phase,level,voltage,measured,stamp,ack,direction):
        # Only a rise is gated. The real guard is still responsible for
        # freshness, electrical/thermal checks and confirmed all-phase zero.
        if level==0:
            return 0<=measured<=2.
        if (stamp is None or ack is None or not all(math.isfinite(x) for x in (stamp,ack,voltage,measured))
                or stamp<=ack or direction not in ("up","down")):
            return False
        f=self.fits[phase-1]
        if self.clamp(phase,level)!=level:
            return False
        try:
            expected=_nominal(f.curve,level,voltage)
        except ValueError:
            return False
        return (stamp>=ack+f.shapes[direction]["typical"].settled
                and abs(measured-expected)<=max(25.,.12*expected))

    def metadata(self):
        return dict(self.guard.metadata(),adaptive_response={"version":"0.3.22",
            "held_out_variable_run_id":self.held_out_run,
            "fit":{str(p):dict(_fit_summary(self.fits[p-1]),shared_support_pct=self.support(p))
                   for p in PHASES},
            "test_only":True,"existing_reaction_wait_is_minimum":True,
            "no_extrapolation":True,"wp_timing_not_physical_switching":True})


def load_adaptive_evidence(db,plan,profile,temp_limit,margin):
    """Rebuild the v0.3.22 held-out variable fit from validated source runs.

    No change to prior test-model evidence. Require the exact archived
    guard model and identical settings; no fallback to another policy.
    """
    if plan.strategy_name not in ADAPTIVE_TEST_POLICIES or plan.profile_name!="variable_steps":
        raise ValueError("test_adaptive_invalid_plan")
    pair=_load(db.observer)
    if not pair:
        raise ValueError("test_adaptive_matching_archives_required")
    variable=pair[1];old_model,old_profile,old_limit,old_margin,caps,reserve=variable[1]
    if (old_profile!=profile.metadata() or old_limit!=temp_limit or old_margin!=margin
            or caps!=plan.caps or reserve!=plan.reserve):
        raise ValueError("test_adaptive_settings_differ_from_archives")
    guard=load_evidence(db,replace(plan,strategy_name="default"),profile,temp_limit,margin)
    if normalized(guard.metadata())!=normalized(old_model):
        raise ValueError("test_adaptive_guard_model_changed")
    runs=load_runs(db.observer,pair)
    training=[r for r in runs if r.run_id!=variable[0] and r.profile=="reference_steps"]
    if len(training)<2 or len({r.run_id for r in training})!=len(training):
        raise ValueError("test_adaptive_independent_training_required")
    fits=tuple(fit([r.traces[p-1] for r in training]) for p in PHASES)
    evidence=AdaptiveEvidence(guard,fits,variable[0])
    for p in PHASES:
        evidence.support(p)
    return evidence


def phase_conditions(batch):
    """Context only; no matching/compensating unmeasured heater temperature."""
    p=batch["phase"]
    result={}
    for key in (f"vp{p}","bottom","top"):
        vals=[];last=-math.inf
        for row in batch["raw"]:
            if row.get("stage")!="profile":
                continue
            try:
                v=row["readings"][key];stamp=number(v["reported"])
                if v["status"]=="fresh" and stamp>last:
                    vals.append(number(v["value"]));last=stamp
            except (ValueError,TypeError,KeyError):
                continue
        result[key]={"min":min(vals),"median":round(median(vals),3),"max":max(vals),"reports":len(vals)} if vals else None
    return result


def adaptive_phase_metrics(batch,plan):
    metrics=phase_metrics(batch,plan)
    return dict(metrics,environment=phase_conditions(batch),
                capture_pct=round(100*metrics["useful_heat_wh"]/metrics["usable_wh"],3)
                if metrics["usable_wh"]>0 else None,
                positive_commands=sum(c["phase"]==batch["phase"] and c["percentage"]>0
                                      for c in batch["commands"]))


def adaptive_summary(metrics):
    return dict(summarize(metrics),positive_commands=sum(m["positive_commands"] for m in metrics))


def _plan_without_strategy(meta):
    return {k:v for k,v in meta.items() if k!="strategy"}


def _comparison_fields(m):
    return {k:m[k] for k in ("usable_wh","useful_heat_wh","capture_pct","heater_wh",
                             "fictional_import_wh","fictional_import_s",
                             "fictional_import_peak_w","reserve_breach_wh","confirmed_count","positive_commands")}


def compare_adaptive_pair(db,plan,profile,temp_limit,margin,evidence,run_id,current,energy):
    """Only compare matched, completed, verified-off peer tests.

    Runs must have the same frozen response/guard evidence and all stored
    settings except the adaptive strategy itself. They are separate tests,
    not simultaneous measurements or an automatic selection.
    """
    peer_name="adaptive_1000" if plan.strategy_name=="adaptive_750" else "adaptive_750"
    out={"status":"waiting_for_matching_completed_peer","current_run_id":run_id,
         "current_strategy":plan.strategy_name,"peer_strategy":peer_name,
         "diagnostic_only":True,"eligible_for_live_control":False,"eligible_for_live_curve":False}
    if not current.get("complete") or not valid_energy({"energy":energy}):
        return dict(out,status="current_incomplete")
    wanted_plan=normalized(plan.metadata());wanted_model=normalized(evidence.metadata())
    peer_plan=replace(plan,strategy_name=peer_name)
    with db.connect(db.observer) as con:
        for rid,raw in con.execute("SELECT id,details_json FROM observer_runs WHERE event_type="
                                  "'hardware_pv_test_result' ORDER BY id DESC LIMIT 20"):
            try:
                d=json.loads(raw);peer_id=d["run_id"]
                if (peer_id==run_id or not _test_only(d) or d["status"]!="completed"
                        or d["variant"]!=variant_name(peer_plan,evidence) or not valid_energy(d)
                        or d["completed_phases"]!=list(PHASES) or d["shutdown"]["status"]!="confirmed"
                        or d["plan"]!=normalized(peer_plan.metadata())
                        or _plan_without_strategy(d["plan"])!=_plan_without_strategy(wanted_plan)
                        or d["model"]!=wanted_model):
                    continue
                match=con.execute("SELECT id,details_json FROM observer_runs WHERE event_type="
                    "'hardware_pv_test_started' AND id<? AND json_extract(details_json,'$.run_id')=? "
                    "ORDER BY id DESC LIMIT 1",(rid,peer_id)).fetchone()
                if not match:
                    continue
                sid,start=match[0],json.loads(match[1])
                if (not _test_only(start) or start["version"] not in ("0.3.23","0.3.24","0.3.25","0.3.26","0.3.27","0.3.28","0.3.29","0.3.30","0.3.31","0.3.32","0.3.33","0.3.34","0.3.35") or start["variant"]!=d["variant"]
                        or start["plan"]!=d["plan"] or start["model"]!=wanted_model
                        or start["profile"]!=profile.metadata() or start["temperature_limit_c"]!=temp_limit
                        or start["temperature_margin_c"]!=margin):
                    continue
                batches=[json.loads(r[0]) for r in con.execute("SELECT details_json FROM observer_runs WHERE "
                    "event_type='hardware_pv_test_phase' AND id>? AND id<? AND json_extract(details_json,'$.run_id')=? "
                    "ORDER BY id",(sid,rid,peer_id))]
                if [b["phase"] for b in batches]!=list(PHASES) or not all(
                        _test_only(b) and valid_energy(b) and b["variant"]==d["variant"]
                        and b.get("strategy_name")==peer_name and b["profile_name"]=="variable_steps"
                        and b["completed_phases"]==list(range(1,b["phase"]+1)) for b in batches):
                    continue
                # Independently re-evaluate archived WP and profile coverage.
                # Actual measured zero from the final guard is required;
                # no synthetic or failed-run substitution.
                rows=[adaptive_phase_metrics(b,peer_plan) for b in batches]
                peer=adaptive_summary(rows)
                if (not peer["complete"] or not d["comparison"]["current"]["complete"]
                        or any(abs(peer[k]-d["comparison"]["current"][k])>.02
                               for k in ("heater_wh","usable_wh","useful_heat_wh","fictional_import_wh"))
                        or any(m["start_approximated"] for m in rows)):
                    continue
                def deltas(a,b):
                    return {"capture_delta_pp":round(b["capture_pct"]-a["capture_pct"],3),
                            "useful_heat_delta_wh":round(b["useful_heat_wh"]-a["useful_heat_wh"],5),
                            "fictional_import_delta_wh":round(b["fictional_import_wh"]-a["fictional_import_wh"],5),
                            "confirmed_command_delta":b["confirmed_count"]-a["confirmed_count"],
                            "positive_command_delta":b["positive_commands"]-a["positive_commands"]}
                a,b=(current,peer) if plan.strategy_name=="adaptive_750" else (peer,current)
                result={"adaptive_750":dict(_comparison_fields(a),run_id=run_id if a is current else peer_id),
                        "adaptive_1000":dict(_comparison_fields(b),run_id=run_id if b is current else peer_id),
                        "delta_1000_minus_750":deltas(a,b),"phases":[]}
                for p,x,y in zip(PHASES,a["phases"],b["phases"]):
                    result["phases"].append({"phase":p,"adaptive_750":_comparison_fields(x),
                        "adaptive_1000":_comparison_fields(y),"delta_1000_minus_750":deltas(x,y),
                        "environment_750":x.get("environment"),"environment_1000":y.get("environment")})
                return dict(out,status="matched_settings_test_pair",comparison=result,
                            different_run_conditions_possible=True,not_a_live_recommendation=True)
            except (ValueError,TypeError,KeyError,IndexError,OverflowError):
                continue
    return out
