"""Supervised upper-range characterization. No unmeasured model extrapolation.

Real measured setpoint staircase, not a closed-loop PV qualification or a
power/thermal certification. Never changes the selected calibration curve.
"""
from dataclasses import dataclass
from statistics import median
import math

from .const import PHASES
from .hardware_pv_test import HardwarePVTest, SAMPLE_WAIT, FEEDBACK_WAIT, OFF_WAIT, SLP_TOL, ILP_TOL, ACTIVE_FREEZE_SECONDS
from .hardware_pv_cascade_optimization import load_cases
from .hardware_pv_dynamics import _load
from .live_runner import LiveFault
from .meter_freeze import MeterFreezeMonitor

START_EVENT="hardware_full_range_started"
POINT_EVENT="hardware_full_range_point"
RESULT_EVENT="hardware_full_range_result"
STEP_PP=5.
FULL_HOLD_S=20.
MAX_FULL_HOLD_S=30.
MIN_HOLD_VECTORS=10


@dataclass(frozen=True)
class FullRangePlan:
    base:object
    reference_run_id:str
    anchors:tuple
    up_levels:tuple
    pressure_config:object

    @property
    def levels(self):return (100.,)*3

    def metadata(self):
        return dict(self.base.metadata(),scope="supervised_full_range_characterization",
            reference_run_id=self.reference_run_id,previous_dynamic_caps_pct=self.anchors,
            commanded_up_levels_pct=self.up_levels,full_setpoint_pct=100.,upper_range_step_pp=STEP_PP,
            full_parallel_hold_s=FULL_HOLD_S,max_full_parallel_hold_s=MAX_FULL_HOLD_S,pressure=self.pressure_config.metadata(),
            concurrent_phases=3,no_synthetic_surplus=True,eligible_for_live_control=False,
            eligible_for_live_curve=False,not_dynamic_validation=True,
            no_model_extrapolation=True,no_automatic_restart=True)


def plan_from_case(case,base,profile,pressure_cfg):
    if (case.budget!=1000. or case.profile!=profile or base.caps!=case.plan.base.caps
        or not pressure_cfg.configured or not pressure_cfg.hydraulic_confirmed or not pressure_cfg.full_parallel_confirmed):
        raise LiveFault("full_range_approved_profile_and_pressure_required")
    levels=[]
    for p in PHASES:
        model=case.evidence.phases[p-1]
        anchor=case.plan.levels[p-1]
        vmax=profile.limits[p].max_voltage_v
        # The initial step is inside the existing measured support and
        # retains the old 750 W modeled rise increment. Above the tested
        # anchor only explicit small setpoint increments are characterized.
        old=0.;steps=[]
        while old<anchor:
            x=min(anchor,case.evidence.clamp(p,model.level(model.upper(old,vmax)+750.,vmax)))
            if x<=old:raise LiveFault("full_range_initial_anchor_unavailable",f"L{p}")
            steps.append(x);old=x
        while old<100.:
            old=min(100.,old+STEP_PP);steps.append(old)
        levels.append(tuple(steps))
    return FullRangePlan(base,case.run_id,case.plan.levels,tuple(levels),pressure_cfg)


def prepare_full_range(db,base,profile,limit,margin,pressure_cfg):
    # Validate both completed matched dynamic runs, not merely a report
    # declaring successful completion. The previous fit is deliberately
    # used only to establish the already tested initial anchor.
    archive=_load(db.observer)
    if not archive or archive[1][1][2:4]!=(limit,margin):
        raise LiveFault("full_range_matching_temperature_archive_required")
    _,case=load_cases(db.observer,db.calibration)
    return plan_from_case(case,base,profile,pressure_cfg),case.evidence


class FullRangeTest(HardwarePVTest):
    def __init__(self,runner,plan,grid_reader,settings_ok,progress,evidence):
        super().__init__(runner,plan.base,grid_reader,settings_ok,progress,evidence)
        self.full_plan=plan
        self.active={}
        self.pending=None
        self.monitor=MeterFreezeMonitor(minimum_seconds=ACTIVE_FREEZE_SECONDS)
        self.points=[]
        self.plateaus={}
        self.full_hold=None
        self.completed_steps=[]
        self.total_steps=sum(2*len(x) for x in plan.up_levels)

    def _checked_full(self):
        self._clock()
        wall,r=self.io.read()
        stamp,paired,_,_=self._grid(wall)
        for k in ("bottom","top"):
            v=self.runner._require(r.get(k),k)
            if v>=self.runner.limit-self.runner.margin:
                raise LiveFault("temperature_high",k,{"source":k,"value":v})
        vals={}
        for p in PHASES:
            v=vals[p]=self.runner._phase(r,p)
            x=self.active.get(p,0.)
            if self.pending and p==self.pending[0]:
                new=self.pending[1]
                if (min(abs(v["slp"]-x),abs(v["slp"]-new))>SLP_TOL or v["ilp"]>max(x,new)+ILP_TOL):
                    raise LiveFault("unexpected_feedback",f"L{p}",{"values":v,"previous":x,"target":new})
            elif not x:
                if not self.runner._is_off(v):raise LiveFault("unexpected_active_phase",f"L{p}",{"values":v})
            elif abs(v["slp"]-x)>SLP_TOL or abs(v["ilp"]-x)>ILP_TOL:
                raise LiveFault("feedback_lost",f"L{p}",{"values":v,"target":x})
            elif v["wp"]<=2 or v["ap"]<=.02:
                raise LiveFault("parallel_active_response_lost",f"L{p}")
        if self.active or self.pending:
            self.monitor.process(r,wall,self.io.mono())
            if self.monitor.status=="suspected":
                raise LiveFault("meter_group_unchanged_60s",diagnostic=self.monitor.last_incident)
        stamps=tuple(s for p in PHASES for s in self.runner._stamps(r,p))
        return wall,r,vals,stamps,paired,stamp

    def _snapshot(self,r,vals,stamps):
        return {"report_wall":min(stamps),"phases":{str(p):{**vals[p],
            "wp_230v":vals[p]["wp"]*(230./vals[p]["vp"])**2} for p in PHASES},
            "temperature_c":{k:r[k].value for k in ("bottom","top")},
            "pressure":getattr(self.io.base,"last_pressure",None)}

    @staticmethod
    def _stable(rows,p):
        w=[r["phases"][str(p)]["wp_230v"] for r in rows]
        return median(w)>2 and max(w)-min(w)<=max(15.,.05*median(w))

    async def zero(self):
        self.io.permitted=False
        self.io.context={"stage":"full_range_shutdown"}
        if not await self.runner.shutdown():
            raise LiveFault("shutdown_unconfirmed",self.runner.shutdown_result.get("reason") or "")
        self.active.clear();self.pending=None;self.io.phase=None
        self.monitor=MeterFreezeMonitor(minimum_seconds=ACTIVE_FREEZE_SECONDS)

    async def _step(self,p,x):
        self._checked_full()
        old=self.active.get(p,0.)
        legal=self.full_plan.up_levels[p-1]
        if (not self.io.permitted or self.pending or p not in PHASES or x==old or x not in (*legal,0.)):
            raise LiveFault("full_range_unauthorized_step")
        if x>old and x!=next((a for a in legal if a>old),None):
            raise LiveFault("full_range_step_skipped")
        if x<old and x!=next((a for a in reversed((0.,*legal)) if a<old),None):
            raise LiveFault("full_range_step_skipped")
        self.io.phase=p
        self.io.context={"stage":"full_range_step","target_phase":p,"target_pct":x,"previous_pct":old}
        self.pending=(p,x)
        await self.io.command(p,x)
        ack=self.io.wall();end=self.io.mono()+(FEEDBACK_WAIT if x else OFF_WAIT)
        rows=[];prev=None;prev_grid=None
        while True:
            wall,r,vals,stamps,paired,grid=self._checked_full()
            val=vals[p]
            valid=(min(stamps)>ack and max(stamps)-min(stamps)<=2. and paired
                and abs(grid-min(stamps))<=3.5
                and (prev is None or all(a>b for a,b in zip(stamps,prev)))
                and (prev_grid is None or grid>prev_grid))
            exact=abs(val["slp"]-x)<=SLP_TOL and abs(val["ilp"]-x)<=ILP_TOL
            ready=(self.runner._is_off(val) if not x else exact and val["wp"]>2 and val["ap"]>.02
                   and wall-ack>=self.evidence.phases[p-1].reaction_s)
            if valid and ready:
                rows.append(self._snapshot(r,vals,stamps));prev=stamps;prev_grid=grid
                rows=rows[-4:]
                if (not x and len(rows)>=2) or (x and len(rows)>=4
                    and rows[-1]["report_wall"]-rows[0]["report_wall"]>=2.9 and self._stable(rows,p)):
                    break
            elif not ready:
                rows=[];prev=None;prev_grid=None
            if self.io.mono()>=end:
                raise LiveFault("full_range_step_unconfirmed",f"L{p} {x:g} %",{"phase":p,"target_pct":x,"values":val,"vectors":len(rows)})
            await self.io.sleep(SAMPLE_WAIT)
        measured=median(r["phases"][str(p)]["wp_230v"] for r in rows)
        prior=self.plateaus.get(p,0.)
        # Detect a substantial reversal; plateaus are measurements, not
        # extrapolated expectations. A flat but corroborated plateau can
        # legitimately indicate a saturated actuator.
        if x and old and (x-old)*(measured-prior)<0 and abs(measured-prior)>max(15.,.05*max(measured,prior)):
            raise LiveFault("full_range_response_reversed",f"L{p}",{"previous_wp_230v":prior,"current_wp_230v":measured})
        self.plateaus[p]=measured
        if x:self.active[p]=x
        else:self.active.pop(p,None)
        self.pending=None
        self.completed_steps.append({"phase":p,"old_pct":old,"target_pct":x,
             "ack_wall":ack,"confirmed_wall":wall,"wp_230v_median":measured,
             "measured_vectors":rows})
        self.progress({"completed_full_steps":len(self.completed_steps),"total_full_steps":self.total_steps,
            "current_phase":p,"current_target_pct":x,**self.io.energy()})

    async def _hold_full(self):
        if self.active!={p:100. for p in PHASES} or self.pending:
            raise LiveFault("full_range_triple_not_confirmed")
        self.io.context={"stage":"full_range_all_100"}
        start=self.io.mono();wall_start=self.io.wall();rows=[];prev=None;prev_grid=None
        while True:
            wall,r,vals,stamps,paired,grid=self._checked_full()
            if (min(stamps)>wall_start and max(stamps)-min(stamps)<=2. and paired and abs(grid-min(stamps))<=3.5
                and (prev is None or all(a>b for a,b in zip(stamps,prev)))
                and (prev_grid is None or grid>prev_grid)):
                rows.append(self._snapshot(r,vals,stamps));prev=stamps;prev_grid=grid
            elapsed=self.io.mono()-start
            if elapsed>=MAX_FULL_HOLD_S or (elapsed>=FULL_HOLD_S and len(rows)>=MIN_HOLD_VECTORS
                and rows[-1]["report_wall"]-rows[0]["report_wall"]>=15.):break
            await self.io.sleep(SAMPLE_WAIT)
        if (len(rows)<MIN_HOLD_VECTORS or rows[-1]["report_wall"]-rows[0]["report_wall"]<15.
                or any(b["report_wall"]-a["report_wall"]>3.5 for a,b in zip(rows,rows[1:]))
                or not all(self._stable(rows,p) for p in PHASES)):
            raise LiveFault("full_range_triple_insufficient_vectors")
        self.full_hold={"duration_s":rows[-1]["report_wall"]-rows[0]["report_wall"],
            "vectors":rows,"total_wp_median_w":median(sum(r["phases"][str(p)]["wp"] for p in PHASES) for r in rows)}
        self.progress({"full_parallel_confirmed":True,"full_parallel_power_w":self.full_hold["total_wp_median_w"],**self.io.energy()})

    async def point(self,index):
        if index!=0 or not self.io.permitted or self.active or self.pending:
            raise LiveFault("full_range_not_authorized")
        # Ramp each phase in turn, retaining measured earlier phases; then
        # reduce in reverse order. No unmeasured model decides a new command.
        for p in PHASES:
            for x in self.full_plan.up_levels[p-1]:await self._step(p,x)
        await self._hold_full()
        for p in reversed(PHASES):
            for x in reversed((0.,*self.full_plan.up_levels[p-1][:-1])):await self._step(p,x)
        await self.zero()
        result={"completed_steps":self.completed_steps,"full_hold":self.full_hold,
            "step_count":len(self.completed_steps),"zero_confirmed":True,"not_dynamic_validation":True}
        self.points.append(result)
        return result

    def comparison(self):
        complete=(len(self.points)==1 and self.full_hold is not None
                  and len(self.completed_steps)==self.total_steps and not self.active and not self.pending
                  and self.io.dropped==0 and self.io.energy_unknown_s==0.)
        return {"complete":complete,"coverage_passed":complete,"points":self.points,
                "completed_steps":len(self.completed_steps),"total_steps":self.total_steps,
                "full_parallel_confirmed":self.full_hold is not None,
                "full_parallel_power_w":self.full_hold["total_wp_median_w"] if self.full_hold else None,
                "descriptive_only":True,"not_dynamic_validation":True,"not_thermal_validation":True}
