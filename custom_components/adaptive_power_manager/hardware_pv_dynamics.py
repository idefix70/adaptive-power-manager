"""Offline-only, causal counterfactuals of the v0.3.20 hardware profiles.

Real telemetry supplies the report clock, voltage, and empirical response ranges.
Alternate commands and their feedback are entirely modeled, never hardware calls.
The frozen test model is not a calibrated physical transfer function.
"""
from dataclasses import dataclass
from pathlib import Path
from statistics import median
import json
import math
import sqlite3

from .const import PHASES
from .hardware_pv_model import PhaseModel, number, phase_metrics, summarize, valid_energy
from .hardware_pv_test import TEST_PROFILES
from .response_policy import shortened_age_limit

EVENT = "hardware_pv_dynamic_comparison"
PROFILES = ("reference_steps", "variable_steps")
MAX_AGE = 10.
FEEDBACK_DEADLINE = 15.
KEYS = ("slp", "ilp", "wp", "ap", "vp")


@dataclass(frozen=True)
class ReplayPlan:
    profile_name: str
    caps: tuple
    reserve: float

    def metadata(self):
        return {"synthetic_steps": TEST_PROFILES[self.profile_name]}

    @property
    def duration(self):
        return sum(s for s, _ in TEST_PROFILES[self.profile_name])

    def usable(self, p, elapsed):
        for seconds, frac in TEST_PROFILES[self.profile_name]:
            if elapsed < seconds:
                return self.caps[p-1]*frac
            elapsed -= seconds
        return 0.

    def gross(self, p, elapsed):
        usable = self.usable(p, elapsed)
        return usable+self.reserve if usable > 0 else 0.


def _test_only(d):
    return (d.get("mode") == "supervised_hardware_test" and
            d.get("eligible_for_live_control") is False and
            d.get("eligible_for_live_curve") is False)


def _plan(d):
    name = d["profile_name"]
    caps = tuple(number(x) for x in d["virtual_caps_w"])
    reserve = number(d["reserve_w"])
    if (name not in PROFILES or len(caps) != 3 or not all(0 < x <= 100000 for x in caps)
            or not 0 <= reserve <= 100000 or d["concurrent_phases"] != 1
            or d["synthetic_steps"] != [list(x) for x in TEST_PROFILES[name]]
            or d["synthetic_phase_seconds"] != sum(s for s, _ in TEST_PROFILES[name])):
        raise ValueError("profile mismatch")
    return ReplayPlan(name, caps, reserve)


def _nominal(model, level, voltage):
    if level == 0:
        return 0.
    if not model.first_positive_level <= level <= model.max_level:
        raise ValueError("unobserved positive setpoint")
    for (a, x), (b, y) in zip(model.knots, model.knots[1:]):
        if level <= b:
            return (x+(y-x)*(level-a)/(b-a))*(voltage/230.)**2
    raise ValueError("outside supported range")


def _compact(m):
    return {k: m[k] for k in ("usable_wh", "useful_heat_wh", "capture_pct", "heater_wh",
                              "fictional_import_wh", "fictional_import_s",
                              "fictional_import_peak_w", "reserve_breach_wh")}


@dataclass(frozen=True)
class Tick:
    t: float
    stamps: tuple  # recorded report timing, relative to phase start
    voltage: float
    all_phase_stamps: tuple


@dataclass(frozen=True)
class Case:
    plan: ReplayPlan
    phase: int
    ticks: tuple
    model: PhaseModel
    measured: dict
    up_lags: tuple
    down_lags: tuple
    zero_lags: tuple
    ratios: tuple


def _case(batch, plan, model):
    p = batch["phase"]
    base = number(batch["phase_start_mono"])
    raw = batch["raw"]
    if not 2 <= len(raw) <= 2400 or len(batch["commands"]) > 2400:
        raise ValueError("invalid batch")
    metric = phase_metrics(batch, plan)
    if metric["start_approximated"] or metric["covered_s"] < plan.duration-.1:
        raise ValueError("incomplete coverage")
    ticks = []
    last = -math.inf
    for row in raw:
        t = number(row["mono"])-base
        wall = number(row["wall"])
        if t < 0 or t > plan.duration:
            continue
        if t < last:
            raise ValueError("clock regressed")
        if t == last:
            continue
        last = t
        r = row["readings"]
        if (row["phase"] != p or row["actual_grid_reason"] is not None
                or not row["actual_grid_reports"] or row["actual_grid_net_w"] is None):
            raise ValueError("invalid grid evidence")
        stamps = []
        for key in KEYS:
            v = r[f"{key}{p}"]
            if v["status"] != "fresh":
                raise ValueError("invalid vector evidence")
            number(v["value"])
            stamps.append(number(v["reported"]))
        stamps.extend(number(x) for x in row["actual_grid_reports"])
        if any(s > wall or wall-s > MAX_AGE for s in stamps):
            raise ValueError("invalid stamp")
        if ticks and (len(stamps) != len(ticks[-1].stamps) or
                      any(a < b-0.01 for a, b in zip((t+s-wall for s in stamps), ticks[-1].stamps))):
            raise ValueError("report clock regressed")
        voltage = number(r[f"vp{p}"]["value"])
        if not 0 < voltage <= 300:
            raise ValueError("invalid measured voltage")
        all_stamps=[]
        for phase in PHASES:
            for key in KEYS:
                v=r[f"{key}{phase}"]
                stamp=number(v["reported"])
                if v["status"]!="fresh" or not 0<=wall-stamp<=MAX_AGE:
                    raise ValueError("invalid all-phase vector")
                all_stamps.append(t+stamp-wall)
        ticks.append(Tick(t, tuple(t+s-wall for s in stamps), voltage, tuple(all_stamps)))
    if (not ticks or ticks[0].t > 2.5 or plan.duration-ticks[-1].t > 2.5
            or any(b.t-a.t > 2.5 for a,b in zip(ticks,ticks[1:]))):
        raise ValueError("incomplete report clock")
    up, down, zero, ratios = [], [], [], []
    commands = batch["commands"]
    for transition in batch["transitions"]:
        if transition["phase"] != p:
            raise ValueError("phase mismatch")
        ack = number(transition["ack_wall"])
        confirmed = number(transition["feedback_confirmed_wall"])
        old, new = number(transition["old_pct"]), number(transition["new_pct"])
        lag = confirmed-ack
        if not 0 < lag <= FEEDBACK_DEADLINE or not model.first_positive_level <= new <= model.max_level:
            raise ValueError("invalid measured transition")
        (up if new > old else down).append(lag)
        stop = min((number(c["wall"]) for c in commands if c["phase"] == p
                    and number(c["wall"]) > ack), default=math.inf)
        values = []
        previous = -math.inf
        for row in raw:
            if not confirmed+1 <= row["wall"] < stop or row["stage"] != "profile":
                continue
            r = row["readings"]
            wp, vp, slp, ilp = (r[f"{key}{p}"] for key in ("wp","vp","slp","ilp"))
            if not all(v["status"] == "fresh" and ack < v["reported"] <= row["wall"]
                       for v in (wp,vp,slp,ilp)):
                continue
            if (wp["reported"] <= previous or abs(slp["value"]-new) > .01
                    or abs(ilp["value"]-new) > .02 or wp["value"] <= 0):
                continue
            expected = _nominal(model, new, number(vp["value"]))
            if expected > 0:
                values.append(number(wp["value"])/expected)
                previous = wp["reported"]
        if len(values) >= 3:
            stable = values[-8:]
            if max(stable)-min(stable) <= .08*median(stable):
                ratios.append(median(stable))
    final_acks = {}
    for c in commands:
        if c["percentage"] == 0:
            final_acks[c["phase"]] = number(c["ack_wall"])
    if set(final_acks) != set(PHASES):
        raise ValueError("missing final off commands")
    previous = None
    good = 0
    for row in raw:
        if row["wall"] <= max(final_acks.values()):
            continue
        r = row["readings"]
        if not all(r[f"{k}{q}"]["status"] == "fresh" and
                   r[f"{k}{q}"]["reported"] > final_acks[q] and
                   abs(r[f"{k}{q}"]["value"]) <= tol
                   for q in PHASES for k,tol in (("slp",.01),("ilp",.01),("wp",2),("ap",.02))):
            good=0;previous=None
            continue
        stamps=tuple(r[f"{k}{q}"]["reported"] for q in PHASES for k in KEYS)
        if previous is None or all(a>b for a,b in zip(stamps,previous)):
            good+=1;previous=stamps
    if good<2:
        raise ValueError("missing measured final off vectors")
    # A zero event is only usable for latency evidence when the phase was
    # actually drawing power, not a gratuitous zero during final cleanup.
    for cmd in commands:
        if cmd["phase"] != p or cmd["percentage"] != 0:
            continue
        ack = number(cmd["ack_wall"])
        if not any(row["wall"] <= ack and ack-row["wall"] <= 2.5
                   and row["readings"][f"wp{p}"]["value"] > 2 for row in raw):
            continue
        end = next((row for row in raw if ack < row["wall"] <= ack+FEEDBACK_DEADLINE
                    and all(row["readings"][f"{k}{p}"]["status"] == "fresh"
                            and row["readings"][f"{k}{p}"]["reported"] > ack
                            and abs(row["readings"][f"{k}{p}"]["value"]) <= tol
                            for k,tol in (("wp",2),("ap",.02)))), None)
        if end:
            zero.append(end["wall"]-ack)
    if not up or not zero or not ratios or not all(.5 <= r <= 1.5 for r in ratios):
        raise ValueError("insufficient measured response evidence")
    return Case(plan,p,tuple(ticks),model,metric,tuple(up),tuple(down),tuple(zero),tuple(ratios))


def _load(path):
    """Use read-only local SQLite connection; reject incomplete or unmatched runs."""
    from contextlib import closing
    found = {name: [] for name in PROFILES}
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro", uri=True, timeout=5)) as con:
        con.execute("BEGIN")
        for rid, raw in con.execute("SELECT id,details_json FROM observer_runs WHERE event_type="
                                    "'hardware_pv_test_result' ORDER BY id DESC LIMIT 20"):
            try:
                d = json.loads(raw)
                run = d["run_id"]
                if (not _test_only(d) or d["status"] != "completed"
                        or d["completed_phases"] != list(PHASES) or d["shutdown"]["status"] != "confirmed"
                        or not valid_energy(d) or not d["comparison"]["current"]["complete"]):
                    continue
                plan = _plan(d["plan"])
                variant = "measured_variable" if plan.profile_name == "variable_steps" else "measured_feedback"
                if d["variant"] != variant:
                    continue
                match = con.execute("SELECT id,details_json FROM observer_runs WHERE event_type='hardware_pv_test_started'"
                                    " AND id<? AND json_extract(details_json,'$.run_id')=? ORDER BY id DESC LIMIT 1",
                                    (rid,run)).fetchone()
                if not match:
                    continue
                sid,start = match[0],json.loads(match[1])
                model = start["model"]
                if (not _test_only(start) or start["version"] != "0.3.20"
                        or start["variant"] != variant or start["plan"] != d["plan"]
                        or model != d["model"] or model["test_only"] is not True
                        or model["source"] not in ("combined_completed_tests_only", "completed_reference_test_only",
                                                   "selected_live_calibration")):
                    continue
                batches = [json.loads(row[0]) for row in con.execute(
                    "SELECT details_json FROM observer_runs WHERE event_type='hardware_pv_test_phase' "
                    "AND id>? AND id<? AND json_extract(details_json,'$.run_id')=? ORDER BY id",(sid,rid,run))]
                if [b["phase"] for b in batches] != list(PHASES):
                    continue
                cases = []
                for p,b in zip(PHASES,batches):
                    if (not _test_only(b) or not valid_energy(b) or b["variant"] != variant
                            or b["profile_name"] != plan.profile_name or b["completed_phases"] != list(range(1,p+1))):
                        raise ValueError("phase incomplete")
                    m = model["phases"][str(p)]
                    pm = PhaseModel.validated(m["knots_230v"],m["reaction_wait_s"])
                    if m["max_setpoint_pct"] != pm.max_level:
                        raise ValueError("support mismatch")
                    cases.append(_case(b,plan,pm))
                observed = summarize([c.measured for c in cases])
                if not observed["complete"] or any(abs(observed[k]-d["comparison"]["current"][k]) > .02
                           for k in ("usable_wh","useful_heat_wh","heater_wh","fictional_import_wh")):
                    continue
                # Both profiles must share the identical frozen model and approved
                # settings from the source run, not today's unrelated settings.
                signature = (model,start["profile"],start["temperature_limit_c"],start["temperature_margin_c"],
                             plan.caps,plan.reserve)
                found[plan.profile_name].append((run,signature,cases,observed))
            except (ValueError,TypeError,KeyError,IndexError,StopIteration,OverflowError):
                continue
    for a in found[PROFILES[0]]:
        for b in found[PROFILES[1]]:
            if a[1] == b[1]:
                return (a,b)
    return ()


@dataclass(frozen=True)
class Strategy:
    name: str
    rise_w: float
    headroom: float
    adaptive_wait: bool


STRATEGIES = (
    Strategy("reference_500",500.,.8,False),
    Strategy("faster_confirmation",500.,.8,True),
    Strategy("adaptive_750",750.,.9,True),
    Strategy("adaptive_1000",1000.,.95,True),
)


def _assumptions(cases, p):
    pc = [c for c in cases if c.phase == p]
    up = [x for c in pc for x in c.up_lags]
    down = [x for c in pc for x in c.down_lags] or up
    zero = [x for c in pc for x in c.zero_lags]
    ratio = [x for c in pc for x in c.ratios]
    # Sensitivity, not confidence intervals. The observed minima/maxima
    # do not guarantee any true bound at new commands/temperatures.
    return {
        "typical": (median(up),median(down),median(zero),median(ratio)),
        "slow_high": (max(up),max(down),max(zero),max(1.,max(ratio))),
        "slow_low": (max(up),max(down),max(zero),min(ratio)),
    }


def simulate(case, strategy, assumptions, *, report_loss=False, trace=False):
    """Discrete observed report-clock replay; no future step/feedback in decisions.

    The virtual plant holds previous WP until the modeled response time and
    an advancing post-command vector. This is intentionally a simplified
    delayed-step hypothesis, not a replay of actual WP after new commands.
    """
    p,plan,model = case.phase,case.plan,case.model
    up_lag,down_lag,zero_lag,factor = assumptions
    achieved=level=wp=0.
    pending=None
    zero_previous=None
    zero_good=0
    ack=-math.inf
    not_before=0.
    last_vector=None
    last_fresh=0.
    grid_last=None
    gaps=[]
    confirmed_lags=[]
    fault=None
    last=0.
    voltage=case.ticks[0].voltage
    metrics={k:0. for k in ("usable_wh","useful_heat_wh","heater_wh","fictional_import_wh",
                            "fictional_import_s","fictional_import_peak_w","reserve_breach_wh")}
    commands=[]; confirmations=[]; restarts=0; was_on=False
    boundaries=[]; total=0.
    for duration,_ in TEST_PROFILES[plan.profile_name]:
        total+=duration; boundaries.append(total)

    def integrate(end):
        nonlocal last
        for stop in [b for b in boundaries if last < b < end]+[end]:
            dt=stop-last
            if dt<=0:
                continue
            raw=plan.usable(p,last+dt/2)
            gross=plan.gross(p,last+dt/2)
            imp=max(0.,wp-gross)
            for k,v in (("usable_wh",raw),("useful_heat_wh",min(raw,wp)),("heater_wh",wp),
                        ("fictional_import_wh",imp),("reserve_breach_wh",max(0.,wp-raw))):
                metrics[k]+=v*dt/3600.
            metrics["fictional_import_s"]+=dt if imp>0 else 0.
            metrics["fictional_import_peak_w"]=max(metrics["fictional_import_peak_w"],imp)
            last=stop

    def issue(t, wanted, reason):
        nonlocal level,pending,ack,restarts,was_on,zero_previous,zero_good,not_before
        assert wanted==0 or (pending is None and not fault
                             and model.first_positive_level<=wanted<=model.max_level)
        if wanted>0 and level==0:
            restarts+=int(was_on)
            was_on=True
        delay=zero_lag if wanted==0 else up_lag if wanted>level else down_lag
        commands.append({"t":round(t,4),"level":wanted,"reason":reason,
                         "usable_w":plan.usable(p,t),"previous_level":level,
                         "measured_w":round(wp,3)})
        level=wanted
        ack=t
        not_before=t
        pending=(wanted,t+delay)
        zero_previous=None;zero_good=0

    for tick in case.ticks:
        t=tick.t
        integrate(t)
        missing=report_loss and 52<=t<66
        voltage=tick.voltage if not missing else voltage
        stamps=tick.stamps
        # The grid estimate is limited by the actual rate of the slower
        # stream. Require every report component to advance before rising.
        grid_stamp=min(stamps[len(KEYS):])
        if not missing and (grid_last is None or grid_stamp>grid_last+.0001):
            if grid_last is not None:
                gaps.append(grid_stamp-grid_last)
                gaps=gaps[-30:]
            grid_last=grid_stamp
        age_limit=shortened_age_limit("capture_fast",median(gaps) if len(gaps)>=5 else None,MAX_AGE)
        valid=not missing and 0<=t-min(stamps)+1e-6<age_limit
        fresh=valid and min(stamps)>not_before+1e-5 and (last_vector is None or
                             all(a>b+.0001 for a,b in zip(stamps,last_vector)))
        if fresh:
            last_vector=stamps
            last_fresh=min(stamps)
        just_zero=False
        if pending is not None and pending[0]==0:
            # Separate the modeled measured-WP drop from the availability
            # of two all-phase advancing off vectors. A report-only outage
            # assumes the virtual zero command is delivered, NOT confirmed.
            if t>=pending[1]:
                achieved=wp=0.
                if not valid or min(tick.all_phase_stamps)<=ack+1e-5:
                    zero_previous=None;zero_good=0
                elif zero_previous is None or all(a>b+.0001 for a,b in
                                                  zip(tick.all_phase_stamps,zero_previous)):
                    zero_previous=tick.all_phase_stamps
                    zero_good+=1
                if zero_good>=2:
                    confirmations.append({"t":round(t,4),"level":0.,"lag":round(t-ack,4)})
                    just_zero=True
                    pending=None
                    not_before=t
                    last_vector=None
                    last_fresh=t
        elif pending is not None and fresh and t>=pending[1]:
            achieved=pending[0]
            wp=_nominal(model,achieved,voltage)*factor
            confirmations.append({"t":round(t,4),"level":achieved,"lag":round(t-ack,4)})
            confirmed_lags.append(t-ack)
            pending=None
        elif achieved>0 and valid:
            wp=_nominal(model,achieved,voltage)*factor
        raw=plan.usable(p,t)
        gross=plan.gross(p,t)
        current=model.upper(level,voltage)
        if (not fault and ((pending is not None and t-ack>=FEEDBACK_DEADLINE)
                or (level>0 and t-max(last_fresh,ack)>=age_limit)
                or (missing and (grid_last is None or t-grid_last>=age_limit))
                or (not valid and not missing))):
            fault="modeled_feedback_stale"
        if fault or (level>0 and (raw<=0 or wp>gross or
                                  pending is not None and current>raw+1e-6)):
            if level>0:
                issue(t,0.,"fault" if fault else "zero_or_import")
            continue
        if pending is not None or just_zero:
            continue
        if level==0 and achieved!=0:
            raise AssertionError("unconfirmed modeled zero")
        # No lookahead: only now and earlier (oldest report timestamp).
        decision=min(raw,plan.usable(p,max(0.,min(stamps)))) if fresh else raw
        bias=max(0.,wp-current) if level else 0.
        budget=max(0.,decision-bias)
        wait=model.reaction_s
        if strategy.adaptive_wait and confirmed_lags:
            # At least the previous observed confirmation, and never faster
            # than one second; wait is measured from the last command.
            wait=max(1.,min(model.reaction_s,median(confirmed_lags[-4:])))
        if wp>decision or not fresh or t-ack<wait:
            wanted=min(level,model.level(budget,voltage))
        else:
            wanted=model.level(min(budget,current+strategy.rise_w,
                                    current+strategy.headroom*max(0.,decision-wp)),voltage)
        if wanted!=level:
            issue(t,wanted,"rise" if wanted>level else "reduce")
    integrate(plan.duration)
    metrics["capture_pct"]=100*metrics["useful_heat_wh"]/metrics["usable_wh"]
    metrics.update(commands=len(commands),positive_commands=sum(c["level"]>0 for c in commands),
                   restarts=restarts,confirmed_zero=level==achieved==0 and pending is None,
                   fault=fault)
    if trace:
        metrics.update(command_trace=commands,confirmation_trace=confirmations)
    return metrics


def _aggregate(rows):
    out={k:round(sum(r[k] for r in rows),5) for k in ("usable_wh","useful_heat_wh","heater_wh",
                "fictional_import_wh","fictional_import_s","reserve_breach_wh","positive_commands","restarts")}
    out.update(capture_pct=round(100*out["useful_heat_wh"]/out["usable_wh"],3),
               fictional_import_peak_w=round(max(r["fictional_import_peak_w"] for r in rows),2),
               all_zero_confirmed=all(r["confirmed_zero"] for r in rows),
               faults=sum(r["fault"] is not None for r in rows))
    return out


def compare_dynamics(path):
    base={"schema":1,"algorithm_version":"0.3.21","mode":EVENT,"diagnostic_only":True,
          "eligible_for_live_control":False,"eligible_for_live_curve":False,
          "model_not_validated_for_new_commands":True,"no_hardware_commands":True}
    pair=_load(path)
    if not pair:
        return dict(base,status="no_data",summary={"reason":"two_matching_completed_v0320_profiles_required"})
    cases=[c for run in pair for c in run[2]]
    assumptions={p:_assumptions(cases,p) for p in PHASES}
    observed={name:dict(_compact(run[3]),run_id=run[0]) for name,run in zip(PROFILES,pair)}
    trials={}
    for strategy in STRATEGIES:
        trials[strategy.name]={}
        for scenario in ("typical","slow_high","slow_low","report_loss"):
            rows={}
            for name in PROFILES:
                selected=[c for c in cases if c.plan.profile_name==name]
                phase_rows=[dict(simulate(c,strategy,assumptions[c.phase][
                    "slow_high" if scenario=="report_loss" else scenario],
                    report_loss=scenario=="report_loss"),phase=c.phase) for c in selected]
                rows[name]=dict(_aggregate(phase_rows),phases=phase_rows)
            trials[strategy.name][scenario]=rows
    # Paired modeled comparison only. An offline candidate should improve
    # both profiles without increasing fictional imports in ANY normal
    # response scenario, and show zero at the end of each replay.
    baseline=trials[STRATEGIES[0].name]
    candidates=[]
    comparisons={}
    for strategy in STRATEGIES[1:]:
        data=trials[strategy.name]
        differences=[]
        for scenario in ("typical","slow_high","slow_low"):
            for name in PROFILES:
                a,b=data[scenario][name],baseline[scenario][name]
                differences.append((a["capture_pct"]-b["capture_pct"],
                                    a["fictional_import_wh"]-b["fictional_import_wh"],
                                    a["all_zero_confirmed"] and a["faults"]==0))
        min_gain=min(x[0] for x in differences)
        max_import=max(x[1] for x in differences)
        safe_model=all(x[2] for x in differences) and all(
            r["all_zero_confirmed"] and r["faults"]==3 for r in data["report_loss"].values())
        comparisons[strategy.name]={"minimum_capture_gain_pp":round(min_gain,3),
            "maximum_additional_fictional_import_wh":round(max_import,5),
            "maximum_additional_fictional_import_peak_w":round(max(
                data[scenario][name]["fictional_import_peak_w"]-baseline[scenario][name]["fictional_import_peak_w"]
                for scenario in ("typical","slow_high","slow_low") for name in PROFILES),2),
            "modeled_zero_and_fault_checks":safe_model}
        if safe_model and min_gain>0 and max_import<=.00001:
            candidates.append((min_gain,strategy.name))
    modeled_fit={name:{"capture_error_pp":round(baseline["typical"][name]["capture_pct"]-
                    observed[name]["capture_pct"],3),"import_error_wh":round(
                    baseline["typical"][name]["fictional_import_wh"]-observed[name]["fictional_import_wh"],5)}
                 for name in PROFILES}
    summary={"source_runs":{k:v["run_id"] for k,v in observed.items()},
        "reserve_w":cases[0].plan.reserve,"virtual_caps_w":cases[0].plan.caps,
        "measured_baseline":observed,"modeled_reference_fit":modeled_fit,
        "typical_modeled":{s:{p:{k:v for k,v in r.items() if k!="phases"}
            for p,r in t["typical"].items()} for s,t in trials.items()},
        "paired_sensitivity":comparisons,
        "candidate_for_further_offline_review":max(candidates)[1] if candidates else None,
        "not_a_live_recommendation":True,"actual_pv_replay":False,
        "report_loss_modeled":True,"report_loss_assumes_zero_command_delivery":True}
    return dict(base,status="limited",summary=summary,
                details={"assumptions_by_phase":{str(p):assumptions[p] for p in PHASES},
                         "assumption_tuple":"up_confirm_s,down_confirm_s,zero_wp_report_s,nominal_power_factor",
                         "strategies":[s.__dict__ for s in STRATEGIES],"trials":trials})
