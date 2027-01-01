"""Diagnostic-only matched parallel response reference.

A completed and verified-off nominal high-tier cycle may supply a narrowly
scoped reference even when a later cycle failed. Never use the failed
measurement, recurse through corrected tests, or change power allocation.
"""
from dataclasses import dataclass
from statistics import median
import math

from .const import PHASES
from .hardware_pv_dynamics import _nominal
from .hardware_pv_test import SLP_TOL,ILP_TOL,FEEDBACK_WAIT

REFERENCE_DRIFT=.05
MIN_RATIO=.80
REFERENCE_VECTORS=10
LIVE_VECTORS=4
LIVE_SPAN_S=3.
LIVE_MAX_GAP=3.5


@dataclass(frozen=True)
class ParallelResponse:
    run_id:str
    cycle:int
    levels:tuple
    minimum_ratios:tuple
    median_ratios:tuple
    vectors:int
    duration_s:float

    def metadata(self):
        return {"source_run_id":self.run_id,"source_completed_cycle":self.cycle,
                "exact_triple_target_pct":dict(zip(PHASES,self.levels)),
                "minimum_nominal_ratios":dict(zip(PHASES,self.minimum_ratios)),
                "median_nominal_ratios":dict(zip(PHASES,self.median_ratios)),
                "reference_vectors":self.vectors,"reference_duration_s":self.duration_s,
                "additional_downward_reference_margin_fraction":REFERENCE_DRIFT,
                "absolute_nominal_ratio_floor":MIN_RATIO,"minimum_live_vectors":LIVE_VECTORS,
                "minimum_live_span_s":LIVE_SPAN_S,"scope":"exact_observed_three_phase_point_only",
                "upper_model_and_allocation_unchanged":True,"not_a_calibration_or_production_model":True}

    def lower(self,p,expected):
        return expected*max(MIN_RATIO,self.minimum_ratios[p-1]*(1.-REFERENCE_DRIFT))


def reference_from_cycle(batch,levels,evidence,profile):
    """Require a coherent, contiguous nominal-compatible plateau.

    Caller checks archive identity, completed-cycle metadata and measured final
    zero. Here independently reconstruct actual command acknowledgements,
    confirmation times, then the joint fresh SLP/ILP/WP/AP/VP measurement.
    """
    point=batch["point"]
    if (point["maximum_concurrent"]!=3 or point["settled_triple_seconds"]<10 or
            not point["zero_dwell_confirmed"] or batch.get("eligible_for_live_control") is not False
            or batch.get("eligible_for_live_curve") is not False):
        return None
    transitions=point["transitions"]
    commands=batch["commands"]
    by_phase={p:[] for p in PHASES}
    for t in transitions:
        ack=float(t["ack_wall"]);confirmed=float(t["confirmed_wall"]);p=t["phase"]
        if not 0<confirmed-ack<=FEEDBACK_WAIT or t.get("confirmation_mode","nominal") not in ("nominal","measured_zero"):
            return None
        if p not in by_phase:return None
        by_phase[p].append(t)
    recent={}
    best=[];segment=[];previous=None;index=0
    for row in batch["raw"]:
        wall=float(row["wall"])
        while index<len(commands) and float(commands[index]["ack_wall"])<=wall:
            cmd=commands[index];recent[cmd["phase"]]=cmd;index+=1
        good=row.get("stage")=="cascade_profile" and set(recent)==set(PHASES)
        stamps=[];ratios=[]
        if good:
            for p in PHASES:
                cmd=recent[p];ack=float(cmd["ack_wall"])
                matches=[t for t in by_phase[p] if abs(float(t["ack_wall"])-ack)<=.01]
                trans=matches[0] if len(matches)==1 else None
                target=levels[p-1]
                if (cmd["percentage"]!=target or trans is None or trans["new_pct"]!=target
                        or wall<float(trans["confirmed_wall"])+2.):
                    good=False;break
                r=row["readings"];vs={};limit=profile.limits[p]
                for k in ("slp","ilp","wp","ap","vp"):
                    z=r[f"{k}{p}"];value=float(z["value"]);stamp=float(z["reported"])
                    if (z["status"]!="fresh" or not math.isfinite(value) or
                            not ack<stamp<=wall or wall-stamp>10.):
                        good=False;break
                    vs[k]=value;stamps.append(stamp)
                if not good:break
                if (abs(vs["slp"]-target)>SLP_TOL or abs(vs["ilp"]-target)>ILP_TOL
                        or not 2<vs["wp"]<=limit.max_power_w or not .02<vs["ap"]<=limit.max_current_a
                        or not limit.min_voltage_v<=vs["vp"]<=limit.max_voltage_v):
                    good=False;break
                expected=_nominal(evidence.fits[p-1].curve,target,vs["vp"])
                if expected<100 or abs(vs["wp"]-expected)>max(25.,.12*expected):
                    good=False;break
                ratios.append(vs["wp"]/expected)
        if not good or len(stamps)!=15 or max(stamps)-min(stamps)>2.:
            segment=[];previous=None;continue
        if previous is not None:
            if any(a<b for a,b in zip(stamps,previous)) or min(stamps)-min(previous)>LIVE_MAX_GAP:
                segment=[];previous=None
            elif not all(a>b for a,b in zip(stamps,previous)):
                continue
        segment.append((min(stamps),tuple(ratios)));previous=tuple(stamps)
        if len(segment)>len(best):best=list(segment)
    if len(best)<REFERENCE_VECTORS or best[-1][0]-best[0][0]<8.:
        return None
    ratios=list(zip(*(x[1] for x in best)))
    return ParallelResponse(batch["run_id"],point["cycle"],levels,
        tuple(min(a) for a in ratios),tuple(median(a) for a in ratios),len(best),
        round(best[-1][0]-best[0][0],3))


def observe_under_response(samples,all_stamps,wall,ack,expected,wp,ap,old_wp,old_ap,old_expected,lower):
    """Collect stable distinct post-ack vectors with measured upward response.

    The additional branch never accepts over-response, zero response, no
    measured change, inconsistent timestamps or an unobserved setpoint.
    """
    # WP/AP must both respond positively relative to the pre-command
    # measurement. A nominal model alone cannot supply either confirmation.
    meaningful=max(2.,.10*max(0.,expected-old_expected))
    if (not all(math.isfinite(x) for x in (expected,wp,ap,old_wp,old_ap,lower))
        or not lower<=wp<expected-max(25.,.12*expected)
        or wp-old_wp<meaningful or ap-old_ap<=.02 or ap<=.02
        or min(all_stamps)<=ack or max(all_stamps)>wall or max(all_stamps)-min(all_stamps)>2.):
        samples.clear();return False
    if samples:
        previous=samples[-1][0]
        if any(a<b for a,b in zip(all_stamps,previous)) or min(all_stamps)-min(previous)>LIVE_MAX_GAP:
            samples.clear()
        elif not all(a>b for a,b in zip(all_stamps,previous)):
            return False
    samples.append((tuple(all_stamps),wp,ap))
    # Keep a rolling short confirmation window; a long ramp cannot become
    # stable by merely waiting for more samples.
    if len(samples)>LIVE_VECTORS:samples.pop(0)
    if len(samples)<LIVE_VECTORS or min(samples[-1][0])-min(samples[0][0])<LIVE_SPAN_S-0.05:
        return False
    powers=[s[1] for s in samples];currents=[s[2] for s in samples]
    return (max(powers)-min(powers)<=max(5.,.025*median(powers))
        and max(currents)-min(currents)<=max(.05,.025*median(currents)))
