from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone

from .config import get_system_config, settings
from .db import Database
from .geo import (
    estimate_arrival_seconds,
    estimate_intensity,
    haversine_km,
    intensity_text,
    parse_dt,
    wave_status,
)
from .models import Decision, EarthquakeEvent, utc_now
from .push import dispatch_push

LOGGER = logging.getLogger(__name__)
MAX_SCHEDULED_ARRIVAL_SECONDS = 1800
GLOBAL_LOCAL_MAX_DISTANCE_KM = 1000
FAR_FIELD_SOURCES = {"emsc_global", "jma_eew"}
PUSH_RETRY_DELAYS = (0, 2, 5)
PENDING_PUSH_MAX_AGE_SECONDS = 600
BACKGROUND_TASKS: set[asyncio.Task] = set()
ARRIVAL_TASKS: dict[tuple[str, int], asyncio.Task] = {}


def is_global_local_distance(distance_km: float, device: dict) -> bool:
    return distance_km <= GLOBAL_LOCAL_MAX_DISTANCE_KM


def is_far_field_event(event: EarthquakeEvent, distance_km: float, device: dict) -> bool:
    return not is_global_local_distance(distance_km, device)


def is_jma_forecast_only(event: EarthquakeEvent) -> bool:
    if event.source != "jma_eew":
        return False
    return event.raw.get("isWarn") is False


async def _dispatch_and_update_push(db: Database, push_id: int, device: dict, event: EarthquakeEvent, decision: Decision) -> None:
    result = None
    for delay in PUSH_RETRY_DELAYS:
        if delay:
            await asyncio.sleep(delay)
        try:
            result = await dispatch_push(device, event, decision)
        except Exception as exc:
            result = {
                "channel": device.get("push_type", "bark"),
                "ok": False,
                "status_code": None,
                "latency_ms": 0,
                "message": f"dispatch failed: {type(exc).__name__}",
            }
        if result["ok"]:
            break
    assert result is not None
    if not result["ok"]:
        LOGGER.error("Background push task failed after %s attempts", len(PUSH_RETRY_DELAYS))
    db.execute(
        """
        UPDATE pushes
        SET channel = ?, ok = ?, status_code = ?, latency_ms = ?, message = ?
        WHERE id = ?
        """,
        (
            result["channel"],
            int(result["ok"]),
            result["status_code"],
            result["latency_ms"],
            result["message"],
            push_id,
        ),
    )


def _track_task(task: asyncio.Task) -> asyncio.Task:
    BACKGROUND_TASKS.add(task)

    def _done(done: asyncio.Task) -> None:
        BACKGROUND_TASKS.discard(done)
        try:
            done.result()
        except asyncio.CancelledError:
            return
        except Exception:
            LOGGER.exception("Background push task failed")

    task.add_done_callback(_done)
    return task


def _create_background_task(coro) -> asyncio.Task:
    return _track_task(asyncio.create_task(coro))


def _insert_pending_push(db: Database, event_id: str, device: dict, phase: str) -> int:
    cur = db.execute(
        """
        INSERT INTO pushes
        (event_id, device_id, push_phase, channel, ok, status_code, latency_ms, message, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            event_id,
            device["id"],
            phase,
            device["push_type"],
            0,
            None,
            0,
            "pending",
            utc_now(),
        ),
    )
    return int(cur.lastrowid)


def _insert_pending_push_conn(conn, event_id: str, device: dict, phase: str) -> int:
    cur = conn.execute(
        """
        INSERT INTO pushes
        (event_id, device_id, push_phase, channel, ok, status_code, latency_ms, message, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            event_id,
            device["id"],
            phase,
            device["push_type"],
            0,
            None,
            0,
            "pending",
            utc_now(),
        ),
    )
    return int(cur.lastrowid)


def _has_push(db: Database, event_id: str, device_id: int, phase: str) -> bool:
    return bool(
        db.one(
            "SELECT id FROM pushes WHERE event_id = ? AND device_id = ? AND push_phase = ? LIMIT 1",
            (event_id, device_id, phase),
        )
    )


def _has_push_conn(conn, event_id: str, device_id: int, phase: str) -> bool:
    return bool(
        conn.execute(
            "SELECT id FROM pushes WHERE event_id = ? AND device_id = ? AND push_phase = ? LIMIT 1",
            (event_id, device_id, phase),
        ).fetchone()
    )


def _already_notified_by_other_source(conn, event: EarthquakeEvent, device_id: int) -> bool:
    if event.test:
        return False
    rows = conn.execute(
        """
        SELECT DISTINCT e.origin_time, e.latitude, e.longitude, e.magnitude
        FROM events e JOIN pushes p ON p.event_id = e.event_id
        WHERE e.test = 0 AND e.source != ? AND e.event_id != ?
          AND p.device_id = ? AND (p.ok = 1 OR p.message = 'pending')
          AND ABS(julianday(e.origin_time) - julianday(?)) <= 30.0 / 86400
        """,
        (event.source, event.event_id, device_id, event.origin_time),
    ).fetchall()
    for row in rows:
        if abs((parse_dt(event.origin_time) - parse_dt(row["origin_time"])).total_seconds()) > 30:
            continue
        if abs(event.magnitude - row["magnitude"]) > 1:
            continue
        if haversine_km(event.latitude, event.longitude, row["latitude"], row["longitude"]) <= 30:
            return True
    return False


def cancel_arrival_push(event_id: str, device_id: int) -> bool:
    task = ARRIVAL_TASKS.pop((event_id, int(device_id)), None)
    if not task or task.done():
        return False
    task.cancel()
    return True


def cancel_device_arrival_pushes(device_id: int) -> int:
    keys = [key for key in ARRIVAL_TASKS if key[1] == int(device_id)]
    return sum(cancel_arrival_push(event_id, current_device_id) for event_id, current_device_id in keys)


def cancel_all_arrival_pushes() -> int:
    keys = list(ARRIVAL_TASKS)
    return sum(cancel_arrival_push(event_id, device_id) for event_id, device_id in keys)


def _should_schedule_arrival(event: EarthquakeEvent, decision: Decision) -> bool:
    if decision.distance_km > GLOBAL_LOCAL_MAX_DISTANCE_KM and event.magnitude >= get_system_config()["global_min_magnitude"]:
        return False
    return 1 <= decision.arrival_seconds <= MAX_SCHEDULED_ARRIVAL_SECONDS


async def _dispatch_arrival_push_later(db: Database, device: dict, event: EarthquakeEvent, decision: Decision) -> None:
    key = (event.event_id, int(device["id"]))
    try:
        await asyncio.sleep(decision.arrival_seconds)
        if _has_push(db, event.event_id, device["id"], "arrival"):
            return
        current_event = db.one("SELECT is_cancel FROM events WHERE event_id = ?", (event.event_id,))
        current_device = db.one("SELECT * FROM devices WHERE id = ?", (device["id"],))
        current_decision = db.one(
            "SELECT should_push FROM decisions WHERE event_id = ? AND device_id = ? ORDER BY id DESC LIMIT 1",
            (event.event_id, device["id"]),
        )
        if not current_event or current_event["is_cancel"] or not current_device or not current_device["enabled"]:
            return
        if not current_decision or not current_decision["should_push"]:
            return
        arrival_decision = decision.model_copy(update={"arrival_seconds": 0, "status": "arrived"})
        push_id = _insert_pending_push(db, event.event_id, device, "arrival")
        await _dispatch_and_update_push(db, push_id, normalize_device(current_device), event, arrival_decision)
    finally:
        if ARRIVAL_TASKS.get(key) is asyncio.current_task():
            ARRIVAL_TASKS.pop(key, None)


def _schedule_arrival_push(db: Database, device: dict, event: EarthquakeEvent, decision: Decision) -> bool:
    key = (event.event_id, int(device["id"]))
    existing = ARRIVAL_TASKS.get(key)
    if existing and not existing.done():
        existing.cancel()
    ARRIVAL_TASKS[key] = _create_background_task(_dispatch_arrival_push_later(db, device, event, decision))
    return True


def _elapsed_seconds(value: str) -> int:
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0, int((datetime.now(timezone.utc) - dt).total_seconds()))


def normalize_device(row: dict) -> dict:
    result = dict(row)
    result["enabled"] = bool(result["enabled"])
    result["receive_tests"] = bool(result["receive_tests"])
    return result


def public_device(row: dict) -> dict:
    result = normalize_device(row)
    result["bark_key_configured"] = bool(result.get("bark_key"))
    result["push_url_configured"] = bool(result.get("push_url"))
    result.pop("bark_key", None)
    result.pop("push_url", None)
    return result


def decide_for_device(event: EarthquakeEvent, device: dict, override: dict | None = None) -> Decision:
    config = get_system_config()
    global_major_magnitude = float(config["global_min_magnitude"])
    if override:
        distance = float(override.get("distance_km", 0))
        arrival = int(override.get("countdown_seconds", 0))
        intensity = float(override.get("intensity", 0))
    else:
        distance = haversine_km(event.latitude, event.longitude, device["latitude"], device["longitude"])
        arrival = estimate_arrival_seconds(event.origin_time, distance)
        intensity = estimate_intensity(event.magnitude, distance, event.depth_km)
        if is_far_field_event(event, distance, device):
            intensity = min(intensity, 1)
    text = intensity_text(intensity)
    status = wave_status(arrival)
    if event.is_cancel:
        should_push, reason = False, "cancel report"
    elif event.test and not device["receive_tests"]:
        should_push, reason = False, "device disabled test alerts"
    elif not device["enabled"]:
        should_push, reason = False, "device disabled"
    elif event.test:
        should_push, reason = True, "test drill"
    elif is_jma_forecast_only(event):
        should_push, reason = False, "jma forecast only"
    elif is_far_field_event(event, distance, device) and event.magnitude >= global_major_magnitude and not config["global_far_alert_enabled"]:
        should_push, reason = False, "global far alerts disabled"
    elif event.magnitude >= global_major_magnitude:
        should_push, reason = True, "global major earthquake"
    elif event.source in FAR_FIELD_SOURCES:
        if is_far_field_event(event, distance, device):
            should_push, reason = False, "below threshold"
        elif distance <= device["max_distance_km"] and event.magnitude >= device["min_magnitude"] and intensity >= device["min_intensity"]:
            should_push, reason = True, "global local threshold matched"
        elif distance <= device["max_distance_km"] and event.magnitude >= device["min_magnitude"]:
            should_push, reason = True, "local magnitude threshold matched"
        elif is_global_local_distance(distance, device) and intensity >= 2:
            should_push, reason = True, "felt intensity"
        else:
            should_push, reason = False, "below threshold"
    elif distance <= device["max_distance_km"] and event.magnitude >= device["min_magnitude"] and intensity >= device["min_intensity"]:
        should_push, reason = True, "threshold matched"
    elif distance <= device["max_distance_km"] and event.magnitude >= device["min_magnitude"]:
        should_push, reason = True, "local magnitude threshold matched"
    elif intensity >= 2:
        should_push, reason = True, "felt intensity"
    else:
        should_push, reason = False, "below threshold"
    return Decision(
        device_id=device["id"],
        device_name=device["name"],
        distance_km=round(distance, 1),
        arrival_seconds=arrival,
        intensity=intensity,
        intensity_text=text,
        status=status,
        should_push=should_push,
        reason=reason,
        device_city=device.get("default_city", ""),
        device_latitude=device.get("latitude"),
        device_longitude=device.get("longitude"),
    )


async def process_event(db: Database, event: EarthquakeEvent, override: dict | None = None) -> list[Decision]:
    now = utc_now()
    current = db.one("SELECT report_num, is_final, is_cancel FROM events WHERE event_id = ?", (event.event_id,))
    if current and event.report_num < current["report_num"] and not event.is_cancel:
        stored = db.query(
            """
            SELECT d.device_id, devices.name AS device_name, d.distance_km, d.arrival_seconds,
                   d.intensity, d.intensity_text, d.status, d.should_push, d.reason
            FROM decisions d
            JOIN devices ON devices.id = d.device_id
            WHERE d.event_id = ?
            ORDER BY d.id DESC
            """,
            (event.event_id,),
        )
        return [Decision(**{**row, "should_push": bool(row["should_push"])}) for row in stored]
    devices = [normalize_device(row) for row in db.query("SELECT * FROM devices ORDER BY id")]
    decisions: list[Decision] = []
    dispatches = []
    arrivals = []
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO events
            (event_id, source, report_num, is_final, is_cancel, epicenter, latitude, longitude,
             magnitude, depth_km, origin_time, raw_json, test, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(event_id) DO UPDATE SET
              source=excluded.source, report_num=excluded.report_num, is_final=excluded.is_final,
              is_cancel=excluded.is_cancel, epicenter=excluded.epicenter, latitude=excluded.latitude,
              longitude=excluded.longitude, magnitude=excluded.magnitude, depth_km=excluded.depth_km,
              origin_time=excluded.origin_time, raw_json=excluded.raw_json, test=excluded.test,
              updated_at=excluded.updated_at
            """,
            (
                event.event_id,
                event.source,
                event.report_num,
                int(event.is_final),
                int(event.is_cancel),
                event.epicenter,
                event.latitude,
                event.longitude,
                event.magnitude,
                event.depth_km,
                event.origin_time,
                json.dumps(event.raw, ensure_ascii=False),
                int(event.test),
                now,
                now,
            ),
        )
        for device in devices:
            decision = decide_for_device(event, device, override)
            if decision.should_push and decision.arrival_seconds <= 0 and _already_notified_by_other_source(conn, event, device["id"]):
                decision = decision.model_copy(update={"should_push": False, "reason": "already notified by another source"})
            decisions.append(decision)
            already_pushed = _has_push_conn(conn, event.event_id, device["id"], "initial")
            conn.execute(
                """
                INSERT INTO decisions
                (event_id, device_id, distance_km, arrival_seconds, intensity, intensity_text,
                 status, should_push, reason, pushed, device_city, device_latitude,
                 device_longitude, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.event_id,
                    device["id"],
                    decision.distance_km,
                    decision.arrival_seconds,
                    decision.intensity,
                    decision.intensity_text,
                    decision.status,
                    int(decision.should_push),
                    decision.reason,
                    int(already_pushed),
                    decision.device_city,
                    decision.device_latitude,
                    decision.device_longitude,
                    utc_now(),
                ),
            )
            if decision.should_push:
                if not already_pushed:
                    push_id = _insert_pending_push_conn(conn, event.event_id, device, "initial")
                    dispatches.append((push_id, device, decision))
                if _should_schedule_arrival(event, decision) and not _has_push_conn(conn, event.event_id, device["id"], "arrival"):
                    arrivals.append((device, decision))
            if not decision.should_push or not _should_schedule_arrival(event, decision):
                cancel_arrival_push(event.event_id, device["id"])
        latest_alert = {"event": event.model_dump(), "decisions": [d.model_dump() for d in decisions]}
        conn.execute(
            """
            INSERT INTO app_state (key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
            """,
            ("latest_alert", json.dumps(latest_alert, ensure_ascii=False), utc_now()),
        )
        conn.execute(
            "DELETE FROM decisions WHERE id NOT IN (SELECT id FROM decisions ORDER BY id DESC LIMIT ?)",
            (settings.max_decisions,),
        )
        conn.execute(
            "DELETE FROM pushes WHERE id NOT IN (SELECT id FROM pushes ORDER BY id DESC LIMIT ?)",
            (settings.max_pushes,),
        )
        conn.execute(
            "DELETE FROM events WHERE event_id NOT IN (SELECT event_id FROM events ORDER BY updated_at DESC LIMIT ?)",
            (settings.max_events,),
        )
        conn.execute(
            "DELETE FROM observed_events WHERE event_id NOT IN (SELECT event_id FROM observed_events ORDER BY updated_at DESC LIMIT ?)",
            (settings.max_events,),
        )
    for push_id, device, decision in dispatches:
        _create_background_task(_dispatch_and_update_push(db, push_id, device, event, decision))
    for device, decision in arrivals:
        _schedule_arrival_push(db, device, event, decision)
    return decisions


def restore_pending_pushes(db: Database) -> int:
    rows = db.query(
        """
        SELECT p.id AS push_id, p.push_phase, p.created_at AS push_created_at,
               e.*, d.id AS dev_id, d.name AS device_name, d.push_type, d.bark_key,
               d.push_url, d.default_city, d.latitude AS dev_latitude,
               d.longitude AS dev_longitude, d.min_magnitude, d.max_distance_km,
               d.min_intensity, d.enabled, d.receive_tests,
               x.distance_km, x.arrival_seconds, x.intensity, x.intensity_text,
               x.status, x.should_push, x.reason, x.device_city,
               x.device_latitude, x.device_longitude
        FROM pushes p
        JOIN events e ON e.event_id = p.event_id
        JOIN devices d ON d.id = p.device_id
        JOIN decisions x ON x.id = (
          SELECT MAX(latest.id) FROM decisions latest
          WHERE latest.event_id = p.event_id AND latest.device_id = p.device_id
        )
        WHERE p.message = 'pending' AND p.push_phase IN ('initial', 'arrival')
        ORDER BY p.id
        """
    )
    restored = 0
    for row in rows:
        if _elapsed_seconds(row["push_created_at"]) > PENDING_PUSH_MAX_AGE_SECONDS:
            db.execute("UPDATE pushes SET message = ? WHERE id = ?", ("not retried after restart: stale", row["push_id"]))
            continue
        if row["is_cancel"] or not row["enabled"] or not row["should_push"]:
            db.execute("UPDATE pushes SET message = ? WHERE id = ?", ("not retried after restart: inactive", row["push_id"]))
            continue
        event = EarthquakeEvent(
            event_id=row["event_id"], source=row["source"], report_num=row["report_num"],
            is_final=bool(row["is_final"]), is_cancel=bool(row["is_cancel"]),
            epicenter=row["epicenter"], latitude=row["latitude"], longitude=row["longitude"],
            magnitude=row["magnitude"], depth_km=row["depth_km"], origin_time=row["origin_time"],
            raw=json.loads(row["raw_json"]), test=bool(row["test"]),
        )
        arrival_seconds = 0 if row["push_phase"] == "arrival" else row["arrival_seconds"]
        decision = Decision(
            device_id=row["dev_id"], device_name=row["device_name"], distance_km=row["distance_km"],
            arrival_seconds=arrival_seconds, intensity=row["intensity"], intensity_text=row["intensity_text"],
            status="arrived" if arrival_seconds <= 0 else row["status"], should_push=True,
            reason=row["reason"], device_city=row["device_city"],
            device_latitude=row["device_latitude"], device_longitude=row["device_longitude"],
        )
        device = normalize_device({
            "id": row["dev_id"], "name": row["device_name"], "push_type": row["push_type"],
            "bark_key": row["bark_key"], "push_url": row["push_url"], "default_city": row["default_city"],
            "latitude": row["dev_latitude"], "longitude": row["dev_longitude"],
            "min_magnitude": row["min_magnitude"], "max_distance_km": row["max_distance_km"],
            "min_intensity": row["min_intensity"], "enabled": row["enabled"],
            "receive_tests": row["receive_tests"],
        })
        _create_background_task(_dispatch_and_update_push(db, row["push_id"], device, event, decision))
        restored += 1
    return restored


def restore_scheduled_arrival_pushes(db: Database) -> int:
    rows = db.query(
        """
        SELECT d.event_id, d.device_id, d.distance_km, d.arrival_seconds, d.intensity,
               d.intensity_text, d.status, d.should_push, d.reason, d.created_at,
               devices.id AS dev_id, devices.name AS device_name, devices.push_type,
               devices.bark_key, devices.push_url, devices.default_city,
               devices.latitude AS dev_latitude, devices.longitude AS dev_longitude,
               devices.min_magnitude, devices.max_distance_km, devices.min_intensity,
               devices.enabled, devices.receive_tests,
               events.source, events.report_num, events.is_final, events.is_cancel,
               events.epicenter, events.latitude, events.longitude, events.magnitude,
               events.depth_km, events.origin_time, events.raw_json, events.test
        FROM decisions d
        JOIN devices ON devices.id = d.device_id
        JOIN events ON events.event_id = d.event_id
        WHERE d.id = (
          SELECT MAX(latest.id) FROM decisions latest
          WHERE latest.event_id = d.event_id AND latest.device_id = d.device_id
        )
        ORDER BY d.id DESC
        LIMIT ?
        """,
        (settings.max_decisions,),
    )
    scheduled = 0
    seen: set[tuple[str, int]] = set()
    for row in rows:
        key = (row["event_id"], row["device_id"])
        if key in seen:
            continue
        seen.add(key)
        if not row["should_push"] or row["is_cancel"] or not row["enabled"]:
            continue
        if _has_push(db, row["event_id"], row["device_id"], "arrival"):
            continue
        remaining = int(row["arrival_seconds"]) - _elapsed_seconds(row["created_at"])
        if remaining < 1 or remaining > MAX_SCHEDULED_ARRIVAL_SECONDS:
            continue
        event = EarthquakeEvent(
            event_id=row["event_id"],
            source=row["source"],
            report_num=row["report_num"],
            is_final=bool(row["is_final"]),
            is_cancel=bool(row["is_cancel"]),
            epicenter=row["epicenter"],
            latitude=row["latitude"],
            longitude=row["longitude"],
            magnitude=row["magnitude"],
            depth_km=row["depth_km"],
            origin_time=row["origin_time"],
            raw=json.loads(row["raw_json"]),
            test=bool(row["test"]),
        )
        decision = Decision(
            device_id=row["device_id"],
            device_name=row["device_name"],
            distance_km=row["distance_km"],
            arrival_seconds=remaining,
            intensity=row["intensity"],
            intensity_text=row["intensity_text"],
            status=row["status"],
            should_push=bool(row["should_push"]),
            reason=row["reason"],
        )
        device = normalize_device(
            {
                "id": row["dev_id"],
                "name": row["device_name"],
                "push_type": row["push_type"],
                "bark_key": row["bark_key"],
                "push_url": row["push_url"],
                "default_city": row["default_city"],
                "latitude": row["dev_latitude"],
                "longitude": row["dev_longitude"],
                "min_magnitude": row["min_magnitude"],
                "max_distance_km": row["max_distance_km"],
                "min_intensity": row["min_intensity"],
                "enabled": row["enabled"],
                "receive_tests": row["receive_tests"],
            }
        )
        if _schedule_arrival_push(db, device, event, decision):
            scheduled += 1
    return scheduled
