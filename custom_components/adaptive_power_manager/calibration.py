"""Adaptive planner and explicitly synthetic end-to-end calibration preview.

There is deliberately no actuator interface in this release. Real measurements
must never be confused with synthetic results.
"""
from collections import deque
from dataclasses import dataclass
import math
from .calibration_core import COARSE, refine, stable, summarize, make_curve
from .const import PHASES

STAGE_ORDER=("coarse","fine","half")
SETTLE_S=15
WINDOW_S=60
FINE_BUDGET=40
HALF_BUDGET=20
SPREAD_W=20
ERROR_W=10

@dataclass(frozen=True)
class Target:
    phase:int
    percentage:float
    stage:str

class CalibrationPlanner:
    def __init__(self):
        self.stage="coarse"
        self.queue=deque(Target(p,float(s),"coarse") for p in PHASES for s in COARSE)
        self.points={p:[] for p in PHASES}
        self.active=None
        self.done=False

    def next_target(self):
        if self.active is not None:
            raise RuntimeError("Previous point not accepted")
        while not self.queue:
            if self.stage=="coarse":
                self.stage="fine"; step=1; budget=FINE_BUDGET
            elif self.stage=="fine":
                self.stage="half"; step=.5; budget=HALF_BUDGET
            else:
                self.done=True
                return None
            self.queue=deque(Target(p,s,self.stage) for p in PHASES
                for s in refine(self.points[p],step,budget,ERROR_W))
        self.active=self.queue.popleft()
        return self.active

    def accept(self,target,rows,command_time):
        """Requires fresh, ordered source measurements and stable post-settle window."""
        if self.active!=target or not rows:
            raise ValueError("Unexpected calibration point")
        last_time=None
        last_reports=None
        keys=("slp","ilp","wp","ap","vp")
        for r in rows:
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
        if not stable(rows,WINDOW_S,7,SPREAD_W):
            raise ValueError("Unstable measurement")
        summary=summarize(rows,target.percentage)
        self.points[target.phase].append(summary)
        self.active=None
        return summary

    def curves(self):
        if not self.done or self.active is not None:
            raise ValueError("Incomplete calibration")
        return {p:make_curve(self.points[p],ERROR_W) for p in PHASES}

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
        fraction=max(0.,min(1.,(x-(12+3*p))/(77-2*p)))
        # Example only: no user device rating or actual measurement.
        power=(1800+100*p)*(fraction*fraction*(3-2*fraction))
        rows=[]
        for i in range(SETTLE_S,SETTLE_S+WINDOW_S+1):
            t=command+i
            voltage=230+0.15*math.sin(i/9)
            actual=power*(voltage/230)**2
            bottom,top=45.,65.
            if max(bottom,top)>=limit-margin:
                raise ValueError("Synthetic temperature stop")
            if any(self.levels[k]!=0 for k in PHASES if k!=p):
                raise ValueError("Synthetic interlock violation")
            keys=("slp","ilp","wp","ap","vp")
            rows.append(dict(t=t,slp=x,ilp=x,wp=actual,ap=math.sqrt(max(0,actual)/(voltage**2/(1800+100*p))),
                vp=voltage,bottom=bottom,top=top,reports={k:t for k in keys},mode="simulation"))
        self.time=rows[-1]["t"]
        return rows,command
