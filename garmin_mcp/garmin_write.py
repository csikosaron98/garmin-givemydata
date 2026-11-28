"""
Write access to Garmin Connect: workouts, their calendar, and an activity's sets.

Everything else this server does is read-only. Writes reach Áron's real Garmin
account, so this module is deliberately narrow:

* It is off unless ``GARMIN_WRITE_ENABLED=1`` is set (``.env`` or environment).
  The HTTP deployment must also sit behind a secret path (see run_mcp_http.py):
  an unauthenticated public endpoint must never be able to change the account.
* Only five operations exist, each hitting one known Garmin endpoint. There is
  no generic "send any request" tool.
* Every job runs in the background (the browser takes 20–60 s to start, longer
  than MCP clients wait), one at a time, and records exactly what Garmin
  answered, refusals included.
"""

from __future__ import annotations

import concurrent.futures
import logging
import os
import threading
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .workout_builder import SpecError, build_workout, summarize

log = logging.getLogger(__name__)

PROJECT_DIR = Path(__file__).parent.parent
# Exists while a write job runs, so the auto-deploy timer never restarts the server mid-write.
BUSY_MARKER = PROJECT_DIR / ".garmin_write_running"
JOB_TIMEOUT_SEC = 600
MAX_JOBS_KEPT = 20

_jobs: dict[str, dict] = {}
_job_order: list[str] = []
_jobs_lock = threading.Lock()
_run_lock = threading.Lock()  # one write job at a time in this process


def _load_env() -> None:
    env_file = PROJECT_DIR / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                os.environ.setdefault(key.strip(), value.strip())


def write_enabled() -> bool:
    _load_env()
    return os.environ.get("GARMIN_WRITE_ENABLED", "").strip().lower() in ("1", "true", "yes", "on")


def _make_client():
    from garmin_client import GarminClient

    _load_env()
    email = os.environ.get("GARMIN_EMAIL", "")
    password = os.environ.get("GARMIN_PASSWORD", "")
    if not email or not password:
        raise RuntimeError("Garmin credentials are not configured on the server")
    os.chdir(str(PROJECT_DIR))
    return GarminClient(
        email=email,
        password=password,
        profile_dir=PROJECT_DIR / "browser_profile",
        headless=True,
        session_file=PROJECT_DIR / "garmin_session.json",
    )


# ── Validation helpers ─────────────────────────────────────────────────────


def _check_date(d: str) -> str:
    try:
        return date.fromisoformat(d).isoformat()
    except (TypeError, ValueError):
        raise SpecError(f"date must be YYYY-MM-DD, got {d!r}")


def _check_id(v: Any, what: str) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise SpecError(f"{what} must be a number, got {v!r}")
    if n <= 0:
        raise SpecError(f"{what} must be positive")
    return n


def _ok(res: dict) -> bool:
    return isinstance(res.get("status"), int) and 200 <= res["status"] < 300


def _garmin_error(res: dict) -> dict:
    data = res.get("data")
    msg = data.get("message") if isinstance(data, dict) else data
    return {"status": "error", "http_status": res.get("status"), "garmin_message": msg}


# ── Operations (pure given a logged-in client; unit-tested with a fake) ─────


def op_push_workout(client, dto: dict, schedule_date: str | None) -> dict:
    res = client.api_send("POST", "/gc-api/workout-service/workout", dto)
    if not _ok(res) or not isinstance(res.get("data"), dict) or not res["data"].get("workoutId"):
        return _garmin_error(res)
    wid = res["data"]["workoutId"]
    out = {"status": "ok", "workout_id": wid, "workout_name": res["data"].get("workoutName")}
    if schedule_date:
        sch = client.api_send("POST", f"/gc-api/workout-service/schedule/{wid}", {"date": schedule_date})
        if _ok(sch):
            out["scheduled"] = schedule_date
            if isinstance(sch.get("data"), dict):
                out["schedule_id"] = sch["data"].get("workoutScheduleId")
        else:
            out["status"] = "partial"
            out["schedule_error"] = _garmin_error(sch)
    return out


def op_schedule(client, workout_id: int, schedule_date: str) -> dict:
    res = client.api_send("POST", f"/gc-api/workout-service/schedule/{workout_id}", {"date": schedule_date})
    if not _ok(res):
        return _garmin_error(res)
    sid = res["data"].get("workoutScheduleId") if isinstance(res.get("data"), dict) else None
    return {"status": "ok", "workout_id": workout_id, "scheduled": schedule_date, "schedule_id": sid}


def list_scheduled(client, on_date: str) -> list[dict]:
    """Workouts on the Garmin calendar for one day (the calendar API is monthly, months 0-based)."""
    d = date.fromisoformat(on_date)
    cal = client.api_fetch(f"/gc-api/calendar-service/year/{d.year}/month/{d.month - 1}") or {}
    items = cal.get("calendarItems", []) if isinstance(cal, dict) else []
    return [
        {"schedule_id": it.get("id"), "workout_id": it.get("workoutId"), "title": it.get("title"), "date": it.get("date")}
        for it in items
        if it.get("itemType") == "workout" and it.get("date") == on_date
    ]


def op_unschedule(client, on_date: str, workout_id: int | None, schedule_id: int | None) -> dict:
    found = list_scheduled(client, on_date)
    targets = [
        f for f in found
        if (schedule_id and f["schedule_id"] == schedule_id) or (workout_id and f["workout_id"] == workout_id)
        or (not schedule_id and not workout_id)
    ]
    if not targets:
        return {"status": "not_found", "date": on_date, "scheduled_that_day": found}
    removed, errors = [], []
    for t in targets:
        res = client.api_send("DELETE", f"/gc-api/workout-service/schedule/{t['schedule_id']}")
        (removed if _ok(res) else errors).append(t if _ok(res) else {**t, **_garmin_error(res)})
    return {"status": "ok" if not errors else "partial", "removed": removed, "errors": errors}


def op_delete_workout(client, workout_id: int) -> dict:
    res = client.api_send("DELETE", f"/gc-api/workout-service/workout/{workout_id}")
    return {"status": "ok", "deleted_workout_id": workout_id} if _ok(res) else _garmin_error(res)


def apply_set_edits(sets: list[dict], edits: list[dict]) -> list[dict]:
    """Apply edits to Garmin exerciseSets in place-safe fashion; raises SpecError on a bad edit."""
    out = [dict(s) for s in sets]
    for e in edits:
        if not isinstance(e, dict):
            raise SpecError(f"each edit must be an object, got {e!r}")
        i = e.get("index")
        if not isinstance(i, int) or not 0 <= i < len(out):
            raise SpecError(f"edit index {i!r} is outside 0..{len(out) - 1}")
        s = out[i]
        if e.get("to_rest"):
            s.update(setType="REST", exercises=[], repetitionCount=None, weight=None)
            continue
        if e.get("to_active") or s.get("setType") == "REST" and ("category" in e or "reps" in e):
            s["setType"] = "ACTIVE"
        if "category" in e:
            cat = e["category"]
            if not isinstance(cat, str) or not cat.replace("_", "").isalnum() or not cat.isupper():
                raise SpecError(f"category must be UPPER_SNAKE, got {cat!r}")
            name = e.get("name")
            if name is not None and (not isinstance(name, str) or not name.replace("_", "").isalnum()):
                raise SpecError(f"name must be UPPER_SNAKE or null, got {name!r}")
            s["exercises"] = [{"category": cat, "name": name, "probability": 100}]
        if "reps" in e:
            r = e["reps"]
            if r is not None and (not isinstance(r, int) or not 0 <= r <= 500):
                raise SpecError(f"reps must be 0-500 or null, got {r!r}")
            s["repetitionCount"] = r
        if "weight_kg" in e:
            w = e["weight_kg"]
            if w is not None and (not isinstance(w, (int, float)) or not 0 <= w <= 400):
                raise SpecError(f"weight_kg must be 0-400 or null, got {w!r}")
            s["weight"] = None if w is None else round(w * 1000)
    return out


def op_edit_sets(client, activity_id: int, edits: list[dict] | None) -> dict:
    path = f"/gc-api/activity-service/activity/{activity_id}/exerciseSets"
    cur = client.api_fetch(path)
    if not isinstance(cur, dict) or not isinstance(cur.get("exerciseSets"), list):
        return {"status": "error", "garmin_message": "could not read the activity's sets (not a strength activity?)"}
    sets = cur["exerciseSets"]
    if not edits:  # read-only view, so the caller can pick indexes
        return {"status": "ok", "activity_id": activity_id, "sets": _set_view(sets)}
    new = apply_set_edits(sets, edits)
    res = client.api_send("PUT", path, {"activityId": activity_id, "exerciseSets": new})
    if not _ok(res):
        return _garmin_error(res)
    after = client.api_fetch(path) or {}
    return {"status": "ok", "activity_id": activity_id, "sets": _set_view(after.get("exerciseSets") or new)}


def _set_view(sets: list[dict]) -> list[dict]:
    view = []
    for i, s in enumerate(sets):
        ex = (s.get("exercises") or [{}])[0] or {}
        view.append({
            "index": i, "type": s.get("setType"), "duration_s": round(s.get("duration") or 0),
            "category": ex.get("category"), "name": ex.get("name"), "reps": s.get("repetitionCount"),
            "weight_kg": None if s.get("weight") is None else s["weight"] / 1000,
        })
    return view


# ── Job runner ──────────────────────────────────────────────────────────────


def _record(job: dict) -> None:
    with _jobs_lock:
        _jobs[job["job_id"]] = job
        _job_order.append(job["job_id"])
        while len(_job_order) > MAX_JOBS_KEPT:
            _jobs.pop(_job_order.pop(0), None)


def _mark_busy(on: bool) -> None:
    try:
        if on:
            BUSY_MARKER.write_text(datetime.now(timezone.utc).isoformat())
        else:
            BUSY_MARKER.unlink(missing_ok=True)
    except OSError:
        pass  # the marker is a courtesy to the deployer, never a reason to fail a write


def start_job(kind: str, summary: Any, fn: Callable[[Any], dict],
              client_factory: Callable[[], Any] = None) -> dict:
    """Run ``fn(client)`` in the background with a logged-in client; return the job record."""
    if not write_enabled():
        return {"status": "disabled",
                "message": "Writing to Garmin is turned off on this server (GARMIN_WRITE_ENABLED is not set)."}
    if not _run_lock.acquire(blocking=False):
        running = [j for j in _jobs.values() if j["state"] == "running"]
        return {"status": "busy", "message": "Another Garmin write is running; check garmin_write_status.",
                "running": running[:1]}
    job = {"job_id": uuid.uuid4().hex[:10], "kind": kind, "state": "running", "summary": summary,
           "started_at": datetime.now(timezone.utc).isoformat(), "finished_at": None, "result": None}
    _record(job)
    factory = client_factory or _make_client

    def _work():
        client = factory()
        try:
            if not client.login():
                return {"status": "error", "garmin_message": "Garmin login failed"}
            return fn(client)
        finally:
            client.close()

    def _bg():
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        _mark_busy(True)
        try:
            fut = pool.submit(_work)
            try:
                job["result"] = fut.result(timeout=JOB_TIMEOUT_SEC)
            except concurrent.futures.TimeoutError:
                job["result"] = {"status": "error", "garmin_message": f"timed out after {JOB_TIMEOUT_SEC}s"}
        except Exception as exc:  # noqa: BLE001 — report, never crash the server
            log.exception("garmin write job failed")
            job["result"] = {"status": "error", "garmin_message": str(exc)[:500]}
        finally:
            pool.shutdown(wait=False)
            job["state"] = "done"
            job["finished_at"] = datetime.now(timezone.utc).isoformat()
            _mark_busy(False)
            _run_lock.release()

    try:
        threading.Thread(target=_bg, daemon=True, name=f"garmin-write-{job['job_id']}").start()
    except RuntimeError:
        job.update(state="done", result={"status": "error", "garmin_message": "could not start a thread"})
        _run_lock.release()
    return {"status": "started", "job_id": job["job_id"], "kind": kind, "summary": summary}


def job_status(job_id: str = "") -> dict:
    with _jobs_lock:
        if job_id:
            j = _jobs.get(job_id)
            return dict(j) if j else {"status": "unknown_job", "job_id": job_id}
        return {"jobs": [dict(_jobs[i]) for i in reversed(_job_order) if i in _jobs][:5]}


# ── Entry points used by the MCP tools ──────────────────────────────────────


def push_workout(spec: dict, schedule_date: str = "", dry_run: bool = False, client_factory=None) -> dict:
    dto = build_workout(spec)
    sd = _check_date(schedule_date) if schedule_date else None
    preview = {"name": dto["workoutName"], "sport": dto["sportType"]["sportTypeKey"],
               "schedule_date": sd, "steps": summarize(dto)}
    if dry_run:
        return {"status": "dry_run", **preview}
    return start_job("push_workout", preview, lambda c: op_push_workout(c, dto, sd), client_factory)


def schedule(workout_id, schedule_date: str, client_factory=None) -> dict:
    wid, sd = _check_id(workout_id, "workout_id"), _check_date(schedule_date)
    return start_job("schedule", {"workout_id": wid, "date": sd}, lambda c: op_schedule(c, wid, sd), client_factory)


def unschedule(on_date: str, workout_id=None, schedule_id=None, client_factory=None) -> dict:
    d = _check_date(on_date)
    wid = _check_id(workout_id, "workout_id") if workout_id else None
    sid = _check_id(schedule_id, "schedule_id") if schedule_id else None
    return start_job("unschedule", {"date": d, "workout_id": wid, "schedule_id": sid},
                     lambda c: op_unschedule(c, d, wid, sid), client_factory)


def delete_workout(workout_id, client_factory=None) -> dict:
    wid = _check_id(workout_id, "workout_id")
    return start_job("delete_workout", {"workout_id": wid}, lambda c: op_delete_workout(c, wid), client_factory)


def edit_sets(activity_id, edits: list | None, client_factory=None) -> dict:
    aid = _check_id(activity_id, "activity_id")
    if edits is not None:
        if not isinstance(edits, list) or len(edits) > 100:
            raise SpecError("edits must be a list of at most 100 objects")
        # Validate every edit's shape before starting a browser (indexes are checked again on the real sets).
        apply_set_edits([{} for _ in range(501)], edits)
    return start_job("edit_sets", {"activity_id": aid, "edits": len(edits or [])},
                     lambda c: op_edit_sets(c, aid, edits), client_factory)
