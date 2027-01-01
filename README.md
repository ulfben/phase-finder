# <img alt="" src="https://raw.githubusercontent.com/ulfben/phase-finder/main/custom_components/phase_finder/brand/icon@2x.png" height="48" align="top"> Phase Finder

[![Validate](https://github.com/ulfben/phase-finder/actions/workflows/validate.yml/badge.svg?branch=main)](https://github.com/ulfben/phase-finder/actions/workflows/validate.yml)

A Home Assistant integration that works out which mains phase (L1, L2 or L3) each of your
smart plugs and circuit meters is on, from the power history Home Assistant already records.

Knowing the phase helps you spread big loads across the main fuse, plan where to plug in the
heater, and read your per-phase meter: "L3 is high because the dishwasher and the desk are on it".
Nobody needs to open the fuse box.

![A dashboard with a small phase label, such as L3, on every smart plug](https://raw.githubusercontent.com/ulfben/phase-finder/main/docs/images/dashboard-plugs.png)

*The phase of every plug, on an ordinary power dashboard (highlighted here). `L3?` is a first guess;
the camera and the network rack never switch, so they have no phase yet. The screenshots show a
demo house with simulated history.*

## Requirements

- Home Assistant 2025.8 or newer, with the recorder enabled (it is by default).
- A 3-phase connection and a meter on the main fuse that reports **power per phase** (best)
  or **current per phase** (a Tibber Pulse, many HAN/P1 readers): see [Current meters](#current-meters).
- Power sensors (W or kW) on the loads you want to place: smart plugs, Shelly relays with power
  metering, sub-meter channels...

## Installation

**Marketplace** (HACS before Home Assistant 2026.11): search for **Phase Finder**, install it and
restart Home Assistant.

**Manually**: copy `custom_components/phase_finder` into your `config/custom_components/` folder
and restart Home Assistant.

Then go to **Settings → Devices & services → Add integration → Phase Finder**.

## How it works

When a plug's power jumps by, say, +2000 W, the phase it is wired to jumps by about 2000 W
at the same moment and the other two phases don't. Phase Finder looks for those steps in the
recorder history and compares them with a meter that reports power per phase (a P1/DSMR
reader, an inverter's grid meter, a Tibber Pulse, a clamp meter...).

- **Each clear step is one vote.** Steps that coincide with another load switching on another
  phase are ambiguous and are skipped, so a few coincidences can't decide the answer.
- **Multi-phase loads** are recognised: a 400 V heater across two phases is reported as `L1+L3`.
- **Moved loads are noticed.** Votes are kept per day; when the recent days clearly agree on
  another phase than the older ones, the older votes are dropped and the new phase is shown
  right away (the event below has `moved: true`).
- **Votes add up across runs** and fade slowly (60-day half-life by default), so the answer gets
  surer over time, even beyond the recorder's retention, and follows a plug you move.
- **Answers don't flip-flop:** once shown, a phase changes only when a new answer is clearly
  stronger.
- **Several meters:** a meter that reports every few seconds finds far more phases than one that
  reports every minute. Add the fast one as an extra meter. Phase Finder learns how its phase
  labels match the reference meter's (many inverters use another order than the grid company),
  and uses it only once that mapping is clear.
- **Works with any recorder database** (SQLite, MariaDB, PostgreSQL) through the recorder's
  history API. Each day of history is read and analysed separately, in the recorder's own
  thread, and nothing is written to the database.

Loads that never switch (a network rack, a camera) have no steps, so their phase stays unknown.

## Setup

1. **Reference meter.** Phase Finder suggests the meters it finds (sensors whose names differ only
   in the phase, such as `..._phase_l1/_l2/_l3`, with the export side subtracted when there is
   one). Pick the one on your main fuse whose L1/L2/L3 you trust, normally the utility meter's
   P1 port. You can also pick the sensors yourself. Choosing another reference meter later, or
   changing the order of its phases, its direction or its export sensors, starts over:
   everything learned came from the old readings.

   <img alt="Setup: choosing the reference meter from the meters found" src="https://raw.githubusercontent.com/ulfben/phase-finder/main/docs/images/setup-meter.png" width="400">

2. **More meters** (optional). Add other meters on the main fuse that report more often, such
   as an inverter's grid meter. Not sub-meters that measure only part of the house.

   <img alt="Setup: adding an inverter's grid meter as a second meter" src="https://raw.githubusercontent.com/ulfben/phase-finder/main/docs/images/setup-more-meters.png" width="400">

3. **Loads.** By default Phase Finder analyses every power sensor that looks like a single load
   (it skips meters, inverters, template and statistics sensors, totals and forecasts), including
   ones added later. You can add and exclude sensors.

   <img alt="Setup: the list of loads found automatically" src="https://raw.githubusercontent.com/ulfben/phase-finder/main/docs/images/setup-loads.png" width="400">

The first analysis runs two minutes after setup, over the history the recorder keeps (at most
the last 30 days). After that it runs weekly at 03:17 (the interval is in the options).

## Entities

For every analysed load, a sensor named **Phase** on the load's own device, with the entity id
of the power sensor plus `_phase` (`sensor.dishwasher_power` → `sensor.dishwasher_power_phase`):

| | |
|---|---|
| State | `L1`, `L2`, `L3`, `L1+L2`, `L1+L3`, `L2+L3`, `L1+L2+L3`, or unknown |
| `label` | The state for display: `L3`, `L3?` while it is still a guess, `?` when unknown |
| `certain` | `true` once the confidence is at least 0.8 over 8 or more votes, and for a single-phase answer multi-phase votes are at most a third of all votes |
| `confidence` | 0–1, and 0 until there are four votes. Four votes out of four gives 0.71; twenty out of twenty gives 0.91 |
| `votes` | The (fading) vote count per phase |
| `candidate` | Present when the current evidence points elsewhere than the state, but not clearly enough to change it yet |

<img alt="A phase sensor: the state L3, its confidence and its votes" src="https://raw.githubusercontent.com/ulfben/phase-finder/main/docs/images/phase-sensor.png" width="400">

If you rename a device and let Home Assistant update its entity ids, the phase sensor becomes
`sensor.<device>_phase`. Rename it back if a dashboard looks for the `_power_phase` name.

On the **Phase Finder** service device:

- **Last analysis** (diagnostic): when the history was last analysed, with the number of steps
  and votes, and per meter its sample count and the phase mapping learned for it.
- **Analyse now**: analyses the history recorded since the last run.

## Actions and events

- `phase_finder.rescan`: the same as the button. With `full: true` it forgets all votes and
  learned mappings and analyses all the recorded history again.
- `phase_finder.forget`: forget what was learned about the given phase sensors' loads, for
  example right after you move a plug. They are learned again from the next analysis.
- Event `phase_finder_phase_changed` (`entity_id`, `old_phase`, `new_phase`, `moved`) when a
  load's shown phase changes, for example to send a notification.

## Dashboard examples

What is running on each phase right now, in a Markdown card. It finds the loads by itself:

<img alt="A table with the running loads and the total power per phase" src="https://raw.githubusercontent.com/ulfben/phase-finder/main/docs/images/dashboard-phases.png" width="480">

```yaml
type: markdown
title: What is on each phase
content: |
  {% set ns = namespace(loads=[]) %}
  {% for p in integration_entities('phase_finder') if state_attr(p, 'source_entity_id') %}
  {% set src = state_attr(p, 'source_entity_id') %}
  {% set name = device_attr(src, 'name_by_user') or device_attr(src, 'name') or state_attr(src, 'friendly_name') %}
  {% set w = states(src) | float(0) * (1000 if state_attr(src, 'unit_of_measurement') == 'kW' else 1) %}
  {% set ns.loads = ns.loads + [{'phase': states(p), 'name': name, 'w': w}] %}
  {% endfor %}
  | | On now | Power |
  |:--|:--|--:|
  {% for l in ['L1', 'L2', 'L3'] %}
  {%- set on = ns.loads | selectattr('phase', 'search', l) | selectattr('w', 'gt', 5) | sort(attribute='w', reverse=true) | list %}
  {%- set t = namespace(w=0) %}
  {%- for d in on %}{% set t.w = t.w + d.w / (d.phase.split('+') | length) %}{% endfor -%}
  | **{{ l }}** | {{ on | map(attribute='name') | join(', ') or '–' }} | **{{ t.w | round | int }} W** |
  {% endfor %}
```

The totals are estimates: they include guessed phases, and a multi-phase load is split evenly
between its phases.

The phase with its guess marker, in an entities card:

```yaml
type: entities
entities:
  - entity: sensor.dishwasher_power_phase
    type: attribute
    attribute: label
    name: Dishwasher phase
```

In a [button-card](https://github.com/custom-cards/button-card) template, as in the picture at the
top, the phase entity is the power entity plus `_phase`:

```js
[[[ const p = states[`${entity.entity_id}_phase`]; return p ? p.attributes.label : '?'; ]]]
```

## Tuning

**Options → Settings**: analysis interval, vote half-life, the smallest step to learn from
(40 W) and the time window compared around a step (±12 s). A shorter window needs meters that
report more often.

`tools/replay_sqlite.py` runs the analysis on a recorder SQLite database outside Home Assistant,
read-only, and prints the phase, confidence and votes for each load. Give it the database and
the file from **Download diagnostics** (Settings → Devices & services → Phase Finder → ⋮); it
needs nothing else. `--min-step` and `--window` replace the settings:

    python tools/replay_sqlite.py home-assistant_v2.db diagnostics.json

## Current meters

A meter that reports only current per phase works too. Phase Finder multiplies the current by a
nominal voltage (230 V, in the options) to get watts. Current has no direction: importing and
exporting 3 A look the same. So a step counts for a phase when the phase moved by about the same
amount up *or* down, which also covers a phase that is exporting solar power. Such a meter can't
tell a load split over two phases, so it only votes for single phases.

On the house this was developed in, a Tibber Pulse (current only, a reading every 30–40 s) placed
11 of 16 known loads correctly and none wrongly, with half the votes a power meter gave. Use a
power meter as the reference when you have one, and add the current meter as an extra meter if
it reports more often.

## Troubleshooting

- **A load stays unknown.** It may never switch (see [How it works](#how-it-works)), its steps may
  be smaller than the smallest step in [Tuning](#tuning), or the meter may report too seldom
  around a step (see [Limitations](#limitations)). Check that both the load's power sensor and
  the meter are recorded; the recorder can be set to exclude entities.
- **A plug was moved.** Use `phase_finder.forget`, as described in
  [Actions and events](#actions-and-events).
- **What a run did.** See **Last analysis** in [Entities](#entities): few samples from a meter,
  or no mapping learned for it, explains a load that stays unknown.

## Limitations

- A P1/DSMR reader that Home Assistant samples only every 30–60 s finds few phases: most steps
  have no fresh reading around them. An inverter or clamp meter that reports every few seconds
  helps a lot. So does a shorter update interval for the reader, if it has one.
- A load whose power only drifts (a thermostat-controlled heater with a dimmer) has no steps.
- Two loads that switch at the same instant on different phases cancel each other's vote.

## License

MIT
