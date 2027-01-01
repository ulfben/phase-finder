"""End to end: record history in a real recorder, analyse it, read the phase sensor."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.phase_finder.const import DOMAIN, EVENT_PHASE_CHANGED, STORAGE_VERSION
from custom_components.phase_finder.finder import PhaseFinder

W = {"device_class": "power", "unit_of_measurement": "W", "state_class": "measurement"}
KW = {"device_class": "power", "unit_of_measurement": "kW", "state_class": "measurement"}
A = {"device_class": "current", "unit_of_measurement": "A", "state_class": "measurement"}
METER = {"name": "Meter", "l1": "sensor.grid_l1", "l2": "sensor.grid_l2", "l3": "sensor.grid_l3"}


async def _record_history(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, amps: bool = False, kw: bool = False
) -> None:
    """Every 5 s a meter reading; the plug on L2 switches 600 W on and off.

    With amps the meter reports current (W / 230) instead of power. With kw the plug
    reports its power in kW.
    """
    freezer.move_to(dt_util.utcnow() - timedelta(hours=3))
    plug_on = False
    second_on = False
    plug_attrs = KW if kw else W
    for tick in range(1200):
        if tick % 60 == 0:
            second_on = not second_on
            hass.states.async_set("sensor.washing_machine_power", "400" if second_on else "0", W)
        if tick % 60 == 30:
            plug_on = not plug_on
            if kw:
                hass.states.async_set(
                    "sensor.dishwasher_power", "0.6" if plug_on else "0", plug_attrs
                )
            else:
                hass.states.async_set(
                    "sensor.dishwasher_power", "600" if plug_on else "0", plug_attrs
                )
        jitter = tick % 7
        base = {
            "l1": 900,
            "l2": 500 + (600 if plug_on else 0),
            "l3": 300 + (400 if second_on else 0),
        }
        for phase, value in base.items():
            if amps:
                hass.states.async_set(f"sensor.grid_{phase}", f"{(value + jitter) / 230:.2f}", A)
            else:
                hass.states.async_set(f"sensor.grid_{phase}", str(value + jitter), W)
        freezer.tick(timedelta(seconds=5))
        if tick % 100 == 0:
            await hass.async_block_till_done()
    await hass.async_block_till_done()
    await async_wait_recording_done(hass)
    freezer.tick(timedelta(minutes=10))


async def _record_more(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ticks: int = 240
) -> None:
    """Record `ticks` * 5 s more readings, the dishwasher on L2 switching every 30 ticks."""
    plug_on = False
    for tick in range(ticks):
        if tick % 30 == 0:
            plug_on = not plug_on
            hass.states.async_set("sensor.dishwasher_power", "600" if plug_on else "0", W)
        jitter = tick % 7
        base = {"l1": 900, "l2": 500 + (600 if plug_on else 0), "l3": 300}
        for phase, value in base.items():
            hass.states.async_set(f"sensor.grid_{phase}", str(value + jitter), W)
        freezer.tick(timedelta(seconds=5))
        if tick % 100 == 0:
            await hass.async_block_till_done()
    await hass.async_block_till_done()
    await async_wait_recording_done(hass)


async def test_finds_the_phase(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    other = MockConfigEntry(domain="test")
    other.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=other.entry_id, identifiers={("test", "plug")}, name="Dishwasher"
    )
    er.async_get(hass).async_get_or_create(
        "sensor", "test", "plug", suggested_object_id="dishwasher_power", device_id=device.id
    )
    hass.states.async_set("sensor.dishwasher_power", "0", W)
    await _record_history(hass, freezer)

    entry = MockConfigEntry(
        domain=DOMAIN,
        options={"meters": [METER], "auto": False, "include": ["sensor.dishwasher_power"]},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await entry.runtime_data.async_run()
    await hass.async_block_till_done()

    state = hass.states.get("sensor.dishwasher_power_phase")
    assert state is not None
    assert state.state == "L2"
    assert state.attributes["label"] == "L2"
    assert state.attributes["certain"] is True
    assert state.attributes["source_entity_id"] == "sensor.dishwasher_power"
    phase_entry = er.async_get(hass).async_get("sensor.dishwasher_power_phase")
    assert phase_entry.device_id == device.id  # shown on the plug's own device

    last = hass.states.get("sensor.phase_finder_last_analysis")
    assert last is not None and last.attributes["votes"] >= 15

    # A second run adds nothing new but keeps the answer; a restart keeps the votes.
    await entry.runtime_data.async_run()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.dishwasher_power_phase").state == "L2"

    await hass.services.async_call(DOMAIN, "rescan", {"full": True}, blocking=True)
    assert hass.states.get("sensor.dishwasher_power_phase").state == "L2"

    await hass.services.async_call(
        DOMAIN, "forget", {"entity_id": "sensor.dishwasher_power_phase"}, blocking=True
    )
    await hass.async_block_till_done()
    assert hass.states.get("sensor.dishwasher_power_phase").state == "unknown"


async def test_current_meter(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """A meter that reports only current per phase still finds the phase."""
    hass.states.async_set("sensor.dishwasher_power", "0", W)
    await _record_history(hass, freezer, amps=True)
    entry = MockConfigEntry(
        domain=DOMAIN,
        options={"meters": [METER], "auto": False, "include": ["sensor.dishwasher_power"]},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.meters()[0].unsigned
    await entry.runtime_data.async_run()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.dishwasher_power_phase").state == "L2"


async def test_load_in_kilowatts(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """A load that reports kW is analysed in watts."""
    hass.states.async_set("sensor.dishwasher_power", "0", KW)
    await _record_history(hass, freezer, kw=True)
    entry = MockConfigEntry(
        domain=DOMAIN,
        options={"meters": [METER], "auto": False, "include": ["sensor.dishwasher_power"]},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await entry.runtime_data.async_run()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.dishwasher_power_phase").state == "L2"


async def test_forgetting_survives_the_next_run(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """After forget, history recorded before it does not vote in the next run."""
    hass.states.async_set("sensor.dishwasher_power", "0", W)
    await _record_history(hass, freezer)
    entry = MockConfigEntry(
        domain=DOMAIN,
        options={"meters": [METER], "auto": False, "include": ["sensor.dishwasher_power"]},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await entry.runtime_data.async_run()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.dishwasher_power_phase").state == "L2"

    # Move on a while and record more switching, then forget the plug.
    freezer.tick(timedelta(minutes=5))
    await _record_more(hass, freezer)
    freezer.tick(timedelta(minutes=10))
    await hass.services.async_call(
        DOMAIN, "forget", {"entity_id": "sensor.dishwasher_power_phase"}, blocking=True
    )
    await hass.async_block_till_done()
    assert hass.states.get("sensor.dishwasher_power_phase").state == "unknown"

    # The next run must not learn the old phase again from before the forgetting.
    await entry.runtime_data.async_run()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.dishwasher_power_phase").state == "unknown"


async def test_load_added_later_reads_its_older_history(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """A load added after a run starts at the beginning of the kept history."""
    hass.states.async_set("sensor.dishwasher_power", "0", W)
    hass.states.async_set("sensor.washing_machine_power", "0", W)
    await _record_history(hass, freezer)
    options = {"meters": [METER], "auto": False, "include": ["sensor.dishwasher_power"]}
    entry = MockConfigEntry(domain=DOMAIN, options=options)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await entry.runtime_data.async_run()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.dishwasher_power_phase").state == "L2"

    freezer.tick(timedelta(minutes=5))
    options["include"] = ["sensor.dishwasher_power", "sensor.washing_machine_power"]
    hass.config_entries.async_update_entry(entry, options=options)
    await hass.async_block_till_done()
    finder = entry.runtime_data
    await finder.async_run()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.washing_machine_power_phase").state == "L3"
    washer_key = next(
        k for k, v in finder.loads.items() if v.entity_id == "sensor.washing_machine_power"
    )
    washer_votes = dict(finder.loads[washer_key].votes)
    assert sum(washer_votes.values()) > 0

    # Another run does not count the same steps again (the old votes only fade a little).
    freezer.tick(timedelta(minutes=5))
    await finder.async_run()
    await hass.async_block_till_done()
    total = sum(finder.loads[washer_key].votes.values())
    assert sum(washer_votes.values()) * 0.99 < total <= sum(washer_votes.values())


async def test_forget_during_a_run_is_discarded(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """A run that was going when the load was forgotten throws its results away."""
    hass.states.async_set("sensor.dishwasher_power", "0", W)
    await _record_history(hass, freezer)
    entry = MockConfigEntry(
        domain=DOMAIN,
        options={"meters": [METER], "auto": False, "include": ["sensor.dishwasher_power"]},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    finder = entry.runtime_data
    original = finder._async_analyse

    async def forget_mid_run(*args: object, **kwargs: object) -> object:
        result = await original(*args, **kwargs)
        await finder.async_forget(["sensor.dishwasher_power_phase"])
        return result

    finder._async_analyse = forget_mid_run
    await finder.async_run()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.dishwasher_power_phase").state == "unknown"


async def test_loads_data_saved_by_2027_1_3(hass: HomeAssistant) -> None:
    """Data in 2027.1.3's format keeps votes, phases, mappings and the shared position."""
    hass.states.async_set("sensor.a_power", "10", W)
    hass.states.async_set("sensor.b_power", "0.5", KW)
    options = {
        "meters": [METER],
        "auto": False,
        "include": ["sensor.a_power", "sensor.b_power"],
    }
    entry = MockConfigEntry(domain=DOMAIN, options=options)
    entry.add_to_hass(hass)
    a_key, b_key = "entity:sensor.a_power", "entity:sensor.b_power"
    legacy = {
        "analysed_until": 5000.0,
        "cross": {"sensor.other": {"L1>L2": 12}},
        "mappings": {"sensor.other": {"L1": "L2", "L2": "L1", "L3": "L3"}},
        "last_run": {"finished_ts": 6000.0, "loads": 2},
        "loads": {
            a_key: {
                "entity_id": "sensor.a_power",
                "votes": {"L2": 12.0},
                "published": "L2",
                "steps": 20.0,
                "tested": 20.0,
                "last_vote_ts": 4500.0,
                "history": [[4500.0, {"L2": 12}]],
            },
            b_key: {
                "entity_id": "sensor.b_power",
                "votes": {},
                "published": None,
                "steps": 0.0,
                "tested": 0.0,
                "last_vote_ts": None,
                "history": [],
            },
        },
    }
    store = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")
    await store.async_save(legacy)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    finder = entry.runtime_data
    assert finder.loads[a_key].votes == {"L2": 12.0}
    assert finder.loads[a_key].published == "L2"
    assert finder.loads[a_key].analysed_until == 5000.0
    assert finder.mappings == legacy["mappings"]
    assert finder.cross == legacy["cross"]
    assert finder.last_run == legacy["last_run"]
    # The kW load with no steps gets no position, so its history is read again in watts.
    assert finder.loads[b_key].analysed_until is None

    # The meters are on record from the update on, so a change before the next run counts.
    swapped = {**METER, "l1": METER["l2"], "l2": METER["l1"]}
    hass.config_entries.async_update_entry(entry, options={**options, "meters": [swapped]})
    await hass.async_block_till_done()
    assert entry.runtime_data is not finder
    assert entry.runtime_data.loads[a_key].published is None
    assert entry.runtime_data.loads[a_key].votes == {}


async def test_full_rescan_shows_only_the_new_answer(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """A full rescan forgets the shown phase and reports against what was shown before."""
    hass.states.async_set("sensor.dishwasher_power", "0", W)
    await _record_history(hass, freezer)
    entry = MockConfigEntry(
        domain=DOMAIN,
        options={"meters": [METER], "auto": False, "include": ["sensor.dishwasher_power"]},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    finder = entry.runtime_data
    await finder.async_run()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.dishwasher_power_phase").state == "L2"

    events: list[dict] = []
    hass.bus.async_listen(EVENT_PHASE_CHANGED, lambda event: events.append(event.data))

    # The same phase again: no event.
    await hass.services.async_call(DOMAIN, "rescan", {"full": True}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.dishwasher_power_phase").state == "L2"
    assert events == []

    # A rescan that finds nothing shows unknown and announces the change.
    async def nothing(*args: object, **kwargs: object) -> tuple:
        return {}, {}, {}

    finder._async_analyse = nothing
    await hass.services.async_call(DOMAIN, "rescan", {"full": True}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.dishwasher_power_phase").state == "unknown"
    assert events == [
        {
            "entity_id": "sensor.dishwasher_power",
            "old_phase": "L2",
            "new_phase": None,
            "moved": False,
        }
    ]


async def _save_state(hass: HomeAssistant, entry: MockConfigEntry, data: dict) -> None:
    await Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}").async_save(data)


def _meter_record(*sensors: str) -> dict:
    """A saved record of a meter without registry ids or export sensors."""
    return {"invert": False, "sensors": [[None, s] for s in (*sensors, None, None, None)]}


def _load_record(entity_id: str, votes: dict, published: str | None) -> dict:
    return {
        "entity_id": entity_id,
        "votes": votes,
        "published": published,
        "steps": 20.0,
        "tested": 20.0,
        "last_vote_ts": 4500.0,
        "history": [[4500.0, votes]],
        "analysed_until": 5000.0,
    }


async def _learn(finder: PhaseFinder) -> None:
    """Save an answer for the dishwasher, as an analysis would."""
    load = finder.loads["entity:sensor.dishwasher_power"]
    load.votes, load.published, load.analysed_until = {"L2": 20.0}, "L2", 5000.0
    await finder._async_save()


async def test_changing_reference_starts_over(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Another reference meter, or another order of its phases, starts over."""
    hass.states.async_set("sensor.dishwasher_power", "0", W)
    await _record_history(hass, freezer)
    swapped = {
        "name": "Meter",
        "l1": "sensor.grid_l1",
        "l2": "sensor.grid_l3",
        "l3": "sensor.grid_l2",
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        options={"meters": [swapped], "auto": False, "include": ["sensor.dishwasher_power"]},
    )
    entry.add_to_hass(hass)
    key = "entity:sensor.dishwasher_power"
    await _save_state(
        hass,
        entry,
        {
            "reference": _meter_record("sensor.grid_l1", "sensor.grid_l2", "sensor.grid_l3"),
            "meters": {},
            "cross": {"sensor.other": {"L1>L2": 5}},
            "mappings": {"sensor.other": {"L1": "L2", "L2": "L1", "L3": "L3"}},
            "last_run": {"finished_ts": 6000.0},
            "loads": {key: _load_record("sensor.dishwasher_power", {"L2": 20.0}, "L2")},
        },
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    finder = entry.runtime_data
    assert finder.loads[key].votes == {}
    assert finder.loads[key].published is None
    assert finder.loads[key].analysed_until is None
    assert finder.mappings == {}
    assert finder.cross == {}
    assert finder.last_run is None
    assert finder.reference == _meter_record("sensor.grid_l1", "sensor.grid_l3", "sensor.grid_l2")

    # The normal first run then analyses the kept history again by itself, with the new
    # labels (the plug was on the old L2, which the reordered reference calls L3).
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=121))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("sensor.dishwasher_power_phase").state == "L3"


async def test_changed_other_meter_drops_its_mapping_only(hass: HomeAssistant) -> None:
    """Changing one other meter drops only its mapping and comparisons; votes stay."""
    meter = {
        "name": "Meter",
        "l1": "sensor.grid_l1",
        "l2": "sensor.grid_l2",
        "l3": "sensor.grid_l3",
    }
    inverter = {
        "name": "Inverter",
        "l1": "sensor.inv_l1",
        "l2": "sensor.inv_l2",
        "l3": "sensor.inv_l3",
    }
    reordered = {
        "name": "Other",
        "l1": "sensor.other_l2",
        "l2": "sensor.other_l1",
        "l3": "sensor.other_l3",
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            "meters": [meter, inverter, reordered],
            "auto": False,
            "include": ["sensor.dishwasher_power"],
        },
    )
    entry.add_to_hass(hass)
    key = "entity:sensor.dishwasher_power"
    await _save_state(
        hass,
        entry,
        {
            "reference": _meter_record("sensor.grid_l1", "sensor.grid_l2", "sensor.grid_l3"),
            "meters": {
                "sensor.inv_l1": _meter_record("sensor.inv_l1", "sensor.inv_l2", "sensor.inv_l3"),
                "sensor.other_l1": _meter_record(
                    "sensor.other_l1", "sensor.other_l2", "sensor.other_l3"
                ),
            },
            "mappings": {
                "sensor.inv_l1": {"L1": "L1", "L2": "L2", "L3": "L3"},
                "sensor.other_l1": {"L1": "L2", "L2": "L3", "L3": "L1"},
            },
            "cross": {
                "sensor.inv_l1": {"L1>L1": 10},
                "sensor.other_l1": {"L1>L2": 10},
            },
            "last_run": {"finished_ts": 6000.0},
            "loads": {key: _load_record("sensor.dishwasher_power", {"L2": 20.0}, "L2")},
        },
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    finder = entry.runtime_data
    assert finder.loads[key].votes == {"L2": 20.0}
    assert finder.loads[key].published == "L2"
    assert finder.mappings == {"sensor.inv_l1": {"L1": "L1", "L2": "L2", "L3": "L3"}}
    assert finder.cross == {"sensor.inv_l1": {"L1>L1": 10}}


@pytest.mark.parametrize("configured", ["sensor.mains_l1", "sensor.grid_l1"])
async def test_renamed_meter_sensor_is_the_same_meter(hass: HomeAssistant, configured: str) -> None:
    """Renaming a meter's sensor does not count as another meter, whether the new name has
    been picked in the options or the old one is still there."""
    ent_reg = er.async_get(hass)
    ids = []
    for object_id in ("grid_l1", "grid_l2", "grid_l3"):
        created = ent_reg.async_get_or_create(
            "sensor",
            "test",
            object_id,
            suggested_object_id=object_id,
            unit_of_measurement="W",
            original_device_class="power",
        )
        ids.append([created.id, created.entity_id])
    ent_reg.async_update_entity("sensor.grid_l1", new_entity_id="sensor.mains_l1")
    meter = {
        "name": "Meter",
        "l1": configured,
        "l2": "sensor.grid_l2",
        "l3": "sensor.grid_l3",
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        options={"meters": [meter], "auto": False, "include": ["sensor.dishwasher_power"]},
    )
    entry.add_to_hass(hass)
    key = "entity:sensor.dishwasher_power"
    await _save_state(
        hass,
        entry,
        {
            "reference": {"invert": False, "sensors": [*ids, *[[None, None]] * 3]},
            "meters": {},
            "cross": {},
            "mappings": {},
            "last_run": {"finished_ts": 6000.0},
            "loads": {key: _load_record("sensor.dishwasher_power", {"L2": 20.0}, "L2")},
        },
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    finder = entry.runtime_data
    assert finder.loads[key].votes == {"L2": 20.0}
    assert finder.loads[key].published == "L2"
    assert finder.last_run is not None


@pytest.mark.parametrize(
    "change",
    [
        {"invert": True},
        {
            "l1_export": "sensor.export_l1",
            "l2_export": "sensor.export_l2",
            "l3_export": "sensor.export_l3",
        },
    ],
)
async def test_reading_the_reference_another_way_starts_over(
    hass: HomeAssistant, change: dict
) -> None:
    """Another direction or other export sensors change the readings: start over."""
    options = {"meters": [METER], "auto": False, "include": ["sensor.dishwasher_power"]}
    entry = MockConfigEntry(domain=DOMAIN, options=options)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await _learn(entry.runtime_data)

    # Other changes keep what was learned.
    renamed = {**METER, "name": "Main fuse"}
    hass.config_entries.async_update_entry(entry, options={**options, "meters": [renamed]})
    await hass.async_block_till_done()
    load = entry.runtime_data.loads["entity:sensor.dishwasher_power"]
    assert load.votes == {"L2": 20.0}

    hass.config_entries.async_update_entry(
        entry, options={**options, "meters": [{**METER, **change}]}
    )
    await hass.async_block_till_done()
    load = entry.runtime_data.loads["entity:sensor.dishwasher_power"]
    assert load.votes == {}
    assert load.published is None
    assert load.analysed_until is None


async def test_meter_renamed_before_it_is_picked_again(hass: HomeAssistant) -> None:
    """A renamed meter sensor is recognised when its new name is picked, also when Phase
    Finder has been reloaded and has saved under the old name in between."""
    ent_reg = er.async_get(hass)
    for object_id in ("grid_l1", "grid_l2", "grid_l3"):
        ent_reg.async_get_or_create("sensor", "test", object_id, suggested_object_id=object_id)
    options = {"meters": [METER], "auto": False, "include": ["sensor.dishwasher_power"]}
    entry = MockConfigEntry(domain=DOMAIN, options=options)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await _learn(entry.runtime_data)

    ent_reg.async_update_entity("sensor.grid_l1", new_entity_id="sensor.mains_l1")
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await entry.runtime_data._async_save()

    picked = {**METER, "l1": "sensor.mains_l1"}
    hass.config_entries.async_update_entry(entry, options={**options, "meters": [picked]})
    await hass.async_block_till_done()
    load = entry.runtime_data.loads["entity:sensor.dishwasher_power"]
    assert load.votes == {"L2": 20.0}
    assert load.published == "L2"


async def test_unload_during_run_does_not_save_or_publish(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """A run still going when the entry unloads saves and publishes nothing."""
    hass.states.async_set("sensor.dishwasher_power", "0", W)
    await _record_history(hass, freezer)
    entry = MockConfigEntry(
        domain=DOMAIN,
        options={"meters": [METER], "auto": False, "include": ["sensor.dishwasher_power"]},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    finder = entry.runtime_data
    started = asyncio.Event()
    release = asyncio.Event()
    original = finder._async_analyse

    async def slow(*args: object, **kwargs: object) -> object:
        started.set()
        await release.wait()
        return await original(*args, **kwargs)

    finder._async_analyse = slow
    events: list[dict] = []
    hass.bus.async_listen(EVENT_PHASE_CHANGED, lambda event: events.append(event.data))
    task = hass.async_create_task(finder.async_run())
    await started.wait()
    assert await hass.config_entries.async_unload(entry.entry_id)
    release.set()
    await task
    await hass.async_block_till_done()
    assert events == []
    saved = await Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}").async_load()
    assert saved is None or not any(
        load.get("votes") for load in (saved.get("loads") or {}).values()
    )


async def test_auto_off_keeps_only_included_sensors(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """With automatic discovery off, only the included loads have phase sensors."""
    other = MockConfigEntry(domain="test")
    other.add_to_hass(hass)
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    for object_id, name in (
        ("dishwasher", "Dishwasher"),
        ("washing_machine", "Washing machine"),
    ):
        device = dev_reg.async_get_or_create(
            config_entry_id=other.entry_id, identifiers={("test", object_id)}, name=name
        )
        ent_reg.async_get_or_create(
            "sensor",
            "test",
            object_id,
            suggested_object_id=f"{object_id}_power",
            device_id=device.id,
        )
    hass.states.async_set("sensor.dishwasher_power", "0", W)
    hass.states.async_set("sensor.washing_machine_power", "0", W)
    await _record_history(hass, freezer)
    options: dict = {"meters": [METER], "auto": True, "include": [], "exclude": []}
    entry = MockConfigEntry(domain=DOMAIN, options=options)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    finder = entry.runtime_data
    await finder.async_run()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.dishwasher_power_phase").state == "L2"
    assert hass.states.get("sensor.washing_machine_power_phase").state == "L3"

    # Turn automatic discovery off, including one of the loads.
    options = {
        "meters": [METER],
        "auto": False,
        "include": ["sensor.dishwasher_power"],
        "exclude": [],
    }
    hass.config_entries.async_update_entry(entry, options=options)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.dishwasher_power_phase").state == "L2"
    assert hass.states.get("sensor.washing_machine_power_phase") is None
    # What was learned is still saved.
    washer_key = next(
        k
        for k, v in entry.runtime_data.loads.items()
        if v.entity_id == "sensor.washing_machine_power"
    )
    assert entry.runtime_data.loads[washer_key].published == "L3"

    # Turning it on again brings the answer back.
    hass.config_entries.async_update_entry(entry, options={**options, "auto": True})
    await hass.async_block_till_done()
    assert hass.states.get("sensor.washing_machine_power_phase").state == "L3"
