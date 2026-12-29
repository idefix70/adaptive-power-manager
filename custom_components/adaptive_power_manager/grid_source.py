"""Read-only combination of one signed or two non-negative power sensors."""
from dataclasses import dataclass
from .cascade import grid_export

@dataclass
class PairProgress:
    """A zero confirmation needs both source timestamps to advance.
    Fresh individual changes may affect the target, but cannot manufacture
    a paired zero confirmation or hide regression in one source.
    """
    last_reports: tuple | None = None
    last_pair: tuple | None = None
    stamp: float | None = None

    def reset(self):
        self.last_reports=self.last_pair=self.stamp=None

    def update(self,stamps):
        if self.last_reports is not None and any(new<old for new,old in zip(stamps,self.last_reports)):
            self.reset()
            return None
        self.last_reports=stamps
        if self.last_pair is None or all(new>old for new,old in zip(stamps,self.last_pair)):
            self.last_pair=stamps
            self.stamp=min(stamps)
        return self.stamp


def read_source(hass,entity,wall,boot,sign,nonnegative=False):
    state=hass.states.get(entity)
    reported=getattr(state,"last_reported",None)
    stamp=reported.timestamp() if reported else None
    value=grid_export(state.state if state else None,
                      state.attributes.get("unit_of_measurement") if state else None,
                      stamp,wall,boot,sign)
    if nonnegative and value is not None and value<0:
        value=None
    return value,stamp


def read_grid(hass,config,wall,boot):
    """Return signed export, timestamps and non-overclaimed component context.

    Each component must independently be fresh and valid. Two zero/positive
    sensors use export-import, never missing-as-zero. They are asynchronous
    observations, not proof of a simultaneous physical reading.
    """
    split=bool(config.import_entity)
    a,at=read_source(hass,config.grid_entity,wall,boot,config.sign,split)
    if not split:
        return a,(at,),{"grid_source_mode":"single_signed",
             "grid_feed_in_w":max(0.,a) if a is not None else None,
             "grid_import_w":max(0.,-a) if a is not None else None,
             "grid_component_skew_s":None},("grid_report_invalid_or_stale" if a is None else None)
    b,bt=read_source(hass,config.import_entity,wall,boot,"export_positive",True)
    reason=("grid_export_report_invalid_or_stale" if a is None else
            "grid_import_report_invalid_or_stale" if b is None else None)
    return (a-b if reason is None else None),(at,bt),{
        "grid_source_mode":"split_export_import","grid_feed_in_w":a,"grid_import_w":b,
        "grid_component_skew_s":round(abs(at-bt),3) if reason is None else None},reason
