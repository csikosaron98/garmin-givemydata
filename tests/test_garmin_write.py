"""Garmin write tools: off by default, narrow, and honest about refusals.

A fake client stands in for the browser, so these tests pin the requests the
server would send and how it reports Garmin's answers, without touching the
real account.
"""

import json
import time

import pytest

from garmin_mcp import garmin_write as gw
from garmin_mcp import server as S


class FakeClient:
    def __init__(self, responses=None, calendar=None, sets=None):
        self.sent = []
        self.responses = list(responses or [])
        self.calendar = calendar or {}
        self.sets = sets
        self.closed = False

    def login(self):
        return True

    def close(self):
        self.closed = True

    def api_send(self, method, path, body=None):
        self.sent.append((method, path, body))
        return self.responses.pop(0) if self.responses else {"status": 204, "data": None}

    def api_fetch(self, path):
        if "calendar-service" in path:
            return self.calendar
        if "exerciseSets" in path:
            return {"exerciseSets": self.sets}
        return None


SPEC = {"name": "Teszt", "sport": "running",
        "steps": [{"type": "interval", "end": "time", "value": 600, "hr": [133, 145]}]}


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setenv("GARMIN_WRITE_ENABLED", "1")
    monkeypatch.setattr(gw, "_load_env", lambda: None)


def wait(job_id, timeout=5):
    t = time.time()
    while time.time() - t < timeout:
        st = gw.job_status(job_id)
        if st.get("state") == "done":
            return st
        time.sleep(0.02)
    raise AssertionError("job did not finish")


def test_disabled_by_default(monkeypatch):
    monkeypatch.delenv("GARMIN_WRITE_ENABLED", raising=False)
    monkeypatch.setattr(gw, "_load_env", lambda: None)
    out = json.loads(S.garmin_workout_push(SPEC, schedule_date="2026-12-01"))
    assert out["status"] == "disabled"


def test_dry_run_never_starts_a_browser(monkeypatch):
    monkeypatch.delenv("GARMIN_WRITE_ENABLED", raising=False)
    monkeypatch.setattr(gw, "_make_client", lambda: (_ for _ in ()).throw(AssertionError("no browser")))
    out = json.loads(S.garmin_workout_push(SPEC, dry_run=True))
    assert out["status"] == "dry_run" and out["steps"]


def test_invalid_spec_is_reported_not_raised():
    out = json.loads(S.garmin_workout_push({"name": "x", "sport": "running", "steps": []}))
    assert out["status"] == "invalid"


def test_push_creates_then_schedules(enabled):
    fake = FakeClient([{"status": 200, "data": {"workoutId": 111, "workoutName": "Teszt"}},
                       {"status": 200, "data": {"workoutScheduleId": 999}}])
    started = gw.push_workout(SPEC, schedule_date="2026-12-01", client_factory=lambda: fake)
    res = wait(started["job_id"])["result"]
    assert res == {"status": "ok", "workout_id": 111, "workout_name": "Teszt", "scheduled": "2026-12-01",
                   "schedule_id": 999}
    assert fake.sent[0][:2] == ("POST", "/gc-api/workout-service/workout")
    assert fake.sent[1] == ("POST", "/gc-api/workout-service/schedule/111", {"date": "2026-12-01"})
    assert fake.closed


def test_garmin_refusal_is_reported(enabled):
    fake = FakeClient([{"status": 400, "data": {"message": "Invalid Sub-Category"}}])
    started = gw.push_workout(SPEC, client_factory=lambda: fake)
    res = wait(started["job_id"])["result"]
    assert res["status"] == "error" and res["http_status"] == 400 and "Sub-Category" in res["garmin_message"]


def test_one_job_at_a_time(enabled):
    import threading
    gate = threading.Event()

    class Slow(FakeClient):
        def login(self):
            gate.wait(2)
            return True

    first = gw.push_workout(SPEC, client_factory=lambda: Slow([{"status": 200, "data": {"workoutId": 1}}]))
    second = gw.push_workout(SPEC, client_factory=lambda: FakeClient())
    assert second["status"] == "busy"
    gate.set()
    wait(first["job_id"])


def test_unschedule_matches_by_date_and_workout(enabled):
    cal = {"calendarItems": [
        {"itemType": "workout", "date": "2026-12-01", "id": 5, "workoutId": 111, "title": "A"},
        {"itemType": "workout", "date": "2026-12-01", "id": 6, "workoutId": 222, "title": "B"},
        {"itemType": "activity", "date": "2026-12-01", "id": 7},
    ]}
    fake = FakeClient(calendar=cal)
    res = wait(gw.unschedule("2026-12-01", workout_id=222, client_factory=lambda: fake)["job_id"])["result"]
    assert [r["schedule_id"] for r in res["removed"]] == [6]
    assert fake.sent == [("DELETE", "/gc-api/workout-service/schedule/6", None)]


def test_set_edits_change_only_what_was_asked():
    sets = [
        {"setType": "ACTIVE", "exercises": [{"category": "BENCH_PRESS", "name": "X"}], "repetitionCount": 8,
         "weight": 80000},
        {"setType": "REST", "exercises": [], "repetitionCount": None, "weight": None},
        {"setType": "ACTIVE", "exercises": [{"category": "HIP_RAISE", "name": "Y"}], "repetitionCount": 21,
         "weight": None},
    ]
    new = gw.apply_set_edits(sets, [
        {"index": 1, "to_active": True, "category": "HYPEREXTENSION", "name": None, "reps": 12, "weight_kg": 5},
        {"index": 2, "to_rest": True},
    ])
    assert new[0] == sets[0]
    assert new[1]["setType"] == "ACTIVE" and new[1]["weight"] == 5000 and new[1]["repetitionCount"] == 12
    assert new[1]["exercises"][0] == {"category": "HYPEREXTENSION", "name": None, "probability": 100}
    assert new[2]["setType"] == "REST" and new[2]["exercises"] == []
    assert sets[1]["setType"] == "REST"  # input untouched


@pytest.mark.parametrize("edit", [
    {"index": 99}, {"index": 0, "category": "bench"}, {"index": 0, "reps": -1}, {"index": 0, "weight_kg": 900},
])
def test_bad_set_edits_are_refused(edit):
    with pytest.raises(gw.SpecError):
        gw.apply_set_edits([{"setType": "ACTIVE"}], [edit])


def test_edit_sets_puts_full_list(enabled):
    sets = [{"setType": "ACTIVE", "exercises": [{"category": "ROW", "name": None}], "repetitionCount": 10,
             "weight": 50000, "duration": 40}]
    fake = FakeClient(sets=sets)
    res = wait(gw.edit_sets(123, [{"index": 0, "weight_kg": 52.5}], client_factory=lambda: fake)["job_id"])
    method, path, body = fake.sent[0]
    assert (method, path) == ("PUT", "/gc-api/activity-service/activity/123/exerciseSets")
    assert body["activityId"] == 123 and body["exerciseSets"][0]["weight"] == 52500
    assert res["result"]["status"] == "ok"


def test_busy_marker_exists_only_while_a_write_runs(enabled, monkeypatch, tmp_path):
    import threading
    marker = tmp_path / ".garmin_write_running"
    monkeypatch.setattr(gw, "BUSY_MARKER", marker)
    gate = threading.Event()

    class Slow(FakeClient):
        def login(self):
            gate.wait(2)
            return True

    job = gw.push_workout(SPEC, client_factory=lambda: Slow([{"status": 200, "data": {"workoutId": 1}}]))
    t = time.time()
    while not marker.exists() and time.time() - t < 2:
        time.sleep(0.01)
    assert marker.exists()  # the auto-deployer must see it and wait
    gate.set()
    wait(job["job_id"])
    assert not marker.exists()
