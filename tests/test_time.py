"""Tests for the time entity."""

from datetime import time
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant.common import MockConfigEntry

from custom_components.tuya_local.const import (
    CONF_DEVICE_ID,
    CONF_PROTOCOL_VERSION,
    CONF_TYPE,
    DOMAIN,
)
from custom_components.tuya_local.helpers.device_config import TuyaEntityConfig
from custom_components.tuya_local.time import TuyaLocalTime, async_setup_entry

HMS_DP = {"id": 1, "name": "hms", "type": "string"}


def _make_time(state, dps):
    """Use the real DP mapping with an in-memory device."""
    device = Mock()
    device.get_property.side_effect = state.get
    device.async_set_properties = AsyncMock(side_effect=state.update)
    config = TuyaEntityConfig(device, {"entity": "time", "dps": dps})
    return TuyaLocalTime(device, config), device


@pytest.mark.parametrize(
    ("current", "expected", "readback"),
    [
        ("18:45", "06:07", time(6, 7)),
        ("18:45:00", "06:07:08", time(6, 7, 8)),
        ("1845", "0607", time(6, 7)),
        ("184500", "060708", time(6, 7, 8)),
    ],
)
@pytest.mark.asyncio
async def test_hms_round_trip(current, expected, readback):
    """Preserve the device's separator and precision, including zero seconds."""
    entity, device = _make_time({"1": current}, [HMS_DP])
    assert entity.native_value == time(18, 45)

    await entity.async_set_value(time(6, 7, 8))

    device.async_set_properties.assert_awaited_once_with({"1": expected})
    assert entity.native_value == readback


@pytest.mark.parametrize("current", [None, 1234, "", "12-34", "1234:56", "abcd"])
@pytest.mark.asyncio
async def test_hms_unknown_format(current):
    """Fail explicitly without sending an empty or guessed DP."""
    entity, device = _make_time({"1": current}, [HMS_DP])

    with pytest.raises(HomeAssistantError, match="hms"):
        await entity.async_set_value(time(6, 7, 8))

    device.async_set_properties.assert_not_awaited()


@pytest.mark.asyncio
async def test_hms_readonly():
    """An empty DP mapping must not look like a successful time change."""
    entity, device = _make_time({"1": "18:45"}, [{**HMS_DP, "readonly": True}])

    with pytest.raises(HomeAssistantError, match="writable"):
        await entity.async_set_value(time(6, 7, 8))

    device.async_set_properties.assert_not_awaited()


@pytest.mark.asyncio
async def test_hms_with_numeric_dp():
    """Send both time representations in a single update."""
    entity, device = _make_time(
        {"1": "18:45:00", "2": 0},
        [HMS_DP, {"id": 2, "name": "second", "type": "integer"}],
    )

    await entity.async_set_value(time(6, 7, 8))

    device.async_set_properties.assert_awaited_once_with({"1": "06:07:08", "2": 22028})


@pytest.mark.asyncio
async def test_set_total_minutes():
    """A single numeric minute DP still includes the hours."""
    entity, device = _make_time(
        {"2": 0}, [{"id": 2, "name": "minute", "type": "integer"}]
    )

    await entity.async_set_value(time(6, 7, 8))

    device.async_set_properties.assert_awaited_once_with({"2": 367})
    assert entity.native_value == time(6, 7)


@pytest.mark.asyncio
async def test_init_entry(hass):
    """Test the initialisation."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_TYPE: "mustool_mt15mt29_airbox",
            CONF_DEVICE_ID: "dummy",
            CONF_PROTOCOL_VERSION: "auto",
        },
    )
    m_add_entities = Mock()
    m_device = AsyncMock()

    hass.data[DOMAIN] = {
        "dummy": {"device": m_device},
    }

    await async_setup_entry(hass, entry, m_add_entities)
    assert type(hass.data[DOMAIN]["dummy"]["time_alarm_1"]) is TuyaLocalTime
    m_add_entities.assert_called_once()


@pytest.mark.asyncio
async def test_init_entry_fails_if_device_has_no_time(hass):
    """Test initialisation when device has no matching entity"""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_TYPE: "simple_switch",
            CONF_DEVICE_ID: "dummy",
            CONF_PROTOCOL_VERSION: "auto",
        },
    )
    m_add_entities = Mock()
    m_device = AsyncMock()

    hass.data[DOMAIN] = {
        "dummy": {"device": m_device},
    }
    try:
        await async_setup_entry(hass, entry, m_add_entities)
        assert False
    except ValueError:
        pass
    m_add_entities.assert_not_called()


@pytest.mark.asyncio
async def test_init_entry_fails_if_config_is_missing(hass):
    """Test initialisation when device has no matching entity"""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_TYPE: "non_existing",
            CONF_DEVICE_ID: "dummy",
            CONF_PROTOCOL_VERSION: "auto",
        },
    )
    m_add_entities = Mock()
    m_device = AsyncMock()

    hass.data[DOMAIN] = {
        "dummy": {"device": m_device},
    }
    try:
        await async_setup_entry(hass, entry, m_add_entities)
        assert False
    except ValueError:
        pass
    m_add_entities.assert_not_called()
