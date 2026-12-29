"""Read-only HA shadow experiment. No real control path or calibration coupling."""
import logging
from .cascade import (Cascade, Model, ShadowConfig, ZERO, grid_export,
                      ROTATION_EVENT, SAMPLE_EVENT)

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
        self.config = None
        self.last_mono = None
        self.last_log = None
        self.storage_error = False
        self.status = "disabled"
        self.reason = None
        self.summary = {}
        self.energy = {"observed_seconds":0., "export_wh":0., "modeled_capture_wh":0.,
                       "modeled_extra_import_wh":0.}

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

    def _data(self,status,reason,export=None,target=ZERO,power=ZERO):
        self.status,self.reason=status,reason
        surplus = max(0.,export) if export is not None else None
        self.summary = {"mode":"shadow_model_only","reason":reason,
            "eligible_for_live_control":False,"eligible_for_live_curve":False,
            "lead_phase":self.cascade.lead,
            "activation_order":list(self.cascade.order),
            "rotation_count":self.cascade.cycles,"cycle_active":self.cascade.active,
            "grid_export_w":round(export,2) if export is not None else None,
            "available_surplus_w":round(surplus,2) if surplus is not None else None,
            "virtual_target_w":{str(p):round(target[p-1],2) for p in (1,2,3)},
            "modeled_power_w":{str(p):round(power[p-1],2) for p in (1,2,3)},
            "modeled_output_pct":{str(p):round(self.model.levels[p-1],3) for p in (1,2,3)},
            "assumed_model_caps_w":list(self.model.caps),
            "unallocated_target_w":round(max(0.,surplus-sum(target)),2) if surplus is not None else None,
            "modeled_extra_import_w":round(max(0.,sum(power)-surplus),2) if surplus is not None else None,
            "interval_energy":{k:round(v,4) for k,v in self.energy.items()}}
        if self.config:
            self.summary.update(zero_wait_s=self.config.zero_wait_s,hysteresis_w=self.config.hysteresis_w)

    async def update(self,manager,readings,wall,mono):
        old_status=self.status
        old_lead,old_cycles=self.cascade.lead,self.cascade.cycles
        rotated = False
        rotation_saved = False
        was_active=self.cascade.active
        try:
            try:
                config=ShadowConfig.from_options(getattr(manager.entry,"options",{}))
                if config.grid_entity and config.grid_entity in manager.mapping.values():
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
                self.last_log=None
            if self.storage_error:
                self.interrupt()
                self._data("storage_error","rotation_storage_unavailable")
                return
            if not config.enabled:
                self.interrupt()
                self._data("disabled","not_enabled")
                return
            # Actual heaters must be idle and telemetry valid, so measured
            # export is not already reduced by their actual consumption.
            # Preflight is read-only, not a bypass or modification of live guards.
            if (manager.live.busy or manager._sim_task is not None and not manager._sim_task.done()
                    or manager._preflight!="telemetry_ok" or manager._status!="monitoring"
                    or any(readings[f"{k}{p}"].reported is None
                           or readings[f"{k}{p}"].reported<=manager.boot_wall
                           for p in (1,2,3) for k in ("slp","ilp","wp","ap","vp"))):
                self.interrupt()
                self._data("blocked","actual_heaters_or_telemetry_not_ready")
            else:
                state=manager.hass.states.get(config.grid_entity)
                stamp=getattr(state,"last_reported",None)
                stamp=stamp.timestamp() if stamp else None
                export=grid_export(state.state if state else None,
                                   state.attributes.get("unit_of_measurement") if state else None,
                                   stamp,wall,manager.boot_wall,config.sign)
                if export is None:
                    self.interrupt()
                    self._data("waiting_for_data","grid_report_invalid_or_stale")
                elif self.cascade.last_stamp is not None and stamp < self.cascade.last_stamp:
                    self.interrupt()
                    self._data("waiting_for_data","grid_report_regressed")
                else:
                    dt=mono-self.last_mono if self.last_mono is not None else 0.
                    if dt>2.5 or dt<0:
                        self.interrupt()
                        dt=0.
                    # Positive export is what would remain available for the
                    # fictional load. Import is not silently made into export.
                    surplus=max(0.,export)
                    target,rotated=self.cascade.step(surplus,config.caps,stamp,
                        self.model.confirmed_zero(),config.zero_wait_s,config.hysteresis_w)
                    power=self.model.step(target,mono)
                    self.last_mono=mono
                    self.energy["observed_seconds"]+=dt
                    self.energy["export_wh"]+=surplus*dt/3600
                    self.energy["modeled_capture_wh"]+=min(surplus,sum(power))*dt/3600
                    self.energy["modeled_extra_import_wh"]+=max(0.,sum(power)-surplus)*dt/3600
                    if rotated:
                        # Commit before exposing the next lead. No write to
                        # calibration DB or live guard, even when interlocked.
                        await manager._db(manager.db.observer_event,wall,ROTATION_EVENT,
                            {"previous_lead":old_lead,"next_lead":self.cascade.lead,
                             "rotation_count":self.cascade.cycles,"mode":"shadow_model_only"})
                        rotation_saved = True
                    status="active" if surplus>0 else "zero_wait" if self.cascade.active else "idle"
                    self._data(status,None,export,target,power)
            if (old_status!=self.status or was_active!=self.cascade.active or rotated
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
