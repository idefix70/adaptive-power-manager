"""Native configuration: map existing HA entities, not addresses or credentials."""
from __future__ import annotations

import math
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import selector
from .live_config import LiveProfile, CONFIRMATIONS, LIMIT_KEYS
from .pressure import PressureConfig, DEFAULT_PRESSURE_AGE
from .cascade import ShadowConfig, DEFAULT_CAPS, DEFAULT_ZERO_WAIT_S, DEFAULT_HYSTERESIS_W, MAX_GRID_AGE_S
from .grid_history import ReplayOptions, MAX_HOURS, MAX_OFFSET_HOURS, MAX_HOLD_S
from .economic_comparison import Tariffs, DEFAULT_IMPORT_EUR_KWH, DEFAULT_EXPORT_EUR_KWH
from .const import (DOMAIN, NAME, PHASES, REQUIRED_PHASE, OPTIONAL_PHASE, DEFAULT_TEMP_LIMIT,
                    DEFAULT_TEMP_MARGIN, DEFAULT_TEMPERATURE_MAX_AGE, MIN_TEMPERATURE_MAX_AGE,
                    MAX_TEMPERATURE_MAX_AGE, DEFAULT_CALIBRATION_ERROR_W,
                    MIN_CALIBRATION_ERROR_W, MAX_CALIBRATION_ERROR_W)

class AdaptivePowerConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION=1

    def __init__(self):
        self._mapping={}
        self._old={}
        self._settings={}
        self._reconfigure=False
        self._pending_data={}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return ShadowOptionsFlow()

    async def async_step_user(self,user_input=None):
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")
        return await self._phase(1,"user",user_input)

    async def async_step_phase2(self,user_input=None):
        return await self._phase(2,"phase2",user_input)

    async def async_step_phase3(self,user_input=None):
        return await self._phase(3,"phase3",user_input)

    async def async_step_reconfigure(self,user_input=None):
        self._reconfigure=True
        runtime=getattr(self._get_reconfigure_entry(),"runtime_data",None)
        if runtime is not None and runtime.live.reconfigure_blocked:
            return self.async_abort(reason="live_interlock")
        if not self._old:
            old=self._get_reconfigure_entry().data
            self._old=dict(old["entities"])
            self._settings=dict(old)
        return await self._phase(1,"reconfigure",user_input)

    def _entity_schema(self,keys,supplied=None,phase=None,optional=()):
        supplied=supplied or {}
        schema={}
        for key in keys:
            flat=f"{key}{phase}" if phase else key
            default=supplied.get(key,self._mapping.get(flat,self._old.get(flat)))
            marker=vol.Optional if key in optional else vol.Required
            field=marker(key,default=default) if default else marker(key)
            domain="number" if key=="slp" else "sensor"
            schema[field]=selector.EntitySelector(selector.EntitySelectorConfig(domain=domain))
        return schema

    def _validate(self,mapping):
        errors={}
        ids=list(mapping.values())
        for key,e in mapping.items():
            kind=key[:-1] if key[-1:].isdigit() else key
            # The selector validates the domain; verify against current HA state too.
            if not isinstance(e,str) or not e.startswith("number." if kind=="slp" else "sensor."):
                errors[key]="wrong_domain"
            elif ids.count(e)>1:
                errors[key]="duplicate_entity"
            elif self.hass.states.get(e) is None:
                errors[key]="entity_missing"
        return errors

    async def _phase(self,p,step,user_input):
        errors={}
        keys=(*REQUIRED_PHASE,*OPTIONAL_PHASE)
        if user_input is not None:
            selected={f"{k}{p}":e for k,e in user_input.items() if e}
            other={k:v for k,v in self._mapping.items() if not k.endswith(str(p))}
            found=self._validate(other|selected)
            errors={k[:-1]:v for k,v in found.items() if k.endswith(str(p))}
            if not set(f"{k}{p}" for k in REQUIRED_PHASE).issubset(selected):
                errors["base"]="missing_required"
            if not errors:
                self._mapping=other|selected
                return await (self.async_step_phase2() if p==1 else
                              self.async_step_phase3() if p==2 else self.async_step_context())
        return self.async_show_form(step_id=step,data_schema=vol.Schema(
            self._entity_schema(keys,user_input,p,OPTIONAL_PHASE)),errors=errors)

    async def async_step_context(self,user_input=None):
        errors={}
        keys=("bottom","top","freq")
        if user_input is not None:
            context={k:user_input[k] for k in keys if user_input.get(k)}
            phases={k:v for k,v in self._mapping.items() if k not in keys}
            found=self._validate(phases|context)
            errors={k:v for k,v in found.items() if k in keys}
            if set(("bottom","top"))-set(context):
                errors["base"]="missing_required"
            limit=float(user_input["temperature_limit_c"])
            margin=float(user_input["temperature_margin_c"])
            error_w=float(user_input["calibration_error_w"])
            if not math.isfinite(error_w) or not MIN_CALIBRATION_ERROR_W<=error_w<=MAX_CALIBRATION_ERROR_W:
                errors["calibration_error_w"]="invalid_calibration_error"
            if limit-margin<20:
                errors["temperature_margin_c"]="invalid_margin"
            if not errors:
                data={"entities":phases|context,"temperature_limit_c":limit,"temperature_margin_c":margin,
                      "temperature_max_age_s":int(user_input["temperature_max_age_s"]),
                      "calibration_error_w":error_w,"adaptive_measurement":user_input.get("adaptive_measurement",True) is True}
                self._pending_data=dict(data,live_enabled=bool(user_input.get("live_enabled",False)),live_profile={})
                if self._pending_data["live_enabled"]:
                    return await self.async_step_live_setup()
                return self._finish(self._pending_data)
        schema=self._entity_schema(keys,user_input,optional=("freq",))
        supplied=user_input or self._settings
        schema[vol.Required("temperature_limit_c",default=supplied.get("temperature_limit_c",DEFAULT_TEMP_LIMIT))]=vol.All(vol.Coerce(float),vol.Range(min=25,max=95))
        schema[vol.Required("temperature_margin_c",default=supplied.get("temperature_margin_c",DEFAULT_TEMP_MARGIN))]=vol.All(vol.Coerce(float),vol.Range(min=1,max=10))
        schema[vol.Required("temperature_max_age_s", default=supplied.get("temperature_max_age_s",DEFAULT_TEMPERATURE_MAX_AGE))]=vol.All(vol.Coerce(int),vol.Range(min=MIN_TEMPERATURE_MAX_AGE,max=MAX_TEMPERATURE_MAX_AGE))
        schema[vol.Required("calibration_error_w", default=supplied.get("calibration_error_w",DEFAULT_CALIBRATION_ERROR_W))]=vol.All(vol.Coerce(float),vol.Range(min=MIN_CALIBRATION_ERROR_W,max=MAX_CALIBRATION_ERROR_W))
        schema[vol.Required("adaptive_measurement",default=supplied.get("adaptive_measurement",True))]=bool
        schema[vol.Required("live_enabled",default=supplied.get("live_enabled",False))]=bool
        return self.async_show_form(step_id="context",data_schema=vol.Schema(schema),errors=errors)

    def _finish(self,data):
        if self._reconfigure:
            runtime=getattr(self._get_reconfigure_entry(),"runtime_data",None)
            if runtime is not None and runtime.live.reconfigure_blocked:
                return self.async_abort(reason="live_interlock")
            # Disarm any outstanding short-lived authorization before reload.
            if runtime is not None:
                runtime.live.reconfiguring=True
                runtime.live.abort()
            return self.async_update_reload_and_abort(self._get_reconfigure_entry(),
                data_updates=data,reason="reconfigure_successful")
        return self.async_create_entry(title=NAME,data=data)

    async def async_step_live_setup(self,user_input=None):
        errors={}
        if user_input is not None:
            try:
                LiveProfile.from_data(user_input)
            except (ValueError,TypeError,KeyError,OverflowError):
                errors["base"]="invalid_live_profile"
            if not errors:
                return self._finish(dict(self._pending_data,live_profile=dict(user_input)))
        supplied=user_input or self._settings.get("live_profile",{})
        schema={}
        # Reconfirm safeguards when reconfiguring; never preset a checked box.
        for key in CONFIRMATIONS:
            schema[vol.Required(key,default=bool(user_input and user_input.get(key,False)))]=bool
        for p in PHASES:
            for field in LIMIT_KEYS:
                key=f"{field}{p}"
                marker=vol.Required(key,default=supplied[key]) if key in supplied else vol.Required(key)
                schema[marker]=vol.Coerce(float)
        for key,maximum in (("watchdog_timeout_s",600),("thermal_max_age_s",300),("max_run_minutes",480)):
            marker=vol.Required(key,default=supplied[key]) if key in supplied else vol.Required(key)
            schema[marker]=vol.All(vol.Coerce(int),vol.Range(min=1,max=maximum))
        return self.async_show_form(step_id="live_setup",data_schema=vol.Schema(schema),errors=errors)

class ShadowOptionsFlow(config_entries.OptionsFlow):
    """Shadow options and separate hydraulic data source configuration.
    The pressure fields do not change the electrical mapping/fingerprint.
    """
    async def async_step_init(self,user_input=None):
        errors={}
        old=dict(self.config_entry.options)
        supplied=old if user_input is None else user_input
        if user_input is not None:
            try:
                import_source=user_input.get("grid_import_entity")
                if import_source and (user_input.get("grid_sign")!="export_positive"
                        or not user_input.get("grid_entity") or import_source==user_input.get("grid_entity")):
                    errors["grid_import_entity"]="invalid_split_grid"
                    raise ValueError("invalid split grid")
                profile=ShadowConfig.from_options(user_input)
                ReplayOptions.from_options(user_input)
                try:
                    pressure=PressureConfig.from_options(user_input)
                    if pressure.configured and any(e in set(self.config_entry.data["entities"].values())|{profile.grid_entity,profile.import_entity,profile.reserve_entity} or self.hass.states.get(e) is None for e in (pressure.current_entity,pressure.maximum_entity)):
                        raise ValueError("invalid pressure entities")
                    if (pressure.hydraulic_confirmed or pressure.full_parallel_confirmed) and not pressure.configured:
                        raise ValueError("pressure config required")
                except (ValueError,TypeError,OverflowError):
                    errors["base"]="invalid_pressure_options"
                    raise ValueError("invalid pressure options")
                try:
                    Tariffs.from_options(user_input)
                except (ValueError,TypeError) as exc:
                    errors["base"]="invalid_economic_tariffs"
                    raise ValueError("invalid_economic_tariffs") from exc
                if profile.grid_entity and (profile.grid_entity in self.config_entry.data["entities"].values()
                        or self.hass.states.get(profile.grid_entity) is None):
                    errors["grid_entity"]="invalid_grid_source"
                if profile.import_entity and (profile.import_entity in self.config_entry.data["entities"].values()
                        or self.hass.states.get(profile.import_entity) is None):
                    errors["grid_import_entity"]="invalid_grid_source"
                if profile.enabled and not profile.reserve_entity:
                    errors["reserve_entity"]="reserve_required"
                elif profile.enabled and self.hass.states.get(profile.reserve_entity) is None:
                    errors["reserve_entity"]="reserve_missing"
            except (ValueError,TypeError):
                if not errors:
                    errors["base"]="invalid_shadow_options"
            if not errors:
                data=dict(old,**user_input)
                data["grid_entity"]=user_input.get("grid_entity") or ""
                data["reserve_entity"]=user_input.get("reserve_entity") or ""
                data["grid_import_entity"]=user_input.get("grid_import_entity") or ""
                data["pressure_entity"]=user_input.get("pressure_entity") or ""
                data["pressure_max_entity"]=user_input.get("pressure_max_entity") or ""
                return self.async_create_entry(title="",data=data)
        schema={
            vol.Required("shadow_enabled",default=supplied.get("shadow_enabled",False)):bool,
            vol.Required("grid_sign",default=supplied.get("grid_sign","unconfigured")):
                vol.In({"unconfigured":"Not selected / Nicht gewählt",
                        "export_positive":"Export / Einspeisung: +",
                        "export_negative":"Export / Einspeisung: −"}),
            vol.Required("zero_wait_s",default=supplied.get("zero_wait_s",DEFAULT_ZERO_WAIT_S)):
                vol.All(vol.Coerce(int),vol.Range(min=0,max=600)),
            vol.Required("cascade_hysteresis_w",default=supplied.get("cascade_hysteresis_w",DEFAULT_HYSTERESIS_W)):
                vol.All(vol.Coerce(float),vol.Range(min=0,max=500)),
        }
        for key,default,lo,hi in (
            ("history_hours",24,1,MAX_HOURS),
            ("history_offset_hours",0,0,MAX_OFFSET_HOURS),
            ("history_hold_s",MAX_GRID_AGE_S,1,MAX_HOLD_S),
            ("history_scan_days",7,1,10),
        ):
            schema[vol.Required(key,default=supplied.get(key,default))]=vol.All(
                vol.Coerce(int),vol.Range(min=lo,max=hi))
        for key,default in (("economic_import_eur_kwh",DEFAULT_IMPORT_EUR_KWH),
                            ("economic_export_eur_kwh",DEFAULT_EXPORT_EUR_KWH)):
            schema[vol.Required(key,default=supplied.get(key,default))]=vol.All(
                vol.Coerce(float),vol.Range(min=0,max=10))
        entity=supplied.get("grid_entity")
        schema[vol.Optional("grid_entity",default=entity) if entity else vol.Optional("grid_entity")]=(
            selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor")))
        import_entity=supplied.get("grid_import_entity")
        schema[vol.Optional("grid_import_entity",default=import_entity) if import_entity else vol.Optional("grid_import_entity")]=(
            selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor")))
        helper=supplied.get("reserve_entity")
        schema[vol.Optional("reserve_entity",default=helper) if helper else vol.Optional("reserve_entity")]=(
            selector.EntitySelector(selector.EntitySelectorConfig(domain="input_number")))
        for key,domains in (("pressure_entity",["sensor"]),("pressure_max_entity",["sensor","number","input_number"])):
            entity=supplied.get(key)
            schema[vol.Optional(key,default=entity) if entity else vol.Optional(key)]=selector.EntitySelector(selector.EntitySelectorConfig(domain=domains))
        schema[vol.Required("pressure_max_age_s",default=supplied.get("pressure_max_age_s",DEFAULT_PRESSURE_AGE))]=vol.All(vol.Coerce(int),vol.Range(min=1,max=300))
        for key in ("hydraulic_confirmed","full_parallel_confirmed"):
            schema[vol.Required(key,default=supplied.get(key,False))]=bool
        for p in PHASES:
            key=f"virtual_cap_w{p}"
            schema[vol.Required(key,default=supplied.get(key,DEFAULT_CAPS[p-1]))]=(
                vol.All(vol.Coerce(float),vol.Range(min=1,max=100000)))
        return self.async_show_form(step_id="init",data_schema=vol.Schema(schema),errors=errors)
