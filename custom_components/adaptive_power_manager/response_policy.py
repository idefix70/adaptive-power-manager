"""Experimental, pure virtual feedback policy and plant-response assumptions.

No HA, actuator APIs or real calibration. The policy receives delivered
observations only; response timing is learned from virtual measurements.
"""
from dataclasses import dataclass, field
import math
from .virtual_feedback import nominal_power, PHASES

QUALITY_STRATEGIES = {
    # nominal W per confirmed increase, fraction of observed headroom, margin
    "confirmed_steps": (650., .75, .0),
    "reserve_brake": (500., .50, .01),
    "reserve_brake_slow": (300., .35, .02),
    "reserve_brake_uncertainty": (350., .40, .01),
}


# New diagnostic-only alternatives. The v0.3.15 candidate set and behavior
# stay unchanged; the economics experiment alone includes these strategies.
CAPTURE_STRATEGIES = {
    "capture_fast": (1000., .85, 0.),
    "capture_stable": (650., .75, 0.),
    "capture_stable_brake": (500., .65, 0.),
}
FEEDBACK_STRATEGIES = QUALITY_STRATEGIES | CAPTURE_STRATEGIES


def shortened_age_limit(name, learned, absolute):
    # Used only in the new fictional comparison. A complete report must
    # keep advancing; the old absolute age remains an upper bound.
    if name in CAPTURE_STRATEGIES and learned is not None:
        return min(absolute, max(3., 2.*learned + .5))
    return absolute


@dataclass(frozen=True)
class ResponseProfile:
    name: str
    up_tau_s: tuple | None
    down_tau_s: tuple | None

    def advance(self, power, expected, phase, dt):
        if self.up_tau_s is None:
            # Legacy 1s fractional approach (exact old behavior).
            fraction=1-(1-1/(2+phase))**dt
        else:
            tau=(self.up_tau_s if expected>=power else self.down_tau_s)[phase-1]
            fraction=1. if tau==0 else -math.expm1(-dt/tau)
        return power+(expected-power)*fraction


RESPONSE_MODELS = {
    "legacy": ResponseProfile("legacy",None,None),
    # Fictional electrical response: fast switch vs slow/asymmetric measured
    # power response. Not water temperature or a real hardware guarantee.
    "instant": ResponseProfile("instant",(0.,0.,0.),(0.,0.,0.)),
    "slow_asymmetric": ResponseProfile("slow_asymmetric",(6.,9.,12.),(2.,4.,6.)),
}


def nominal_watts(caps,levels):
    return tuple(nominal_power(p,level)/nominal_power(p,100.)*caps[p-1]
                 for p,level in zip(PHASES,levels))


@dataclass
class Pending:
    issued: float
    before_w: float
    increment_w: float
    baseline_w: float | None = None
    previous_stamp: float | None = None
    stable_reports: int = 0


@dataclass
class FeedbackPolicy:
    """One rise per advancing, post-command feedback vector.

    An increase is budgeted in nominal model watts. Unobserved nominal
    increase is reserved before allocating further watts. No integration on
    a held report. Negative reserve error or a reduced budget can reduce
    immediately; invalid data/report import independently force zero.
    """
    name: str
    last_stamp: float | None = None
    pending: Pending | None = None
    estimated_reaction_s: float | None = None
    rise_commands: int = 0
    confirmed_rises: int = 0
    stable_release: int = 0
    wait_ticks: int = 0
    blocked_near_reserve_ticks: int = 0
    fresh_vectors: int = 0
    late_rise_blocks: int = 0
    recent_drop_w: float = 0.
    last_gross_w: float | None = None
    last_gross_stamp: float | None = None
    max_margin_w: float = 0.
    max_unobserved_w: float = 0.
    stable_since: float | None = None
    stable_differences: int = 0
    stable_fast_reports: int = 0

    def reset(self):
        # A discontinuity must not bridge evidence. Previously learned
        # response description stays diagnostic; no pending action survives.
        self.pending=None
        self.last_stamp=None
        self.last_gross_stamp=None
        self.last_gross_w=None
        self.recent_drop_w=0.
        self.stable_since=None
        self.stable_differences=0

    def _observe_gross(self,stamp,gross,raw):
        # Causal stability of external surplus, not of the reduced grid meter.
        if self.last_gross_stamp is not None and stamp>self.last_gross_stamp:
            elapsed=stamp-self.last_gross_stamp
            change=gross-self.last_gross_w
            self.recent_drop_w=max(self.recent_drop_w*.5**(elapsed/30.),max(0.,-change))
            if abs(change)<=max(10.,.01*raw) and raw>0:
                if self.stable_since is None:
                    self.stable_since=self.last_gross_stamp
                self.stable_differences+=1
            else:
                self.stable_since=None
                self.stable_differences=0
        self.last_gross_stamp,self.last_gross_w=stamp,gross

    def _confirm(self,stamp,observed,current,reported,interval):
        pending=self.pending
        if pending is None:
            return True
        if stamp<=pending.issued or any(abs(a-b)>1e-4 for a,b in zip(current,reported)):
            return False
        measured=sum(observed)
        elapsed=stamp-pending.issued
        # The response may already have progressed between the issued
        # command and the first visible packet. Never use a duplicate stamp.
        if measured-pending.before_w >= max(1.,.50*pending.increment_w):
            self.confirmed_rises+=1
            estimate=min(15.,max(.2,elapsed))
            self.estimated_reaction_s=(estimate if self.estimated_reaction_s is None
                else .7*self.estimated_reaction_s+.3*estimate)
            self.pending=None
            return True
        if pending.previous_stamp is None or stamp>pending.previous_stamp:
            tol=max(1.,.03*pending.increment_w)
            pending.stable_reports=(pending.stable_reports+1
                if pending.baseline_w is not None and abs(measured-pending.baseline_w)<=tol else 0)
            pending.baseline_w=measured
            pending.previous_stamp=stamp
        # A very small or saturated response need not wait forever. Require
        # three successive stable differences and at least two report
        # intervals; still reserve the nominal-vs-measured gap independently.
        wait=max(2*interval,self.estimated_reaction_s or interval)
        if pending.stable_reports>=3 and elapsed>=wait:
            self.stable_release+=1
            self.pending=None
            return True
        return False

    def budget(self,t,stamp,net,observed,levels,reported,raw,falling,interval,caps,reserve):
        step,fraction,margin_fraction=FEEDBACK_STRATEGIES[self.name]
        current=sum(nominal_watts(caps,levels))
        observed_sum=sum(observed)
        gap=max(0.,current-observed_sum)
        self.max_unobserved_w=max(self.max_unobserved_w,gap)
        fresh=self.last_stamp is None or stamp>self.last_stamp
        if fresh:
            self.last_stamp=stamp
            self.fresh_vectors+=1
        interval=min(10.,max(.2,interval or 2.))
        # Confirmed-response timing is used for conservative *prediction*
        # of falling external surplus, not as a real hardware safety timeout.
        horizon=min(10.,max(interval,self.estimated_reaction_s or interval))
        predictive=horizon*max(0.,falling)
        # Configured reserve remains unchanged; optional extra virtual
        # headroom shrinks with the usable budget as it approaches zero.
        margin=margin_fraction*raw
        if self.name in CAPTURE_STRATEGIES:
            if fresh:
                self._observe_gross(stamp,net+observed_sum,raw)
            stable=(self.stable_since is not None and self.stable_differences>=3
                    and stamp-self.stable_since>=max(6.,3*interval)-1e-8)
            if self.name!="capture_fast" and stable and raw>0:
                step,fraction=1250.,.90
                if fresh:
                    self.stable_fast_reports+=1
            elif self.name=="capture_stable_brake":
                # Small, temporary additional buffer only during observed
                # variability; the helper reserve is still subtracted once.
                margin=min(.08*raw,.15*self.recent_drop_w)
        if self.name=="reserve_brake_uncertainty":
            # Remember observed *external* downward changes; decay this
            # extra fictional headroom with advancing report time. A large
            # previous decline cannot consume the entire new budget.
            gross=net+observed_sum
            if fresh:
                if self.last_gross_stamp is not None and stamp>self.last_gross_stamp:
                    elapsed=stamp-self.last_gross_stamp
                    self.recent_drop_w=max(self.recent_drop_w*.5**(elapsed/30.),
                                           max(0.,self.last_gross_w-gross))
                self.last_gross_stamp,self.last_gross_w=stamp,gross
            margin=max(margin,min(.25*raw,self.recent_drop_w))
        self.max_margin_w=max(self.max_margin_w,margin)
        budget=max(0.,raw-predictive-margin)
        headroom=net-reserve-margin
        if not fresh:
            # A held reserve-error sample never subtracts the same error
            # again from a command already reduced on that report.
            return min(budget,current),False
        # Pre-empt the zero-on-import rule: reduce actual nominal request
        # when remaining export has already approached/breached reserve.
        if headroom<0:
            budget=min(budget,max(0.,current+headroom))
            self.blocked_near_reserve_ticks+=1
        allowed_up=False
        if fresh and headroom>gap and budget>current:
            settled=self._confirm(stamp,observed,levels,reported,interval)
            # No rise from a delayed vector that predates a current command.
            same=all(abs(a-b)<=1e-4 for a,b in zip(levels,reported))
            age_ok=t-stamp<=min(10.,interval+.5)+1e-8
            if settled and same and not age_ok:
                self.late_rise_blocks+=1
            if settled and same and age_ok:
                inc=min(step,fraction*max(0.,headroom-gap),max(0.,budget-current))
                if inc>=1.:
                    current+=inc
                    allowed_up=True
            elif not settled:
                self.wait_ticks+=1
        elif fresh and self.pending is not None:
            # Still measure response while the budget cannot rise.
            self._confirm(stamp,observed,levels,reported,interval)
        return min(budget,current),allowed_up

    def command(self,t,old,new,observed,caps):
        previous=sum(nominal_watts(caps,old))
        current=sum(nominal_watts(caps,new))
        delta=current-previous
        if delta>.05:
            self.rise_commands+=1
            self.pending=Pending(t,sum(observed),delta)
        elif delta< -.05:
            self.pending=None

    def diagnostics(self):
        return {"rise_commands":self.rise_commands,"confirmed_rises":self.confirmed_rises,
                "stable_releases":self.stable_release,"waiting_feedback_reports":self.wait_ticks,
                "near_reserve_ticks":self.blocked_near_reserve_ticks,
                "fresh_vectors":self.fresh_vectors,"late_rise_blocks":self.late_rise_blocks,
                "estimated_virtual_response_s":round(self.estimated_reaction_s,4) if self.estimated_reaction_s is not None else None,
                "max_extra_margin_w":round(self.max_margin_w,4),
                "max_nominal_unobserved_w":round(self.max_unobserved_w,4),
                **({"stable_fast_reports":self.stable_fast_reports} if self.name in CAPTURE_STRATEGIES else {})}
