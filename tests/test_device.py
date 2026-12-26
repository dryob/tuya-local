import asyncio
import logging
from time import time

import pytest
from homeassistant.const import CONF_HOST, CONF_NAME
from homeassistant.core import CoreState, callback
from homeassistant.exceptions import ConfigEntryNotReady

from custom_components.tuya_local import (
    async_setup_entry,
    async_unload_entry,
    cleanup_failed_device,
)
from custom_components.tuya_local.config_flow import create_test_device
from custom_components.tuya_local.const import (
    CONF_DEVICE_CID,
    CONF_DEVICE_ID,
    CONF_LOCAL_KEY,
    CONF_POLL_ONLY,
    CONF_PROTOCOL_VERSION,
    CONF_TYPE,
    DATA_DISCOVERY,
    DOMAIN,
)
from custom_components.tuya_local.device import (
    TuyaLocalDevice,
    async_delete_device,
    setup_device,
)

from .const import EUROM_600_HEATER_PAYLOAD


@pytest.fixture
def mock_api(mocker):
    mock = mocker.patch("tinytuya.Device")
    mock.parent = None
    yield mock


@pytest.fixture
def patched_hass(hass, mocker):
    hass.is_running = True
    hass.is_stopping = False
    hass.data = {"tuya_local": {}}

    async def job(func, *args):
        print(f"{args}")
        return func(*args)

    mocker.patch.object(hass, "async_add_executor_job", side_effect=job)
    mocker.patch.object(hass, "async_create_task")
    return hass


@pytest.fixture
def subject(patched_hass, mock_api, mocker):
    subject = TuyaLocalDevice(
        "Some name",
        "some_dev_id",
        "some.ip.address",
        "some_local_key",
        "auto",
        None,
        patched_hass,
    )
    # For most tests we want the protocol working
    subject._api_protocol_version_index = 0
    subject._api_protocol_working = True
    subject._protocol_configured = "auto"
    return subject


def test_name(subject):
    """Returns the name given at instantiation."""
    assert subject.name == "Some name"


def test_unique_id(subject, mock_api):
    """Returns the unique ID presented by the API class."""
    assert subject.unique_id is mock_api().id


def test_subdevice_unique_id_is_scoped_by_gateway(patched_hass, mock_api):
    """Returns a gateway-scoped ID for a child device."""
    subject = TuyaLocalDevice(
        "Some name",
        "gateway_id",
        "some.ip.address",
        "some_local_key",
        "3.3",
        "child_id",
        patched_hass,
    )

    assert subject.unique_id == "gateway_id/child_id"


@pytest.fixture
def gateway_config(mock_api, mocker):
    """Model separate TinyTuya transports and their child registrations."""

    def make_api(dev_id, address=None, local_key="", *, cid=None, parent=None):
        api = mocker.Mock(id=dev_id, children={}, address=address)
        api.parent = parent
        api.real_local_key = api.local_key = local_key.encode("latin1")
        if parent is not None:
            assert cid == dev_id
            parent.children[dev_id] = api
        return api

    mock_api.side_effect = make_api
    return {
        CONF_NAME: "Gateway",
        CONF_DEVICE_ID: "gateway_id",
        CONF_HOST: "first.invalid",
        CONF_LOCAL_KEY: "first",
        CONF_PROTOCOL_VERSION: 3.3,
        CONF_POLL_ONLY: False,
        CONF_TYPE: "synthetic",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {CONF_HOST: "second.invalid"},
        {CONF_LOCAL_KEY: "second"},
        {CONF_PROTOCOL_VERSION: 3.4},
    ],
)
async def test_subdevice_reconfigure_with_live_sibling(
    patched_hass, gateway_config, change
):
    """Changing one endpoint must not move or disconnect unchanged siblings."""
    config = {**gateway_config, CONF_DEVICE_CID: "one"}
    other = {**gateway_config, CONF_DEVICE_CID: "two"}
    first = setup_device(patched_hass, config)
    parent = first._api.parent
    parent.local_key = b"session"
    sibling = setup_device(patched_hass, other)
    assert sibling._api.parent is parent
    assert sibling._api_lock is first._api_lock

    await async_delete_device(patched_hass, config)
    updated = {**config, **change}
    replacement = setup_device(patched_hass, updated)
    new_parent = replacement._api.parent
    assert new_parent is not parent
    assert replacement._api_lock is not first._api_lock
    assert new_parent.address == updated[CONF_HOST]
    assert new_parent.real_local_key == updated[CONF_LOCAL_KEY].encode()
    assert parent.children == {"two": sibling._api}
    parent.set_socketPersistent.assert_not_called()
    sibling._api.status.return_value = {"dps": {"1": True}}
    await sibling.async_refresh()
    assert sibling.get_property("1") is True
    assert sibling._api.parent is parent
    assert sibling._api_lock is first._api_lock

    await async_delete_device(patched_hass, other)
    parent.set_socketPersistent.assert_called_with(False)
    new_parent.set_socketPersistent.assert_not_called()
    next_child = setup_device(patched_hass, {**updated, CONF_DEVICE_CID: "three"})
    assert next_child._api.parent is new_parent
    assert next_child._api_lock is replacement._api_lock


@pytest.mark.asyncio
async def test_subdevice_failed_stop_then_last_unload(
    patched_hass, gateway_config, mocker
):
    """Release the child and parent only after a successful stop."""
    config = {**gateway_config, CONF_DEVICE_CID: "one"}
    data = patched_hass.data[DOMAIN]
    data[DATA_DISCOVERY] = object()
    child = setup_device(patched_hass, config)
    parent = child._api.parent
    stop = mocker.patch.object(
        child, "async_stop", side_effect=RuntimeError("stop failed")
    )
    with pytest.raises(RuntimeError, match="stop failed"):
        await async_delete_device(patched_hass, config)
    assert data[child.unique_id]["device"] is child
    assert data[child.unique_id]["tuyadevicelock"] is child._api_lock
    assert parent.children == {"one": child._api}
    parent.set_socketPersistent.assert_not_called()

    mocker.stop(stop)
    await async_delete_device(patched_hass, config)
    assert set(data) == {DATA_DISCOVERY}
    assert not parent.children
    parent.set_socketPersistent.assert_called_with(False)
    reloaded = setup_device(patched_hass, config)
    assert reloaded._api.parent is not parent
    assert reloaded._api_lock is not child._api_lock


@pytest.mark.asyncio
@pytest.mark.parametrize("gateway_first", [True, False])
async def test_direct_gateway_and_child_unload(
    patched_hass, gateway_config, gateway_first, mocker
):
    """The integration pops the unloaded entry, even for a shared gateway."""
    config = {**gateway_config, CONF_DEVICE_CID: "one"}
    first, second = (
        (gateway_config, config) if gateway_first else (config, gateway_config)
    )
    departing = setup_device(patched_hass, first)
    staying = setup_device(patched_hass, second)
    parent = departing._api.parent or departing._api
    assert (staying._api.parent or staying._api) is parent
    assert staying._api_lock is departing._api_lock
    get_config = mocker.patch("custom_components.tuya_local.get_config")
    get_config.return_value.all_entities.return_value = []
    entry = mocker.Mock(data=first, entry_id="first")

    # Stop the monitor while its first poll is waiting for the shared lock.
    departing._running = True
    departing.anticipate_property_value("1", True)
    departing._api.status.return_value = {"dps": {"1": True}}
    async with staying._api_lock:
        departing._refresh_task = asyncio.create_task(
            departing.receive_loop(), eager_start=True
        )
        parent.set_socketPersistent.reset_mock()
        unload = asyncio.create_task(
            async_unload_entry(patched_hass, entry), eager_start=True
        )
        assert not unload.done()
    assert await unload
    parent.set_socketPersistent.assert_not_called()
    assert patched_hass.data[DOMAIN][staying.unique_id]["device"] is staying

    changed = {**first, CONF_HOST: "second.invalid"}
    reloaded = setup_device(patched_hass, changed)
    assert (reloaded._api.parent or reloaded._api) is not parent
    sibling = setup_device(patched_hass, {**config, CONF_DEVICE_CID: "two"})
    assert sibling._api.parent is parent
    assert sibling._api_lock is staying._api_lock

    await async_delete_device(patched_hass, changed)
    await async_delete_device(patched_hass, second)
    parent.set_socketPersistent.assert_not_called()
    await async_delete_device(patched_hass, {**config, CONF_DEVICE_CID: "two"})
    parent.set_socketPersistent.assert_called_with(False)
    assert not patched_hass.data[DOMAIN]


@pytest.mark.parametrize("cid", [None, "one"])
def test_staged_gateway_not_cached(patched_hass, gateway_config, cid):
    """Config flow probes must not register on a live gateway or own its lock."""
    config = {**gateway_config, CONF_DEVICE_CID: cid}
    initial = create_test_device(patched_hass, config)
    assert not patched_hass.data[DOMAIN]
    live = setup_device(patched_hass, {**gateway_config, CONF_DEVICE_CID: "one"})
    assert (initial._api.parent or initial._api) is not live._api.parent
    probe = create_test_device(patched_hass, config)
    assert (probe._api.parent or probe._api) is not live._api.parent
    assert probe._api_lock is not live._api_lock
    assert live._api.parent.children == {"one": live._api}


def test_failed_subdevice_setup_does_not_reuse_orphan(patched_hass, gateway_config):
    """Failed setup skips async_delete_device and pops just the scoped entry."""
    config = {**gateway_config, CONF_DEVICE_CID: "one"}
    failed = setup_device(patched_hass, config)
    cleanup_failed_device(patched_hass, failed.unique_id)
    assert failed.unique_id not in patched_hass.data[DOMAIN]
    assert not failed._api.parent.children
    failed._api.set_socketPersistent.assert_called_once_with(False)
    failed._api.parent.set_socketPersistent.assert_called_once_with(False)
    retried = setup_device(patched_hass, config)
    assert retried._api.parent is not failed._api.parent
    assert retried._api_lock is not failed._api_lock


@pytest.mark.parametrize("cid", ["one", None])
def test_failed_setup_keeps_live_child_connected(patched_hass, gateway_config, cid):
    """A failed sibling or direct gateway entry must release only its own API."""
    live = setup_device(patched_hass, {**gateway_config, CONF_DEVICE_CID: "two"})
    parent = live._api.parent
    failed = setup_device(patched_hass, {**gateway_config, CONF_DEVICE_CID: cid})

    cleanup_failed_device(patched_hass, failed.unique_id)

    data = patched_hass.data[DOMAIN]
    assert failed.unique_id not in data
    assert data[live.unique_id]["device"] is live
    assert data[live.unique_id]["tuyadevicelock"] is live._api_lock
    assert parent.children == {"two": live._api}
    if cid:
        failed._api.set_socketPersistent.assert_called_once_with(False)
    parent.set_socketPersistent.assert_not_called()
    live._api.set_socketPersistent.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["constructor", "refresh", "offline"])
async def test_failed_entry_setup_keeps_replacement(
    patched_hass, gateway_config, mocker, failure
):
    """Only a device returned by this setup attempt belongs to its cleanup."""
    config = {**gateway_config, CONF_DEVICE_CID: "one"}
    entry = mocker.Mock(data=config, options={}, title="Child")
    mocker.patch("custom_components.tuya_local.async_start_discovery")
    data = patched_hass.data[DOMAIN]
    failed = replacement = bucket = None

    async def replace_during_refresh(device):
        nonlocal failed, replacement, bucket
        failed = device
        replacement = setup_device(patched_hass, config)
        bucket = data[replacement.unique_id]
        if failure == "refresh":
            raise RuntimeError("refresh failed")

    if failure == "constructor":
        replacement = setup_device(patched_hass, config)
        bucket = data[replacement.unique_id]
        mocker.patch(
            "custom_components.tuya_local.setup_device", side_effect=ValueError
        )
    else:
        mocker.patch.object(TuyaLocalDevice, "async_refresh", replace_during_refresh)

    with pytest.raises(ConfigEntryNotReady):
        await async_setup_entry(patched_hass, entry)

    assert data[replacement.unique_id] is bucket
    assert bucket["device"] is replacement
    assert bucket["tuyadevice"] is replacement._api
    assert bucket["tuyadevicelock"] is replacement._api_lock
    assert replacement._api.parent.children == {"one": replacement._api}
    replacement._api.set_socketPersistent.assert_not_called()
    replacement._api.parent.set_socketPersistent.assert_not_called()
    if failed is not None:
        failed._api.set_socketPersistent.assert_called_once_with(False)


@pytest.fixture
def child_entry(patched_hass, gateway_config, mocker):
    """Publish one synthetic platform and a shared discovery observer."""
    config = {**gateway_config, CONF_DEVICE_CID: "one"}
    entry = mocker.Mock(data=config, entry_id="child")
    child = setup_device(patched_hass, config)
    data = patched_hass.data[DOMAIN]
    data[child.unique_id]["reading"] = object()
    data[DATA_DISCOVERY] = mocker.Mock()
    get_config = mocker.patch("custom_components.tuya_local.get_config")
    get_config.return_value.all_entities.return_value = [
        mocker.Mock(config_id="reading", entity="sensor")
    ]
    forward = mocker.patch.object(
        patched_hass.config_entries, "async_forward_entry_unload"
    )
    return entry, child, forward


@pytest.mark.asyncio
async def test_refused_unload_retains_ownership_for_retry(
    patched_hass, child_entry, mocker
):
    """A platform veto leaves the device, platform data and discovery intact."""
    entry, child, forward = child_entry
    data = patched_hass.data[DOMAIN]
    bucket = data[child.unique_id]
    contents = bucket.copy()
    discovery = data[DATA_DISCOVERY]
    stop = mocker.spy(child, "async_stop")
    forward.return_value = False

    assert await async_unload_entry(patched_hass, entry) is False
    forward.assert_awaited_once_with(entry, "sensor")
    stop.assert_not_awaited()
    assert data[child.unique_id] is bucket
    assert bucket == contents
    assert child._api.parent.children == {"one": child._api}
    child._api.set_socketPersistent.assert_not_called()
    child._api.parent.set_socketPersistent.assert_not_called()
    assert data[DATA_DISCOVERY] is discovery
    discovery.async_stop.assert_not_called()

    forward.return_value = True
    assert await async_unload_entry(patched_hass, entry)
    stop.assert_awaited_once()
    assert not child._api.parent.children
    child._api.parent.set_socketPersistent.assert_called_with(False)
    discovery.async_stop.assert_called_once_with()
    assert not data


@pytest.mark.asyncio
@pytest.mark.parametrize("during", ["platform", "stop", "stop_in_place"])
async def test_entry_unload_keeps_replacement(
    patched_hass, child_entry, mocker, during
):
    """A same-ID reload can publish a new child at either unload await."""
    entry, child, forward = child_entry
    data = patched_hass.data[DOMAIN]
    discovery = data[DATA_DISCOVERY]
    original = data[child.unique_id]
    replacement = bucket = None

    async def replace(*args):
        nonlocal replacement, bucket
        replacement = setup_device(patched_hass, entry.data)
        if during == "stop_in_place":
            original.update(data[child.unique_id])
            data[child.unique_id] = original
        bucket = data[child.unique_id]
        bucket["new_reading"] = object()
        return True

    if during == "platform":
        forward.side_effect = replace
    else:
        forward.return_value = True
        mocker.patch.object(child, "async_stop", side_effect=replace)

    assert await async_unload_entry(patched_hass, entry)
    assert data[child.unique_id] is bucket
    assert bucket["device"] is replacement
    assert bucket["tuyadevice"] is replacement._api
    assert bucket["tuyadevicelock"] is child._api_lock
    assert "new_reading" in bucket
    assert child._api.parent.children == {"one": replacement._api}
    child._api.set_socketPersistent.assert_called_once_with(False)
    child._api.parent.set_socketPersistent.assert_not_called()
    replacement._api.set_socketPersistent.assert_not_called()
    assert data[DATA_DISCOVERY] is discovery
    discovery.async_stop.assert_not_called()


def test_device_info(subject, mock_api):
    """Returns generic info plus the unique ID for categorisation."""
    assert subject.device_info == {
        "identifiers": {("tuya_local", mock_api().id)},
        "name": "Some name",
        "manufacturer": "Tuya",
    }


@pytest.mark.asyncio
async def test_delete_keeps_device_entry_when_stop_fails(hass, mocker):
    """Device cache should not be removed before stop succeeds."""
    device = mocker.MagicMock()
    device.async_stop = mocker.AsyncMock(side_effect=RuntimeError("stop failed"))
    hass.data[DOMAIN] = {
        "deviceid": {
            "device": device,
            "tuyadevice": mocker.MagicMock(),
            "tuyadevicelock": mocker.MagicMock(),
        }
    }

    with pytest.raises(RuntimeError, match="stop failed"):
        await async_delete_device(hass, {CONF_DEVICE_ID: "deviceid"})

    assert hass.data[DOMAIN]["deviceid"]["device"] is device


def test_has_returned_state(subject):
    """Returns True if the device has returned its state."""
    subject._cached_state = EUROM_600_HEATER_PAYLOAD
    assert subject.has_returned_state

    subject._cached_state = {"updated_at": 0}
    assert not subject.has_returned_state


@pytest.mark.asyncio
async def test_refreshes_state_if_no_cached_state_exists(subject, mocker):
    subject._cached_state = {}
    subject.async_refresh = mocker.AsyncMock()

    await subject.async_inferred_type()

    subject.async_refresh.assert_awaited()


@pytest.mark.asyncio
async def test_detection_returns_none_when_device_type_not_detected(subject):
    subject._cached_state = {"192": False, "updated_at": time()}
    assert await subject.async_inferred_type() is None


@pytest.mark.asyncio
async def test_refresh_retries_up_to_eleven_times(subject, mock_api):
    subject._api_protocol_working = False
    mock_api().status.side_effect = [
        Exception("Error"),
        Exception("Error"),
        Exception("Error"),
        Exception("Error"),
        Exception("Error"),
        Exception("Error"),
        Exception("Error"),
        Exception("Error"),
        Exception("Error"),
        Exception("Error"),
        {"dps": {"1": False}},
    ]

    await subject.async_refresh()

    assert mock_api().status.call_count == 11
    assert subject._cached_state["1"] is False


@pytest.mark.asyncio
async def test_refresh_clears_cache_after_allowed_failures(subject, mock_api):
    subject._cached_state = {"1": True}
    subject._pending_updates = {
        "1": {"value": False, "updated_at": time(), "sent": True}
    }
    mock_api().status.side_effect = [
        Exception("Error"),
        Exception("Error"),
        Exception("Error"),
    ]

    await subject.async_refresh()

    assert mock_api().status.call_count == 3
    assert subject._cached_state == {"updated_at": 0}
    assert subject._pending_updates == {}


@pytest.mark.asyncio
async def test_api_protocol_version_is_rotated_with_each_failure(
    subject, mock_api, mocker
):
    subject._api_protocol_version_index = None
    subject._api_protocol_working = False
    mock_api().status.side_effect = [
        Exception("Error"),
        Exception("Error"),
        Exception("Error"),
        Exception("Error"),
        Exception("Error"),
        Exception("Error"),
        Exception("Error"),
    ]
    await subject.async_refresh()

    mock_api().set_version.assert_has_calls(
        [
            mocker.call(3.3),
            mocker.call(3.1),
            mocker.call(3.2),
            mocker.call(3.4),
            mocker.call(3.5),
            mocker.call(3.3),
            mocker.call(3.4),
            mocker.call(3.5),
            mocker.call(3.3),
            mocker.call(3.1),
            mocker.call(3.2),
            mocker.call(3.4),
            mocker.call(3.5),
            mocker.call(3.3),
            mocker.call(3.4),
            mocker.call(3.5),
            mocker.call(3.3),
            mocker.call(3.1),
        ]
    )


@pytest.mark.asyncio
async def test_api_protocol_version_is_stable_once_successful(
    subject, mock_api, mocker
):
    subject._api_protocol_version_index = None
    subject._api_protocol_working = False
    mock_api().status.side_effect = [
        Exception("Error"),
        Exception("Error"),
        Exception("Error"),
        {"dps": {"1": False}},
        {"dps": {"1": False}},
        Exception("Error"),
        Exception("Error"),
        {"dps": {"1": False}},
    ]

    await subject.async_refresh()
    assert subject._api_protocol_version_index == 3
    assert subject._api_protocol_working
    await subject.async_refresh()
    assert subject._api_protocol_version_index == 3
    await subject.async_refresh()
    assert subject._api_protocol_version_index == 3

    mock_api().set_version.assert_has_calls(
        [
            mocker.call(3.1),
            mocker.call(3.2),
            mocker.call(3.4),
        ]
    )


@pytest.mark.asyncio
async def test_api_protocol_version_is_not_rotated_when_not_auto(subject, mock_api):
    # Set up preconditions for the test

    subject._protocol_configured = 3.4
    subject._api_protocol_version_index = None
    subject._api_protocol_working = False
    mock_api().status.side_effect = [
        Exception("Error"),
        Exception("Error"),
        Exception("Error"),
        {"dps": {"1": False}},
        {"dps": {"1": False}},
        Exception("Error"),
        Exception("Error"),
        Exception("Error"),
        Exception("Error"),
        Exception("Error"),
        Exception("Error"),
        Exception("Error"),
        {"dps": {"1": False}},
    ]
    await subject._rotate_api_protocol_version()
    mock_api().set_version.assert_called_once_with(3.4)
    mock_api().set_version.reset_mock()

    await subject.async_refresh()
    assert subject._api_protocol_version_index == 3
    await subject.async_refresh()
    assert subject._api_protocol_version_index == 3
    await subject.async_refresh()
    assert subject._api_protocol_version_index == 3


def test_reset_cached_state_clears_cached_state_and_pending_updates(subject):
    subject._cached_state = {"1": True, "updated_at": time()}
    subject._pending_updates = {
        "1": {"value": False, "updated_at": time(), "sent": True}
    }

    subject._reset_cached_state()

    assert subject._cached_state == {"updated_at": 0}
    assert subject._pending_updates == {}


def test_get_property_returns_value_from_cached_state(subject):
    subject._cached_state = {"1": True}
    assert subject.get_property("1") is True


def test_get_property_returns_pending_update_value(subject):
    subject._pending_updates = {
        "1": {"value": False, "updated_at": time() - 4, "sent": True}
    }
    assert subject.get_property("1") is False


def test_pending_update_value_overrides_cached_value(subject):
    subject._cached_state = {"1": True}
    subject._pending_updates = {
        "1": {"value": False, "updated_at": time() - 4, "sent": True}
    }

    assert subject.get_property("1") is False


def test_expired_pending_update_value_does_not_override_cached_value(subject):
    subject._cached_state = {"1": True}
    subject._pending_updates = {
        "1": {"value": False, "updated_at": time() - 5, "sent": True}
    }

    assert subject.get_property("1") is True


def test_get_property_returns_none_when_value_does_not_exist(subject):
    subject._cached_state = {"1": True}
    assert subject.get_property("2") is None


@pytest.mark.asyncio
async def test_async_set_property_sends_to_api(subject, mock_api):
    await subject.async_set_property("1", False)

    mock_api().set_multiple_values.assert_called_once()


@pytest.mark.asyncio
async def test_set_property_immediately_stores_pending_updates(subject):
    subject._cached_state = {"1": True}
    await subject.async_set_property("1", False)
    assert not subject.get_property("1")


@pytest.mark.asyncio
async def test_set_properties_takes_no_action_when_nothing_provided(subject, mocker):
    mock = mocker.patch("asyncio.sleep")
    await subject.async_set_properties({})
    mock.assert_not_called()


def test_anticipate_property_value_updates_cached_state(subject):
    subject._cached_state = {"1": True}
    subject.anticipate_property_value("1", False)
    assert subject._cached_state["1"] is False


def test_get_key_for_value_returns_key_from_object_matching_value(subject):
    obj = {"key1": "value1", "key2": "value2"}

    assert TuyaLocalDevice.get_key_for_value(obj, "value1") == "key1"
    assert TuyaLocalDevice.get_key_for_value(obj, "value2") == "key2"


def test_get_key_for_value_returns_fallback_when_value_not_found(subject):
    obj = {"key1": "value1", "key2": "value2"}
    assert TuyaLocalDevice.get_key_for_value(obj, "value3", fallback="fb") == "fb"


def test_refresh_cached_state(subject, mock_api):
    # set up preconditions
    mock_api().status.return_value = {"dps": {"1": "CHANGED"}}
    subject._cached_state = {"1": "UNCHANGED", "updated_at": 123}

    # call the function under test
    subject._refresh_cached_state()

    # Did it call the API as expected?
    mock_api().status.assert_called_once()
    # Did it update the cached state?
    assert subject._cached_state == {"1": "CHANGED"} | subject._cached_state
    # Did it update the timestamp on the cached state?
    assert subject._cached_state["updated_at"] == pytest.approx(time(), abs=2)


def test_set_values(subject, mock_api):
    # set up preconditions
    subject._pending_updates = {
        "1": {"value": "sample", "updated_at": time() - 2, "sent": False},
    }

    # call the function under test
    subject._set_values({"1": "sample"})

    # did it send what it was asked?
    mock_api().set_multiple_values.assert_called_once_with({"1": "sample"}, nowait=True)
    # did it mark the pending updates as sent?
    assert subject._pending_updates["1"]["sent"]
    # did it update the time on the pending updates?
    assert subject._pending_updates["1"]["updated_at"] == pytest.approx(time(), abs=2)
    # did it lock and unlock when sending
    # subject._lock.acquire.assert_called_once()
    # subject._lock.release.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", ["new", "old"])
async def test_update_replaced_while_waiting_for_api_lock(
    subject, mock_api, mocker, replacement
):
    clock = mocker.patch("custom_components.tuya_local.device.time", return_value=10)
    subject._add_properties_to_pending_updates({"1": "old", "2": True})

    async with subject._api_lock:
        # Run up to the lock so the first batch has already been selected.
        sending = asyncio.create_task(subject._send_pending_updates(), eager_start=True)
        assert not sending.done()
        subject._add_properties_to_pending_updates({"1": replacement})
        clock.return_value = 11
    await sending

    mock_api().set_multiple_values.assert_called_once_with(
        {"1": "old", "2": True}, nowait=True
    )
    assert subject._pending_updates == {
        "1": {"value": replacement, "updated_at": 10, "sent": False},
        "2": {"value": True, "updated_at": 11, "sent": True},
    }

    await subject._send_pending_updates()
    mock_api().set_multiple_values.assert_called_with({"1": replacement}, nowait=True)
    assert subject._pending_updates["1"]["sent"]


@pytest.mark.asyncio
async def test_update_replaced_during_api_call(subject, mock_api):
    def replace_update(properties, nowait):
        subject._add_properties_to_pending_updates({"1": True})

    subject._add_properties_to_pending_updates({"1": False})
    mock_api().set_multiple_values.side_effect = replace_update
    await subject._send_pending_updates()

    mock_api().set_multiple_values.assert_called_once_with({"1": False}, nowait=True)
    assert not subject._pending_updates["1"]["sent"]
    subject._remove_properties_from_pending_updates({"1": True})
    assert subject.get_property("1") is True


def test_pending_updates_cleared_on_receipt(subject):
    # Set up the preconditions
    now = time()
    subject._pending_updates = {
        "1": {"value": True, "updated_at": now, "sent": True},
        "2": {"value": True, "updated_at": now, "sent": False},  # unsent
        "3": {"value": True, "updated_at": now, "sent": True},  # unmatched
        "4": {"value": True, "updated_at": now, "sent": True},  # not received
    }
    subject._remove_properties_from_pending_updates({"1": True, "2": True, "3": False})
    assert subject._pending_updates == {
        "2": {"value": True, "updated_at": now, "sent": False},
        "3": {"value": True, "updated_at": now, "sent": True},
        "4": {"value": True, "updated_at": now, "sent": True},
    }


def test_actually_start(subject, mocker, patched_hass):
    # Set up the preconditions
    mocker.patch.object(subject, "receive_loop", return_value="LOOP")
    mocker.patch.object(subject, "_refresh_task", new=mocker.AsyncMock)
    subject._running = False
    mocker.patch.object(patched_hass, "async_create_task")
    # patched_hass.async_create_task = mocker.MagicMock()
    # patched_hass.bus.async_listen_once = mocker.AsyncMock()
    # patched_hass.bus.async_listen_once.return_value = "LISTENER"
    # run the function under test
    subject.actually_start()

    # did it register a listener for EVENT_HOMEASSISTANT_STOP?
    # patched_hass.bus.async_listen_once.assert_called_once_with(
    #     EVENT_HOMEASSISTANT_STOP, subject.async_stop
    # )
    # assert subject._shutdown_listener == "LISTENER"
    # did it set the running flag?
    assert subject._running
    # did it schedule the loop?
    # task.assert_called_once()


def test_start_starts_when_ha_running(subject, patched_hass, mocker):
    # Set up preconditions
    patched_hass.is_running = True
    listener = mocker.MagicMock()
    subject._startup_listener = listener
    subject.actually_start = callback(mocker.MagicMock())

    # Call the function under test
    subject.start()

    # Did it actually start?
    subject.actually_start.assert_called_once()


def test_start_schedules_for_later_when_ha_starting(subject, patched_hass, mocker):
    # Set up preconditions
    patched_hass.state = CoreState.starting
    patched_hass.is_running = False
    subject.actually_start = callback(mocker.MagicMock())

    # Call the function under test
    subject.start()

    # Did it avoid actually starting?
    subject.actually_start.assert_not_called()
    # Did it register a listener?
    # assert subject._startup_listener == "LISTENER"
    # patched_hass.bus.async_listen_once.assert_called_once_with(
    #     EVENT_HOMEASSISTANT_STARTED, subject.actually_start
    # )


def test_start_does_nothing_when_ha_stopping(subject, patched_hass, mocker):
    # Set up preconditions
    patched_hass.is_running = True
    patched_hass.is_stopping = True
    subject.actually_start = callback(mocker.MagicMock())

    # Call the function under test
    subject.start()

    # Did it avoid actually starting?
    subject.actually_start.assert_not_called()
    # Did it avoid registering a listener?
    # patched_hass.bus.async_listen_once.assert_not_called()
    assert subject._startup_listener is None


@pytest.mark.asyncio
async def test_async_stop(subject, mocker):
    # Set up preconditions
    listener = mocker.MagicMock()
    subject._refresh_task = None
    subject._shutdown_listener = listener
    subject._children = [1, 2, 3]

    # Call the function under test
    await subject.async_stop()

    # Shutdown listener doesn't get cancelled as HA does that
    listener.assert_not_called()
    # Were the child entities cleared?
    assert subject._children == []
    # Did it wait for the refresh task to finish then clear it?
    # This doesn't work because AsyncMock only mocks awaitable method calls
    # but we want an awaitable object
    # refresh.assert_awaited_once()
    assert subject._refresh_task is None


@pytest.mark.asyncio
async def test_async_stop_when_not_running(subject):
    # Set up preconditions
    _refresh_task = None
    subject._shutdown_listener = None
    subject._children = []

    # Call the function under test
    await subject.async_stop()

    # Was the shutdown listener left empty?
    assert subject._shutdown_listener is None
    # Were the child entities cleared?
    assert subject._children == []
    # Was the refresh task left empty?
    assert subject._refresh_task is None


def test_register_first_entity_ha_running(subject, mocker):
    # Set up preconditions
    subject._children = []
    subject._running = False
    subject._startup_listener = None
    subject.start = mocker.MagicMock()
    entity = mocker.AsyncMock()
    entity._config = mocker.MagicMock()
    entity._config.dps.return_value = []
    # despite the name, the below HA function is not async and does not need to be awaited
    entity.async_schedule_update_ha_state = mocker.MagicMock()

    # Call the function under test
    subject.register_entity(entity)

    # Was the entity added to the list?
    assert subject._children == [entity]

    # Did we start the loop?
    subject.start.assert_called_once()


def test_register_subsequent_entity_ha_running(subject, mocker):
    # Set up preconditions
    first = mocker.AsyncMock()
    second = mocker.AsyncMock()
    second._config = mocker.MagicMock()
    second._config.dps.return_value = []
    subject._children = [first]
    subject._running = True

    subject._startup_listener = None
    subject.start = mocker.MagicMock()

    # Call the function under test
    subject.register_entity(second)

    # Was the entity added to the list?
    assert set(subject._children) == set([first, second])

    # Did we avoid restarting the loop?
    subject.start.assert_not_called()


def test_register_subsequent_entity_ha_starting(subject, mocker):
    # Set up preconditions
    first = mocker.AsyncMock()
    second = mocker.AsyncMock()
    second._config = mocker.MagicMock()
    second._config.dps.return_value = []
    subject._children = [first]
    subject._running = False
    subject._startup_listener = mocker.MagicMock()
    subject.start = mocker.MagicMock()

    # Call the function under test
    subject.register_entity(second)

    # Was the entity added to the list?
    assert set(subject._children) == set([first, second])
    # Did we avoid restarting the loop?
    subject.start.assert_not_called()


@pytest.mark.asyncio
async def test_unregister_one_of_many_entities(subject, mocker):
    # Set up preconditions
    subject._children = ["First", "Second"]
    subject.async_stop = mocker.AsyncMock()

    # Call the function under test
    await subject.async_unregister_entity("First")

    # Was the entity removed from the list?
    assert set(subject._children) == set(["Second"])
    # Is the loop still running?
    subject.async_stop.assert_not_called()


@pytest.mark.asyncio
async def test_unregister_last_entity(subject, mocker):
    # Set up preconditions
    subject._children = ["Last"]
    subject.async_stop = mocker.AsyncMock()

    # Call the function under test
    await subject.async_unregister_entity("Last")

    # Was the entity removed from the list?
    assert subject._children == []
    # Was the loop stopped?
    subject.async_stop.assert_called_once()


@pytest.mark.asyncio
async def test_async_receive(subject, mock_api, mocker):
    # Set up preconditions
    mock_api().status.return_value = {"dps": {"1": "INIT", "2": 2}}
    mock_api().receive.return_value = {"1": "UPDATED"}
    subject._running = True
    subject._cached_state = {"updated_at": 0}
    # Call the function under test
    print("starting test loop...")
    loop = subject.async_receive()
    print("getting first iteration...")
    result = await loop.__anext__()

    # Check that the loop was started, but without persistent connection
    # since there was no state returned yet and it might need to negotiate
    # version.
    mock_api().set_socketPersistent.assert_called_once_with(False)
    # Check that a full poll was done
    mock_api().status.assert_called_once()
    assert result == {"1": "INIT", "2": 2, "full_poll": True}
    # Prepare for next round
    subject._cached_state = subject._cached_state | result
    mock_api().status.reset_mock()
    mock_api().set_socketPersistent.reset_mock()
    print("getting second iteration...")
    result = await loop.__anext__()
    # Check that the connection was made persistent now that data has been
    # returned
    mock_api().set_socketPersistent.assert_called_once_with(True)
    mock_api().status.reset_mock()
    # Wait long enough to force a heartbeat poll on the next iteration
    subject._cached_state = subject._cached_state | {"updated_at": time()}
    await asyncio.sleep(10.1)
    print("getting third iteration...")
    # Call the function under test
    result = await loop.__anext__()

    # Check that a heartbeat poll was done
    mock_api().status.assert_not_called()
    mock_api().heartbeat.assert_called_once()
    mock_api().receive.assert_called_once()
    assert result == {"1": "UPDATED", "full_poll": False}
    # Prepare for next iteration
    subject._running = False
    mock_api().set_socketPersistent.reset_mock()

    # Call the function under test
    print("getting last iteration...")
    try:
        result = await loop.__anext__()
        pytest.fail("Should have raised an exception to quit the loop")
    # Check that the loop terminated
    except StopAsyncIteration:
        pass
    mock_api().set_socketPersistent.assert_called_once_with(False)


def test_should_poll(subject):
    subject._cached_state = {"1": "sample", "updated_at": time()}
    subject._poll_only = False
    subject._temporary_poll = False

    # Test temporary poll via pause/resume
    assert not subject.should_poll
    subject.pause()
    assert subject.should_poll
    subject.resume()
    assert not subject.should_poll

    # Test configured polling
    subject._poll_only = True
    assert subject.should_poll
    subject._poll_only = False

    # Test initial polling
    subject._cached_state = {}
    assert subject.should_poll


@pytest.mark.asyncio
async def test_refresh_error_reports_device_error_code(subject, mock_api, caplog):
    """The error code and message returned by the device are logged."""
    subject._api_protocol_working = False
    subject._protocol_configured = "3.3"
    mock_api().status.return_value = {
        "Error": "Check device key or version",
        "Err": "914",
        "Payload": None,
    }

    with caplog.at_level(logging.ERROR):
        await subject.async_refresh()

    assert "914" in caplog.text
    assert "Check device key or version" in caplog.text
    # 914 is ambiguous, so the possible causes are spelled out
    assert "power cycled" in caplog.text


@pytest.mark.asyncio
async def test_refresh_error_without_error_code_is_unchanged(subject, mock_api, caplog):
    """A failure that is not a device error logs the bare message."""
    subject._api_protocol_working = False
    subject._protocol_configured = "3.3"
    mock_api().status.side_effect = Exception("connection refused")

    with caplog.at_level(logging.ERROR):
        await subject.async_refresh()

    assert "Failed to refresh device state for Some name." in caplog.text
    assert "Device reported error" not in caplog.text


@pytest.mark.asyncio
async def test_refresh_error_914_stays_quiet_when_rotating_protocols(
    subject, mock_api, caplog
):
    """914 is expected while auto-detecting, so it must not log at error."""
    subject._api_protocol_working = False
    subject._protocol_configured = "auto"
    mock_api().status.return_value = {
        "Error": "Check device key or version",
        "Err": "914",
        "Payload": None,
    }

    with caplog.at_level(logging.ERROR):
        await subject.async_refresh()

    assert caplog.text == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        OSError("private connection details"),
        {"Err": "901", "Error": "private error", "Payload": "private payload"},
        {"Err": "902"},
    ],
)
async def test_write_reports_exhausted_retries(subject, mock_api, mocker, failure):
    from homeassistant.exceptions import HomeAssistantError

    subject._cached_state = {"1": "old", "updated_at": time()}
    write = mock_api().set_multiple_values
    write.side_effect = [failure] * 3

    with pytest.raises(HomeAssistantError) as exc:
        await subject.async_set_property("1", "private value")

    assert str(exc.value) == "Failed to update device state."
    assert (
        write.call_args_list == [mocker.call({"1": "private value"}, nowait=True)] * 3
    )
    assert subject._api_working_protocol_failures == 1
    assert subject._cached_state == {"updated_at": 0}
    assert subject._pending_updates == {}


@pytest.mark.asyncio
async def test_write_retries_error_before_marking_nowait_success(subject, mock_api):
    sent = []

    def write(properties, nowait):
        sent.append(subject._pending_updates["1"]["sent"])
        if len(sent) == 1:
            return {"Err": "901", "Error": "Connection failed"}
        return None

    subject._api_working_protocol_failures = 1
    mock_api().set_multiple_values.side_effect = write

    await subject.async_set_properties({"1": True})

    assert sent == [False, False]
    assert subject._pending_updates["1"]["sent"]
    assert subject._api_working_protocol_failures == 0


@pytest.mark.asyncio
async def test_cancelled_write_is_not_retried(subject, mock_api):
    mock_api().set_multiple_values.side_effect = asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await subject.async_set_property("1", True)

    mock_api().set_multiple_values.assert_called_once_with({"1": True}, nowait=True)
    mock_api().set_socketPersistent.assert_not_called()
    assert subject._api_working_protocol_failures == 0
    assert not subject._pending_updates["1"]["sent"]


@pytest.mark.asyncio
async def test_refresh_error_exhausts_retries_without_raising(subject, mock_api):
    subject._cached_state = {"1": True, "updated_at": time()}
    mock_api().status.return_value = {"Err": "901", "Error": "Connection failed"}

    await subject.async_refresh()

    assert mock_api().status.call_count == 3
    assert subject._api_working_protocol_failures == 1
    assert not subject.has_returned_state


@pytest.mark.asyncio
async def test_refresh_error_900_still_marks_device_reachable(subject, mock_api):
    mock_api().status.return_value = {"Err": "900", "Error": "No data"}

    await subject.async_refresh()

    mock_api().status.assert_called_once()
    assert subject.has_returned_state
    assert subject._api_working_protocol_failures == 0
