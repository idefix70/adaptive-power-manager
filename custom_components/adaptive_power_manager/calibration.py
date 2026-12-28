"""Adaptive planner and pure synthetic fixtures; no actuator interface here."""
from collections import deque
from dataclasses import dataclass
import math
from .calibration_core import COARSE, midpoint, assess_probe, stable, summarize, make_curve
from .const import PHASES, DEFAULT_CALIBRATION_ERROR_W
from .measurement import FULL_WINDOW_S, FULL_SPREAD_W, early_assessment

SETTLE_S=15
WINDOW_S=FULL_WINDOW_S
# Twenty midpoint checks per phase, then at most forty additional probes.
REFINE_BUDGET=40
SPREAD_W=FULL_SPREAD_W

@dataclass(frozen=True)
class Target:
    phase:int
    percentage:float
    stage:str
    interval:tuple[float,float] | None = None

class CalibrationPlanner:
    def __init__(self,error_w=DEFAULT_CALIBRATION_ERROR_W,refine_budget=REFINE_BUDGET,mode="simulation"):
        if mode not in ("simulation","live"):
            raise ValueError("Invalid measurement mode")
        self.mode=mode
        if not math.isfinite(error_w) or error_w<=0 or refine_budget<0:
            raise ValueError("Invalid calibration accuracy or budget")
        self.error_w=float(error_w)
        self.refine_budget=refine_budget
        self.stage="coarse"
        self.queue=deque(Target(p,float(s),"coarse") for p in PHASES for s in COARSE)
        self.points={p:[] for p in PHASES}
        self._by_target={p:{} for p in PHASES}
        self._pending=[]
        self._quality={p:dict(coarse=0,check=0,refine=0,violations=0,noise_limited=0,
                              resolution_limited=0,budget_limited=0,max_checked_residual_w=None)
                       for p in PHASES}
        self.active=None
        self.done=False

    def next_target(self):
        if self.active is not None:
            raise RuntimeError("Previous point not accepted")
        if self.done:
            return None
        if not self.queue and self.stage=="coarse":
            self.stage="check"
            self.queue=deque(Target(p,midpoint(a,b),"check",(float(a),float(b)))
                             for p in PHASES for a,b in zip(COARSE,COARSE[1:]))
        if self.queue:
            self.active=self.queue.popleft()
            return self.active
        self.stage="refine"
        # Probe both children of failing intervals; prioritize larger measured
        # excesses. A slope alone never triggers more measurements.
        while self._pending:
            self._pending.sort(key=lambda item:(-item[0],item[1].phase,item[1].percentage))
            _,target=self._pending.pop(0)
            q=self._quality[target.phase]
            if q["refine"]>=self.refine_budget:
                q["budget_limited"]+=1
                continue
            self.active=target
            return self.active
        self.done=True
        return None

    def _record(self,target,summary):
        p=target.phase
        q=self._quality[p]
        q[target.stage]+=1
        if target.interval:
            a,b=target.interval
            check=assess_probe(self._by_target[p][a],summary,self._by_target[p][b],self.error_w)
            summary["interpolation_check"]=check
            residual=check["residual_w"]
            maximum=q["max_checked_residual_w"]
            q["max_checked_residual_w"]=residual if maximum is None else max(maximum,residual)
            q["noise_limited"]+=int(check["noise_limited"])
            if check["exceeds_tolerance"]:
                q["violations"]+=1
                priority=residual/check["effective_error_w"]
                for left,right in ((a,target.percentage),(target.percentage,b)):
                    middle=midpoint(left,right)
                    if middle is None:
                        q["resolution_limited"]+=1
                    else:
                        self._pending.append((priority,Target(p,middle,"refine",(left,right))))
        self.points[p].append(summary)
        self._by_target[p][target.percentage]=summary

    def quality(self):
        """Describe empirical checks and limits, including incomplete runs."""
        phases={}
        for p,q in self._quality.items():
            pending=sum(t.phase==p for _,t in self._pending)
            if self.active and self.active.phase==p and self.active.stage=="refine":
                pending+=1
            limited=any(q[k] for k in ("noise_limited","resolution_limited","budget_limited"))
            phases[str(p)]=dict(q,pending_refinements=pending,
                                status=("incomplete" if not self.done else "limited" if limited else "checked"))
        return dict(requested_error_w=self.error_w, minimum_grid_percentage_points=.5,
                    refine_budget_per_phase=self.refine_budget, phases=phases,
                    status=("incomplete" if not self.done else
                            "limited" if any(q["status"]=="limited" for q in phases.values()) else "checked"))

    def reference_boundary(self,target):
        """End of a known per-phase stage/batch, independent of setpoint values."""
        if target.stage=="refine":
            return not any(t.phase==target.phase for _,t in self._pending)
        return not any(t.phase==target.phase for t in self.queue)

    def accept(self,target,rows,command_time,measurement=None):
        """Requires fresh, ordered source measurements and stable post-settle window."""
        if self.active!=target or not rows:
            raise ValueError("Unexpected calibration point")
        last_time=None
        last_reports=None
        keys=("slp","ilp","wp","ap","vp")
        for r in rows:
            if r.get("mode")!=self.mode:
                raise ValueError("Measurement mode mismatch")
            stamp=r["t"]
            reports=tuple(r["reports"][k] for k in keys)
            if (not math.isfinite(stamp) or stamp<command_time+SETTLE_S or
                last_time is not None and (stamp<=last_time or stamp-last_time>10) or
                any(not math.isfinite(t) or t<=command_time or not -2<=stamp-t<=8 for t in reports) or
                last_reports is not None and any(a<=b for a,b in zip(reports,last_reports))):
                raise ValueError("Repeat, delay or stale source reports")
            if any(not math.isfinite(r[k]) for k in (*keys,"bottom","top")) or r["vp"]<=0:
                raise ValueError("Invalid measurement")
            if abs(r["slp"]-target.percentage)>.011 or abs(r["ilp"]-target.percentage)>.05:
                raise ValueError("Unconfirmed setpoint")
            last_time=stamp; last_reports=reports
        duration=rows[-1]["t"]-rows[0]["t"]
        if measurement is not None:
            if (measurement.get("decision") not in ("short","full")
                    or measurement.get("count")!=len(rows)
                    or not math.isclose(measurement.get("duration_s",-1),duration,abs_tol=1e-6)):
                raise ValueError("Invalid measurement window metadata")
        if measurement is not None and measurement["decision"]=="short":
            if duration>=WINDOW_S or not early_assessment(rows,self.error_w)["eligible"]:
                raise ValueError("Short measurement not stable")
        elif not stable(rows,WINDOW_S,7,SPREAD_W):
            raise ValueError("Unstable measurement")
        summary=summarize(rows,target.percentage)
        if measurement is not None:
            summary["measurement_window"]=dict(measurement)
        self._record(target,summary)
        self.active=None
        return summary

    def curves(self):
        if not self.done or self.active is not None:
            raise ValueError("Incomplete calibration")
        return {p:make_curve(self.points[p],DEFAULT_CALIBRATION_ERROR_W) for p in PHASES}

def synthetic_phase_sample(phase, level, t, voltage, bottom=45., top=65.):
    """Single synthetic sample shared by the planner fixture and sequencer."""
    fraction=max(0.,min(1.,(level-(12+3*phase))/(77-2*phase)))
    power=(1800+100*phase)*(fraction*fraction*(3-2*fraction))
    actual=power*(voltage/230)**2
    keys=("slp","ilp","wp","ap","vp","bottom","top")
    return dict(t=t,slp=level,ilp=level,wp=actual,
                ap=math.sqrt(max(0,actual)/(voltage**2/(1800+100*phase))),
                vp=voltage,bottom=bottom,top=top,reports={k:t for k in keys},
                mode="simulation")


class SimulatedPlant:
    """Synthetic resistive example with different onset and saturation per phase."""
    def __init__(self):
        self.time=0
        self.levels={p:0. for p in PHASES}

    def off(self):
        for p in PHASES: self.levels[p]=0.
        self.time+=2

    def window(self,target,limit,margin):
        self.off()
        assert all(v==0 for v in self.levels.values())
        self.levels[target.phase]=target.percentage
        command=self.time
        p=target.phase; x=target.percentage
        rows=[]
        for i in range(SETTLE_S,SETTLE_S+WINDOW_S+1):
            t=command+i
            voltage=230+0.15*math.sin(i/9)
            bottom,top=45.,65.
            if max(bottom,top)>=limit-margin:
                raise ValueError("Synthetic temperature stop")
            if any(self.levels[k]!=0 for k in PHASES if k!=p):
                raise ValueError("Synthetic interlock violation")
            rows.append(synthetic_phase_sample(p,x,t,voltage,bottom,top))
        self.time=rows[-1]["t"]
        return rows,command
