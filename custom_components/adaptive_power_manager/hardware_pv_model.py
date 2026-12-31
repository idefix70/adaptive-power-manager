"""Read-only, bounded evidence for the separately armed hardware test.

Neither experimental knots nor the comparison are published as calibration
curves or used by the normal PV shadow/production controller.
"""
from dataclasses import dataclass,replace
from statistics import median
import json
import math

from .const import PHASES


def number(x):
    if isinstance(x,bool) or not isinstance(x,(int,float)) or not math.isfinite(x):
        raise ValueError("invalid measured model number")
    return float(x)


@dataclass(frozen=True)
class PhaseModel:
    knots: tuple  # (setpoint %, conservative 230 V W)
    reaction_s: float

    @classmethod
    def validated(cls,points,delay=3.):
        points=tuple((number(x),number(y)) for x,y in points)
        if (len(points)<4 or points[0]!=(0.,0.) or points[-1][0]>100 or
                points[-1][1]<=0 or any(a[0]>=b[0] or a[1]>b[1] for a,b in zip(points,points[1:])) or
                any(x<0 or y<0 for x,y in points) or sum(y>0 for _,y in points)<3):
            raise ValueError("invalid or insufficient measured curve")
        return cls(points,min(5.,max(2.,number(delay))))

    @property
    def max_level(self):
        return self.knots[-1][0]

    @property
    def first_positive_level(self):
        return next(x for x,y in self.knots if y>0)

    def upper(self,level,voltage):
        if level<=0:return 0.
        if not 0<voltage or not 0<=level<=self.max_level:
            raise ValueError("outside measured model")
        for (x,a),(y,b) in zip(self.knots,self.knots[1:]):
            if level<=y:
                value=a+(b-a)*(level-x)/(y-x)
                scaled=value*(voltage/230.)**2
                # Heuristic interpolation/voltage uncertainty, not a
                # physical error bound or modification to the reserve.
                return scaled+max(10.,.05*scaled) if scaled>0 else 0.
        raise ValueError("outside measured model")

    def level(self,budget,voltage):
        if budget<=0:return 0.
        # Do not extrapolate into an unobserved positive range or above the
        # largest measured setpoint. Quantize only downwards (HALiveIO grid).
        lo=math.ceil(2*self.first_positive_level);hi=math.floor(2*self.max_level)
        if lo>hi or self.upper(lo/2.,voltage)>budget:return 0.
        while lo<hi:
            mid=(lo+hi+1)//2
            if self.upper(mid/2.,voltage)<=budget+1e-8:lo=mid
            else:hi=mid-1
        return lo/2.


@dataclass(frozen=True)
class ModelEvidence:
    source: str
    run_id: str
    phases: tuple
    baseline: dict | None
    previous_measured: dict | None=None
    source_run_ids: tuple=()
    merge_reason: str | None=None

    def metadata(self):
        return {"source":self.source,"run_id":self.run_id,"test_only":True,
                "voltage_normalization_approximate":True,"not_physical_upper_bound":True,
                "phases":{str(p):{"knots_230v":self.phases[p-1].knots,
                    "max_setpoint_pct":self.phases[p-1].max_level,
                    "reaction_wait_s":self.phases[p-1].reaction_s} for p in PHASES},
                "baseline_run_id":self.baseline.get("run_id") if self.baseline else None,
                "previous_measured_run_id":self.previous_measured.get("run_id") if self.previous_measured else None,
                "source_run_ids":self.source_run_ids or (self.run_id,),"merge_reason":self.merge_reason}


def valid_energy(d):
    e=d.get("energy",{})
    return e.get("dropped_records")==0 and e.get("unknown_seconds")==0


def _matching_runs(db,plan,profile,temp_limit,margin):
    """Only complete, confirmed, matched reference/first-generation tests.

    This is the mapping-scoped local DB. Exclude newer merged models and
    variable profiles so evidence cannot recursively shrink its own range.
    """
    runs=[]
    standard=replace(plan,profile_name="reference_steps")
    with db.connect(db.observer) as con:
        rows=con.execute("SELECT id,details_json FROM observer_runs WHERE event_type='hardware_pv_test_result' ORDER BY id DESC LIMIT 20").fetchall()
        for rid,raw in rows:
            try:
                d=json.loads(raw);run=d["run_id"]
                if (d.get("status")!="completed" or d.get("completed_phases")!=list(PHASES) or
                    d.get("shutdown",{}).get("status")!="confirmed" or not valid_energy(d) or
                    d.get("mode")!="supervised_hardware_test" or d.get("eligible_for_live_control") is not False or
                    d.get("eligible_for_live_curve") is not False):continue
                match=con.execute("SELECT id,details_json FROM observer_runs WHERE event_type='hardware_pv_test_started' AND id<? AND json_extract(details_json,'$.run_id')=? ORDER BY id DESC LIMIT 1",(rid,run)).fetchone()
                if not match:continue
                sid,raw_start=match;start=json.loads(raw_start);old=start["plan"];now=standard.metadata()
                if start.get("mode")!="supervised_hardware_test" or start.get("eligible_for_live_curve") is not False or start.get("eligible_for_live_control") is not False:continue
                variant=start.get("variant","reference_nominal" if start.get("version")=="0.3.18" else None)
                model=start.get("model")
                if d.get("variant",variant)!=variant or d.get("plan")!=old:continue
                if variant=="measured_feedback":
                    # No recursive self-training. The existing v0.3.19
                    # result must explicitly cite the reference run, with
                    # the same frozen model in start and successful result.
                    if (not isinstance(model,dict) or model.get("source")!="completed_reference_test_only" or
                            not model.get("run_id") or model.get("test_only") is not True or model!=d.get("model")):continue
                elif variant!="reference_nominal":continue
                if start.get("profile")!=profile.metadata() or start.get("temperature_limit_c")!=temp_limit or start.get("temperature_margin_c")!=margin:continue
                if old.get("profile_name","reference_steps")!="reference_steps":continue
                if any(old.get(k)!=json.loads(json.dumps(now[k])) for k in ("synthetic_steps","virtual_caps_w","reserve_w","concurrent_phases")):continue
                batches=[json.loads(r[0]) for r in con.execute("SELECT details_json FROM observer_runs WHERE event_type='hardware_pv_test_phase' AND id>? AND id<? AND json_extract(details_json,'$.run_id')=? ORDER BY id",(sid,rid,run))]
                if ([x.get("phase") for x in batches]!=list(PHASES) or not all(
                    valid_energy(x) and x.get("mode")=="supervised_hardware_test" and x.get("variant",variant)==variant and
                    x.get("eligible_for_live_curve") is False and x.get("eligible_for_live_control") is False
                    and x.get("completed_phases")==list(range(1,x["phase"]+1)) for x in batches)):continue
                summary=dict(summarize([phase_metrics(b,standard) for b in batches]),run_id=run,
                             profile_name="reference_steps",variant=variant)
                if not summary["complete"]:continue
                runs.append((run,variant,model,batches,summary))
            except (ValueError,TypeError,KeyError,IndexError,StopIteration):continue
    return runs


def _previous(db,plan,profile,temp_limit,margin):
    for run,variant,model,batches,summary in _matching_runs(db,plan,profile,temp_limit,margin):
        if variant=="reference_nominal":return run,batches
    return None,[]


def _phase_from_test(batch):
    """Stable post-confirmation vectors only, one sample per advancing WP report."""
    p=batch["phase"];raw=batch["raw"];commands=batch["commands"]
    points={0.:0.};lags=[]
    if not 0<len(raw)<=2400 or len(commands)>2400:raise ValueError("invalid reference batch")
    for t in batch["transitions"]:
        ack=number(t["ack_wall"]);confirmed=number(t["feedback_confirmed_wall"]);level=number(t["new_pct"])
        if t["phase"]!=p or not 0<level<=100 or not 0<confirmed-ack<=15:continue
        lags.append(confirmed-ack)
        stop=min((number(cmd["wall"]) for cmd in commands if cmd["phase"]==p and cmd["wall"]>ack),default=float("inf"))
        samples=[];last=-float("inf")
        for row in raw:
            w=number(row["wall"])
            if row.get("stage")!="profile" or row.get("phase")!=p or not confirmed+1<=w<stop:continue
            r=row["readings"]
            try:
                def read(k):
                    v=r[k];stamp=number(v["reported"])
                    if v["status"]!="fresh" or not ack<stamp<=w:raise ValueError("stale test evidence")
                    return number(v["value"]),stamp
                slp,_=read(f"slp{p}");ilp,_=read(f"ilp{p}");wp,stamp=read(f"wp{p}");vp,_=read(f"vp{p}")
                if (abs(slp-level)>.01 or abs(ilp-level)>.02 or not wp>0 or not vp>0 or stamp<=last):continue
                if any(abs(number(r[f"wp{a}"]["value"]))>2 or r[f"wp{a}"]["status"]!="fresh" for a in PHASES if a!=p):continue
                samples.append((stamp,wp*(230./vp)**2));last=stamp
            except (ValueError,TypeError,KeyError):continue
        samples=samples[-8:]
        if len(samples)<3 or samples[-1][0]-samples[0][0]<2:continue
        vals=[a[1] for a in samples]
        if max(vals)-min(vals)>max(15.,.05*median(vals)):continue
        points[level]=max(points.get(level,0.),max(vals))
    levels=sorted(points)
    if len(levels)<4 or levels[-1]-levels[1]<15:raise ValueError("insufficient stable observed range")
    fitted=[];prior=0.
    for level in levels:
        now=points[level]
        if prior-now>max(15.,.05*prior):raise ValueError("nonmonotonic test evidence")
        prior=max(prior,now);fitted.append((level,prior))
    # Use observed maximum command-to-confirmation wait; not permission to
    # accept stale feedback, which remains guarded independently.
    return PhaseModel.validated(fitted,max(lags,default=3.))


def phase_metrics(batch,plan):
    """Left-held WP on <=2.5 s measured intervals, including shutdown periods.

    Replay the exact fixed synthetic time profile, not the logging stage
    label, which changes to 'shutdown' during an active profile step.
    """
    p=batch["phase"];raw=batch["raw"]
    base=batch.get("phase_start_mono")
    approximate=base is None
    if approximate:base=next(x["mono"] for x in raw if x.get("stage")=="profile")
    base=number(base);pos=base;covered=0.;available=0.;useful=0.;heat=0.;extra=0.;over=0.;peak=0.;import_s=0.
    step_rows=[];previous_cap=0.
    for index,(seconds,fraction) in enumerate(plan.metadata()["synthetic_steps"]):
        cap=plan.caps[p-1]*fraction;gross=cap+plan.reserve if fraction else 0.
        before=(covered,available,useful,heat,over,extra,import_s);step_peak=0.
        for a,b in zip(raw,raw[1:]):
            dt=number(b["mono"])-number(a["mono"])
            if not 0<dt<=2.5 or a.get("actual_heater_power_w") is None or b.get("actual_heater_power_w") is None:continue
            overlap=min(pos+seconds,b["mono"])-max(pos,a["mono"])
            if overlap<=0:continue
            wp=max(0.,number(a["actual_heater_power_w"]));covered+=overlap;available+=cap*overlap/3600
            useful+=min(cap,wp)*overlap/3600;heat+=wp*overlap/3600
            over+=max(0.,wp-cap)*overlap/3600;extra+=max(0.,wp-gross)*overlap/3600
            peak=max(peak,wp-gross);step_peak=max(step_peak,wp-gross);import_s+=overlap if wp>gross else 0.
        delta=[a-b for a,b in zip((covered,available,useful,heat,over,extra,import_s),before)]
        step_rows.append({"index":index,"start_s":round(pos-base,3),"expected_s":seconds,"usable_w":round(cap,3),
            "direction":"up" if cap>previous_cap else "down" if cap<previous_cap else "flat",
            **{k:round(v,5) for k,v in zip(("covered_s","usable_wh","useful_heat_wh","heater_wh","reserve_breach_wh","fictional_import_wh","fictional_import_s"),delta)},
            "capture_pct":round(100*delta[2]/delta[1],3) if delta[1]>0 else None,
            "fictional_import_peak_w":round(step_peak,2)})
        previous_cap=cap;pos+=seconds
    lags=[number(x["feedback_confirmed_wall"])-number(x["ack_wall"]) for x in batch["transitions"]]
    return {"phase":p,"covered_s":round(covered,4),"expected_s":pos-base,"start_approximated":approximate,
            "usable_wh":round(available,5),"useful_heat_wh":round(useful,5),"heater_wh":round(heat,5),
            "reserve_breach_wh":round(over,5),"fictional_import_wh":round(extra,5),"fictional_import_s":round(import_s,3),
            "fictional_import_peak_w":round(peak,2),"confirmed_count":len(lags),"max_feedback_s":round(max(lags),3) if lags else None,
            "steps":step_rows}


def summarize(metrics):
    complete=([m["phase"] for m in metrics]==list(PHASES) and
              all(m["covered_s"]>=m["expected_s"]-.1 for m in metrics))
    out={k:round(sum(m[k] for m in metrics),5) for k in ("covered_s","expected_s","usable_wh","useful_heat_wh","heater_wh","reserve_breach_wh","fictional_import_wh","fictional_import_s","confirmed_count")}
    steps=[s for m in metrics for s in m.get("steps",[])]
    out["step_directions"]={direction:{"fictional_import_wh":round(sum(s["fictional_import_wh"] for s in steps if s["direction"]==direction),5),
        "fictional_import_s":round(sum(s["fictional_import_s"] for s in steps if s["direction"]==direction),5),
        "step_count":sum(s["direction"]==direction for s in steps)} for direction in ("up","down","flat")}
    out.update(complete=complete,phases=metrics,fictional_import_peak_w=max((m["fictional_import_peak_w"] for m in metrics),default=0.),
               capture_pct=round(100*out["useful_heat_wh"]/out["usable_wh"],3) if out["usable_wh"]>0 else None,
               estimates_not_actual_pv=True)
    return out


def _merge_models(reference,measured):
    """Keep every measured knot within the original measured range.

    At equal setpoints retain the higher observed normalized value; tolerate
    only the same small monotonic reversals as the individual fits. Neither
    voltage nor temperature dependence is claimed to be fully identified.
    """
    if measured.max_level>reference.max_level or measured.first_positive_level<reference.first_positive_level:
        raise ValueError("measured evidence outside reference range")
    merged={}
    for x,y in (*reference.knots,*measured.knots):
        merged[x]=max(merged.get(x,0.),y)
    fitted=[];prior=0.
    for x,y in sorted(merged.items()):
        if prior-y>max(15.,.05*prior):raise ValueError("inconsistent combined evidence")
        prior=max(prior,y);fitted.append((x,prior))
    return PhaseModel.validated(fitted,max(reference.reaction_s,measured.reaction_s))


def load_evidence(db,plan,profile,temp_limit,margin):
    candidates=_matching_runs(db,plan,profile,temp_limit,margin)
    references={r[0]:r for r in candidates if r[1]=="reference_nominal"}
    pairs=[(references[r[2]["run_id"]],r) for r in candidates if r[1]=="measured_feedback" and r[2]["run_id"] in references]
    ref,second=pairs[0] if pairs else (next(iter(references.values()),None),None)
    run,batches,baseline=(ref[0],ref[3],ref[4]) if ref else (None,[],None)
    previous_measured=second[4] if second else None
    # Prefer the existing strictly selected, completed real calibration.
    with db.connect(db.calibration) as con:
        row=con.execute("SELECT r.id,r.details_json FROM current_live_curve s JOIN calibration_runs r ON r.id=s.run_id WHERE s.singleton=1 AND r.mode='live' AND r.status='completed'").fetchone()
        if row:
            try:
                identifier,details=row;d=json.loads(details);quality=d["quality"]
                if (d["shutdown"]["status"]!="confirmed" or quality["status"]!="checked" or
                    quality.get("measurement_timing",{}).get("suspect_short_points",0)!=0):raise ValueError("unapproved curve")
                models=[]
                for p in PHASES:
                    coarse={x[0] for x in con.execute("SELECT target FROM calibration_points WHERE run_id=? AND phase=? AND stage='coarse'",(identifier,p))}
                    if coarse!=set(range(0,101,5)):raise ValueError("incomplete curve")
                    knots=json.loads(con.execute("SELECT knots_json FROM calibration_curves WHERE run_id=? AND phase=?",(identifier,p)).fetchone()[0]);pts=[(k["slp"],k["wp_230v"]) for k in knots]
                    if pts[-1][0]!=100 or pts[0][0]!=0 or not 0<=pts[0][1]<=2:raise ValueError("curve endpoints")
                    pts[0]=(0.,0.)
                    delay=3.
                    if batches:
                        try:delay=_phase_from_test(batches[p-1]).reaction_s
                        except (ValueError,TypeError,KeyError,IndexError):pass
                    models.append(PhaseModel.validated(pts,delay))
                return ModelEvidence("selected_live_calibration",identifier,tuple(models),baseline,previous_measured,(identifier,))
            except (ValueError,KeyError,IndexError,TypeError):pass
    if batches and baseline and baseline["complete"]:
        try:
            reference_models=tuple(_phase_from_test(b) for b in batches)
            if second:
                try:
                    fitted=tuple(_merge_models(a,_phase_from_test(b)) for a,b in zip(reference_models,second[3]))
                    return ModelEvidence("combined_completed_tests_only",run,fitted,baseline,previous_measured,(run,second[0]))
                except (KeyError,ValueError,TypeError,IndexError):
                    # Fail closed for the merge; explicitly labelled older
                    # reference remains usable without promoting bad data.
                    return ModelEvidence("completed_reference_test_only",run,reference_models,baseline,previous_measured,(run,),"combined_evidence_rejected")
            return ModelEvidence("completed_reference_test_only",run,reference_models,baseline,None,(run,),"no_compatible_measured_run")
        except (KeyError,ValueError,TypeError,IndexError):pass
    raise ValueError("test_no_valid_measured_model")
