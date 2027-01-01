"""Replay the analysis on a recorder SQLite database, read-only. For tuning.

    python tools/replay_sqlite.py home-assistant_v2.db diagnostics.json

The diagnostics file comes from Phase Finder's Download diagnostics. It has the meters and
settings (options), and the loads and learned mappings (state), so nothing about the house is
in this script. --min-step and --window replace the saved settings.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sqlite3
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_ANALYSIS = (
    Path(__file__).resolve().parent.parent / "custom_components" / "phase_finder" / "analysis.py"
)
_spec = importlib.util.spec_from_file_location("phase_finder_analysis", _ANALYSIS)
if _spec is None or _spec.loader is None:
    raise SystemExit(f"Cannot load {_ANALYSIS}")
an: Any = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = an
_spec.loader.exec_module(an)

PHASES = ("L1", "L2", "L3")
PHASE_FIELDS = ("l1", "l2", "l3")
EXPORT_FIELDS = ("l1_export", "l2_export", "l3_export")
POWER_UNITS = {"W": 1.0, "kW": 1000.0, "MW": 1_000_000.0}
CURRENT_UNITS = {"A": 1.0, "mA": 0.001}
DEFAULT_MIN_STEP_W = 40.0
DEFAULT_WINDOW_S = 12.0
DEFAULT_VOLTAGE = 230.0
DAY_S = 86400.0


class Recorder:
    """The part of a recorder database this script reads, opened read-only."""

    def __init__(self, path: str) -> None:
        self.db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=30)

    def close(self) -> None:
        self.db.close()

    def unit(self, entity_id: str) -> str | None:
        row = self.db.execute(
            "SELECT a.shared_attrs FROM states s "
            "JOIN states_meta m ON s.metadata_id = m.metadata_id "
            "JOIN state_attributes a ON s.attributes_id = a.attributes_id "
            "WHERE m.entity_id = ? ORDER BY s.last_updated_ts DESC LIMIT 1",
            (entity_id,),
        ).fetchone()
        if not row or not row[0]:
            return None
        try:
            return json.loads(row[0]).get("unit_of_measurement")
        except (TypeError, ValueError):
            return None

    def series(self, entity_id: str) -> Any:
        row = self.db.execute(
            "SELECT metadata_id FROM states_meta WHERE entity_id = ?", (entity_id,)
        ).fetchone()
        if row is None:
            return an.Series()
        samples: list[tuple[float, float | None]] = []
        for ts, state in self.db.execute(
            "SELECT last_updated_ts, state FROM states WHERE metadata_id = ? "
            "ORDER BY last_updated_ts",
            (row[0],),
        ):
            try:
                value = float(state)
            except (TypeError, ValueError):
                value = None
            samples.append((float(ts), value))
        return an.Series(samples)


def _term(db: Recorder, entity_id: str, sign: float, voltage: float) -> tuple[Any, bool]:
    unit = db.unit(entity_id)
    if unit in CURRENT_UNITS:
        return an.Term(entity_id, CURRENT_UNITS[unit] * voltage, sign), True
    return an.Term(entity_id, POWER_UNITS.get(unit or "", 1.0), sign), False


def _meter(db: Recorder, option: Mapping[str, Any], voltage: float) -> Any:
    sign = -1.0 if option.get("invert") else 1.0
    phases: dict[str, list[Any]] = {}
    unsigned = False
    for phase, imp, exp in zip(PHASES, PHASE_FIELDS, EXPORT_FIELDS, strict=True):
        term, is_current = _term(db, option[imp], sign, voltage)
        terms = [term]
        unsigned |= is_current
        if option.get(exp):
            term, is_current = _term(db, option[exp], -sign, voltage)
            terms.append(term)
            unsigned |= is_current
        phases[phase] = terms
    return an.Meter(option["l1"], phases, unsigned=unsigned)


def _diagnostics_parts(doc: object) -> tuple[dict[str, Any], dict[str, Any]]:
    if not isinstance(doc, dict):
        raise SystemExit("The diagnostics file is not a Phase Finder diagnostics file.")
    data = doc.get("data") if isinstance(doc.get("data"), dict) else {}
    options = doc.get("options") or data.get("options") or {}
    state = doc.get("state") or data.get("state") or data or {}
    if not isinstance(options, dict) or not isinstance(state, dict):
        raise SystemExit("The diagnostics file is not a Phase Finder diagnostics file.")
    return options, state


def _load_entities(doc: Mapping[str, Any], state: Mapping[str, Any]) -> list[str]:
    named = [
        record["entity_id"]
        for record in (state.get("loads") or {}).values()
        if isinstance(record, dict) and record.get("entity_id")
    ]
    if not named:
        named = list(doc.get("active_loads") or state.get("active_loads") or [])
    return sorted(dict.fromkeys(named))


def _to_watts(series: Any, scale: float) -> Any:
    if scale == 1.0:
        return series
    return an.Series(
        (t, None if v is None else v * scale)
        for t, v in zip(series.ts, series.values, strict=True)
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Replay Phase Finder on a recorder database.")
    parser.add_argument("database", help="Home Assistant recorder SQLite database")
    parser.add_argument("diagnostics", help="diagnostics JSON from Phase Finder")
    parser.add_argument("--min-step", type=float, help="smallest step to learn from, in watts")
    parser.add_argument("--window", type=float, help="seconds compared around a step")
    args = parser.parse_args(argv)

    doc = json.loads(Path(args.diagnostics).read_text())
    options, state = _diagnostics_parts(doc)
    loads = _load_entities(doc, state)
    voltage = float(options.get("voltage", DEFAULT_VOLTAGE))
    params = an.Params(
        min_step_w=args.min_step
        if args.min_step is not None
        else float(options.get("min_step_w", DEFAULT_MIN_STEP_W)),
        window_s=args.window
        if args.window is not None
        else float(options.get("window_s", DEFAULT_WINDOW_S)),
    )
    db = Recorder(args.database)
    try:
        meters = [_meter(db, option, voltage) for option in options.get("meters") or []]
        if not meters:
            raise SystemExit("The diagnostics file has no meters.")
        sources = set(loads)
        for meter in meters:
            sources |= meter.sources()
        data = {entity_id: db.series(entity_id) for entity_id in sorted(sources)}
        # Loads report W, kW or MW; the analysis works in watts.
        for entity_id in loads:
            unit = db.unit(entity_id)
            data[entity_id] = _to_watts(
                data[entity_id], POWER_UNITS.get(unit or "", 1.0)
            )
    finally:
        db.close()

    timestamps = [t for series in data.values() for t in (series.ts[:1] + series.ts[-1:])]
    if not timestamps:
        return 0
    first, last = min(timestamps), max(timestamps)
    counts: dict[str, int] = {}
    for meter in meters:
        counts[meter.name] = min(
            sum(len(data.get(term.source) or ()) for term in terms)
            for terms in meter.phases.values()
        )
    order = sorted(counts, key=counts.__getitem__, reverse=True)
    mappings = state.get("mappings") or {}

    for entity_id in loads:
        buckets: list[dict[str, float]] = []
        day = first // DAY_S * DAY_S
        while day <= last:
            result = an.analyse_load(
                entity_id, meters, data, params, day, day + DAY_S, mappings, order
            )
            if result.votes:
                buckets.append(result.votes)
            day += DAY_S
        moved_at = an.detect_move(buckets)
        kept = buckets[moved_at:] if moved_at is not None else buckets
        total: dict[str, float] = {}
        for bucket in kept:
            total = an.merge_votes(total, bucket)
        verdict = an.verdict(total)
        phase = verdict.phase or an.UNKNOWN
        print(
            f"{entity_id}  {phase}  confidence={verdict.confidence:.2f}  "
            f"votes={verdict.total:.0f}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
