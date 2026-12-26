"""Tests for diagnostics platform"""

from copy import deepcopy
from unittest.mock import Mock

import pytest
from homeassistant.components.diagnostics import REDACTED
from homeassistant.const import CONF_HOST
from pytest_homeassistant.common import MockConfigEntry

from custom_components.tuya_local.const import (
    CONF_DEVICE_ID,
    CONF_LOCAL_KEY,
    CONF_PROTOCOL_VERSION,
    CONF_TYPE,
    DOMAIN,
)
from custom_components.tuya_local.diagnostics import (
    async_get_config_entry_diagnostics,
    async_get_device_diagnostics,
    redact_dps,
    redact_entity,
)
from custom_components.tuya_local.helpers.device_config import (
    TuyaDeviceConfig,
    TuyaEntityConfig,
)

# Deliberately self describing. Realistic looking values get picked up by
# secret scanners, and names containing "secret" or "password" trip ruff's S105.
EXAMPLE_SENSITIVE_VALUE = "example-not-a-real-value"
EXAMPLE_SNAPSHOT = "example-not-real-snapshot-data"


@pytest.fixture
def get_config(mocker):
    """Keep diagnostics independent of device files on disk."""
    return mocker.patch(
        "custom_components.tuya_local.helpers.device_config.get_config",
        return_value=None,
    )


@pytest.mark.asyncio
async def test_config_entry_diagnostics(hass, get_config):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_DEVICE_ID: "test_device",
            CONF_LOCAL_KEY: "test_key",
            CONF_PROTOCOL_VERSION: "auto",
            CONF_TYPE: "simple_switch",
        },
    )
    m_device = Mock()
    m_device._api_protocol_version_index = 0
    m_device._api.dps_cache = {}
    m_device._children = []
    m_device._cached_state = {"1": "Test"}
    m_device._pending_updates = {}
    hass.data[DOMAIN] = {"test_device": {"device": m_device}}
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["status"] == {}
    assert diag["cached_state"] == {"1": "Test"}


@pytest.mark.asyncio
async def test_device_diagnostics(hass, get_config):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_DEVICE_ID: "test_device",
            CONF_LOCAL_KEY: "test_key",
            CONF_PROTOCOL_VERSION: "auto",
            CONF_TYPE: "simple_switch",
        },
    )
    m_device = Mock()
    m_device._api_protocol_version_index = 0
    m_device._api.dps_cache = None
    m_device._children = []
    m_device._cached_state = {"1": "Test"}
    m_device._pending_updates = {}
    hass.data[DOMAIN] = {"test_device": {"device": m_device}}
    diag = await async_get_device_diagnostics(hass, entry, m_device)

    assert diag["status"] is None


@pytest.mark.asyncio
async def test_diagnostic_redaction(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_DEVICE_ID: "test_device",
            CONF_LOCAL_KEY: "test_key",
            CONF_PROTOCOL_VERSION: "auto",
            CONF_HOST: "auto",
            CONF_TYPE: "",
        },
    )
    m_device = Mock()
    m_entity = Mock()
    config = TuyaEntityConfig(
        Mock(),
        {
            "entity": "sensor",
            "dps": [
                {
                    "id": "1",
                    "type": "string",
                    "name": "sensor",
                },
                {
                    "id": "2",
                    "type": "string",
                    "name": "secrets",
                    "sensitive": True,
                },
            ],
        },
    )
    m_entity._config = config
    m_device._api_protocol_version_index = 0
    m_device._children = [m_entity]
    m_device._api.dps_cache = {1: None, 2: EXAMPLE_SENSITIVE_VALUE}
    m_device._cached_state = {"1": "Test", "2": EXAMPLE_SENSITIVE_VALUE}
    m_device._pending_updates = {}
    hass.data[DOMAIN] = {"test_device": {"device": m_device}}
    diag = await async_get_device_diagnostics(hass, entry, m_device)

    assert diag["device_id"] is REDACTED
    assert diag["local_key"] is REDACTED
    assert diag["cached_state"]["2"] is REDACTED
    assert diag["status"] == {1: None, 2: REDACTED}
    assert m_device._api.dps_cache[2] == EXAMPLE_SENSITIVE_VALUE


@pytest.fixture
def disabled_entity_device(hass, get_config):
    """Only the disabled entity declares the sensitive DP."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_DEVICE_ID: "test_device",
            CONF_PROTOCOL_VERSION: "auto",
            CONF_TYPE: "synthetic",
        },
    )
    config = Mock(spec=TuyaDeviceConfig)
    active = TuyaEntityConfig(
        config,
        {"entity": "switch", "dps": [{"id": 1, "type": "boolean", "name": "switch"}]},
    )
    disabled = TuyaEntityConfig(
        config,
        {
            "entity": "text",
            "hidden": True,
            "dps": [{"id": 2, "type": "string", "name": "value", "sensitive": True}],
        },
    )
    config.all_entities.return_value = [active, disabled]
    get_config.return_value = config
    device = Mock(unique_id="test_device")
    device._api_protocol_version_index = None
    device._children = [Mock(_config=active)]
    device._api.dps_cache = {"1": None, "2": EXAMPLE_SENSITIVE_VALUE, 3: False}
    device._cached_state = {"1": True, 2: EXAMPLE_SENSITIVE_VALUE, "updated_at": 10}
    device._pending_updates = {
        1: {"value": False, "updated_at": 11, "sent": True},
        "2": {"value": EXAMPLE_SENSITIVE_VALUE, "updated_at": 12, "sent": False},
    }
    hass.data[DOMAIN] = {"test_device": {"device": device}}
    return entry, device, disabled


def test_structured_dp_values_are_not_pending_updates(disabled_entity_device):
    """Only pending updates have metadata outside their sensitive value."""
    _, device, _ = disabled_entity_device
    dps = {
        "1": {"2": "public"},
        2: {"value": EXAMPLE_SENSITIVE_VALUE, "other": EXAMPLE_SNAPSHOT},
    }
    assert redact_dps(device, dps) == {"1": {"2": "public"}, 2: REDACTED}


@pytest.mark.asyncio
@pytest.mark.parametrize("with_active_child", [True, False])
async def test_disabled_entity_dps_redacted(
    hass, get_config, disabled_entity_device, with_active_child
):
    """Use the full configuration even when no entities are registered."""
    entry, device, _ = disabled_entity_device
    if not with_active_child:
        device._children.clear()
    original = deepcopy(
        (device._api.dps_cache, device._cached_state, device._pending_updates)
    )

    diag = await async_get_config_entry_diagnostics(hass, entry)

    assert diag["cached_state"] == {"1": True, 2: REDACTED, "updated_at": 10}
    assert diag["pending_state"] == {
        1: {"value": False, "updated_at": 11, "sent": True},
        "2": {"value": REDACTED, "updated_at": 12, "sent": False},
    }
    assert diag["status"] == {"1": None, "2": REDACTED, 3: False}
    assert EXAMPLE_SENSITIVE_VALUE not in str(diag)
    assert (
        device._api.dps_cache,
        device._cached_state,
        device._pending_updates,
    ) == original
    if with_active_child:
        get_config.assert_not_called()
    else:
        get_config.assert_called_once_with("synthetic")


@pytest.mark.asyncio
async def test_disabled_entity_state_redacted(hass, mocker, disabled_entity_device):
    """A remaining state for a disabled registry entry must also be redacted."""
    entry, device, disabled = disabled_entity_device
    device._children.clear()
    device.get_property.return_value = EXAMPLE_SENSITIVE_VALUE
    registry_entry = Mock(
        entity_id="text.synthetic",
        unique_id=disabled.unique_id(device.unique_id),
        disabled=True,
    )
    mocker.patch(
        "custom_components.tuya_local.diagnostics.er.async_entries_for_device",
        return_value=[registry_entry],
    )
    state = Mock()
    state.as_dict.return_value = {
        "state": EXAMPLE_SENSITIVE_VALUE,
        "attributes": {"friendly_name": "Synthetic"},
    }
    mocker.patch.object(type(hass.states), "get", return_value=state)

    diag = await async_get_device_diagnostics(hass, entry, Mock())

    entity = diag["home_assistant"]["entities"][0]
    assert entity["disabled"] is True
    assert entity["state"] == {
        "state": REDACTED,
        "attributes": {"friendly_name": "Synthetic"},
    }
    assert EXAMPLE_SENSITIVE_VALUE not in str(diag)


def _device_with_sensitive_dp(dp_name: str, dp_value: str):
    """Build a device with one entity whose dp `dp_name` is sensitive."""
    config = TuyaEntityConfig(
        Mock(),
        {
            "entity": "lock",
            "dps": [
                {"id": "33", "type": "boolean", "name": "lock"},
                {"id": "1", "type": "string", "name": dp_name, "sensitive": True},
            ],
        },
    )
    m_entity = Mock()
    m_entity._config = config
    m_device = Mock()
    m_device.unique_id = "test_device"
    m_device._children = [m_entity]
    m_device.get_property = lambda dp_id: dp_value if dp_id == "1" else None
    return m_device, config.unique_id("test_device")


def test_sensitive_attribute_is_redacted():
    """A sensitive dp published as an extra attribute must be redacted."""
    m_device, unique_id = _device_with_sensitive_dp(
        "unlock_password", EXAMPLE_SENSITIVE_VALUE
    )
    state = {
        "entity_id": "lock.front_door",
        "state": "locked",
        "attributes": {
            "friendly_name": "Front door",
            "unlock_password": EXAMPLE_SENSITIVE_VALUE,
        },
    }

    result = redact_entity(m_device, unique_id, state)

    assert result["attributes"]["unlock_password"] is REDACTED
    assert result["attributes"]["friendly_name"] == "Front door"
    assert EXAMPLE_SENSITIVE_VALUE not in str(result)
    # the entity's own state is not sensitive, so it stays useful
    assert result["state"] == "locked"


def test_sensitive_primary_value_is_redacted():
    """A sensitive dp consumed by the platform surfaces as state, so redact it."""
    m_device, unique_id = _device_with_sensitive_dp("value", EXAMPLE_SENSITIVE_VALUE)
    state = {
        "entity_id": "text.door_code",
        "state": EXAMPLE_SENSITIVE_VALUE,
        "attributes": {"friendly_name": "Door code"},
    }

    result = redact_entity(m_device, unique_id, state)

    assert result["state"] is REDACTED
    assert EXAMPLE_SENSITIVE_VALUE not in str(result)


def test_state_kept_when_sensitive_dp_is_not_the_state():
    """A camera's snapshot is sensitive, but its state is not - keep the state."""
    m_device, unique_id = _device_with_sensitive_dp("snapshot", EXAMPLE_SNAPSHOT)
    state = {
        "entity_id": "camera.doorbell",
        "state": "recording",
        "attributes": {"friendly_name": "Doorbell"},
    }

    result = redact_entity(m_device, unique_id, state)

    assert result["state"] == "recording"
    assert EXAMPLE_SNAPSHOT not in str(result)


def test_unrelated_entity_state_is_untouched():
    """An entity with no sensitive dps is returned unchanged."""
    m_device, _ = _device_with_sensitive_dp("unlock_password", EXAMPLE_SENSITIVE_VALUE)
    state = {"entity_id": "lock.other", "state": "locked", "attributes": {}}

    assert redact_entity(m_device, "some-other-unique-id", state) == state
