"""Read-only HA shadow experiment. No real control path or calibration coupling."""
import logging
from .cascade import (Cascade, Model, ShadowConfig, ZERO, reserve_w,
                      usable_surplus, power_components, ROTATION_EVENT, SAMPLE_EVENT, HEAT_EVIDENCE_W)

from .grid_source import PairProgress, read_grid
from .shadow_fast import ShadowObservation

_LOGGER = logging.getLogger(__name__)


def restore_rotation(db):
    """Persist only confirmed completed shadow cycles, separate from simulations."""
    import json
    with db.connect(db.observer) as con:
        row = con.execute(
            "SELECT details_json FROM observer_runs WHERE event_type=? ORDER BY id DESC LIMIT 1",
            (ROTATION_EVENT,)).fetchone()
    if row is None:
        return 1, 0
    data = json.loads(row[0])
    lead, cycles = data["next_lead"], data["rotation_count"]
    if (type(lead) is not int or type(cycles) is not int or cycles<1
            or lead != cycles % 3 + 1):
        raise ValueError("invalid persisted shadow rotation")
    return lead, cycles


class ShadowCascade:
    def __init__(self):
        self.cascade = Cascade()
        self.model = Model()
        self.grid_progress=PairProgress()
        self.grid_context={}
        self.observation=None
        self.config = None
        self.last_mono = None
        self.last_log = None
        self.storage_error = False
        self.status = "disabled"
        self.reason = None
        self.summary = {}
        self.reserve_value = None
        self.response_metrics = {"peak_modeled_extra_import_w":0.,
                                 "seconds_modeled_extra_import_above_1w":0.,
                                 "peak_modeled_reserve_consumption_w":0.}
        self.energy = {"observed_seconds":0., "recorded_net_import_wh":0., **{k.removesuffix("_w")+"_wh":0. for k in power_components(0.,0.,0.)}}

    async def restore(self,manager):
        try:
            self.cascade.lead,self.cascade.cycles = await manager._db(restore_rotation,manager.db)
        except Exception:
            self.storage_error=True
            _LOGGER.exception("Cannot restore virtual cascade rotation; shadow suspended")
        self._data("storage_error" if self.storage_error else "disabled",None)

    def interrupt(self):
        self.cascade.interrupt()
        self.model.off()
        self.last_mono = None
        self.grid_progress.reset()
        self.grid_context={}
        self.observation=None

    def _data(self,status,reason,export=None,target=ZERO,power=ZERO,reserve=None):
        self.status,self.reason=status,reason
        self.reserve_value=reserve
        raw_surplus=max(0.,export) if export is not None else None
        surplus=usable_surplus(export,reserve)
        components=power_components(export,reserve,sum(power)) if surplus is not None else None
        self.summary = {"mode":"shadow_model_only","reason":reason,
            "eligible_for_live_control":False,"eligible_for_live_curve":False,
            "lead_phase":self.cascade.lead,
            "activation_order":list(self.cascade.order),
            "rotation_count":self.cascade.cycles,"cycle_active":self.cascade.active,
            "cycle_heated":self.cascade.cycle_heated,
            "cycle_peak_model_w":round(self.cascade.cycle_peak_w,3),
            "ignored_no_heat_cycles":self.cascade.ignored_no_heat_cycles,
            "last_cycle_result":self.cascade.last_cycle_result,
            "last_completed_peak_model_w":self.cascade.last_completed_peak_w,
            "response_strategy":self.model.strategy,"heat_evidence_threshold_w":HEAT_EVIDENCE_W,
            "response_metrics_reported_grid":{k:round(v,3) for k,v in self.response_metrics.items()},
            "grid_export_w":round(export,2) if export is not None else None,
            "grid_net_w":round(export,2) if export is not None else None,
            "grid_source_mode":"split_export_import" if self.config and self.config.import_entity else "single_signed",
            "grid_feed_in_w":None,"grid_import_w":None,"grid_component_skew_s":None,
            **self.grid_context,
            "available_surplus_w":round(raw_surplus,2) if raw_surplus is not None else None,
            "reserve_w":round(reserve,2) if reserve is not None else None,
            "usable_surplus_w":round(surplus,2) if surplus is not None else None,
            "modeled_remaining_grid_export_w":round(export-sum(power),2) if surplus is not None else None,
            "modeled_reserve_consumption_w":round(components["modeled_reserve_consumption_w"],2) if components is not None else None,
            "virtual_target_w":{str(p):round(target[p-1],2) for p in (1,2,3)},
            "modeled_power_w":{str(p):round(power[p-1],2) for p in (1,2,3)},
            "modeled_output_pct":{str(p):round(self.model.levels[p-1],3) for p in (1,2,3)},
            "assumed_model_caps_w":list(self.model.caps),
            "unallocated_target_w":round(max(0.,surplus-sum(target)),2) if surplus is not None else None,
            "modeled_extra_import_w":round(components["modeled_extra_import_w"],2) if components is not None else None,
            "modeled_total_net_import_w":round(max(0.,-export)+components["modeled_extra_import_w"],2)
                if components is not None else None,
            "interval_energy":{k:round(v,4) for k,v in self.energy.items()}}
        if self.config:
            self.summary.update(zero_wait_s=self.config.zero_wait_s,hysteresis_w=self.config.hysteresis_w)

    async def update(self,manager,readings,wall,mono,observation_clock=None):
        self.observation=None
        old_status=self.status
        old_reserve=self.reserve_value
        old_lead,old_cycles=self.cascade.lead,self.cascade.cycles
        rotated = False
        rotation_saved = False
        was_active=self.cascade.active
        was_heated=self.cascade.cycle_heated
        ignored_before=self.cascade.ignored_no_heat_cycles
        try:
            try:
                config=ShadowConfig.from_options(getattr(manager.entry,"options",{}))
                if any(e and e in manager.mapping.values() for e in (config.grid_entity,config.import_entity)):
                    raise ValueError("grid sensor cannot be a heating source")
            except (ValueError,TypeError):
                self.interrupt()
                self._data("config_error","invalid_options")
                return
            if config != self.config:
                self.interrupt()
                self.config=config
                self.model=Model(config.caps)
                self.energy={k:0. for k in self.energy}
                self.response_metrics={k:0. for k in self.response_metrics}
                self.last_log=None
            if self.storage_error:
                self.interrupt()
                self._data("storage_error","rotation_storage_unavailable")
                return
            if not config.enabled:
                self.interrupt()
                self._data("disabled","not_enabled")
                return
            # Input_number is a persistent setting, not a sensor sample.
            # Do not impose a freshness timeout on an unchanged valid setting.
            helper=manager.hass.states.get(config.reserve_entity) if config.reserve_entity else None
            reserve=reserve_w(helper.state if helper else None,
                              helper.attributes.get("unit_of_measurement") if helper else None)
            if reserve is None:
                self.interrupt()
                self._data("waiting_for_reserve",
                           "reserve_helper_not_configured" if not config.reserve_entity else
                           "reserve_helper_missing" if helper is None else "reserve_helper_invalid")
            # Actual heaters must be idle and telemetry valid, so measured
            # export is not already reduced by their actual consumption.
            # Preflight is read-only, not a bypass or modification of live guards.
            elif (manager.live.busy or manager._sim_task is not None and not manager._sim_task.done()
                    or manager._preflight!="telemetry_ok" or manager._status!="monitoring"
                    or any(readings[f"{k}{p}"].reported is None
                           or readings[f"{k}{p}"].reported<=manager.boot_wall
                           for p in (1,2,3) for k in ("slp","ilp","wp","ap","vp"))):
                self.interrupt()
                self._data("blocked","actual_heaters_or_telemetry_not_ready",reserve=reserve)
            else:
                export,stamps,context,reason=read_grid(manager.hass,config,wall,manager.boot_wall)
                capture_wall,capture_mono=observation_clock() if observation_clock else (wall,mono)
                # Regressions are checked per source, not hidden by the other one.
                stamp=self.grid_progress.update(stamps) if export is not None else None
                if export is None:
                    self.interrupt()
                    self.grid_context=context
                    self._data("waiting_for_data",reason,reserve=reserve)
                elif stamp is None:
                    self.interrupt()
                    self.grid_context=context
                    self._data("waiting_for_data","grid_report_regressed",reserve=reserve)
                else:
                    dt=mono-self.last_mono if self.last_mono is not None else 0.
                    if dt>2.5 or dt<0:
                        self.interrupt()
                        stamp=self.grid_progress.update(stamps)
                        dt=0.
                    self.grid_context=context
                    # Only the net export beyond the user-selected reserve
                    # may be assigned. The reserve is read again every tick.
                    surplus=usable_surplus(export,reserve)
                    target,rotated=self.cascade.step(surplus,config.caps,stamp,
                        self.model.confirmed_zero(),config.zero_wait_s,config.hysteresis_w)
                    power=self.model.step(target,mono)
                    self.cascade.record_power(power,self.model.levels)
                    self.last_mono=mono
                    self.energy["observed_seconds"]+=dt
                    self.energy["recorded_net_import_wh"]+=max(0.,-export)*dt/3600
                    components=power_components(export,reserve,sum(power))
                    for key,value in components.items():
                        self.energy[key.removesuffix("_w")+"_wh"]+=value*(dt/3600)
                    for key in ("modeled_extra_import_w","modeled_reserve_consumption_w"):
                        peak_key="peak_"+key
                        self.response_metrics[peak_key]=max(self.response_metrics[peak_key],components[key])
                    if components["modeled_extra_import_w"]>HEAT_EVIDENCE_W:
                        self.response_metrics["seconds_modeled_extra_import_above_1w"]+=dt
                    if rotated:
                        # Commit before exposing the next lead. No write to
                        # calibration DB or live guard, even when interlocked.
                        await manager._db(manager.db.observer_event,wall,ROTATION_EVENT,
                            {"previous_lead":old_lead,"next_lead":self.cascade.lead,
                             "rotation_count":self.cascade.cycles,"mode":"shadow_model_only",
                             "grid_export_w":export,"reserve_w":reserve,"usable_surplus_w":surplus,
                             "grid_source_mode":context["grid_source_mode"],
                             "confirmed_peak_model_w":self.cascade.last_completed_peak_w,
                             "heat_evidence_threshold_w":HEAT_EVIDENCE_W})
                        rotation_saved = True
                    status="active" if surplus>0 else "zero_wait" if self.cascade.active else "idle"
                    self._data(status,None,export,target,power,reserve)
                    # Exact validated snapshot for a second, independent
                    # read-only experiment. No change to reference behavior.
                    self.observation=ShadowObservation(export,stamps,self.grid_progress.last_pair,
                        reserve,tuple(power),bool(context.get("grid_import_w") and context["grid_import_w"]>0),
                        capture_wall,capture_mono)
            if (old_status!=self.status or old_reserve!=self.reserve_value or was_active!=self.cascade.active or rotated
                    or was_heated!=self.cascade.cycle_heated
                    or ignored_before!=self.cascade.ignored_no_heat_cycles
                    or self.last_log is None or mono-self.last_log>=60):
                await manager._db(manager.db.observer_event,wall,SAMPLE_EVENT,
                    dict(self.summary,status=self.status))
                self.last_log=mono
        except Exception:
            # No silent rotation on storage failure. If the event was committed
            # it will be restored from disk on restart; stop this session.
            if not rotation_saved:
                self.cascade=Cascade(old_lead,old_cycles)
            self.interrupt()
            self.storage_error=True
            self._data("storage_error","shadow_update_failed")
            _LOGGER.exception("Shadow cascade suspended")
