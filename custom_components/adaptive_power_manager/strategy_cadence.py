"""v0.3.13: report-cadence-aware OFFLINE rise qualification and stress replay."""
from collections import deque
from dataclasses import dataclass, field, replace
import math
from .cascade import MAX_GRID_AGE_S
from .grid_cadence import percentile
from .grid_source import PairProgress
from .grid_history import Frame
from .strategy_optimization import BASELINE, Parameters, Case, synthetic_reference
from .strategy_refinement import (REFERENCE, PRIOR_AUTOMATIC, RiseGate, Spec,
                                  comparison_cases, optimize_refined)

CADENCE_INTERVAL_WINDOW=40
MIN_LEARNED_INTERVALS=5


@dataclass
class AdaptiveRiseGate:
    """Learn plausible confirmation gaps from *past* advancing report stamps.

    Learn even when net surplus is nonpositive. Separate timing memory from
    positive budget confirmation, which must restart on missing/zero input.
    Neither the gap allowance nor a hold is ever extended beyond the existing
    historical hold AND current 10 s grid-age bound.
    """
    dwell_s:float
    fresh_up_only:bool
    intervals:deque=field(default_factory=lambda:deque(maxlen=CADENCE_INTERVAL_WINDOW),init=False)
    last_stamp:float|None=field(default=None,init=False)
    qualification:RiseGate=field(init=False)
    observations:int=field(default=0,init=False)
    excessive_gaps:int=field(default=0,init=False)
    invalid_gap_resets:int=field(default=0,init=False)
    gap_min:float|None=field(default=None,init=False)
    gap_max:float|None=field(default=None,init=False)
    dwell_min:float|None=field(default=None,init=False)
    dwell_max:float|None=field(default=None,init=False)

    def __post_init__(self):
        self.qualification=RiseGate(self.dwell_s,self.fresh_up_only,MAX_GRID_AGE_S)

    def reset(self):
        # A discontinuity must not bridge positive evidence or be a cadence
        # interval. Earlier valid intervals can still describe this trial.
        self.last_stamp=None
        self.qualification.reset()

    def step(self,stamp,budget,hold_s):
        if stamp is None or not math.isfinite(stamp) or not math.isfinite(budget):
            self.reset()
            return 0.,False
        absolute=min(hold_s,MAX_GRID_AGE_S)
        if absolute<=0:
            self.reset()
            return 0.,False
        if self.last_stamp is not None and stamp<self.last_stamp:
            self.reset()
        # Establish the limit using preceding intervals only. Never validate
        # the new gap by first adding that gap to the distribution.
        learned=len(self.intervals)>=MIN_LEARNED_INTERVALS
        p95=percentile(self.intervals,.95) if learned else None
        median=percentile(self.intervals,.5) if learned else None
        gap_limit=min(absolute,max(1.,1.25*p95+.5)) if learned else absolute
        # A short burst within normally slow reporting is not sufficient by
        # itself; at least two reports must span the configured minimum or
        # 80% of the observed median (whichever is larger).
        effective_dwell=max(self.dwell_s,min(absolute,.8*median)) if learned else self.dwell_s
        self.gap_min=gap_limit if self.gap_min is None else min(self.gap_min,gap_limit)
        self.gap_max=gap_limit if self.gap_max is None else max(self.gap_max,gap_limit)
        self.dwell_min=effective_dwell if self.dwell_min is None else min(self.dwell_min,effective_dwell)
        self.dwell_max=effective_dwell if self.dwell_max is None else max(self.dwell_max,effective_dwell)
        if self.last_stamp is not None and stamp>self.last_stamp:
            delta=stamp-self.last_stamp
            if delta>gap_limit:
                self.excessive_gaps+=1
                self.qualification.reset()
            if delta<=absolute:
                self.intervals.append(delta)
                self.observations+=1
            else:
                self.invalid_gap_resets+=1
        self.last_stamp=stamp
        self.qualification.dwell_s=effective_dwell
        # A zero budget still enters the cadence statistics above, but
        # clears confirmation. Duplicate timestamps can never increase power.
        return self.qualification.step(stamp,budget,gap_limit)

    def diagnostics(self):
        def rnd(x):
            return round(x,4) if x is not None else None
        return {"eligible_preceding_intervals":self.observations,
                "intervals_in_window":len(self.intervals),
                "median_interval_s":rnd(percentile(self.intervals,.5)),
                "p95_interval_s":rnd(percentile(self.intervals,.95)),
                "gap_resets":self.excessive_gaps,
                "gaps_beyond_absolute_bound":self.invalid_gap_resets,
                "effective_gap_min_s":rnd(self.gap_min),"effective_gap_max_s":rnd(self.gap_max),
                "effective_dwell_min_s":rnd(self.dwell_min),"effective_dwell_max_s":rnd(self.dwell_max)}


@dataclass(frozen=True)
class AdaptiveSpec(Spec):
    @property
    def name(self):
        return super().name+"_adaptive"

    def gate(self):
        return AdaptiveRiseGate(self.dwell_s,self.fresh_up_only)

    def info(self):
        return dict(super().info(),confirmation_gap_policy="adaptive_p95_bounded")


# The fixed 5s variants remain comparison-only to show the regression found
# on the recorded pattern. Actual runtime shadow strategy is untouched.
SPECS=(
    Spec(BASELINE),Spec(REFERENCE),Spec(Parameters(1.5,4.,4.)),Spec(Parameters(2,4.,4.)),
    Spec(PRIOR_AUTOMATIC,selectable=False),
    *(Spec(REFERENCE,d,False,False) for d in (2,4,6)),
    Spec(REFERENCE,2,True,False),
    *(AdaptiveSpec(REFERENCE,d,fresh) for d in (2,4,6) for fresh in (False,True)),
    *(AdaptiveSpec(Parameters(h,4.,4.),4,False) for h in (1.5,2)),
    AdaptiveSpec(Parameters(1,1.5,4.),4,False),
)


def report_frames(ref,intervals_a,intervals_b=None,*,phase_b=1,gaps_a=(),gaps_b=(),switch_a=None,switch_b=None):
    """Fictional 1s grid truth vs causal asynchronous source reports.

    Reported values are frozen until each channel's next scheduled update.
    No controller sees a future value, and stale ages are processed by the
    existing replay hold checks, not extended by updates of the other meter.
    """
    a_next=0
    b_next=phase_b if intervals_b is not None else None
    a_count=b_count=0
    a=b=None
    at=bt=None
    progress=PairProgress()
    frames=[]
    def gap(t,gaps):
        return any(lo<=t<hi for lo,hi in gaps)
    def interval(t,count,pattern,switch):
        p=switch[1] if switch is not None and t>=switch[0] else pattern
        return max(1,int(p[count%len(p)]))
    for i,f in enumerate(ref.frames):
        if f.net is None:
            a=b=at=bt=None
            progress.reset()
            frames.append(Frame(f.t,None,None,None,0,"gap",None,None))
            continue
        if i>=a_next and not gap(i,gaps_a):
            a=f.net if intervals_b is None else max(0.,f.net)
            at=f.t
            a_next=i+interval(i,a_count,intervals_a,switch_a)
            a_count+=1
        if b_next is not None and i>=b_next and not gap(i,gaps_b):
            b=max(0.,-f.net)
            bt=f.t
            b_next=i+interval(i,b_count,intervals_b,switch_b)
            b_count+=1
        if at is None or (intervals_b is not None and bt is None):
            frames.append(Frame(f.t,None,None,None,0,"gap",None,None))
            progress.reset()
            continue
        stamps=(at,) if intervals_b is None else (at,bt)
        net=a if intervals_b is None else a-b
        stamp=progress.update(stamps)
        frames.append(Frame(f.t,net,min(stamps),stamp,f.segment,"valid",
                            max(0.,net) if intervals_b is None else a,
                            max(0.,-net) if intervals_b is None else b))
    return frames


def _steps(*parts):
    return [v for v,n in parts for _ in range(n)]


def _ramp(a,b,n):
    return [a+(b-a)*i/max(1,n-1) for i in range(n)]


def _cadence_cases(config,reserve,profile):
    cap=sum(config.caps)
    tail=max(50,config.zero_wait_s+30)
    split=bool(config.import_entity)
    def ref(parts):
        return synthetic_reference([reserve+cap*x for x in parts])
    def cases(name,role,values,a,b,*,basis="fictional_stress",ga=(),gb=(),sa=None,sb=None,delays=((1,0),(2,4))):
        r=ref(values)
        b=b if split else None
        frames=report_frames(r,a,b,gaps_a=ga,gaps_b=gb,switch_a=sa,switch_b=sb)
        meta={"timing_basis":basis,"feed_or_net_intervals_s":list(a),
              "import_intervals_s":list(b) if b else None,"synthetic_cadence":True,
              "resolution_s":1,"import_phase_offset_s":1 if split else None,
              "feed_or_net_missing_ranges_s":list(ga),"import_missing_ranges_s":list(gb) if split else [],
              "feed_or_net_interval_switch":sa,"import_interval_switch":sb if split else None}
        return [Case(f"{name}_{delay}s",role,"synthetic",r,period,delay,"nominal",frames,meta)
                for period,delay in delays]
    train1=_ramp(-.1,.7,85)+_steps((.7,100),(.35,20),(.85,75),(-.1,tail))
    train2=_steps((-.08,20),(.6,3),(-.1,15),(.8,80),(.06,30),(.55,70),(-.14,tail))
    val1=_steps((-.1,18),(.5,70),(.9,65),(.13,20),(.6,90),(-.15,tail))
    val2=_ramp(-.08,.9,100)+_steps((.7,90),(.02,17),(.65,60),(-.1,tail))
    out=cases("cadence_train_slow","tuning",train1,(5,6,5),(6,5,5))
    out+=cases("cadence_train_asymmetric","tuning",train2,(2,3,2),(5,5,6))
    out+=cases("cadence_check_dropout","validation",val1,(4,6,5),(5,7,5),ga=((105,117),),gb=((190,205),),
               delays=((1,0),(2,4),(3,6)))
    out+=cases("cadence_check_change","validation",val2,(1,2,1),(2,1,2),sa=(122,(5,6,6)),sb=(115,(6,5,5)),
               delays=((1,0),(2,4),(3,6)))
    # Live measurements are input only to the independent *fictional timing*
    # profile, never to tuning or a replay of actual heater performance.
    if profile.get("eligible_for_cadence_matched_model"):
        chans=profile.get("channels",{})
        def pattern(role):
            data=chans[role]["valid_report_intervals"]
            # The 1s model cannot represent subsecond report timing. Include
            # median, p95 and an intermediate timing; cap schedule length to
            # 30s as a numerical test bound, not a safety deadline.
            med=max(1,min(30,round(data["median_s"])))
            hi=max(med,min(30,math.ceil(data["p95_s"])))
            return (med,med,hi,med,max(1,round((med+hi)/2)))
        a=pattern("feed_in" if split else "net")
        b=pattern("import") if split else None
        matched=_steps((-.12,25),(.48,96),(.9,48),(.06,16),(.72,100),(-.09,tail))
        out+=cases("cadence_measured_pattern","validation",matched,a,b,basis="observed_ha_report_cadence_fictional_values",
                   delays=((1,0),(2,4),(3,6)))
    return out


def optimize_cadence(config,reserve,opts,extra_cases=(),history_status="no_previous_search",
                     progress=lambda done,total:None,cadence=None):
    profile=cadence or {"status":"collecting","eligible_for_cadence_matched_model":False}
    # All previous verification profiles have been seen. They are regression
    # checks, not new independent validation evidence. Keep prior tuning.
    cases=[replace(c,role="regression") if c.role=="validation" else c
           for c in comparison_cases(config,reserve,extra_cases)]
    additional=_cadence_cases(config,reserve,profile)
    cases+=additional
    assumptions=(
        "adaptive gap: min(historical hold, existing 10s grid freshness, max(1s, 1.25*past p95+0.5s)); bootstrap uses the same absolute bound",
        "learn from advancing timestamps including ordinary observed zero; don't count missing/duplicate timestamps or use a new long gap to retroactively qualify it",
        "adaptive dwell at least the candidate minimum and 80% of the past median after five intervals; distinct positive confirmation remains required",
        "old fixed 5s gates are comparison-only; measured HA report cadence is not physical meter sampling or network latency",
        "reported values in new cadence scenarios are held independently until their simulated source reports; measured cadence is rounded to 1s and used for new synthetic validation only",
    )
    report=optimize_refined(config,reserve,opts,extra_cases,history_status,progress,specs=SPECS,
                           cases_override=cases,algorithm_version="0.3.13",extra_assumptions=assumptions,
                           controller_hold_s=min(opts.hold_s,MAX_GRID_AGE_S))
    report["schema"]=3
    report["cadence_snapshot"]=profile
    report["summary"].update(cadence_status=profile.get("status"),cadence_source_mode=profile.get("source_mode"),
        cadence_matched_validation_cases=[c.name for c in additional if c.report_model["timing_basis"]=="observed_ha_report_cadence_fictional_values"],
        new_cadence_case_count=len(additional),
        cadence_channel_intervals={role:{k:v["valid_report_intervals"].get(k)
            for k in ("window_count","median_s","p95_s","max_s")} for role,v in profile.get("channels",{}).items()},
        cadence_pair_intervals={k:profile.get("paired_progress",{}).get(k) for k in ("window_count","median_s","p95_s","max_s")},
        adaptive_gap_absolute_limit_s=min(opts.hold_s,MAX_GRID_AGE_S))
    return report
