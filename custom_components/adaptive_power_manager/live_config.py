"""Explicit, local operator-approved settings; no inferred device limits."""
from dataclasses import dataclass
import math
from .const import PHASES

CONFIRMATIONS=("thermal_protection","watchdog_manual_reset","approved_full_range",
               "exclusive_control","supervised_operation")
LIMIT_KEYS=("min_voltage_v","max_voltage_v","max_current_a","max_power_w")

@dataclass(frozen=True)
class PhaseLimits:
    min_voltage_v:float
    max_voltage_v:float
    max_current_a:float
    max_power_w:float

@dataclass(frozen=True)
class LiveProfile:
    limits:dict
    watchdog_timeout_s:int
    thermal_max_age_s:int
    max_run_minutes:int

    @classmethod
    def from_data(cls,data):
        if not isinstance(data,dict) or not all(data.get(k) is True for k in CONFIRMATIONS):
            raise ValueError("Safety confirmations required")
        limits={}
        for p in PHASES:
            vals=[float(data[f"{k}{p}"]) for k in LIMIT_KEYS]
            if not all(math.isfinite(v) and v>0 for v in vals) or vals[0]>=vals[1]:
                raise ValueError(f"Invalid phase {p} limits")
            limits[p]=PhaseLimits(*vals)
        timing=[]
        for k,maximum in (("watchdog_timeout_s",600),("thermal_max_age_s",300),("max_run_minutes",480)):
            v=float(data[k])
            if not math.isfinite(v) or not v.is_integer() or not 1<=v<=maximum:
                raise ValueError(f"Invalid {k}")
            timing.append(int(v))
        return cls(limits,*timing)

    def metadata(self):
        return {"limits":{str(p):vars(l) for p,l in self.limits.items()},
                "watchdog_timeout_s":self.watchdog_timeout_s,
                "thermal_max_age_s":self.thermal_max_age_s,
                "max_run_minutes":self.max_run_minutes}
