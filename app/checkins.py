"""Daily check-ins: server-time conditions, account scope and durable external keys."""
from __future__ import annotations

import hmac
import math
import re
import secrets
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from flask import jsonify, request

from .auth import current_user_id, user_required
from .db import connect, get_settings
from .focus_reporter import KEY_PATTERN, SOURCE_PATTERN, REPORT_BASE_URL, ReporterError
from .services import current_time

TIME_PATTERN = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
NFC_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
NFC_UID_PATTERN = re.compile(r"^[0-9A-Fa-f]{4,32}$")
NFC_URI_PREFIX = "mutsumi://nfc/"


def normalize_nfc_uid(value, *, allow_empty=True):
    if value is None or value == "":
        return "" if allow_empty else None
    if not isinstance(value, str):
        raise ReporterError("invalid_nfc_uid")
    cleaned = re.sub(r"[:\-\s]", "", value.strip())
    if not cleaned and allow_empty:
        return ""
    if not NFC_UID_PATTERN.fullmatch(cleaned):
        raise ReporterError("invalid_nfc_uid")
    return cleaned.upper()


def normalize_nfc_label(value):
    if value is None:
        return ""
    if not isinstance(value, str) or len(value.strip()) > 40:
        raise ReporterError("invalid_nfc_label")
    return value.strip()


def account_now(connection, user_id, now):
    return now.astimezone(ZoneInfo(get_settings(connection, user_id).get("timezone", "Asia/Shanghai")))


def number(value, low, high, code):
    if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
        raise ReporterError(code)
    return float(value)


def validate_rule(payload):
    name = payload.get("name")
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 40:
        raise ReporterError("invalid_checkin_name")
    start, end = payload.get("time_start"), payload.get("time_end")
    if start is not None or end is not None:
        if not isinstance(start, str) or not isinstance(end, str) or not TIME_PATTERN.fullmatch(start) or not TIME_PATTERN.fullmatch(end) or start == end:
            raise ReporterError("invalid_checkin_time_window")
    nfc_raw = payload.get("nfc_enabled", False)
    if type(nfc_raw) is not bool:
        raise ReporterError("invalid_checkin_nfc")
    lat, lon = payload.get("latitude"), payload.get("longitude")
    if nfc_raw and (lat is not None or lon is not None):
        raise ReporterError("checkin_location_and_nfc_mutually_exclusive")
    if lat is not None or lon is not None:
        lat = number(lat, -90, 90, "invalid_checkin_location")
        lon = number(lon, -180, 180, "invalid_checkin_location")
    radius = payload.get("radius_meters", 200)
    if type(radius) is not int or not 50 <= radius <= 10000:
        raise ReporterError("invalid_checkin_radius")
    label = "" if nfc_raw else payload.get("place_label", "")
    if not isinstance(label, str) or len(label) > 60:
        raise ReporterError("invalid_checkin_place_label")
    return (name.strip(), start, end, label.strip(), lat, lon, radius, int(nfc_raw))


def catalog(connection, user_id, now):
    from .main_phases import sync_main_phase
    phase_ctx = sync_main_phase(connection, user_id, now)
    day = account_now(connection, user_id, now).date().isoformat()
    rows = connection.execute("""SELECT r.*, c.accepted_at AS completed_at FROM checkin_rules r
        LEFT JOIN checkin_records c ON c.rule_id=r.id AND c.user_id=r.user_id AND c.local_day=?
        WHERE r.user_id=? AND r.archived_at IS NULL ORDER BY r.id""", (day, user_id)).fetchall()
    tag_rows = connection.execute(
        """SELECT id, rule_id, tag_uid, label, created_at, last_used_at
           FROM checkin_nfc_tags
           WHERE user_id=? AND revoked_at IS NULL
           ORDER BY id""",
        (user_id,),
    ).fetchall()
    tags_by_rule = {}
    for tag in tag_rows:
        tags_by_rule.setdefault(tag["rule_id"], []).append(dict(tag))
    items = []
    for row in rows:
        item = dict(row)
        item["nfc_enabled"] = bool(item.get("nfc_enabled"))
        item["nfc_tags"] = tags_by_rule.get(item["id"], [])
        items.append(item)
    return {
        "date": day,
        "timezone": get_settings(connection, user_id).get("timezone", "Asia/Shanghai"),
        "checkin_items": items,
        "phase_locked": phase_ctx["is_locked"],
        "frozen_end_date": phase_ctx["frozen_end_date"],
    }


def heatmap(connection, user_id, now, day_count, dates=None):
    if dates is not None:
        day_keys = [d.isoformat() for d in dates]
        first_iso = day_keys[0] if day_keys else now.date().isoformat()
    else:
        first = now.date() - timedelta(days=day_count - 1)
        day_keys = [(first + timedelta(days=index)).isoformat() for index in range(day_count)]
        first_iso = first.isoformat()
    rules = connection.execute("SELECT id,created_day,archived_day FROM checkin_rules WHERE user_id=?", (user_id,)).fetchall()
    completed = {}
    for row in connection.execute("SELECT local_day,rule_id FROM checkin_records WHERE user_id=? AND local_day>=?", (user_id, first_iso)):
        completed.setdefault(row["local_day"], set()).add(row["rule_id"])
    result = []
    for day in day_keys:
        done = completed.get(day, set())
        # Archived tasks leave future targets; saved accomplishments stay visible.
        eligible = {r["id"] for r in rules if r["created_day"] <= day and (not r["archived_day"] or day < r["archived_day"])} | done
        total = len(eligible)
        result.append({"date": day, "completed": len(done), "total": total,
                       "completion": len(done) / total if total else None})
    return result


def settlement_snapshot(connection, user_id, settled_at):
    """Freeze distinct completed tasks in (settled_at - 24h, settled_at].

    Completion days are deliberately irrelevant here: bedtime check-ins after
    yesterday's settlement must survive midnight and appear in today's report.
    """
    end = settled_at.astimezone(timezone.utc)
    start = end - timedelta(hours=24)
    rules = connection.execute("SELECT id,name,created_at,archived_at FROM checkin_rules WHERE user_id=? ORDER BY id", (user_id,)).fetchall()
    completed = {}
    # A generous SQL prefilter followed by exact aware datetime comparisons
    # avoids Julian-day rounding at microsecond boundaries and accepts offsets.
    rows = connection.execute("""SELECT rule_id,accepted_at FROM checkin_records WHERE user_id=?
        AND julianday(accepted_at)>=julianday(?)-0.00001
        AND julianday(accepted_at)<=julianday(?)+0.00001 ORDER BY id""",
        (user_id, start.isoformat(), end.isoformat())).fetchall()
    for row in rows:
        at = datetime.fromisoformat(row['accepted_at']).astimezone(timezone.utc)
        if start < at <= end:
            completed.setdefault(row['rule_id'], []).append(at)
    items = []
    for rule in rules:
        created = datetime.fromisoformat(rule['created_at']).astimezone(timezone.utc)
        archived = datetime.fromisoformat(rule['archived_at']).astimezone(timezone.utc) if rule['archived_at'] else None
        records = completed.get(rule['id'], [])
        if not records and (created > end or archived is not None and archived <= start):
            continue
        items.append({'id':rule['id'], 'name':rule['name'], 'completed':bool(records),
                      'count':len(records), 'last_completed_at':max(records).isoformat() if records else None})
    done = sum(item['completed'] for item in items)
    return {'window_start':start.isoformat(), 'window_end':end.isoformat(),
            'completed':done, 'total':len(items), 'record_count':sum(item['count'] for item in items),
            'completion':done / len(items) if items else None, 'items':items}


def island_context(connection, user_id, now, sessions):
    """Only native display inputs; no location or external reporter keys."""
    current = catalog(connection, user_id, now)
    from .daily_task_push import status as task_push_status
    return {'task_sync':task_push_status(connection, user_id, now), 'timezone':current['timezone'], 'date':current['date'],
            'sessions':[{'start':s['start'].isoformat(), 'end':s['end'].isoformat()} for s in sessions],
            'checkins':[{'id':r['id'], 'name':r['name'], 'start':r['time_start'], 'end':r['time_end'],
                         'completed_day':current['date'] if r['completed_at'] else None}
                        for r in current['checkin_items'] if r['time_start']]}


def apply_frame(connection, user_id, payload, now, *, via_nfc=False):
    from .main_phases import sync_main_phase
    if sync_main_phase(connection, user_id, now)["is_locked"]:
        raise ReporterError("main_phase_locked", 409)
    source = payload.get("source", "app")
    if not isinstance(source, str) or not SOURCE_PATTERN.fullmatch(source):
        raise ReporterError("invalid_source")
    state = payload.get("state", "checkin")
    if state not in ("checkin", "idle"):
        raise ReporterError("invalid_state")
    if state == "idle":
        return {"ok": True, "state": "idle", "changed": False, "accepted_at": now.isoformat()}
    rule_id = payload.get("checkin_item_id")
    if type(rule_id) is not int or rule_id <= 0:
        raise ReporterError("checkin_item_required")
    local = account_now(connection, user_id, now)
    day = local.date().isoformat()
    connection.execute("BEGIN IMMEDIATE")
    try:
        rule = connection.execute("SELECT * FROM checkin_rules WHERE id=? AND user_id=? AND archived_at IS NULL", (rule_id, user_id)).fetchone()
        if not rule:
            raise ReporterError("checkin_item_not_found", 404)
        if rule["nfc_enabled"] and not via_nfc:
            raise ReporterError("checkin_nfc_required", 409)
        existing = connection.execute("SELECT * FROM checkin_records WHERE user_id=? AND rule_id=? AND local_day=?", (user_id, rule_id, day)).fetchone()
        if existing:
            connection.commit()
            return {"ok": True, "state": "checkin", "changed": False, "record_id": existing["id"],
                    "date": day, "accepted_at": existing["accepted_at"]}
        if rule["time_start"]:
            current = local.strftime("%H:%M")
            start, end = rule["time_start"], rule["time_end"]
            in_window = start <= current < end if start < end else current >= start or current < end
            if not in_window:
                raise ReporterError("checkin_outside_time_window", 409)
        if rule["latitude"] is not None:
            lat = number(payload.get("latitude"), -90, 90, "checkin_location_required")
            lon = number(payload.get("longitude"), -180, 180, "checkin_location_required")
            accuracy = number(payload.get("accuracy"), 0, 100000, "checkin_location_accuracy_required")
            if accuracy > rule["radius_meters"]:
                raise ReporterError("checkin_location_too_inaccurate", 409)
            lat1, lat2 = math.radians(rule["latitude"]), math.radians(lat)
            a = math.sin((lat2-lat1)/2)**2 + math.cos(lat1)*math.cos(lat2)*math.sin(math.radians(lon-rule["longitude"])/2)**2
            distance = 6371000 * 2 * math.asin(math.sqrt(min(1, max(0, a))))
            if distance > rule["radius_meters"]:
                raise ReporterError("checkin_outside_location", 409)
        accepted = now.astimezone(timezone.utc).isoformat()
        cursor = connection.execute("INSERT INTO checkin_records(user_id,rule_id,local_day,accepted_at,source) VALUES (?,?,?,?,?)",
                                    (user_id, rule_id, day, accepted, source))
        connection.commit()
        return {"ok": True, "state": "checkin", "changed": True, "record_id": cursor.lastrowid,
                "date": day, "accepted_at": accepted}
    except Exception:
        connection.rollback()
        raise


def issue_nfc_tag(connection, user_id, rule_id, payload, now):
    label = normalize_nfc_label(payload.get("label", ""))
    tag_uid = normalize_nfc_uid(payload.get("tag_uid", ""))
    now_iso = now.astimezone(timezone.utc).isoformat()
    connection.execute("BEGIN IMMEDIATE")
    try:
        rule = connection.execute(
            "SELECT id, name, nfc_enabled FROM checkin_rules WHERE id=? AND user_id=? AND archived_at IS NULL",
            (rule_id, user_id),
        ).fetchone()
        if not rule:
            raise ReporterError("checkin_item_not_found", 404)
        if not rule["nfc_enabled"]:
            raise ReporterError("checkin_nfc_not_enabled", 409)
        active_count = connection.execute(
            "SELECT count(*) FROM checkin_nfc_tags WHERE user_id=? AND rule_id=? AND revoked_at IS NULL",
            (user_id, rule_id),
        ).fetchone()[0]
        if active_count >= 10:
            raise ReporterError("too_many_nfc_tags", 409)
        if tag_uid:
            connection.execute(
                "UPDATE checkin_nfc_tags SET revoked_at=? WHERE user_id=? AND tag_uid=? AND revoked_at IS NULL",
                (now_iso, user_id, tag_uid),
            )
        token = secrets.token_urlsafe(12)
        cursor = connection.execute(
            "INSERT INTO checkin_nfc_tags(user_id,rule_id,token,tag_uid,label,created_at) VALUES (?,?,?,?,?,?)",
            (user_id, rule_id, token, tag_uid, label, now_iso),
        )
        connection.commit()
        return {
            "id": cursor.lastrowid,
            "rule_id": rule_id,
            "rule_name": rule["name"],
            "token": token,
            "uri": NFC_URI_PREFIX + token,
            "tag_uid": tag_uid,
            "label": label,
            "created_at": now_iso,
        }
    except Exception:
        connection.rollback()
        raise


def update_nfc_tag(connection, user_id, tag_id, payload, now):
    has_uid = "tag_uid" in payload
    has_label = "label" in payload
    tag_uid = normalize_nfc_uid(payload.get("tag_uid")) if has_uid else None
    label = normalize_nfc_label(payload.get("label")) if has_label else None
    now_iso = now.astimezone(timezone.utc).isoformat()
    connection.execute("BEGIN IMMEDIATE")
    try:
        tag = connection.execute(
            "SELECT * FROM checkin_nfc_tags WHERE id=? AND user_id=? AND revoked_at IS NULL",
            (tag_id, user_id),
        ).fetchone()
        if not tag:
            raise ReporterError("nfc_tag_not_found", 404)
        next_uid = tag_uid if has_uid else tag["tag_uid"]
        next_label = label if has_label else tag["label"]
        if has_uid and next_uid:
            connection.execute(
                "UPDATE checkin_nfc_tags SET revoked_at=? WHERE user_id=? AND tag_uid=? AND id!=? AND revoked_at IS NULL",
                (now_iso, user_id, next_uid, tag_id),
            )
        connection.execute(
            "UPDATE checkin_nfc_tags SET tag_uid=?, label=? WHERE id=? AND user_id=?",
            (next_uid, next_label, tag_id, user_id),
        )
        connection.commit()
        return {
            "ok": True,
            "tag": {
                "id": tag["id"],
                "rule_id": tag["rule_id"],
                "tag_uid": next_uid,
                "label": next_label,
                "created_at": tag["created_at"],
                "last_used_at": tag["last_used_at"],
            },
        }
    except Exception:
        connection.rollback()
        raise


def revoke_nfc_tag(connection, user_id, tag_id, now):
    now_iso = now.astimezone(timezone.utc).isoformat()
    connection.execute("BEGIN IMMEDIATE")
    try:
        cursor = connection.execute(
            "UPDATE checkin_nfc_tags SET revoked_at=? WHERE id=? AND user_id=? AND revoked_at IS NULL",
            (now_iso, tag_id, user_id),
        )
        if not cursor.rowcount:
            raise ReporterError("nfc_tag_not_found", 404)
        connection.commit()
        return {"ok": True}
    except Exception:
        connection.rollback()
        raise


def tap_nfc_tag(connection, user_id, payload, now):
    token = payload.get("token")
    if not isinstance(token, str) or not NFC_TOKEN_PATTERN.fullmatch(token.strip()):
        raise ReporterError("invalid_nfc_token", 400)
    token = token.strip()
    incoming_uid = normalize_nfc_uid(payload.get("tag_uid", ""))
    tag = connection.execute(
        "SELECT * FROM checkin_nfc_tags WHERE token=? AND user_id=? AND revoked_at IS NULL",
        (token, user_id),
    ).fetchone()
    if not tag:
        raise ReporterError("nfc_tag_not_found", 404)
    rule = connection.execute(
        "SELECT * FROM checkin_rules WHERE id=? AND user_id=? AND archived_at IS NULL",
        (tag["rule_id"], user_id),
    ).fetchone()
    if not rule:
        raise ReporterError("checkin_item_not_found", 404)
    window = f"{rule['time_start']}–{rule['time_end']}" if rule["time_start"] else None
    if not rule["nfc_enabled"]:
        return None, ({"error": "checkin_nfc_not_enabled", "rule_name": rule["name"], "time_window": window}, 409)
    if tag["tag_uid"] and (not incoming_uid or not hmac.compare_digest(tag["tag_uid"], incoming_uid)):
        return None, ({"error": "nfc_tag_uid_mismatch", "rule_name": rule["name"], "time_window": window}, 409)
    try:
        result = apply_frame(
            connection,
            user_id,
            {"source": "nfc", "state": "checkin", "checkin_item_id": rule["id"]},
            now,
            via_nfc=True,
        )
    except ReporterError as error:
        return None, ({"error": error.code, "rule_name": rule["name"], "time_window": window}, error.status)
    now_iso = now.astimezone(timezone.utc).isoformat()
    connection.execute("UPDATE checkin_nfc_tags SET last_used_at=? WHERE id=?", (now_iso, tag["id"]))
    connection.commit()
    zone = account_now(connection, user_id, now).tzinfo
    local_time = datetime.fromisoformat(result["accepted_at"]).astimezone(zone).strftime("%H:%M")
    return {
        **result,
        "rule_id": rule["id"],
        "rule_name": rule["name"],
        "tag_id": tag["id"],
        "tag_label": tag["label"],
        "local_time": local_time,
        "time_window": window,
    }, None


def connection_details(connection, user_id, rotate=False):
    connection.execute("BEGIN IMMEDIATE")
    try:
        row = connection.execute("SELECT token FROM checkin_reporter_keys WHERE user_id=?", (user_id,)).fetchone()
        if row is None or rotate:
            token = f"{user_id}.{secrets.token_hex(32)}"
            connection.execute("INSERT INTO checkin_reporter_keys(user_id,token,created_at) VALUES (?,?,?) ON CONFLICT(user_id) DO UPDATE SET token=excluded.token,created_at=excluded.created_at",
                               (user_id, token, datetime.now(timezone.utc).isoformat()))
        else:
            token = row["token"]
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    base = f"{REPORT_BASE_URL}/api/checkin-reporter/{token}"
    return {"report_url": f"{base}/frame", "catalog_url": f"{base}/catalog"}


def authenticate(connection, key):
    match = KEY_PATTERN.fullmatch(key)
    if not match:
        return None
    row = connection.execute("SELECT token FROM checkin_reporter_keys WHERE user_id=?", (int(match[1]),)).fetchone()
    return int(match[1]) if row and hmac.compare_digest(row["token"], key) else None


def register_checkins(app):
    def run(callback):
        connection = connect(app.config["DATABASE"])
        try:
            return callback(connection)
        except ReporterError as error:
            return jsonify(error=error.code), error.status
        finally:
            connection.close()

    def payload():
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise ReporterError("invalid_json")
        return data

    @app.get("/api/checkins")
    @user_required
    def checkin_catalog():
        return run(lambda conn: jsonify(catalog(conn, current_user_id(), current_time("UTC"))))

    @app.post("/api/checkins")
    @user_required
    def checkin_create():
        def create(conn):
            values = validate_rule(payload())
            user = current_user_id()
            now = current_time("UTC")
            from .main_phases import sync_main_phase
            if sync_main_phase(conn, user, now)["is_locked"]:
                raise ReporterError("main_phase_locked", 409)
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT count(*) FROM checkin_rules WHERE user_id=? AND archived_at IS NULL", (user,)).fetchone()[0] >= 50:
                raise ReporterError("too_many_checkin_items", 409)
            cursor = conn.execute("INSERT INTO checkin_rules(user_id,name,time_start,time_end,place_label,latitude,longitude,radius_meters,nfc_enabled,created_at,created_day) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                                  (user, *values, now.isoformat(), account_now(conn, user, now).date().isoformat()))
            conn.commit()
            return jsonify(id=cursor.lastrowid), 201
        return run(create)

    @app.get("/api/checkins/history")
    @user_required
    def checkin_history():
        def read(conn):
            try:
                day = date.fromisoformat(request.args.get("date", "")).isoformat()
            except ValueError:
                raise ReporterError("invalid_date")
            user = current_user_id()
            zone = account_now(conn, user, current_time("UTC")).tzinfo
            rows = conn.execute("SELECT r.name,c.accepted_at,c.source FROM checkin_records c JOIN checkin_rules r ON r.id=c.rule_id WHERE c.user_id=? AND c.local_day=? ORDER BY c.id", (user, day)).fetchall()
            return jsonify(records=[dict(row, time=datetime.fromisoformat(row["accepted_at"]).astimezone(zone).strftime("%H:%M")) for row in rows])
        return run(read)

    @app.route("/api/checkins/<int:item_id>", methods=["PUT", "DELETE"])
    @user_required
    def checkin_edit(item_id):
        def edit(conn):
            user = current_user_id()
            values = validate_rule(payload()) if request.method == "PUT" else None
            now = current_time("UTC")
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute("SELECT id FROM checkin_rules WHERE id=? AND user_id=? AND archived_at IS NULL", (item_id, user)).fetchone():
                raise ReporterError("checkin_item_not_found", 404)
            if values:
                conn.execute("UPDATE checkin_rules SET name=?,time_start=?,time_end=?,place_label=?,latitude=?,longitude=?,radius_meters=?,nfc_enabled=? WHERE id=? AND user_id=?", (*values, item_id, user))
            else:
                conn.execute("UPDATE checkin_rules SET archived_at=?,archived_day=? WHERE id=? AND user_id=?", (now.isoformat(), account_now(conn, user, now).date().isoformat(), item_id, user))
                conn.execute("UPDATE checkin_nfc_tags SET revoked_at=? WHERE rule_id=? AND user_id=? AND revoked_at IS NULL", (now.isoformat(), item_id, user))
            conn.commit()
            return jsonify(ok=True)
        return run(edit)

    @app.post("/api/checkins/<int:item_id>/nfc-tags")
    @user_required
    def checkin_nfc_tag_create(item_id):
        return run(lambda conn: (jsonify(issue_nfc_tag(conn, current_user_id(), item_id, payload(), current_time("UTC"))), 201))

    @app.route("/api/checkins/nfc-tags/<int:tag_id>", methods=["PATCH", "DELETE"])
    @user_required
    def checkin_nfc_tag_manage(tag_id):
        if request.method == "DELETE":
            return run(lambda conn: jsonify(revoke_nfc_tag(conn, current_user_id(), tag_id, current_time("UTC"))))
        return run(lambda conn: jsonify(update_nfc_tag(conn, current_user_id(), tag_id, payload(), current_time("UTC"))))

    @app.post("/api/checkins/nfc/tap")
    @user_required
    def checkin_nfc_tap():
        def handle(conn):
            user = current_user_id()
            now = current_time("UTC")
            from .main_phases import sync_main_phase
            if sync_main_phase(conn, user, now)["is_locked"]:
                return jsonify(ok=False, error="main_phase_locked", message="主线已收官，打卡已归档锁定"), 409
            result, error = tap_nfc_tag(conn, user, payload(), now)
            if error is not None:
                body, status = error
                return jsonify(body), status
            return jsonify(result)
        return run(handle)

    @app.post("/api/checkins/frame")
    @user_required
    def checkin_trigger():
        return run(lambda conn: jsonify(apply_frame(conn, current_user_id(), payload(), current_time("UTC"))))

    @app.post("/api/checkin-reporter/connection")
    @app.post("/api/checkin-reporter/connection/rotate")
    @user_required
    def checkin_connection():
        return run(lambda conn: jsonify(connection_details(conn, current_user_id(), request.path.endswith("/rotate"))))

    @app.get("/api/checkin-reporter/<key>/catalog")
    def checkin_external_catalog(key):
        def read(conn):
            user = authenticate(conn, key)
            if user is None:
                raise ReporterError("invalid_reporter_key", 401)
            return jsonify(catalog(conn, user, current_time("UTC")))
        return run(read)

    @app.post("/api/checkin-reporter/<key>/frame")
    def checkin_external_frame(key):
        def report(conn):
            user = authenticate(conn, key)
            if user is None:
                raise ReporterError("invalid_reporter_key", 401)
            data = payload()
            if "source" not in data or "state" not in data:
                raise ReporterError("source_and_state_required")
            return jsonify(apply_frame(conn, user, data, current_time("UTC")))
        return run(report)
