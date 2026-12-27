"""Native configuration: map existing HA entities, not addresses or credentials."""
from __future__ import annotations

import math
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.helpers import selector
from .const import (DOMAIN, NAME, REQUIRED_PHASE, OPTIONAL_PHASE, DEFAULT_TEMP_LIMIT,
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
                      "calibration_error_w":error_w}
                if self._reconfigure:
                    return self.async_update_reload_and_abort(self._get_reconfigure_entry(),
                        data_updates=data,reason="reconfigure_successful")
                return self.async_create_entry(title=NAME,data=data)
        schema=self._entity_schema(keys,user_input,optional=("freq",))
        supplied=user_input or self._settings
        schema[vol.Required("temperature_limit_c",default=supplied.get("temperature_limit_c",DEFAULT_TEMP_LIMIT))]=vol.All(vol.Coerce(float),vol.Range(min=25,max=95))
        schema[vol.Required("temperature_margin_c",default=supplied.get("temperature_margin_c",DEFAULT_TEMP_MARGIN))]=vol.All(vol.Coerce(float),vol.Range(min=1,max=10))
        schema[vol.Required("temperature_max_age_s", default=supplied.get("temperature_max_age_s",DEFAULT_TEMPERATURE_MAX_AGE))]=vol.All(vol.Coerce(int),vol.Range(min=MIN_TEMPERATURE_MAX_AGE,max=MAX_TEMPERATURE_MAX_AGE))
        schema[vol.Required("calibration_error_w", default=supplied.get("calibration_error_w",DEFAULT_CALIBRATION_ERROR_W))]=vol.All(vol.Coerce(float),vol.Range(min=MIN_CALIBRATION_ERROR_W,max=MAX_CALIBRATION_ERROR_W))
        return self.async_show_form(step_id="context",data_schema=vol.Schema(schema),errors=errors)
