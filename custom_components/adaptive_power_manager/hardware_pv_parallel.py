"""Finite supervised comparison, not a PV regulator or new calibration.

The same measured-support setpoint is used on each phase in all seven
combinations. Nonzero commands are serialized and individually confirmed.
All original per-phase limits and measured all-phase shutdown remain in use.
"""
from dataclasses import dataclass
from statistics import median

from .const import PHASES
from .hardware_pv_test import HardwarePVTest, SAMPLE_WAIT, FEEDBACK_WAIT, SLP_TOL, ILP_TOL, ACTIVE_FREEZE_SECONDS
from .live_runner import LiveFault
from .meter_freeze import MeterFreezeMonitor

START_EVENT="hardware_parallel_test_started"
POINT_EVENT="hardware_parallel_test_point"
RESULT_EVENT="hardware_parallel_test_result"
COMBINATIONS=((1,),(2,),(3,),(1,2),(2,3),(3,1),(1,2,3))
BUDGET_W=750.
SETTLE_S=5.
WINDOW_S=20.
MIN_VECTORS=10
FREEZE_S=ACTIVE_FREEZE_SECONDS


@dataclass(frozen=True)
class ParallelPlan:
    base: object
    levels: tuple
    budget_w: float=BUDGET_W

    @classmethod
    def from_evidence(cls,base,profile,evidence,budget_w=BUDGET_W):
        if budget_w not in (BUDGET_W,1000.):
            raise LiveFault("parallel_invalid_budget")
        levels=[]
        for p in PHASES:
            model=evidence.phases[p-1]
            voltage=profile.limits[p].max_voltage_v
            budget=min(budget_w,base.caps[p-1])
            level=evidence.clamp(p,model.level(budget,voltage))
            if level<=0 or model.upper(level,voltage)>budget+1e-8:
                raise LiveFault("parallel_no_supported_target",f"L{p}")
            levels.append(level)
        return cls(base,tuple(levels),budget_w)

    def metadata(self):
        meta=self.base.metadata()
        for key in ("profile_name","synthetic_phase_seconds","synthetic_steps","strategy"):
            meta.pop(key,None)
        return dict(meta,concurrent_phases=3,scope="fixed_setpoint_parallel_comparison",
            target_pct=dict(zip(PHASES,self.levels)),model_budget_per_phase_w=self.budget_w,
            combinations=COMBINATIONS,measurement_window_s=WINDOW_S,freeze_suspicion_abort_s=FREEZE_S,
            no_synthetic_surplus=True,eligible_for_live_control=False)


class ParallelTest(HardwarePVTest):
    def __init__(self,runner,plan,grid_reader,settings_ok,progress,evidence):
        super().__init__(runner,plan.base,grid_reader,settings_ok,progress,evidence)
        self.parallel_plan=plan
        self.active={}
        self.monitor=MeterFreezeMonitor(minimum_seconds=FREEZE_S)
        self.points=[]

    def _checked(self,pending=None):
        self._clock()
        wall,r=self.io.read()
        self._grid(wall)
        # Reuse the runner's telemetry requirements and limits for EVERY phase.
        for key in ("bottom","top"):
            v=self.runner._require(r.get(key),key)
            if v>=self.runner.limit-self.runner.margin:
                raise LiveFault("temperature_high",key,{"source":key,"value":v})
        vals={}
        for p in PHASES:
            v=vals[p]=self.runner._phase(r,p)
            x=self.active.get(p)
            if p==pending:
                x=self.parallel_plan.levels[p-1]
                if (min(abs(v["slp"]),abs(v["slp"]-x))>SLP_TOL or v["ilp"]>x+ILP_TOL):
                    raise LiveFault("unexpected_feedback",f"L{p}",{"values":v,"target":x})
            elif x is None:
                if not self.runner._is_off(v):
                    raise LiveFault("unexpected_active_phase",f"L{p}",{"values":v})
            else:
                if abs(v["slp"]-x)>SLP_TOL or abs(v["ilp"]-x)>ILP_TOL:
                    raise LiveFault("feedback_lost",f"L{p}",{"values":v,"target":x})
                if v["wp"]<=2 or v["ap"]<=.02:
                    raise LiveFault("parallel_active_response_lost",f"L{p}",{"values":v})
        if self.active or pending is not None:
            self.monitor.process(r,wall,self.io.mono())
            if self.monitor.status=="suspected":
                raise LiveFault("meter_group_unchanged_60s",diagnostic=self.monitor.last_incident)
        return wall,r,vals

    async def zero(self):
        self.io.permitted=False
        self.io.context={"stage":"parallel_shutdown"}
        if not await self.runner.shutdown():
            raise LiveFault("shutdown_unconfirmed",self.runner.shutdown_result.get("reason") or "")
        self.active.clear()
        self.io.phase=None
        self.monitor=MeterFreezeMonitor(minimum_seconds=FREEZE_S)

    async def point(self,combo):
        if not self.io.permitted or combo not in COMBINATIONS or self.active:
            raise LiveFault("parallel_not_authorized_or_not_zero")
        self.io.context={"stage":"parallel_ramp","combination":combo}
        for p in combo:
            # One command in flight; no next command until the feedback and
            # measured WP/AP are plausible and reported after acknowledgement.
            self._checked()
            target=self.parallel_plan.levels[p-1]
            self.io.phase=p
            await self.io.command(p,target)
            ack=self.io.wall()
            deadline=self.io.mono()+FEEDBACK_WAIT
            while True:
                wall,r,vals=self._checked(pending=p)
                v=vals[p]
                # Apply existing fitted rise-readiness as well as actual current.
                if (abs(v["slp"]-target)<=SLP_TOL and abs(v["ilp"]-target)<=ILP_TOL
                        and all(s>ack for s in self.runner._stamps(r,p))
                        and v["ap"]>.02 and self.evidence.wp_ready(p,target,v["vp"],v["wp"],
                            r[f"wp{p}"].reported,ack,"up")
                        and wall-ack>=self.evidence.phases[p-1].reaction_s):
                    self.active[p]=target
                    break
                if self.io.mono()>=deadline:
                    raise LiveFault("feedback_timeout",f"L{p}")
                await self.io.sleep(SAMPLE_WAIT)
        self.io.context={"stage":"parallel_settling","combination":combo}
        end=self.io.mono()+SETTLE_S
        while self.io.mono()<end:
            self._checked()
            await self.io.sleep(SAMPLE_WAIT)
        self.io.context={"stage":"parallel_measurement","combination":combo}
        deadline=self.io.mono()+WINDOW_S
        start=self.io.wall()
        vectors=[]
        temperatures=[]
        times=[]
        previous=None
        while self.io.mono()<=deadline:
            wall,r,vals=self._checked()
            stamps=tuple(s for p in PHASES for s in self.runner._stamps(r,p))
            if (min(stamps)>start and max(stamps)-min(stamps)<=2.
                    and (previous is None or all(a>b for a,b in zip(stamps,previous)))):
                vectors.append(vals)
                temperatures.append({k:r[k].value for k in ("bottom","top")})
                times.append(min(stamps))
                previous=stamps
            if self.io.mono()>=deadline:
                break
            await self.io.sleep(SAMPLE_WAIT)
        if len(vectors)<MIN_VECTORS or times[-1]-times[0]<15. or any(b-a>3.5 for a,b in zip(times,times[1:])):
            raise LiveFault("parallel_insufficient_vectors")
        result={"combination":combo,"vectors":len(vectors),"levels_pct":dict(self.active),
                "observed_duration_s":round(times[-1]-times[0],3),
                "temperature_c":{k:median(row[k] for row in temperatures) for k in ("bottom","top")},
                "phases":{str(p):{k:median(row[p][k] for row in vectors) for k in ("wp","ap","vp")}
                          for p in PHASES}}
        result["total_wp_w"]=median(sum(row[p]["wp"] for p in PHASES) for row in vectors)
        await self.zero()
        self.points.append(result)
        self.completed.append(combo)
        self.progress({"completed_combinations":len(self.points),"total_combinations":len(COMBINATIONS),
                       **self.io.energy()})
        return result

    def comparison(self):
        baseline={row["combination"][0]:row for row in self.points if len(row["combination"])==1}
        out=[]
        for row in self.points:
            combo=row["combination"]
            if len(combo)>1 and all(p in baseline for p in combo):
                row=dict(row,delta_wp_vs_single_w={str(p):round(row["phases"][str(p)]["wp"]-
                    baseline[p]["phases"][str(p)]["wp"],3) for p in combo})
                out.append(row)
        return {"complete":len(self.points)==len(COMBINATIONS),"points":self.points,
                "comparisons":out,"descriptive_only":True,"not_thermal_validation":True}
