"""The workout builder turns Claude's short step list into Garmin's DTO.

What matters is that a half-right step never reaches the watch: pace bounds in
the order Garmin expects, the primary/secondary target split, and refusals for
anything ambiguous.
"""

import pytest

from garmin_mcp.workout_builder import SpecError, build_workout, pace_to_mps, summarize

Z2 = {
    "name": "Z2 50 perc (teszt)",
    "sport": "running",
    "steps": [
        {"type": "warmup", "end": "time", "value": 300, "hr": [115, 134], "pace": ["5:45", "5:10"]},
        {"type": "interval", "end": "time", "value": 2400, "hr": [133, 143], "pace": ["4:35", "5:00"]},
        {"type": "cooldown", "end": "time", "value": 300, "hr": [110, 138]},
    ],
}


def steps(dto):
    return dto["workoutSegments"][0]["workoutSteps"]


def test_pace_conversion_and_bounds():
    assert pace_to_mps("5:00") == pytest.approx(3.333, abs=1e-3)
    with pytest.raises(SpecError):
        pace_to_mps("5.00")
    with pytest.raises(SpecError):
        pace_to_mps("1:30")


def test_z2_hr_primary_pace_secondary_slower_first():
    s = steps(build_workout(Z2))
    main = s[1]
    assert main["targetType"]["workoutTargetTypeKey"] == "heart.rate.zone"
    assert (main["targetValueOne"], main["targetValueTwo"]) == (133, 143)
    assert main["secondaryTargetType"]["workoutTargetTypeKey"] == "pace.zone"
    # Garmin wants the slower bound (fewer m/s) first, whatever order was written
    assert main["secondaryTargetValueOne"] < main["secondaryTargetValueTwo"]
    assert main["secondaryTargetValueOne"] == pytest.approx(1000 / 300, abs=1e-3)
    assert s[2]["secondaryTargetType"] is None


def test_pace_primary_for_intervals():
    spec = {"name": "Float", "sport": "running", "steps": [
        {"repeat": 4, "steps": [
            {"type": "interval", "end": "time", "value": 180, "pace": ["3:50", "3:45"], "hr": [150, 167],
             "primary": "pace"},
            {"type": "recovery", "end": "time", "value": 120, "pace": ["4:40", "4:30"]},
        ]}]}
    grp = steps(build_workout(spec))[0]
    assert grp["type"] == "RepeatGroupDTO" and grp["numberOfIterations"] == 4
    run, rec = grp["workoutSteps"]
    assert run["targetType"]["workoutTargetTypeKey"] == "pace.zone"
    assert run["secondaryTargetType"]["workoutTargetTypeKey"] == "heart.rate.zone"
    assert rec["targetType"]["workoutTargetTypeKey"] == "pace.zone"
    assert [grp["stepOrder"], run["stepOrder"], rec["stepOrder"]] == [1, 2, 3]


def test_strength_steps_lap_and_weight():
    spec = {"name": "Push", "sport": "strength", "steps": [
        {"type": "warmup", "end": "lap", "description": "LAP-ra indul"},
        {"type": "interval", "end": "reps", "value": 8,
         "exercise": {"category": "BENCH_PRESS", "name": "BARBELL_BENCH_PRESS"}, "weight_kg": 80},
        {"type": "interval", "end": "reps", "value": 12, "exercise": {"category": "FLYE", "name": None},
         "weight_kg": 36},
        {"type": "rest", "end": "time", "value": 150},
        {"type": "cooldown", "end": "lap"},
    ]}
    dto = build_workout(spec)
    s = steps(dto)
    assert dto["sportType"]["sportTypeKey"] == "strength_training"
    assert s[0]["endCondition"]["conditionTypeKey"] == "lap.button" and s[0]["endConditionValue"] is None
    assert s[1]["weightValue"] == 80 and s[1]["weightUnit"]["unitKey"] == "kilogram"
    assert s[2]["category"] == "FLYE" and s[2]["exerciseName"] is None
    assert s[1]["targetType"]["workoutTargetTypeKey"] == "no.target"
    text = "\n".join(summarize(dto))
    assert "BARBELL_BENCH_PRESS" in text and "80 kg" in text and "LAP-ig" in text


@pytest.mark.parametrize("bad", [
    {"name": "", "sport": "running", "steps": [{"type": "interval", "end": "lap"}]},
    {"name": "x", "sport": "swim", "steps": [{"type": "interval", "end": "lap"}]},
    {"name": "x", "sport": "running", "steps": []},
    {"name": "x", "sport": "running", "steps": [{"type": "jog", "end": "lap"}]},
    {"name": "x", "sport": "running", "steps": [{"type": "interval", "end": "time"}]},
    {"name": "x", "sport": "running", "steps": [{"type": "interval", "end": "lap", "hr": [150, 150]}]},
    {"name": "x", "sport": "strength", "steps": [{"type": "interval", "end": "lap", "pace": ["4:00", "5:00"]}]},
    {"name": "x", "sport": "strength", "steps": [{"type": "interval", "end": "reps", "value": 8,
                                                  "exercise": {"category": "bench press"}}]},
    {"name": "x", "sport": "running", "steps": [{"repeat": 0, "steps": [{"type": "interval", "end": "lap"}]}]},
])
def test_ambiguous_specs_are_refused(bad):
    with pytest.raises(SpecError):
        build_workout(bad)


def test_summary_shows_targets_in_human_order():
    lines = summarize(build_workout(Z2))
    assert "pulzus 133-143" in lines[1] and "tempó 4:35-5:00" in lines[1]
