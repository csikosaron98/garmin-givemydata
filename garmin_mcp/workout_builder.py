"""
Build Garmin Connect workout JSON from a small, readable step list.

Garmin's workout format is verbose and unforgiving: ids and keys must agree,
pace targets are metres per second with the slower bound first, and a step that
is half-right is silently turned into "no target" on the watch. Claude writes
the short form below; this module turns it into the exact DTO the
workout-service accepts, and refuses anything ambiguous instead of guessing.

Spec (JSON object)::

    {
      "name": "Z2 50 perc (11.28.)",          # required
      "sport": "running" | "strength",          # required
      "description": "optional text",
      "steps": [                                 # required, at least one
        {"type": "warmup", "end": "time", "value": 300,
         "hr": [115, 134], "pace": ["5:45", "5:10"], "primary": "hr",
         "description": "..."},
        {"repeat": 4, "steps": [ ...steps... ]},
        {"type": "interval", "end": "reps", "value": 8,
         "exercise": {"category": "BENCH_PRESS", "name": "BARBELL_BENCH_PRESS"},
         "weight_kg": 80},
        {"type": "rest", "end": "lap"},
        {"type": "cooldown", "end": "lap"}
      ]
    }

* ``type``: warmup, cooldown, interval, recovery, rest.
* ``end``: lap (until the LAP button), time (seconds), distance (metres), reps.
* ``hr``: [low, high] bpm.  ``pace``: two "m:ss" per-km values in any order.
  With both present, ``primary`` ("hr" or "pace", default "hr") picks which is
  the main target; the other becomes the secondary target.
"""

from __future__ import annotations

import re
from typing import Any

SPORTS = {
    "running": {"sportTypeId": 1, "sportTypeKey": "running"},
    "strength": {"sportTypeId": 5, "sportTypeKey": "strength_training"},
}
STEP_TYPES = {
    "warmup": (1, "warmup"),
    "cooldown": (2, "cooldown"),
    "interval": (3, "interval"),
    "recovery": (4, "recovery"),
    "rest": (5, "rest"),
}
END_CONDITIONS = {
    "lap": (1, "lap.button"),
    "time": (2, "time"),
    "distance": (3, "distance"),
    "reps": (10, "reps"),
}
TARGET_HR = {"workoutTargetTypeId": 4, "workoutTargetTypeKey": "heart.rate.zone"}
TARGET_PACE = {"workoutTargetTypeId": 6, "workoutTargetTypeKey": "pace.zone"}
TARGET_NONE = {"workoutTargetTypeId": 1, "workoutTargetTypeKey": "no.target"}
KG = {"unitId": 8, "unitKey": "kilogram", "factor": 1000}
METER = {"unitId": 1, "unitKey": "meter", "factor": 100}
_NAME_RE = re.compile(r"^[A-Z0-9_]{2,80}$")
MAX_STEPS = 120


class SpecError(ValueError):
    """The spec is not a workout this module can build without guessing."""


def pace_to_mps(pace: str) -> float:
    """'4:35' (min/km) -> metres per second."""
    if not isinstance(pace, str) or not re.fullmatch(r"\d{1,2}:[0-5]\d", pace.strip()):
        raise SpecError(f"pace must look like '4:35' (min:sec per km), got {pace!r}")
    m, s = pace.strip().split(":")
    sec = int(m) * 60 + int(s)
    if not 150 <= sec <= 900:
        raise SpecError(f"pace {pace} is outside 2:30–15:00 per km")
    return round(1000.0 / sec, 3)


def _hr(rng: Any) -> tuple[int, int]:
    if not (isinstance(rng, (list, tuple)) and len(rng) == 2):
        raise SpecError(f"hr must be [low, high], got {rng!r}")
    lo, hi = sorted(int(x) for x in rng)
    if lo < 60 or hi > 220 or lo == hi:
        raise SpecError(f"hr range {lo}-{hi} is not plausible")
    return lo, hi


def _pace(rng: Any) -> tuple[float, float]:
    if not (isinstance(rng, (list, tuple)) and len(rng) == 2):
        raise SpecError(f"pace must be two 'm:ss' values, got {rng!r}")
    a, b = sorted(pace_to_mps(x) for x in rng)  # slower (smaller m/s) first
    if a == b:
        raise SpecError("pace range needs two different values")
    return a, b


def _targets(step: dict, sport: str) -> dict:
    hr = _hr(step["hr"]) if step.get("hr") is not None else None
    pace = _pace(step["pace"]) if step.get("pace") is not None else None
    if sport != "running" and (hr or pace):
        if pace:
            raise SpecError("pace targets only make sense in a running workout")
    primary = step.get("primary", "hr" if hr else "pace")
    if primary not in ("hr", "pace"):
        raise SpecError(f"primary must be 'hr' or 'pace', got {primary!r}")
    first, second = (hr, pace) if primary == "hr" else (pace, hr)
    first_type, second_type = (TARGET_HR, TARGET_PACE) if primary == "hr" else (TARGET_PACE, TARGET_HR)
    if first is None and second is not None:  # only the non-primary one was given
        first, first_type, second = second, second_type, None
    out = {
        "targetType": dict(first_type) if first else dict(TARGET_NONE),
        "targetValueOne": first[0] if first else None,
        "targetValueTwo": first[1] if first else None,
        "secondaryTargetType": dict(second_type) if second else None,
        "secondaryTargetValueOne": second[0] if second else None,
        "secondaryTargetValueTwo": second[1] if second else None,
    }
    return out


class _Counter:
    def __init__(self):
        self.n = 0

    def next(self) -> int:
        self.n += 1
        if self.n > MAX_STEPS:
            raise SpecError(f"more than {MAX_STEPS} steps")
        return self.n


def _step(step: dict, sport: str, order: _Counter) -> dict:
    if not isinstance(step, dict):
        raise SpecError(f"each step must be an object, got {step!r}")
    if "repeat" in step:
        n = step["repeat"]
        if not isinstance(n, int) or not 1 <= n <= 50:
            raise SpecError(f"repeat must be an integer 1-50, got {n!r}")
        children = step.get("steps")
        if not isinstance(children, list) or not children:
            raise SpecError("a repeat needs a non-empty 'steps' list")
        my_order = order.next()
        return {
            "type": "RepeatGroupDTO",
            "stepOrder": my_order,
            "stepType": {"stepTypeId": 6, "stepTypeKey": "repeat"},
            "numberOfIterations": n,
            "smartRepeat": False,
            "endCondition": {"conditionTypeId": 7, "conditionTypeKey": "iterations"},
            "endConditionValue": float(n),
            "workoutSteps": [_step(c, sport, order) for c in children],
        }
    stype = step.get("type")
    if stype not in STEP_TYPES:
        raise SpecError(f"step type must be one of {sorted(STEP_TYPES)}, got {stype!r}")
    end = step.get("end", "lap")
    if end not in END_CONDITIONS:
        raise SpecError(f"end must be one of {sorted(END_CONDITIONS)}, got {end!r}")
    value = step.get("value")
    if end == "lap":
        value = None
    else:
        if not isinstance(value, (int, float)) or value <= 0:
            raise SpecError(f"a '{end}' step needs a positive value, got {value!r}")
        if end == "time" and value > 6 * 3600:
            raise SpecError("a timed step longer than 6 hours is not plausible")
        if end == "reps" and value > 500:
            raise SpecError("more than 500 reps is not plausible")
    ex = step.get("exercise")
    weight = step.get("weight_kg")
    if ex is not None:
        if not isinstance(ex, dict) or not _NAME_RE.match(str(ex.get("category", ""))):
            raise SpecError(f"exercise needs an UPPER_SNAKE 'category', got {ex!r}")
        if ex.get("name") is not None and not _NAME_RE.match(str(ex["name"])):
            raise SpecError(f"exercise name must be UPPER_SNAKE or null, got {ex.get('name')!r}")
    if weight is not None:
        if not isinstance(weight, (int, float)) or not 0 < weight <= 400:
            raise SpecError(f"weight_kg must be 0-400, got {weight!r}")
    desc = step.get("description")
    if desc is not None and (not isinstance(desc, str) or len(desc) > 512):
        raise SpecError("description must be text up to 512 characters")
    out = {
        "type": "ExecutableStepDTO",
        "stepOrder": order.next(),
        "stepType": {"stepTypeId": STEP_TYPES[stype][0], "stepTypeKey": STEP_TYPES[stype][1]},
        "description": desc,
        "endCondition": {"conditionTypeId": END_CONDITIONS[end][0], "conditionTypeKey": END_CONDITIONS[end][1]},
        "endConditionValue": float(value) if value is not None else None,
        "preferredEndConditionUnit": dict(METER) if end == "distance" else None,
        "category": ex["category"] if ex else None,
        "exerciseName": ex.get("name") if ex else None,
        "weightValue": float(weight) if weight is not None else None,
        "weightUnit": dict(KG) if weight is not None else None,
    }
    out.update(_targets(step, sport))
    return out


def build_workout(spec: dict) -> dict:
    """Turn a spec (see module docstring) into a workout-service DTO."""
    if not isinstance(spec, dict):
        raise SpecError("spec must be a JSON object")
    name = spec.get("name")
    if not isinstance(name, str) or not name.strip() or len(name) > 80:
        raise SpecError("name is required (up to 80 characters)")
    sport = spec.get("sport")
    if sport not in SPORTS:
        raise SpecError(f"sport must be one of {sorted(SPORTS)}, got {sport!r}")
    steps = spec.get("steps")
    if not isinstance(steps, list) or not steps:
        raise SpecError("steps must be a non-empty list")
    desc = spec.get("description")
    if desc is not None and (not isinstance(desc, str) or len(desc) > 1024):
        raise SpecError("description must be text up to 1024 characters")
    order = _Counter()
    built = [_step(s, sport, order) for s in steps]
    return {
        "workoutName": name.strip(),
        "description": desc,
        "sportType": dict(SPORTS[sport]),
        "workoutSegments": [
            {"segmentOrder": 1, "sportType": dict(SPORTS[sport]), "workoutSteps": built}
        ],
    }


def summarize(dto: dict) -> list[str]:
    """One line per executable step — what the watch will show, for a dry run."""
    lines: list[str] = []

    def walk(steps, indent=""):
        for s in steps:
            if s["type"] == "RepeatGroupDTO":
                lines.append(f"{indent}{s['numberOfIterations']}× ismétlés:")
                walk(s["workoutSteps"], indent + "  ")
                continue
            end = s["endCondition"]["conditionTypeKey"]
            v = s["endConditionValue"]
            if end == "lap.button":
                what = "LAP-ig"
            elif end == "time":
                what = f"{int(v) // 60}:{int(v) % 60:02d}"
            elif end == "distance":
                what = f"{int(v)} m"
            else:
                what = f"{int(v)} ism."
            parts = [s["stepType"]["stepTypeKey"], what]
            if s.get("exerciseName") or s.get("category"):
                parts.append(s.get("exerciseName") or s["category"])
            if s.get("weightValue"):
                parts.append(f"{s['weightValue']:g} kg")
            tt = s["targetType"]["workoutTargetTypeKey"]
            if tt == "heart.rate.zone":
                parts.append(f"pulzus {s['targetValueOne']:g}-{s['targetValueTwo']:g}")
            elif tt == "pace.zone":
                parts.append(f"tempó {_mps_to_pace(s['targetValueTwo'])}-{_mps_to_pace(s['targetValueOne'])}")
            st = s.get("secondaryTargetType")
            if st:
                if st["workoutTargetTypeKey"] == "pace.zone":
                    parts.append(f"(2.: tempó {_mps_to_pace(s['secondaryTargetValueTwo'])}-{_mps_to_pace(s['secondaryTargetValueOne'])})")
                else:
                    parts.append(f"(2.: pulzus {s['secondaryTargetValueOne']:g}-{s['secondaryTargetValueTwo']:g})")
            lines.append(indent + " · ".join(parts))

    walk(dto["workoutSegments"][0]["workoutSteps"])
    return lines


def _mps_to_pace(mps: float) -> str:
    sec = round(1000 / mps)
    return f"{sec // 60}:{sec % 60:02d}"
