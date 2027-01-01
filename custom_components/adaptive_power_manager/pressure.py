"""Additional software pressure guard, never a hydraulic safety device."""
from dataclasses import dataclass
from decimal import Decimal
import math

PRESSURE_MARGIN_BAR=.2
DEFAULT_PRESSURE_AGE=120

@dataclass(frozen=True)
class PressureConfig:
    current_entity:str=""
    maximum_entity:str=""
    max_age_s:int=DEFAULT_PRESSURE_AGE
    hydraulic_confirmed:bool=False
    full_parallel_confirmed:bool=False

    @classmethod
    def from_options(cls,options):
        current=options.get("pressure_entity") or ""
        maximum=options.get("pressure_max_entity") or ""
        age=float(options.get("pressure_max_age_s",DEFAULT_PRESSURE_AGE))
        if (not isinstance(current,str) or not isinstance(maximum,str)
            or bool(current)!=bool(maximum) or current and not current.startswith("sensor.")
            or maximum and not maximum.startswith(("sensor.","number.","input_number."))
            or current and current==maximum
            or not math.isfinite(age) or not age.is_integer() or not 1<=age<=300):
            raise ValueError("invalid_pressure_options")
        return cls(current,maximum,int(age),options.get("hydraulic_confirmed") is True,
                   options.get("full_parallel_confirmed") is True)

    @property
    def configured(self):
        return bool(self.current_entity and self.maximum_entity)

    def metadata(self):
        # The two entity IDs are local configuration, no need to archive them.
        return {"configured":self.configured,"max_age_s":self.max_age_s,"margin_bar":PRESSURE_MARGIN_BAR,
                "hydraulic_confirmed":self.hydraulic_confirmed,"full_parallel_confirmed":self.full_parallel_confirmed}

def _read(hass,entity,wall,boot,age,setting=False):
    state=hass.states.get(entity)
    if state is None:return None,None,"missing"
    if str(state.attributes.get("unit_of_measurement","")).strip().casefold()!="bar":
        return None,None,"invalid_unit"
    try:
        if isinstance(state.state,bool):raise ValueError()
        v=float(state.state)
        if not math.isfinite(v) or v<=0:raise ValueError()
    except (ValueError,TypeError,OverflowError):return None,None,"invalid_value"
    stamp=getattr(state,"last_reported",None)
    try:elapsed=wall-stamp.timestamp() if stamp is not None else None
    except (ValueError,TypeError,OverflowError):elapsed=None
    # A configured number/input_number represents a persistent setting,
    # whereas a sensor value must have a fresh post-boot report.
    if elapsed is not None and not math.isfinite(elapsed):elapsed=None
    if not setting and (elapsed is None or elapsed<0
                        or elapsed>age or stamp.timestamp()<=boot):
        return v,elapsed,"stale_or_future"
    return v,elapsed,"valid"

def inspect_pressure(hass,cfg,wall,boot):
    result={**cfg.metadata(),"pressure_bar":None,"maximum_bar":None,"cutoff_bar":None,
            "pressure_age_s":None,"maximum_age_s":None}
    if not cfg.configured:
        return dict(result,status="not_configured")
    current,age,status=_read(hass,cfg.current_entity,wall,boot,cfg.max_age_s)
    maximum,max_age,mstatus=_read(hass,cfg.maximum_entity,wall,boot,cfg.max_age_s,
        cfg.maximum_entity.startswith(("number.","input_number.")))
    result.update(pressure_bar=current,maximum_bar=maximum,pressure_age_s=age,maximum_age_s=max_age,
                  pressure_status=status,maximum_status=mstatus)
    if status!="valid" or mstatus!="valid" or maximum<=PRESSURE_MARGIN_BAR:
        return dict(result,status="invalid_pressure_data")
    cutoff=Decimal(str(maximum))-Decimal("0.2")
    result["cutoff_bar"]=float(cutoff)
    return dict(result,status="pressure_high" if Decimal(str(current))>=cutoff else "ok")
