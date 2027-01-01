"""Meter suggestions from entity ids."""

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.phase_finder.discovery import (
    discover_loads,
    phase_token,
    suggest_meters,
)

P1 = "sensor.electricity_meter_power_{}_phase_l{}"
INV = "sensor.meter_phase_{}_active_power_inv_1"


def test_phase_token() -> None:
    assert phase_token("electricity_meter_power_consumption_phase_l2") == (5, "l2")
    assert phase_token("meter_phase_c_active_power_inv_1") == (2, "l3")
    assert phase_token("dishwasher_power") is None


def test_suggests_p1_with_export_first_then_lettered() -> None:
    ids = [P1.format(k, i) for k in ("consumption", "production") for i in (1, 2, 3)]
    ids += [INV.format(c) for c in "abc"]
    ids += ["sensor.export_power_limit_l1", "sensor.dishwasher_power"]
    meters = suggest_meters(ids, {P1.format("consumption", 1): "SlimmeLezer"})
    assert [m["name"] for m in meters] == ["SlimmeLezer", "meter phase active power inv 1"]
    p1 = meters[0]
    assert p1["l2"] == P1.format("consumption", 2)
    assert p1["l2_export"] == P1.format("production", 2)
    assert "l1_export" not in meters[1]


def test_incomplete_meter_is_not_suggested() -> None:
    assert suggest_meters(["sensor.power_l1", "sensor.power_l2"]) == []


def test_current_meters_come_after_power_meters() -> None:
    amps = [f"sensor.current_l{i}_house" for i in (1, 2, 3)]
    watts = [f"sensor.power_l{i}_house" for i in (1, 2, 3)]
    meters = suggest_meters([*amps, *watts], currents=amps)
    assert [m["l1"] for m in meters] == [watts[0], amps[0]]


def _power_sensor(hass: HomeAssistant, object_id: str, device_id: str) -> str:
    """Register a power sensor on a device; returns its entity id."""
    return (
        er.async_get(hass)
        .async_get_or_create(
            "sensor",
            "test",
            object_id,
            suggested_object_id=object_id,
            device_id=device_id,
            capabilities={"state_class": "measurement"},
            original_device_class="power",
            unit_of_measurement="W",
        )
        .entity_id
    )


async def test_service_devices_are_not_loads(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain="test")
    entry.add_to_hass(hass)
    dev_reg = dr.async_get(hass)
    plug = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("test", "plug")}
    )
    service = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={("test", "service")},
        entry_type=dr.DeviceEntryType.SERVICE,
    )
    wanted = _power_sensor(hass, "plug_power", plug.id)
    _power_sensor(hass, "service_power", service.id)
    assert discover_loads(hass, set()) == [wanted]


@pytest.mark.skipif(
    not hasattr(dr, "ChildDeviceEntry"), reason="Child devices need a newer Home Assistant"
)
async def test_child_devices_follow_their_parent(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """An outlet of a power strip is a load; a child of a service is not."""
    entry = MockConfigEntry(domain="test")
    entry.add_to_hass(hass)
    dev_reg = dr.async_get(hass)
    children = {}
    for name, entry_type in (("strip", None), ("service", dr.DeviceEntryType.SERVICE)):
        parent = dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={("test", name)},
            entry_type=entry_type,
        )
        children[name] = dev_reg.async_get_or_create_child(
            config_entry_id=entry.entry_id,
            identifiers={("test", f"{name}_1")},
            name="Output 1",
            parent_device_id=parent.id,
        )
    wanted = _power_sensor(hass, "strip_output_1_power", children["strip"].id)
    _power_sensor(hass, "service_output_1_power", children["service"].id)
    assert discover_loads(hass, set()) == [wanted]
    assert "ChildDeviceEntry" not in caplog.text  # no use of attributes children lack
