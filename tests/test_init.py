"""End to end: record history in a real recorder, analyse it, read the phase sensor."""

from __future__ import annotations

from datetime import timedelta

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.phase_finder.const import DOMAIN, EVENT_PHASE_CHANGED, STORAGE_VERSION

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
            hass.states.async_set(
                "sensor.washing_machine_power", "400" if second_on else "0", W
            )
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
