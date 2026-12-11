"""Room temperature comes from the same poll as the climate entity."""

from unittest.mock import AsyncMock, Mock

import pytest
from conftest import make_entry
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import UnitOfTemperature

from custom_components.viega_fonterra_modbus.const import DOMAIN
from custom_components.viega_fonterra_modbus.coordinator import ViegaDataCoordinator
from custom_components.viega_fonterra_modbus.rediscovery import _reconcile_entities, diff_topology
from custom_components.viega_fonterra_modbus.sensor import async_setup_entry


@pytest.fixture
async def module(hass):
    entry = make_entry(entry_id="hub", data={})
    client = AsyncMock()
    polling = ViegaDataCoordinator(hass, entry, client, 30)
    runtime = {"rooms": {}, "polling": polling, "client": client}
    hass.data[DOMAIN] = {entry.entry_id: runtime}
    yield entry, runtime, polling
    await polling.async_shutdown()


async def test_one_sensor_per_measured_room_without_extra_reads(hass, module):
    entry, runtime, polling = module
    runtime["rooms"] = {
        "room_1": {"name": "Badkamer", "actor": [1, 2]},
        "room_2": {"name": "Hall", "actor": 3},
        "room_12": {"name": "Zolder", "actor": 4},
    }
    added = []
    await async_setup_entry(hass, entry, added.extend)
    rooms = runtime["platform_entities"]["room_temperature"].by_room
    assert not rooms  # Setup precedes the first successful poll.

    samples = {
        ("input", 50, 1): [213],
        ("input", 52, 1): [-99],
        ("holding", 52, 1): [5],  # The hall only has a power setting.
        ("holding", 51, 1): [225],  # Setpoint, not a room measurement.
        ("input", 251, 1): [284],  # Return water, not room air.
    }
    polling.async_set_updated_data(samples)
    polling.async_set_updated_data(samples)
    assert list(rooms) == ["room_1"]
    (sensor,) = rooms["room_1"]
    assert sensor.unique_id == "hub_room_1_room_temperature"
    assert sensor.translation_key == "room_temperature"
    assert sensor.translation_placeholders == {"room": "Badkamer"}
    assert sensor.extra_state_attributes["room_id"] == 1
    assert sensor.device_class == SensorDeviceClass.TEMPERATURE
    assert sensor.native_unit_of_measurement == UnitOfTemperature.CELSIUS
    assert sensor.state_class == SensorStateClass.MEASUREMENT
    assert sensor.entity_registry_enabled_default
    assert sensor.suggested_display_precision == 1
    assert sensor.native_value == 21.3

    # A late measurement from the final room needs no restart or rescan.
    polling.async_set_updated_data({**samples, ("input", 72, 1): [197]})
    assert rooms["room_12"][0].native_value == 19.7
    assert [s for s in added if s.translation_key == "room_temperature"] == [
        sensor,
        rooms["room_12"][0],
    ]
    assert not runtime["client"].mock_calls


async def test_room_reading_recovers_without_recording_the_error_code(hass, module):
    entry, runtime, polling = module
    runtime["rooms"] = {"room_7": {"name": "Kitchen", "actor": 2}}
    polling.async_set_updated_data({("input", 62, 1): [208]})
    await async_setup_entry(hass, entry, Mock())
    rooms = runtime["platform_entities"]["room_temperature"].by_room
    (sensor,) = rooms["room_7"]
    sensor.hass = hass
    sensor.entity_id = "sensor.kitchen_temperature"
    sensor.async_write_ha_state = Mock()
    await sensor.async_added_to_hass()
    assert not sensor.should_poll

    for data, expected in [
        ({}, 20.8),  # A missed read preserves the thermostat's last measurement.
        ({("input", 62, 1): [-99]}, None),
        ({("input", 62, 1): [201]}, 20.1),
    ]:
        polling.async_set_updated_data(data)
        await hass.async_block_till_done()
        assert sensor.native_value == expected
        assert sensor.available == (expected is not None)
    assert rooms["room_7"] == [sensor]
    assert not runtime["client"].mock_calls


async def test_rediscovery_follows_changed_room_names_and_removals(hass, module):
    entry, runtime, polling = module
    old = {"room_1": {"name": "Hall", "actor": 1}, "room_2": {"name": "Bath", "actor": 2}}
    runtime["rooms"] = old
    polling.async_set_updated_data({("input", 50, 1): [203], ("input", 52, 1): [210]})
    await async_setup_entry(hass, entry, Mock())
    platforms = runtime["platform_entities"]
    rooms = platforms["room_temperature"].by_room
    previous = rooms["room_1"][0]
    for platform in platforms.values():
        for entities in platform.by_room.values():
            for entity in entities:
                entity.async_remove = AsyncMock()

    new = {"room_1": {"name": "Study", "actor": [1, 2]}, "room_3": {"name": "Hall", "actor": 3}}
    runtime["rooms"] = new
    await _reconcile_entities(hass, entry.entry_id, old, new, diff_topology(old, new))
    polling.async_set_updated_data({("input", 50, 1): [199], ("input", 54, 1): [188]})
    assert set(rooms) == {"room_1", "room_3"}
    previous.async_remove.assert_awaited_once()
    assert rooms["room_1"][0].unique_id == previous.unique_id
    assert rooms["room_1"][0].translation_placeholders == {"room": "Study"}
    assert rooms["room_3"][0].native_value == 18.8
