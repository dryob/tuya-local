"""Diagnostics support for tuya-local."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.components.diagnostics import REDACTED
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceEntry
from tinytuya import __version__ as tinytuya_version

from .const import (
    API_PROTOCOL_VERSIONS,
    CONF_DEVICE_CID,
    CONF_PROTOCOL_VERSION,
    CONF_TYPE,
    DOMAIN,
)
from .device import TuyaLocalDevice
from .helpers import device_config
from .helpers.config import get_device_id


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    return await _async_get_diagnostics(hass, entry)


async def async_get_device_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry, device_entry: DeviceEntry
) -> dict[str, Any]:
    """Return diagnostics for a device entry."""
    return await _async_get_diagnostics(hass, entry, device_entry)


async def _async_get_diagnostics(
    hass: HomeAssistant,
    entry: ConfigEntry,
    device_entry: DeviceEntry | None = None,
) -> dict[str, Any]:
    """Return diagnostics for a tuya-local config entry."""
    device = hass.data[DOMAIN][get_device_id(entry.data)]["device"]
    hostname = entry.data.get(CONF_HOST, "")

    # If all entities are disabled there is no registered child from which
    # to get the device configuration. Load it off the event loop.
    configs = _entity_configs(device)
    if not configs:
        config = await hass.async_add_executor_job(
            device_config.get_config, entry.data[CONF_TYPE]
        )
        if config is not None:
            configs = list(config.all_entities())

    data = {
        "name": entry.title,
        "type": entry.data[CONF_TYPE],
        "device_id": REDACTED,
        "device_cid": REDACTED if entry.data.get(CONF_DEVICE_CID, "") != "" else "",
        "local_key": REDACTED,
        "host": REDACTED
        if hostname != "" and hostname.casefold() != "auto"
        else hostname,
        "protocol_version": entry.data[CONF_PROTOCOL_VERSION],
        "tinytuya_version": tinytuya_version,
    }

    # The DeviceEntry also has interesting looking data, but this
    # integration does not publish anything to it other than some hardcoded
    # values that don't change between devices. Augment it with runtime info
    data |= _async_device_as_dict(hass, device, device_entry, configs=configs)

    return data


def _entity_configs(device: TuyaLocalDevice) -> list[device_config.TuyaEntityConfig]:
    """Include disabled siblings from the full config used by the platform."""
    for child in device._children:
        config = getattr(child._config, "_device", None)
        if isinstance(config, device_config.TuyaDeviceConfig):
            return list(config.all_entities())
    return [child._config for child in device._children]


def _sensitive_dp_ids(configs: list[device_config.TuyaEntityConfig]) -> set[str]:
    """A DP is sensitive if any entity marks it as such."""
    return {str(dp.id) for config in configs for dp in config.dps() if dp.sensitive}


def redact_dps(
    device: TuyaLocalDevice,
    dps: Mapping[str | int, Any],
    sensitive: set[str] | None = None,
    *,
    pending: bool = False,
) -> dict[str | int, Any]:
    """Copy a DP map, keeping the original keys and pending update metadata."""
    if sensitive is None:
        sensitive = _sensitive_dp_ids(_entity_configs(device))
    redacted = dict(dps)
    for key, value in redacted.items():
        if str(key) not in sensitive:
            continue
        if pending and isinstance(value, Mapping) and "value" in value:
            redacted[key] = {**value, "value": REDACTED}
        else:
            redacted[key] = REDACTED
    return redacted


def redact_entity(
    device: TuyaLocalDevice,
    entity_unique_id: str | None,
    state_dict: dict[str, Any],
    configs: list[device_config.TuyaEntityConfig] | None = None,
) -> dict[str, Any]:
    """Redact any sensitive dps from an entity's state.

    Sensitive dps the entity publishes as extra attributes are redacted by
    name. A sensitive dp consumed by the platform itself, such as a text
    entity's `value`, is reported as the state instead, so the state is
    redacted only when it actually carries that dp's value - blanking it
    unconditionally would discard useful states such as a camera's
    `recording`, whose sensitive `snapshot` dp is never the state.
    """
    names = []
    values = []
    redacted = dict(state_dict)
    # Context is not useful information
    redacted.pop("context", None)
    # Redact entity_picture in case it is sensitive
    if "entity_picture" in redacted.get("attributes"):
        redacted["attributes"] = {
            **redacted["attributes"],
            "entity_picture": REDACTED,
        }

    if configs is None:
        configs = _entity_configs(device)
    for config in configs:
        if config.unique_id(device.unique_id) != entity_unique_id:
            continue
        for dp in config.dps():
            if not dp.sensitive:
                continue
            names.append(dp.name)
            value = dp.get_value(device)
            if value is not None:
                values.append(str(value))

    if not names:
        return redacted

    if isinstance(redacted.get("attributes"), dict):
        redacted["attributes"] = {
            k: (REDACTED if k in names else v)
            for (k, v) in redacted["attributes"].items()
        }
    if "state" in redacted and str(redacted["state"]) in values:
        redacted["state"] = REDACTED
    return redacted


@callback
def _async_device_as_dict(
    hass: HomeAssistant,
    device: TuyaLocalDevice,
    device_entry: DeviceEntry | None = None,
    *,
    configs: list[device_config.TuyaEntityConfig] | None = None,
) -> dict[str, Any]:
    """Represent a Tuya Local device as a dictionary."""
    if configs is None:
        configs = _entity_configs(device)
    sensitive = _sensitive_dp_ids(configs)
    status = device._api.dps_cache
    if isinstance(status, Mapping):
        status = redact_dps(device, status, sensitive)

    # Base device information, without sensitive information
    data = {
        "name": device.name,
        "api_version_set": device._api.version,
        "api_version_used": (
            "none"
            if device._api_protocol_version_index is None
            else API_PROTOCOL_VERSIONS[device._api_protocol_version_index]
        ),
        "api_working": device._api_protocol_working,
        "status": status,
        "cached_state": redact_dps(device, device._cached_state, sensitive),
        "pending_state": redact_dps(
            device, device._pending_updates, sensitive, pending=True
        ),
        "connected": device._running,
        "force_dps": device._force_dps,
    }

    if device_entry:
        data["home_assistant"] = {
            "name": device_entry.name,
            "name_by_user": device_entry.name_by_user,
            "disabled": device_entry.disabled,
            "disabled_by": device_entry.disabled_by,
            "entities": [],
        }

        hass_entities = er.async_entries_for_device(
            er.async_get(hass),
            device_id=device_entry.id,
            include_disabled_entities=True,
        )
        for entity_entry in hass_entities:
            state = hass.states.get(entity_entry.entity_id)
            state_dict = None
            if state:
                state_dict = redact_entity(
                    device,
                    entity_entry.unique_id,
                    state.as_dict(),
                    configs,
                )

            data["home_assistant"]["entities"].append(
                {
                    "disabled": entity_entry.disabled,
                    "disabled_by": entity_entry.disabled_by,
                    "entity_category": entity_entry.entity_category,
                    "device_class": entity_entry.device_class,
                    "original_device_class": entity_entry.original_device_class,
                    "icon": entity_entry.icon,
                    "unit_of_measurement": entity_entry.unit_of_measurement,
                    "state": state_dict,
                }
            )
    return data
