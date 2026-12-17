from datetime import date, datetime, timedelta, timezone
import json
import re

import secrets
import sqlite3

from flask import abort, jsonify, redirect, render_template, request, session, url_for

from .auth import admin_required, current_user_id, is_guest, login_required, user_required
from .db import REPORTER_HEARTBEAT_TIMEOUT_SECONDS, add_friend, connect, consume_migration_code, create_focus_item, create_migration_code, create_subject, delete_focus_item, delete_subject, export_migration_data, finish_focus_session, get_daily_settlement, get_focus_item, get_focus_item_by_name, get_focus_messages, get_settings, get_subject, get_subject_by_name, get_user, get_user_by_username, issue_invitation, list_focus_items, list_focus_modes, list_friends, list_invitations, list_latest_scores, list_plans, list_public_users, list_scores, list_subjects, record_foreground_heartbeat, release_expired_focus_locks, remove_friend, reorder_focus_items, save_focus_messages, update_focus_item, update_subject
from .focus_kline import (
    DEFAULT_BAR_MINUTES,
    INITIAL_INDEX,
    LIMIT_RETURN,
    MODEL_VERSION,
    PRICE_FLOOR,
    PRICE_TICK,
    SETTING_KEYS,
    FocusKlineParameters,
    build_cached_focus_klines,
    build_live_focus_kline,
    current_focus_state,
    trading_sessions_from_settings,
    validate_setting_payload,
)
from .focus_reporter import ReporterError, apply_frame, authenticate_reporter, connection_details
from .checkins import heatmap as checkin_heatmap, settlement_snapshot as checkin_settlement_snapshot, island_context
from .focus_exchange import ExchangeParameters, MODEL as EXCHANGE_MODEL
from .focus_challenge import account_now, challenge_decisions, challenge_payload, set_challenge
from .daily_tasks import catalog as daily_task_catalog, heatmap as daily_task_heatmap, summary as daily_task_summary
from .daily_task_push import enqueue as enqueue_daily_task_push, cancel_settlement as cancel_daily_task_push
from .main_phases import (
    active_heatmap_dates,
    exam_payload_from_phase,
    public_phase_context,
    register_main_phases,
    sync_active_phase_from_settings,
    sync_main_phase,
)
from .services import aggregate_focus_heatmap, aggregate_focus_investment, calculate_window, current_time, focus_leaderboard, score_metrics, seconds_until_exam, summarize_today_focus
from .settlement_report import build_settlement_report
from .blockcolc_friends import SELECTION_KEY


TIME_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
HEATMAP_HOURS = tuple(range(0, 24, 2))
DAILY_TARGET_SECONDS = 7 * 3600


def _heatmap_hours(value: str) -> list[int]:
    parts = [part.strip() for part in str(value).split(",") if part.strip()]
    hours = [int(part) for part in parts]
    if not hours or len(hours) != len(set(hours)) or any(hour not in HEATMAP_HOURS for hour in hours):
        raise ValueError("invalid_heatmap_visible_hours")
    return [hour for hour in HEATMAP_HOURS if hour in hours]


def _focus_messages(value) -> list[dict[str, str]]:
    if not isinstance(value, list) or not 1 <= len(value) <= 100:
        raise ValueError("invalid_focus_messages")
    messages = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("invalid_focus_messages")
        category = str(item.get("category", "")).strip()
        text = str(item.get("text", "")).strip()
        if not category or not text or len(category) > 20 or len(text) > 120:
            raise ValueError("invalid_focus_messages")
        messages.append({"category": category, "text": text})
    return messages


def _now(timezone_name: str = "UTC") -> datetime:
    return current_time(timezone_name)


def _pause_map(connection) -> dict[int, list[dict]]:
    pauses: dict[int, list[dict]] = {}
    for row in connection.execute("SELECT * FROM focus_pauses ORDER BY started_at"):
        pauses.setdefault(row["session_id"], []).append(dict(row))
    return pauses


def _session_segments(row: dict, pauses: list[dict], now: datetime) -> list[tuple[datetime, datetime]]:
    start = datetime.fromisoformat(row["started_at"]).astimezone(now.tzinfo)
    end = datetime.fromisoformat(row["ended_at"]).astimezone(now.tzinfo) if row.get("ended_at") else now
    if not row.get("ended_at") and row.get("reporter_source") and row.get("last_foreground_at"):
        last_seen = datetime.fromisoformat(row["last_foreground_at"]).astimezone(now.tzinfo)
        end = min(end, last_seen + timedelta(seconds=REPORTER_HEARTBEAT_TIMEOUT_SECONDS))
    cursor = start
    segments = []
    for pause in pauses:
        pause_start = datetime.fromisoformat(pause["started_at"]).astimezone(now.tzinfo)
        pause_end = datetime.fromisoformat(pause["ended_at"]).astimezone(now.tzinfo) if pause.get("ended_at") else end
        if pause_end <= cursor or pause_start >= end:
            continue
        pause_start = max(start, pause_start)
        pause_end = min(end, pause_end)
        if pause_start > cursor:
            segments.append((cursor, pause_start))
        cursor = max(cursor, pause_end)
    if cursor < end:
        segments.append((cursor, end))
    return segments


def _session_payload(row: dict | None, pauses: list[dict], now: datetime) -> dict | None:
    if not row:
        return None
    payload = dict(row)
    closed_paused_seconds = 0
    paused_at = None
    for pause in pauses:
        if pause.get("ended_at"):
            closed_paused_seconds += max(0, int((datetime.fromisoformat(pause["ended_at"]) - datetime.fromisoformat(pause["started_at"])).total_seconds()))
        else:
            paused_at = pause["started_at"]
    payload["paused_at"] = paused_at
    payload["paused_seconds"] = closed_paused_seconds
    payload["effective_seconds"] = sum(int((end - start).total_seconds()) for start, end in _session_segments(payload, pauses, now))
    locked = bool(payload.get("focus_locked"))
    lock_until_raw = payload.get("focus_locked_until")
    remaining_seconds = 0
    if locked and lock_until_raw:
        try:
            lock_until = datetime.fromisoformat(lock_until_raw).astimezone(timezone.utc)
            if payload.get("status") == "active":
                delta = int((lock_until - now.astimezone(timezone.utc)).total_seconds())
                if delta <= 0:
                    locked = False
                    lock_until_raw = None
                    remaining_seconds = 0
                else:
                    lock_until_raw = lock_until.isoformat()
                    remaining_seconds = delta
            else:
                lock_until_raw = lock_until.isoformat()
        except ValueError:
            lock_until_raw = None
    elif not locked:
        lock_until_raw = None
    payload["focus_locked"] = locked
    payload["focus_locked_until"] = lock_until_raw
    payload["focus_lock_remaining_seconds"] = remaining_seconds
    payload["trusted"] = bool(payload.get("trusted", 1))
    return payload


def _row(connection, session_id: int, now: datetime | None = None):
    row = connection.execute("SELECT * FROM focus_sessions WHERE id = ?", (session_id,)).fetchone()
    if not row:
        return None
    current = now or _now("UTC")
    return _session_payload(dict(row), _pause_map(connection).get(session_id, []), current)


def _settlement_for_viewer(settlement):
    # Guest dashboards keep the existing public focus summary. Agent plans,
    # task notes and completion history remain account-private.
    if settlement and is_guest():
        report = {key: value for key, value in settlement['report'].items() if key != 'daily_tasks'}
        return {**settlement, 'report': report}
    return settlement


def _focus_rows(connection, now: datetime, limit: int = 20, pauses: dict[int, list[dict]] | None = None, user_id: int | None = None) -> list[dict]:
    query = "SELECT * FROM focus_sessions"
    params: tuple = ()
    if user_id is not None:
        query += " WHERE user_id = ?"
        params = (user_id,)
    query += " ORDER BY started_at DESC LIMIT ?"
    rows = connection.execute(query, (*params, limit)).fetchall()
    pause_rows = pauses if pauses is not None else _pause_map(connection)
    return [_session_payload(dict(row), pause_rows.get(row["id"], []), now) for row in rows]


def _focus_sessions(connection, now: datetime, pauses: dict[int, list[dict]] | None = None, user_id: int | None = None) -> list[tuple[str, datetime, datetime]]:
    query = "SELECT * FROM focus_sessions"
    params: tuple = ()
    if user_id is not None:
        query += " WHERE user_id = ?"
        params = (user_id,)
    rows = connection.execute(query + " ORDER BY started_at", params).fetchall()
    pause_rows = pauses if pauses is not None else _pause_map(connection)
    sessions = []
    for row in rows:
        for start, end in _session_segments(dict(row), pause_rows.get(row["id"], []), now):
            sessions.append((row["subject"], start, end))
    return sessions


def _today_focus_rows(connection, now: datetime, pauses: dict[int, list[dict]] | None = None, user_id: int | None = None) -> list[dict]:
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + timedelta(days=1)
    if user_id is None:
        rows = connection.execute("SELECT * FROM focus_sessions ORDER BY started_at").fetchall()
    else:
        rows = connection.execute("SELECT * FROM focus_sessions WHERE user_id = ? ORDER BY started_at", (user_id,)).fetchall()
    pause_rows = pauses if pauses is not None else _pause_map(connection)
    result = []
    for row in rows:
        row_data = dict(row)
        payload = _session_payload(row_data, pause_rows.get(row["id"], []), now)
        start = datetime.fromisoformat(payload["started_at"]).astimezone(now.tzinfo)
        end = datetime.fromisoformat(payload["ended_at"]).astimezone(now.tzinfo) if payload["ended_at"] else now
        if not payload["ended_at"] and payload.get("reporter_source") and payload.get("last_foreground_at"):
            last_seen = datetime.fromisoformat(payload["last_foreground_at"]).astimezone(now.tzinfo)
            end = min(end, last_seen + timedelta(seconds=REPORTER_HEARTBEAT_TIMEOUT_SECONDS))
        if end <= day_start or start >= day_end:
            continue
        payload["started_at"] = max(start, day_start).isoformat()
        payload["ended_at"] = min(end, day_end).isoformat() if payload["ended_at"] else None
        payload["segments"] = []
        for segment_start, segment_end in _session_segments(row_data, pause_rows.get(row["id"], []), now):
            clipped_start = max(segment_start, day_start)
            clipped_end = min(segment_end, day_end)
            if clipped_end <= clipped_start:
                continue
            is_running = not row_data.get("ended_at") and not payload["paused_at"] and clipped_end >= now
            payload["segments"].append({
                "started_at": clipped_start.isoformat(),
                "ended_at": None if is_running else clipped_end.isoformat(),
            })
        payload["effective_seconds"] = sum(
            max(0, int(((datetime.fromisoformat(segment["ended_at"]) if segment["ended_at"] else now) - datetime.fromisoformat(segment["started_at"])).total_seconds()))
            for segment in payload["segments"]
        )
        result.append(payload)
    return result


def _focus_day_metrics(focus_sessions: list[tuple[str, datetime, datetime]], day_start: datetime) -> tuple[int, dict[str, int]]:
    day_end = day_start + timedelta(days=1)
    subject_totals: dict[str, int] = {}
    for subject, start, end in focus_sessions:
        overlap_start = max(start.astimezone(day_start.tzinfo), day_start)
        overlap_end = min(end.astimezone(day_start.tzinfo), day_end)
        seconds = max(0, int((overlap_end - overlap_start).total_seconds()))
        if seconds:
            subject_totals[subject] = subject_totals.get(subject, 0) + seconds
    return sum(subject_totals.values()), subject_totals


def _viewer_user_id(connection) -> int | None:
    if is_guest() and session.get("profile_user_id") is not None:
        return int(session["profile_user_id"])
    user_id = current_user_id()
    if user_id is not None:
        return user_id
    if is_guest():
        row = connection.execute("SELECT id FROM users WHERE role = 'site_owner' ORDER BY id LIMIT 1").fetchone()
        return int(row["id"]) if row else None
    return None


def _focus_kline_parameters(settings: dict) -> FocusKlineParameters:
    """Convert string-valued settings into the algorithm's public config."""

    try:
        return FocusKlineParameters(
            a_low=float(settings.get(SETTING_KEYS["a_low_hours"], 4)),
            a_mid=float(settings.get(SETTING_KEYS["a_mid_hours"], 7)),
            a_high=float(settings.get(SETTING_KEYS["a_high_hours"], 9)),
            k_low=float(settings.get(SETTING_KEYS["k_low_percent_per_hour"], 3.333333)) / 100,
            k_high=float(settings.get(SETTING_KEYS["k_high_percent_per_hour"], 5)) / 100,
        )
    except (TypeError, ValueError):
        return FocusKlineParameters()


def _focus_kline_payload(
    connection,
    user_id: int | None,
    settings: dict,
    now: datetime | None = None,
    intraday_date: str | None = None,
) -> dict:
    """Reuse derived history without modifying source rows or committing a caller transaction."""

    timezone_name = settings.get("timezone", "Asia/Shanghai")
    current = now or _now(timezone_name)
    parameters = _focus_kline_parameters(settings)
    decisions = challenge_decisions(connection, user_id)
    phase_ctx = sync_main_phase(connection, int(user_id), current) if user_id is not None else None
    is_locked = bool(phase_ctx and phase_ctx["is_locked"])
    frozen_end_date = phase_ctx["frozen_end_date"] if is_locked and phase_ctx else None
    excluded_ranges = phase_ctx["excluded_ranges"] if phase_ctx else ()
    if user_id is None:
        candles = []
    else:
        candles = build_cached_focus_klines(
            connection,
            int(user_id),
            now=current,
            timezone_name=timezone_name,
            parameters=parameters,
            trading_sessions=trading_sessions_from_settings(settings),
            intraday_date=intraday_date or "latest_available",
            commit=not connection.in_transaction,
            end_date=frozen_end_date,
            excluded_ranges=excluded_ranges,
        )
    latest = candles[-1] if candles else None
    selected_intraday = next((row for row in candles if row["date"] == intraday_date), None) if intraday_date else None
    if selected_intraday is None:
        selected_intraday = next((row for row in reversed(candles) if row["intraday"]), None)
    selected_intraday_date = selected_intraday["date"] if selected_intraday else None
    # Minute bars are much larger than daily OHLC data. Keep one requested
    # intraday series in the response; the browser requests another date only
    # when the user selects that daily candle.
    compact_candles = [
        {**{k:v for k,v in row.items() if k!='exchange'}, "intraday": row["intraday"] if row["date"] == selected_intraday_date else []}
        for row in candles
    ]
    compact_daily = [{**{k:v for k,v in row.items() if k!='exchange'}, "intraday": []} for row in candles]
    compact_latest = {**{k:v for k,v in latest.items() if k!='exchange'}, "intraday": []} if latest else None
    previous_close = candles[-2]["close"] if len(candles) > 1 else INITIAL_INDEX
    focus = current_focus_state(connection, int(user_id)) if user_id is not None else {
        "state": "rest",
        "is_focusing": False,
        "is_paused": False,
    }
    status = focus["state"]
    public_parameters = _focus_kline_public_parameters(parameters,settings)
    return {
        "challenge": challenge_payload(decisions, current, timezone_name),
        "parameters": public_parameters,
        "candles": compact_candles,
        "daily": compact_daily,
        "today": compact_latest or {},
        "intraday": selected_intraday["intraday"] if selected_intraday else [],
        "intraday_date": selected_intraday_date,
        "index": {"current": latest["close"] if latest else INITIAL_INDEX},
        "previous_close": previous_close,
        "today_focus_seconds": latest["focus_seconds"] if latest else 0,
        "status": status,
        "focus_state": focus["state"],
        "is_focusing": focus["is_focusing"],
        "is_paused": focus["is_paused"],
        "limit_down": latest["limit_down"] if latest else INITIAL_INDEX * (1 - LIMIT_RETURN),
        "limit_up": latest["limit_up"] if latest else INITIAL_INDEX * (1 + LIMIT_RETURN),
        "phase_locked": is_locked,
        "frozen_end_date": frozen_end_date,
        "market_status": "phase_locked" if is_locked else (latest["status"] if latest else "pre_open"),
        "updated_at": current.isoformat(),
        "latest": compact_latest,
        "current": compact_latest,
        "model_version": EXCHANGE_MODEL if latest and latest.get('exchange') else MODEL_VERSION,
        **({'exchange':latest['exchange']} if latest and latest.get('exchange') else {}),
        "initial_index": INITIAL_INDEX,
        "price_tick": PRICE_TICK,
        "intraday_bar_minutes": DEFAULT_BAR_MINUTES,
        "price_floor": PRICE_TICK,
        "reset_open_price": PRICE_FLOOR,
    }


def _focus_kline_public_parameters(parameters: FocusKlineParameters, settings=None) -> dict:
    return {
        "a_low_hours": parameters.a_low,
        "a_mid_hours": parameters.a_mid,
        "a_high_hours": parameters.a_high,
        "k_low_percent_per_hour": round(float(parameters.k_low) * 100, 6),
        "k_high_percent_per_hour": round(float(parameters.k_high) * 100, 6),
        **ExchangeParameters.from_settings(settings).public(),
    }


def _refresh_focus_kline(connection, user_id: int | None, settings: dict | None = None) -> None:
    """Compatibility hook: cache readers detect changes from source fingerprints.

    Focus and settings writes return as soon as their business transaction
    commits. The next history/live read refreshes only the changed suffix.
    """


def _friend_diff_payload(connection, now: datetime, user_id: int, pauses, own_seconds: int) -> list[dict]:
    result = []
    for friend in list_friends(connection, user_id):
        friend_seconds = summarize_today_focus([(start, end) for _, start, end in _focus_sessions(connection, now, pauses, friend["id"])], now)["seconds"]
        result.append({
            "id": friend["id"],
            "username": friend["username"],
            "today_seconds": friend_seconds,
            "delta_seconds": own_seconds - friend_seconds,
        })
    return result


def _local_friend_options(connection, user_id):
    return [{**item, "source": "local", "key": f"local:{item['id']}"} for item in list_friends(connection, user_id)]


def _ui_preferences(settings: dict, viewer_id: int | None) -> dict:
    try:
        count = int(settings.get("quick_focus_count", "4"))
    except (TypeError, ValueError):
        count = 4
    mode = settings.get("theme_mode", "system")
    palette = settings.get("theme_palette", "clay")
    return {
        "quick_focus_count": count if 2 <= count <= 8 else 4,
        "theme_mode": mode if mode in ("system", "light", "dark") else "system",
        "theme_palette": palette if palette in ("clay", "sage", "ocean") else "clay",
        "viewer_id": viewer_id,
    }


def _detail_session(row: dict, pauses: list[dict], now: datetime,
                    start: datetime | None = None, end: datetime | None = None) -> dict:
    payload = _session_payload(row, pauses, now)
    fields = ("id", "subject", "subject_id", "focus_item_id", "started_at", "ended_at",
              "effective_seconds", "trusted", "focus_locked")
    detail = {key: payload.get(key) for key in fields}
    if start is not None and end is not None:
        detail["effective_seconds"] = sum(
            max(0, int((min(segment_end, end) - max(segment_start, start)).total_seconds()))
            for segment_start, segment_end in _session_segments(row, pauses, now)
        )
        original_start = datetime.fromisoformat(row["started_at"]).astimezone(now.tzinfo)
        original_end = datetime.fromisoformat(row["ended_at"]).astimezone(now.tzinfo) if row.get("ended_at") else now
        detail["started_at"] = max(start, original_start).isoformat()
        detail["ended_at"] = min(end, original_end).isoformat()
    return detail


def register_routes(app):
    @app.context_processor
    def inject_ui_preferences():
        connection = connect(app.config["DATABASE"])
        try:
            viewer_id = _viewer_user_id(connection)
            return {"ui_preferences": _ui_preferences(get_settings(connection, viewer_id), viewer_id)}
        finally:
            connection.close()

    @app.get("/")
    def dashboard():
        connection = connect(app.config["DATABASE"])
        try:
            users = list_public_users(connection)
        finally:
            connection.close()
        return render_template("site_home.html", page_name="site", users=users)

    @app.get("/guest", strict_slashes=False)
    def guest_dashboard():
        session.clear()
        session["authenticated"] = True
        session["role"] = "guest"
        session.pop("profile_user_id", None)
        return render_template("dashboard.html", page_name="home", is_guest=True)

    @app.get("/<username>/guest", strict_slashes=False)
    def profile_guest(username):
        connection = connect(app.config["DATABASE"])
        try:
            user = get_user_by_username(connection, username)
        finally:
            connection.close()
        if not user:
            abort(404)
        if not session.get("authenticated"):
            session.clear()
            session["authenticated"] = True
            session["role"] = "guest"
        session["viewing_as_guest"] = True
        session["profile_user_id"] = user["id"]
        session["profile_username"] = user["username"]
        return render_template("dashboard.html", page_name="home", is_guest=True, profile_user=user)

    @app.get("/<username>", strict_slashes=False)
    def user_dashboard(username):
        connection = connect(app.config["DATABASE"])
        try:
            user = get_user_by_username(connection, username)
        finally:
            connection.close()
        if not user:
            abort(404)
        if not session.get("authenticated") or is_guest() or session.get("username", "").casefold() != user["username"].casefold():
            return redirect(url_for("profile_guest", username=user["username"]))
        return render_template("dashboard.html", page_name="home", is_guest=False)

    @app.get("/focus")
    def focus_compatibility_redirect():
        if session.get("authenticated") and not is_guest() and session.get("username"):
            return redirect(url_for("user_dashboard", username=session["username"]))
        return redirect(url_for("dashboard"))

    @app.get("/focus-kline", strict_slashes=False)
    @login_required
    def focus_kline_page():
        """Standalone market-style view of the derived focus index."""

        return render_template("focus_kline.html", page_name="focus-kline", is_guest=is_guest())

    @app.get("/api/focus-kline")
    @login_required
    def focus_kline_api():
        """Return historical OHLC, updating only its derived cache if needed."""

        requested_date = request.args.get("date")
        if requested_date:
            try:
                parsed_date = datetime.strptime(requested_date, "%Y-%m-%d").date()
            except ValueError:
                return jsonify(error="invalid_date"), 400
            if parsed_date.isoformat() != requested_date:
                return jsonify(error="invalid_date"), 400
        connection = connect(app.config["DATABASE"])
        try:
            viewer_id = _viewer_user_id(connection)
            settings = get_settings(connection, viewer_id)
            return jsonify(_focus_kline_payload(connection, viewer_id, settings, intraday_date=requested_date))
        finally:
            connection.close()

    @app.get("/api/focus-kline/live")
    @login_required
    def focus_kline_live_api():
        """Serve today's official minute path and a lightweight live quote."""

        connection = connect(app.config["DATABASE"])
        try:
            viewer_id = _viewer_user_id(connection)
            settings = get_settings(connection, viewer_id)
            timezone_name = settings.get("timezone", "Asia/Shanghai")
            current = _now(timezone_name)
            phase_ctx = sync_main_phase(connection, viewer_id, current) if viewer_id is not None else None
            is_locked = bool(phase_ctx and phase_ctx["is_locked"])
            return jsonify(build_live_focus_kline(
                connection, viewer_id,
                now=current, timezone_name=timezone_name,
                parameters=_focus_kline_parameters(settings),
                trading_sessions=trading_sessions_from_settings(settings),
                end_date=phase_ctx["frozen_end_date"] if is_locked and phase_ctx else None,
                excluded_ranges=phase_ctx["excluded_ranges"] if phase_ctx else (),
                phase_locked=is_locked,
            ))
        finally:
            connection.close()

    @app.route("/api/focus-kline/challenge", methods=["GET", "PATCH"])
    @login_required
    def focus_kline_challenge_api():
        if request.method == "PATCH" and (is_guest() or current_user_id() is None):
            return jsonify(error="guest_read_only"), 403
        connection = connect(app.config["DATABASE"])
        try:
            user_id = current_user_id() if request.method == "PATCH" else _viewer_user_id(connection)
            settings = get_settings(connection, user_id)
            timezone_name = settings.get("timezone", "Asia/Shanghai")
            current = _now(timezone_name)
            if request.method == "PATCH":
                if sync_main_phase(connection, user_id, current)["is_locked"]:
                    return jsonify(error="main_phase_locked"), 409
                payload = request.get_json(silent=True)
                if not isinstance(payload, dict) or set(payload) != {"enabled"} or type(payload["enabled"]) is not bool:
                    return jsonify(error="invalid_challenge_enabled"), 400
                challenge = set_challenge(connection, user_id, payload["enabled"], current, timezone_name)
            else:
                challenge = challenge_payload(challenge_decisions(connection, user_id), current, timezone_name)
            response = jsonify(challenge=challenge)
            response.headers["Cache-Control"] = "no-store"
            return response
        finally:
            connection.close()

    @app.route("/api/focus-kline/settings", methods=["GET", "PATCH"])
    @app.post("/api/focus-kline/parameters")
    @login_required
    def focus_kline_settings_api():
        """Read or persist the five public focus-index parameters."""

        if request.method in {"PATCH", "POST"} and is_guest():
            return jsonify(error="guest_read_only"), 403
        connection = connect(app.config["DATABASE"])
        try:
            user_id = _viewer_user_id(connection)
            settings = get_settings(connection, user_id)
            if request.method in {"PATCH", "POST"}:
                payload = request.get_json(silent=True) or {}
                try:
                    values = validate_setting_payload(payload, settings)
                except ValueError as error:
                    return jsonify(error=str(error)), 400
                for key, value in values.items():
                    connection.execute(
                        "INSERT INTO user_settings(user_id, key, value) VALUES (?, ?, ?) "
                        "ON CONFLICT(user_id, key) DO UPDATE SET value = excluded.value",
                        (current_user_id(), key, value),
                    )
                connection.commit()
                settings = get_settings(connection, user_id)
                _refresh_focus_kline(connection, user_id, settings)
            parameters = _focus_kline_public_parameters(_focus_kline_parameters(settings),settings)
            result = jsonify(
                settings={key: settings.get(key) for key in SETTING_KEYS.values()},
                parameters=parameters,
            )
            return result
        finally:
            connection.close()

    @app.post("/api/focus-reporter/connection")
    @user_required
    def focus_reporter_connection():
        connection = connect(app.config["DATABASE"])
        try:
            response = jsonify(connection_details(connection, current_user_id(), app.config["SECRET_KEY"]))
            response.headers["Cache-Control"] = "no-store"
            return response
        finally:
            connection.close()

    @app.post("/api/focus-reporter/connection/rotate")
    @user_required
    def rotate_focus_reporter_connection():
        connection = connect(app.config["DATABASE"])
        try:
            response = jsonify(connection_details(connection, current_user_id(), app.config["SECRET_KEY"], rotate=True))
            response.headers["Cache-Control"] = "no-store"
            return response
        finally:
            connection.close()

    @app.get("/api/focus-reporter/<key>/catalog")
    def focus_reporter_catalog(key):
        connection = connect(app.config["DATABASE"])
        try:
            user_id = authenticate_reporter(connection, key, app.config["SECRET_KEY"])
            if user_id is None:
                return jsonify(error="invalid_reporter_key"), 401
            response = jsonify(subjects=list_subjects(connection, user_id), focus_items=list_focus_items(connection, user_id))
            response.headers["Cache-Control"] = "no-store"
            return response
        finally:
            connection.close()

    @app.post("/api/focus-reporter/<key>/frame")
    def focus_reporter_frame(key):
        connection = connect(app.config["DATABASE"])
        try:
            user_id = authenticate_reporter(connection, key, app.config["SECRET_KEY"])
            if user_id is None:
                return jsonify(error="invalid_reporter_key"), 401
            if request.content_length is not None and request.content_length > 4096:
                return jsonify(error="frame_too_large"), 413
            payload = request.get_json(silent=True)
            if not isinstance(payload, dict):
                return jsonify(error="json_object_required"), 400
            try:
                result = apply_frame(connection, user_id, payload, _now("UTC"))
            except ReporterError as error:
                return jsonify(error=error.code), error.status
            if result["changed"]:
                _refresh_focus_kline(connection, user_id)
            response = jsonify(result)
            response.headers["Cache-Control"] = "no-store"
            return response
        finally:
            connection.close()

    @app.get("/account")
    @user_required
    def account_page():
        return render_template("settings.html", page_name="account", settings_tab="account", is_guest=False)

    @app.get("/settings")
    @user_required
    def settings_page():
        tab = request.args.get("tab", "system").strip().lower()
        if tab not in {"system", "account"}:
            tab = "system"
        return render_template("settings.html", page_name="settings", settings_tab=tab, is_guest=False)

    @app.get("/api/dashboard")
    @login_required
    def dashboard_api():
        connection = connect(app.config["DATABASE"])
        viewer_id = _viewer_user_id(connection)
        # Native island polling is also a dashboard reader. Only the explicit
        # visible-page heartbeat may attest that focus is still in foreground.
        settings = get_settings(connection, viewer_id)
        now = _now(settings.get("timezone", "Asia/Shanghai"))
        try:
            release_expired_focus_locks(connection, now, commit=True)
            phase_ctx = sync_main_phase(connection, viewer_id, now)
            windows = {
                "morning": calculate_window(now, settings["morning_start"], settings["lunch_start"]),
                "library": calculate_window(now, settings["library_open"], settings["library_close"]),
            }
            pauses = _pause_map(connection)
            active_row = connection.execute("SELECT * FROM focus_sessions WHERE status = 'active' AND user_id = ? ORDER BY id DESC LIMIT 1", (viewer_id,)).fetchone()
            settlement_date = now.date().isoformat()
            daily_settlement = _settlement_for_viewer(get_daily_settlement(connection, viewer_id, settlement_date))
            focus_sessions = _focus_sessions(connection, now, pauses, viewer_id)
            sessions = [(start, end) for _, start, end in focus_sessions]
            own_dashboard = viewer_id is not None and viewer_id == current_user_id() and not is_guest()
            effective_end_day = (
                date.fromisoformat(phase_ctx["frozen_end_date"])
                if phase_ctx["is_locked"] and phase_ctx["frozen_end_date"]
                else now.date()
            )
            excluded_ranges = phase_ctx["excluded_ranges"]
            local_session_starts = [
                start.astimezone(now.tzinfo).date()
                for start, end in sessions
                if end > start and start.astimezone(now.tzinfo).date() <= effective_end_day
            ]
            first_checkin = connection.execute("SELECT min(created_day) FROM checkin_rules WHERE user_id=?", (viewer_id,)).fetchone()[0]
            first_task = connection.execute(
                "SELECT min(plan_date) FROM daily_tasks WHERE user_id=? AND (archived=0 OR archived_phase_id IS NOT NULL) AND plan_date BETWEEN ? AND ?",
                (viewer_id, (effective_end_day - timedelta(days=365)).isoformat(), effective_end_day.isoformat()),
            ).fetchone()[0] if own_dashboard else None
            auxiliary_dates = []
            for raw_day in (first_checkin, first_task):
                if raw_day:
                    try:
                        parsed_day = date.fromisoformat(str(raw_day)[:10])
                        if parsed_day <= effective_end_day:
                            auxiliary_dates.append(parsed_day)
                    except ValueError:
                        pass
            candidate_first = min(local_session_starts + auxiliary_dates, default=effective_end_day)
            heatmap_dates = active_heatmap_dates(candidate_first, effective_end_day, excluded_ranges, min_columns=25)
            focus_heat = aggregate_focus_heatmap(sessions, now, dates=heatmap_dates)
            today_rows = _today_focus_rows(connection, now, pauses, viewer_id)
            today_focus = summarize_today_focus(sessions, now)
            today_focus["count"] = len(today_rows)
            local_friends = _friend_diff_payload(connection, now, viewer_id, pauses, today_focus["seconds"]) if own_dashboard else []
            leaderboard_friend = None
            if own_dashboard:
                selected = settings.get(SELECTION_KEY, "")
                if selected.startswith("local:"):
                    match = next((friend for friend in local_friends if f"local:{friend['id']}" == selected), None)
                    if match:
                        leaderboard_friend = {"key": selected, "name": match["username"], "seconds": match["today_seconds"]}
                elif selected.startswith("blockcolc:"):
                    _, remote_friends = app.extensions["blockcolc_friends"].view(connection, viewer_id, now.tzinfo)
                    match = next((friend for friend in remote_friends if friend["key"] == selected), None)
                    if match and match["today_seconds"] is not None:
                        leaderboard_friend = {"key": selected, "name": match["username"], "seconds": match["today_seconds"]}
            scores = score_metrics(list_latest_scores(connection, viewer_id))
            score_history = score_metrics(list_scores(connection, viewer_id))
            plans = list_plans(connection, viewer_id)
            try:
                heatmap_visible_hours = _heatmap_hours(settings.get("heatmap_visible_hours", ""))
            except (TypeError, ValueError):
                heatmap_visible_hours = list(HEATMAP_HOURS)
            return jsonify({
                "now": now.isoformat(),
                "island_context": island_context(connection, viewer_id, now, trading_sessions_from_settings(settings))
                    if viewer_id is not None and not is_guest() and viewer_id == current_user_id() else None,
                "preferences": _ui_preferences(settings, viewer_id),
                "exam": exam_payload_from_phase(phase_ctx, settings, now),
                "main_phase": public_phase_context(phase_ctx, viewer_is_owner=own_dashboard),
                "today_focus": today_focus,
                "focus_investment": aggregate_focus_investment(focus_sessions, now),
                "focus_leaderboard": focus_leaderboard(focus_sessions, now),
                "daily_settlement": daily_settlement,
                "can_settle_today": bool(
                    not is_guest()
                    and not phase_ctx["is_locked"]
                    and daily_settlement is None
                ),
                "windows": windows,
                "focus": {
                    "active": _session_payload(dict(active_row), pauses.get(active_row["id"], []), now) if active_row else None,
                    "recent": _focus_rows(connection, now, pauses=pauses, user_id=viewer_id),
                    "today": today_rows,
                },
                "focus_items": list_focus_items(connection, viewer_id) if viewer_id is not None else [],
                "focus_modes": list_focus_modes(connection, viewer_id),
                "subjects": list_subjects(connection, viewer_id) if viewer_id is not None else [],
                "focus_messages": get_focus_messages(connection, viewer_id),
                "heatmap": focus_heat,
                "heatmap_dates": [d.isoformat() for d in heatmap_dates],
                "checkin_heatmap": checkin_heatmap(connection, viewer_id, now, len(focus_heat), dates=heatmap_dates),
                "daily_task_heatmap": daily_task_heatmap(connection, viewer_id, now, len(focus_heat), dates=heatmap_dates) if own_dashboard else [],
                "heatmap_visible_hours": heatmap_visible_hours,
                "scores": scores,
                "score_history": score_history,
                "daily_plan": daily_task_summary(connection, viewer_id, now) if viewer_id == current_user_id() and not is_guest() else None,
                "plans": plans,
                "friends": local_friends,
                "leaderboard_friend": leaderboard_friend,
                "viewer": get_user(connection, viewer_id),
            })
        finally:
            connection.close()

    @app.get("/api/focus")
    @login_required
    def focus_api():
        connection = connect(app.config["DATABASE"])
        try:
            now = _now("UTC")
            viewer_id = _viewer_user_id(connection)
            active = connection.execute("SELECT * FROM focus_sessions WHERE status = 'active' AND user_id = ? ORDER BY id DESC LIMIT 1", (viewer_id,)).fetchone()
            pauses = _pause_map(connection)
            return jsonify({
                "active": _session_payload(dict(active), pauses.get(active["id"], []), now) if active else None,
                "recent": _focus_rows(connection, now, pauses=pauses, user_id=viewer_id),
            })
        finally:
            connection.close()

    @app.get("/api/focus/interval")
    @login_required
    def focus_interval_api():
        requested_date = request.args.get("date", "")
        requested_hour = request.args.get("hour", "")
        try:
            parsed_date = datetime.strptime(requested_date, "%Y-%m-%d").date()
            if parsed_date.isoformat() != requested_date or parsed_date.year == 9999 and parsed_date.month == 12 and parsed_date.day == 31:
                raise ValueError
        except ValueError:
            return jsonify(error="invalid_date"), 400
        if requested_hour not in {str(hour) for hour in HEATMAP_HOURS}:
            return jsonify(error="invalid_hour"), 400
        hour = int(requested_hour)
        connection = connect(app.config["DATABASE"])
        try:
            viewer_id = _viewer_user_id(connection)
            settings = get_settings(connection, viewer_id)
            now = _now(settings.get("timezone", "Asia/Shanghai"))
            start = datetime.combine(parsed_date, datetime.min.time(), tzinfo=now.tzinfo).replace(hour=hour)
            end = start + timedelta(hours=2)
            pauses = _pause_map(connection)
            sessions = []
            totals = {}
            rows = connection.execute("SELECT * FROM focus_sessions WHERE user_id = ? ORDER BY started_at DESC, id DESC", (viewer_id,))
            for row in rows:
                detail = _detail_session(dict(row), pauses.get(row["id"], []), now, start, end)
                if detail["effective_seconds"] <= 0:
                    continue
                sessions.append(detail)
                totals[detail["subject"]] = totals.get(detail["subject"], 0) + detail["effective_seconds"]
            return jsonify(date=requested_date, hour=hour, total_seconds=sum(totals.values()),
                           subjects=[{"subject": name, "seconds": seconds} for name, seconds in sorted(totals.items(), key=lambda item: (-item[1], item[0]))],
                           sessions=sessions)
        finally:
            connection.close()

    @app.get("/api/focus/items/<int:focus_item_id>/summary")
    @login_required
    def focus_item_summary_api(focus_item_id):
        connection = connect(app.config["DATABASE"])
        try:
            viewer_id = _viewer_user_id(connection)
            item = get_focus_item(connection, viewer_id, focus_item_id) if viewer_id is not None else None
            if item is None:
                return jsonify(error="focus_item_not_found"), 404
            settings = get_settings(connection, viewer_id)
            now = _now(settings.get("timezone", "Asia/Shanghai"))
            start = now.replace(hour=0, minute=0, second=0, microsecond=0)
            end = start + timedelta(days=1)
            pauses = _pause_map(connection)
            rows = connection.execute("SELECT * FROM focus_sessions WHERE user_id = ? AND focus_item_id = ? ORDER BY started_at DESC, id DESC", (viewer_id, focus_item_id))
            today_seconds = all_time_seconds = today_count = 0
            recent = []
            for row in rows:
                row_data = dict(row)
                row_pauses = pauses.get(row["id"], [])
                detail = _detail_session(row_data, row_pauses, now)
                today = _detail_session(row_data, row_pauses, now, start, end)["effective_seconds"]
                all_time_seconds += detail["effective_seconds"]
                today_seconds += today
                today_count += int(today > 0)
                if len(recent) < 10:
                    recent.append(detail)
            return jsonify(item=item, today_seconds=today_seconds, all_time_seconds=all_time_seconds,
                           today_count=today_count, recent_sessions=recent)
        finally:
            connection.close()

    @app.post("/api/focus/start")
    @user_required
    def start_focus():
        payload = request.get_json(silent=True) or {}
        focus_item_id = payload.get("focus_item_id")
        daily_task_id = payload.get("daily_task_id")
        legacy_focus_item = str(payload.get("focus_item", payload.get("subject", ""))).strip()
        mode = str(payload.get("mode", "")).strip()
        client_token = str(payload.get("client_token", "")).strip()
        try:
            planned_minutes = int(payload.get("planned_minutes", 0))
        except (TypeError, ValueError):
            planned_minutes = 0
        if planned_minutes < 0:
            return jsonify(error="planned_minutes_must_be_non_negative"), 400
        if daily_task_id is not None and (type(daily_task_id) is not int or daily_task_id <= 0 or focus_item_id is None
                                         or not 1 <= planned_minutes <= 1440):
            return jsonify(error="invalid_daily_task_focus"), 400
        if focus_item_id is not None:
            try:
                focus_item_id = int(focus_item_id)
            except (TypeError, ValueError):
                return jsonify(error="focus_item_and_mode_required"), 400
        if focus_item_id is None and not legacy_focus_item:
            return jsonify(error="focus_item_and_mode_required"), 400
        if not mode:
            return jsonify(error="focus_item_and_mode_required"), 400
        connection = connect(app.config["DATABASE"])
        try:
            connection.execute("BEGIN IMMEDIATE")
            settings = get_settings(connection, current_user_id())
            local_date = _now(settings.get("timezone", "Asia/Shanghai")).date().isoformat()
            if get_daily_settlement(connection, current_user_id(), local_date):
                connection.rollback()
                return jsonify(error="daily_focus_already_settled"), 409
            if client_token:
                existing = connection.execute("SELECT * FROM focus_sessions WHERE client_token = ? AND user_id = ?", (client_token, current_user_id())).fetchone()
                if existing:
                    connection.commit()
                    return jsonify(session=_row(connection, existing["id"]), idempotent=True), 200
                # Tokens are globally unique in SQLite; a different account's
                # token must never return that account's session payload.
                if connection.execute("SELECT 1 FROM focus_sessions WHERE client_token = ?", (client_token,)).fetchone():
                    connection.rollback()
                    return jsonify(error="client_token_conflict"), 409
            selected_item = (
                get_focus_item(connection, current_user_id(), focus_item_id)
                if focus_item_id is not None
                else get_focus_item_by_name(connection, current_user_id(), legacy_focus_item)
            )
            if not selected_item:
                connection.rollback()
                return jsonify(error="focus_item_not_found" if focus_item_id is not None else "subject_not_found"), 404
            subject_id = int(selected_item["subject_id"])
            subject = selected_item["label"]
            if daily_task_id is not None:
                task = connection.execute(
                    "SELECT * FROM daily_tasks WHERE id=? AND user_id=? AND plan_date=? AND archived=0",
                    (daily_task_id, current_user_id(), local_date),
                ).fetchone()
                if not task:
                    return jsonify(error="daily_task_not_found"), 404
                if task["completed"] or (task["focus_item_id"] and task["focus_item_id"] != selected_item["id"]) or (
                    task["subject_id"] and task["subject_id"] != subject_id
                ):
                    return jsonify(error="daily_task_changed"), 409
            active = connection.execute("SELECT id FROM focus_sessions WHERE status = 'active' AND user_id = ? LIMIT 1", (current_user_id(),)).fetchone()
            if active:
                connection.rollback()
                return jsonify(error="focus_already_active"), 409
            started_at = _now("UTC").isoformat()
            cursor = connection.execute(
                "INSERT INTO focus_sessions(user_id, subject_id, focus_item_id, subject, mode, planned_minutes, started_at, status, client_token, last_foreground_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)",
                (current_user_id(), subject_id, focus_item_id, subject, mode, planned_minutes, started_at, client_token or None, started_at),
            )
            if daily_task_id is not None:
                connection.execute(
                    "INSERT INTO daily_task_focus_links(session_id,task_id,user_id,updated_at) VALUES (?,?,?,?)",
                    (cursor.lastrowid, daily_task_id, current_user_id(), started_at),
                )
                connection.execute("UPDATE daily_tasks SET revision=revision+1,updated_at=? WHERE id=? AND user_id=?",
                                   (started_at, daily_task_id, current_user_id()))
            connection.commit()
            _refresh_focus_kline(connection, current_user_id(), settings)
            return jsonify(session=_row(connection, cursor.lastrowid)), 201
        finally:
            connection.close()

    @app.post("/api/daily-settlement")
    @user_required
    def settle_today():
        requested = request.get_json(silent=True)
        if not isinstance(requested, dict):
            return jsonify(error="json_object_required"), 400
        expected_date = requested.get("expected_date")
        if expected_date is not None:
            try:
                if not isinstance(expected_date, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", expected_date):
                    raise ValueError
                datetime.strptime(expected_date, "%Y-%m-%d")
            except ValueError:
                return jsonify(error="invalid_settlement_date"), 400
        if "session_id" in requested and requested["session_id"] is not None:
            if type(requested["session_id"]) is not int or requested["session_id"] <= 0:
                return jsonify(error="invalid_session_id"), 400
        connection = connect(app.config["DATABASE"])
        try:
            connection.execute("BEGIN IMMEDIATE")
            user_id = current_user_id()
            settings = get_settings(connection, user_id)
            now = _now(settings.get("timezone", "Asia/Shanghai"))
            settlement_date = now.date().isoformat()
            if sync_main_phase(connection, user_id, now)["is_locked"]:
                connection.rollback()
                return jsonify(error="main_phase_locked"), 409
            # A delayed retry for yesterday must return yesterday's immutable
            # report without ending a new session or settling another day.
            existing = get_daily_settlement(connection, user_id, expected_date or settlement_date)
            if existing:
                connection.commit()
                existing_sessions = _focus_sessions(connection, now, _pause_map(connection), user_id)
                return jsonify(
                    settlement=existing, report=existing["report"], ended_session=None,
                    focus_state=current_focus_state(connection, user_id),
                    leaderboard=focus_leaderboard(existing_sessions, now), idempotent=True,
                ), 200
            if expected_date is not None and expected_date != settlement_date:
                connection.rollback()
                return jsonify(error="settlement_date_changed", current_date=settlement_date), 409
            active = connection.execute(
                "SELECT * FROM focus_sessions WHERE status = 'active' AND user_id = ? ORDER BY id DESC LIMIT 1",
                (user_id,),
            ).fetchone()
            if "session_id" in requested and requested["session_id"] != (int(active["id"]) if active else None):
                connection.rollback()
                return jsonify(error="focus_session_changed"), 409
            ended_session_id = None
            if active:
                ended_at = now.astimezone(timezone.utc)
                # Closing a reporter-backed row removes its live timeout cap.
                # Preserve that same cap in the durable end timestamp.
                if active["reporter_source"] and active["last_foreground_at"]:
                    last_seen = datetime.fromisoformat(active["last_foreground_at"]).astimezone(timezone.utc)
                    ended_at = min(ended_at, last_seen + timedelta(seconds=REPORTER_HEARTBEAT_TIMEOUT_SECONDS))
                ended_session_id = int(active["id"])
                finish_focus_session(connection, ended_session_id, ended_at.isoformat(), "daily_settlement")
            pauses = _pause_map(connection)
            focus_sessions = _focus_sessions(connection, now, pauses, user_id)
            today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
            today_seconds, today_subject_totals = _focus_day_metrics(focus_sessions, today_start)
            yesterday_seconds, _ = _focus_day_metrics(focus_sessions, today_start - timedelta(days=1))
            today_rows = _today_focus_rows(connection, now, pauses, user_id)
            top_subject, top_subject_seconds = (None, 0)
            if today_subject_totals:
                top_subject, top_subject_seconds = sorted(
                    today_subject_totals.items(), key=lambda item: (-item[1], item[0])
                )[0]
            payload = {
                "user_id": user_id,
                "settlement_date": settlement_date,
                "settled_at": now.astimezone(timezone.utc).isoformat(),
                "total_seconds": today_seconds,
                "yesterday_seconds": yesterday_seconds,
                "delta_seconds": today_seconds - yesterday_seconds,
                "target_seconds": DAILY_TARGET_SECONDS,
                "completion": round(today_seconds / DAILY_TARGET_SECONDS, 4),
                "session_count": len(today_rows),
                "top_subject": top_subject,
                "top_subject_seconds": top_subject_seconds,
            }
            leaderboard = focus_leaderboard(focus_sessions, now)
            user = get_user(connection, user_id)
            report = build_settlement_report(
                payload, timezone_name=settings.get("timezone", "Asia/Shanghai"),
                username=user["username"] if user else None, today_rows=today_rows,
                subject_names={row["id"]: row["name"] for row in list_subjects(connection, user_id)},
                leaderboard=leaderboard,
                index_payload=_focus_kline_payload(connection, user_id, settings, now),
                checkins=checkin_settlement_snapshot(connection, user_id, now),
                daily_tasks=daily_task_catalog(connection, user_id, now, settlement_date),
            )
            cursor = connection.execute(
                """INSERT INTO daily_settlements(
                    user_id, settlement_date, settled_at, total_seconds, yesterday_seconds,
                    delta_seconds, target_seconds, completion, session_count,
                    top_subject, top_subject_seconds, report_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (*tuple(payload[key] for key in (
                    "user_id", "settlement_date", "settled_at", "total_seconds", "yesterday_seconds",
                    "delta_seconds", "target_seconds", "completion", "session_count",
                    "top_subject", "top_subject_seconds",
                )), json.dumps(report, ensure_ascii=False, separators=(",", ":"))),
            )
            ended_session = _row(connection, ended_session_id, now) if ended_session_id is not None else None
            enqueue_daily_task_push(connection, user_id, {**payload, "id":cursor.lastrowid}, report["daily_tasks"], now)
            connection.commit()
            payload["id"] = cursor.lastrowid
            payload["report"] = report
            _refresh_focus_kline(connection, user_id, settings)
            return jsonify(
                settlement=payload, report=report, ended_session=ended_session,
                focus_state={"state": "rest", "is_focusing": False, "is_paused": False},
                leaderboard=leaderboard, idempotent=False,
            ), 201
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    @app.delete("/api/daily-settlement")
    @user_required
    def cancel_daily_settlement():
        requested = request.get_json(silent=True)
        if not isinstance(requested, dict):
            return jsonify(error="json_object_required"), 400
        expected_date = requested.get("expected_date")
        try:
            if not isinstance(expected_date, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", expected_date):
                raise ValueError
            datetime.strptime(expected_date, "%Y-%m-%d")
        except ValueError:
            return jsonify(error="invalid_settlement_date"), 400
        settlement_id = requested.get("settlement_id")
        if type(settlement_id) is not int or settlement_id <= 0:
            return jsonify(error="invalid_settlement_id"), 400
        connection = connect(app.config["DATABASE"])
        try:
            connection.execute("BEGIN IMMEDIATE")
            user_id = current_user_id()
            settings = get_settings(connection, user_id)
            today = _now(settings.get("timezone", "Asia/Shanghai")).date().isoformat()
            if expected_date != today:
                connection.rollback()
                return jsonify(error="settlement_date_changed", current_date=today), 409
            existing = get_daily_settlement(connection, user_id, today)
            if existing and existing["id"] != settlement_id:
                connection.rollback()
                return jsonify(error="settlement_changed"), 409
            if existing:
                # Reopen the day without changing any completed focus records.
                # The id guard prevents a delayed retry deleting a newer report.
                cancel_daily_task_push(connection, user_id, existing, _now("UTC"))
                connection.execute(
                    "DELETE FROM daily_settlements WHERE id = ? AND user_id = ?",
                    (settlement_id, user_id),
                )
            connection.commit()
            return jsonify(settlement=None, current_date=today, idempotent=existing is None)
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    @app.get("/api/daily-settlement/report")
    @login_required
    def daily_settlement_report():
        connection = connect(app.config["DATABASE"])
        try:
            viewer_id = _viewer_user_id(connection)
            settings = get_settings(connection, viewer_id)
            settlement_date = request.args.get("date", _now(settings.get("timezone", "Asia/Shanghai")).date().isoformat())
            try:
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", settlement_date):
                    raise ValueError
                datetime.strptime(settlement_date, "%Y-%m-%d")
            except ValueError:
                return jsonify(error="invalid_settlement_date"), 400
            settlement = _settlement_for_viewer(get_daily_settlement(connection, viewer_id, settlement_date))
            if not settlement:
                return jsonify(error="daily_settlement_not_found"), 404
            response = jsonify(settlement=settlement, report=settlement["report"])
            response.headers["Cache-Control"] = "no-store"
            return response
        finally:
            connection.close()

    @app.post("/api/focus/end")
    @user_required
    def end_focus():
        payload = request.get_json(silent=True) or {}
        session_id = payload.get("session_id")
        connection = connect(app.config["DATABASE"])
        try:
            connection.execute("BEGIN IMMEDIATE")
            if session_id is None:
                row = connection.execute("SELECT id FROM focus_sessions WHERE status = 'active' AND user_id = ? ORDER BY id DESC LIMIT 1", (current_user_id(),)).fetchone()
                session_id = row["id"] if row else None
            row = connection.execute("SELECT * FROM focus_sessions WHERE id = ? AND user_id = ? AND status = 'active'", (session_id, current_user_id())).fetchone()
            if not row:
                connection.rollback()
                return jsonify(error="active_focus_not_found"), 404
            ended_at = _now("UTC").isoformat()
            finish_focus_session(connection, int(session_id), ended_at)
            connection.commit()
            _refresh_focus_kline(connection, current_user_id())
            return jsonify(session=_row(connection, int(session_id)))
        finally:
            connection.close()

    @app.post("/api/focus/pause")
    @user_required
    def pause_focus():
        payload = request.get_json(silent=True) or {}
        session_id = payload.get("session_id")
        should_pause = payload.get("paused")
        if not isinstance(should_pause, bool):
            return jsonify(error="paused_boolean_required"), 400
        connection = connect(app.config["DATABASE"])
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM focus_sessions WHERE id = ? AND user_id = ? AND status = 'active'", (session_id, current_user_id())).fetchone()
            if not row:
                connection.rollback()
                return jsonify(error="active_focus_not_found"), 404
            open_pause = connection.execute("SELECT id FROM focus_pauses WHERE session_id = ? AND ended_at IS NULL", (session_id,)).fetchone()
            now = _now("UTC").isoformat()
            if should_pause and not open_pause:
                connection.execute("INSERT INTO focus_pauses(session_id, started_at) VALUES (?, ?)", (session_id, now))
                connection.execute("UPDATE focus_sessions SET interruption_count = interruption_count + 1, last_foreground_at = ? WHERE id = ?", (now, session_id))
            elif not should_pause and open_pause:
                connection.execute("UPDATE focus_pauses SET ended_at = ? WHERE id = ?", (now, open_pause["id"]))
                connection.execute("UPDATE focus_sessions SET last_foreground_at = ? WHERE id = ?", (now, session_id))
            connection.commit()
            _refresh_focus_kline(connection, current_user_id())
            return jsonify(session=_row(connection, int(session_id)))
        finally:
            connection.close()

    @app.post("/api/focus/lock")
    @user_required
    def lock_focus():
        payload = request.get_json(silent=True) or {}
        session_id = payload.get("session_id")
        duration_minutes = payload.get("duration_minutes")
        if type(duration_minutes) is not int or not 1 <= duration_minutes <= 480:
            return jsonify(error="invalid_lock_duration"), 400
        now_utc = _now("UTC")
        connection = connect(app.config["DATABASE"])
        try:
            connection.execute("BEGIN IMMEDIATE")
            release_expired_focus_locks(connection, now_utc, commit=False)
            if session_id is None:
                active = connection.execute(
                    "SELECT id FROM focus_sessions WHERE status = 'active' AND user_id = ? ORDER BY id DESC LIMIT 1",
                    (current_user_id(),),
                ).fetchone()
                session_id = active["id"] if active else None
            row = connection.execute(
                "SELECT id, focus_locked FROM focus_sessions WHERE id = ? AND user_id = ? AND status = 'active'",
                (session_id, current_user_id()),
            ).fetchone()
            if not row:
                connection.rollback()
                return jsonify(error="active_focus_not_found"), 404
            if row["focus_locked"]:
                connection.rollback()
                return jsonify(error="focus_already_locked"), 409
            locked_until = (now_utc + timedelta(minutes=duration_minutes)).isoformat()
            connection.execute(
                "UPDATE focus_sessions SET focus_locked = 1, focus_locked_until = ?, last_foreground_at = ? WHERE id = ?",
                (locked_until, now_utc.isoformat(), row["id"]),
            )
            connection.commit()
            return jsonify(session=_row(connection, int(row["id"]), now_utc))
        finally:
            connection.close()

    @app.post("/api/focus/heartbeat")
    @login_required
    def focus_heartbeat():
        payload = request.get_json(silent=True) or {}
        try:
            session_id = int(payload["session_id"]) if payload.get("session_id") is not None else None
        except (TypeError, ValueError):
            return jsonify(error="invalid_session_id"), 400
        connection = connect(app.config["DATABASE"])
        try:
            result = record_foreground_heartbeat(
                connection,
                _now("UTC"),
                user_id=None if is_guest() else current_user_id(),
                session_id=session_id,
                allow_recovery=payload.get("allow_recovery") is True,
                foreground=payload.get("foreground") is not False and (
                    not request.user_agent.string.startswith("MutsumiFocus/")
                    or payload.get("foreground") is True
                ),
            )
            if result["recovered"]:
                _refresh_focus_kline(connection, current_user_id())
            return jsonify(result)
        finally:
            connection.close()

    @app.post("/api/migration/code")
    @admin_required
    def migration_code():
        connection = connect(app.config["DATABASE"])
        try:
            return jsonify(create_migration_code(connection, _now("UTC")))
        finally:
            connection.close()

    @app.get("/api/migration/export")
    def migration_export():
        code = request.headers.get("X-Migration-Code", "").strip()
        if not code:
            return jsonify(error="migration_code_required"), 401
        connection = connect(app.config["DATABASE"])
        try:
            now = _now("UTC")
            if not consume_migration_code(connection, code, now):
                return jsonify(error="invalid_or_expired_migration_code"), 401
            package = export_migration_data(connection, now)
            response = jsonify(package)
            response.headers["Cache-Control"] = "no-store"
            response.headers["Content-Disposition"] = 'attachment; filename="408-dashboard-migration.json"'
            return response
        finally:
            connection.close()

    @app.route("/api/subjects", methods=["GET", "POST"])
    @user_required
    def subjects_api():
        connection = connect(app.config["DATABASE"])
        try:
            user_id = current_user_id()
            if request.method == "POST":
                payload = request.get_json(silent=True) or {}
                try:
                    create_subject(connection, user_id, payload.get("name", ""), payload.get("target", 100))
                except ValueError as error:
                    return jsonify(error=str(error)), 400
                except sqlite3.IntegrityError:
                    return jsonify(error="duplicate_subject"), 409
                connection.commit()
            return jsonify(subjects=list_subjects(connection, user_id)), 201 if request.method == "POST" else 200
        finally:
            connection.close()

    @app.route("/api/subjects/<int:subject_id>", methods=["PATCH", "DELETE"])
    @user_required
    def subject_api(subject_id: int):
        connection = connect(app.config["DATABASE"])
        try:
            user_id = current_user_id()
            if request.method == "DELETE":
                if not delete_subject(connection, user_id, subject_id):
                    return jsonify(error="subject_not_found"), 404
                connection.commit()
                return jsonify(subjects=list_subjects(connection, user_id))
            existing = get_subject(connection, user_id, subject_id)
            if not existing:
                return jsonify(error="subject_not_found"), 404
            payload = request.get_json(silent=True) or {}
            try:
                update_subject(
                    connection,
                    user_id,
                    subject_id,
                    payload.get("name", existing["name"]),
                    payload.get("target", existing["target_score"]),
                )
            except ValueError as error:
                return jsonify(error=str(error)), 400
            except sqlite3.IntegrityError:
                return jsonify(error="duplicate_subject"), 409
            connection.commit()
            return jsonify(subjects=list_subjects(connection, user_id))
        finally:
            connection.close()

    @app.route("/api/focus-items", methods=["GET", "POST"])
    @user_required
    def focus_items_api():
        connection = connect(app.config["DATABASE"])
        try:
            user_id = current_user_id()
            if request.method == "POST":
                payload = request.get_json(silent=True) or {}
                try:
                    subject_id = int(payload.get("subject_id"))
                    create_focus_item(connection, user_id, subject_id, payload.get("name", ""), payload.get("expected_minutes", 0))
                except (TypeError, ValueError) as error:
                    if str(error) == "subject_not_found":
                        return jsonify(error="subject_not_found"), 404
                    return jsonify(error=str(error)), 400
                except sqlite3.IntegrityError:
                    return jsonify(error="duplicate_focus_item"), 409
                connection.commit()
            return jsonify(focus_items=list_focus_items(connection, user_id)), 201 if request.method == "POST" else 200
        finally:
            connection.close()

    @app.route("/api/focus-items/<int:focus_item_id>", methods=["PATCH", "DELETE"])
    @user_required
    def focus_item_api(focus_item_id: int):
        connection = connect(app.config["DATABASE"])
        try:
            user_id = current_user_id()
            if request.method == "DELETE":
                if not delete_focus_item(connection, user_id, focus_item_id):
                    return jsonify(error="focus_item_not_found"), 404
                connection.commit()
                return jsonify(focus_items=list_focus_items(connection, user_id))
            existing = get_focus_item(connection, user_id, focus_item_id)
            if not existing:
                return jsonify(error="focus_item_not_found"), 404
            payload = request.get_json(silent=True) or {}
            try:
                subject_id = int(payload.get("subject_id", existing["subject_id"]))
                update_focus_item(
                    connection,
                    user_id,
                    focus_item_id,
                    subject_id,
                    payload.get("name", existing["name"]),
                    payload.get("expected_minutes"),
                )
            except (TypeError, ValueError) as error:
                if str(error) == "subject_not_found":
                    return jsonify(error="subject_not_found"), 404
                return jsonify(error=str(error)), 400
            except sqlite3.IntegrityError:
                return jsonify(error="duplicate_focus_item"), 409
            connection.commit()
            return jsonify(focus_items=list_focus_items(connection, user_id))
        finally:
            connection.close()

    @app.put("/api/focus-items/order")
    @user_required
    def focus_item_order_api():
        payload = request.get_json(silent=True) or {}
        focus_item_ids = payload.get("focus_item_ids")
        if not isinstance(focus_item_ids, list):
            return jsonify(error="invalid_focus_item_order"), 400
        connection = connect(app.config["DATABASE"])
        try:
            try:
                items = reorder_focus_items(connection, current_user_id(), focus_item_ids)
            except (TypeError, ValueError):
                return jsonify(error="invalid_focus_item_order"), 400
            connection.commit()
            return jsonify(focus_items=items)
        finally:
            connection.close()

    @app.route("/api/settings", methods=["GET", "PATCH"])
    @user_required
    def settings_api():
        connection = connect(app.config["DATABASE"])
        try:
            if request.method == "PATCH":
                payload = request.get_json(silent=True)
                if not isinstance(payload, dict):
                    return jsonify(error="invalid_settings"), 400
                if "focus_subjects" in payload:
                    return jsonify(error="subject_crud_required"), 400
                try:
                    messages = _focus_messages(payload["focus_messages"]) if "focus_messages" in payload else None
                    if "quick_focus_count" in payload:
                        value = payload["quick_focus_count"]
                        if type(value) is not int or not 2 <= value <= 8:
                            raise ValueError("invalid_quick_focus_count")
                    if "theme_mode" in payload and payload["theme_mode"] not in ("system", "light", "dark"):
                        raise ValueError("invalid_theme_mode")
                    if "theme_palette" in payload and payload["theme_palette"] not in ("clay", "sage", "ocean"):
                        raise ValueError("invalid_theme_palette")
                except ValueError as error:
                    return jsonify(error=str(error)), 400
                except sqlite3.IntegrityError:
                    return jsonify(error="duplicate_subject"), 409
                kline_keys = set(SETTING_KEYS.values())
                current_settings = get_settings(connection, current_user_id())
                allowed = {"morning_start", "lunch_start", "library_open", "library_close", "exam_date", "timezone", "heatmap_visible_hours", "quick_focus_count", "theme_mode", "theme_palette"} | kline_keys
                kline_values = {}
                if any(key in payload for key in kline_keys):
                    try:
                        kline_values = validate_setting_payload(payload, current_settings)
                    except ValueError as error:
                        return jsonify(error=str(error)), 400
                updates = {}
                for key, value in payload.items():
                    if key not in allowed:
                        continue
                    if key in kline_values:
                        value = kline_values[key]
                    if key.endswith("_start") or key.endswith("_close") or key == "library_open":
                        if not isinstance(value, str) or not TIME_RE.fullmatch(value):
                            return jsonify(error=f"invalid_time:{key}"), 400
                    if key == "exam_date":
                        try:
                            datetime.fromisoformat(value)
                        except (TypeError, ValueError):
                            return jsonify(error="invalid_exam_date"), 400
                    if key == "heatmap_visible_hours":
                        try:
                            value = ",".join(str(hour) for hour in _heatmap_hours(value))
                        except (TypeError, ValueError):
                            return jsonify(error="invalid_heatmap_visible_hours"), 400
                    updates[key] = str(value)
                if messages is not None:
                    save_focus_messages(connection, messages, current_user_id())
                for key, value in updates.items():
                    connection.execute(
                        "INSERT INTO user_settings(user_id, key, value) VALUES (?, ?, ?) ON CONFLICT(user_id, key) DO UPDATE SET value = excluded.value",
                        (current_user_id(), key, value),
                    )
                if "exam_date" in updates or "phase_name" in payload:
                    try:
                        sync_active_phase_from_settings(
                            connection,
                            current_user_id(),
                            exam_date=updates.get("exam_date"),
                            phase_name=payload.get("phase_name") if "phase_name" in payload else None,
                            now=_now("UTC"),
                        )
                    except ReporterError as error:
                        connection.rollback()
                        return jsonify(error=error.code), error.status
                connection.commit()
                # Display preferences do not affect the derived index. Only
                # refresh when a schedule, timezone or model parameter changed.
                index_source_keys = kline_keys | {"timezone", "morning_start", "lunch_start", "library_open", "library_close"}
                changed_keys = {key for key, value in updates.items() if current_settings.get(key) != value}
                if index_source_keys.intersection(changed_keys):
                    _refresh_focus_kline(connection, current_user_id())
            user_id = current_user_id()
            phase_ctx = sync_main_phase(connection, user_id, _now("UTC"))
            settings_data = get_settings(connection, user_id)
            active_or_ended = phase_ctx["active_phase"] or phase_ctx["ended_phase"]
            if active_or_ended:
                settings_data["phase_name"] = active_or_ended["name"]
            return jsonify(
                settings=settings_data,
                main_phase=public_phase_context(phase_ctx, viewer_is_owner=True),
                focus_items=list_focus_items(connection, user_id),
                focus_modes=list_focus_modes(connection, user_id),
                subjects=list_subjects(connection, user_id),
                focus_messages=get_focus_messages(connection, user_id),
            )
        finally:
            connection.close()

    @app.route("/api/invitations", methods=["GET", "POST"])
    @admin_required
    def invitations_api():
        connection = connect(app.config["DATABASE"])
        try:
            if request.method == "POST":
                owner_id = current_user_id()
                while True:
                    code = secrets.token_urlsafe(7).replace("-", "").replace("_", "")[:10].upper()
                    if not connection.execute("SELECT 1 FROM invitations WHERE code = ?", (code,)).fetchone():
                        break
                issue_invitation(connection, owner_id, code, _now("UTC").isoformat())
                connection.commit()
            invitations = list_invitations(connection, current_user_id())
            for invitation in invitations:
                invitation["url"] = url_for("register", code=invitation["code"], _external=True)
            return jsonify(invitations=invitations)
        finally:
            connection.close()

    @app.get("/api/friends/search")
    @user_required
    def search_friends():
        query = request.args.get("q", "").strip()
        if len(query) < 1:
            return jsonify(users=[])
        connection = connect(app.config["DATABASE"])
        try:
            users = connection.execute(
                "SELECT id, username FROM users WHERE id != ? AND username LIKE ? COLLATE NOCASE ORDER BY username COLLATE NOCASE LIMIT 10",
                (current_user_id(), f"%{query}%"),
            ).fetchall()
            friend_ids = {row["id"] for row in list_friends(connection, current_user_id())}
            return jsonify(users=[{"id": row["id"], "username": row["username"], "is_friend": row["id"] in friend_ids} for row in users])
        finally:
            connection.close()

    @app.route("/api/friends", methods=["GET", "POST"])
    @user_required
    def friends_api():
        connection = connect(app.config["DATABASE"])
        try:
            if request.method == "POST":
                payload = request.get_json(silent=True) or {}
                friend = get_user_by_username(connection, str(payload.get("username", "")).strip())
                if not friend:
                    return jsonify(error="user_not_found"), 404
                try:
                    add_friend(connection, current_user_id(), friend["id"], _now("UTC").isoformat())
                except ValueError as error:
                    return jsonify(error=str(error)), 400
                except sqlite3.IntegrityError:
                    return jsonify(error="already_friend"), 409
                connection.commit()
            user_id = current_user_id()
            settings = get_settings(connection, user_id)
            zone = _now(settings.get("timezone", "Asia/Shanghai")).tzinfo
            link, remote = app.extensions["blockcolc_friends"].view(connection, user_id, zone)
            friends = _local_friend_options(connection, user_id) + remote
            selected = settings.get(SELECTION_KEY)
            response = jsonify(friends=friends, blockcolc=link,
                               selected_friend=selected if any(friend["key"] == selected for friend in friends) else None)
            response.headers["Cache-Control"] = "no-store"
            return response
        finally:
            connection.close()

    @app.put("/api/friends/leaderboard-selection")
    @user_required
    def select_leaderboard_friend():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or "key" not in payload:
            return jsonify(error="invalid_leaderboard_friend"), 400
        key = payload["key"]
        if key is not None and (not isinstance(key, str) or len(key) > 105):
            return jsonify(error="invalid_leaderboard_friend"), 400
        user_id = current_user_id()
        connection = connect(app.config["DATABASE"])
        try:
            connection.execute("BEGIN IMMEDIATE")
            if key is None:
                connection.execute("DELETE FROM user_settings WHERE user_id=? AND key=?", (user_id, SELECTION_KEY))
            else:
                friends = _local_friend_options(connection, user_id)
                if key.startswith("blockcolc:"):
                    _, friends = app.extensions["blockcolc_friends"].view(connection, user_id, refresh=False)
                if not any(friend["key"] == key for friend in friends):
                    return jsonify(error="friend_not_found"), 404
                connection.execute(
                    "INSERT INTO user_settings(user_id, key, value) VALUES (?, ?, ?) "
                    "ON CONFLICT(user_id, key) DO UPDATE SET value=excluded.value",
                    (user_id, SELECTION_KEY, key),
                )
            connection.commit()
            return jsonify(ok=True)
        finally:
            connection.close()

    @app.delete("/api/friends/<username>")
    @user_required
    def delete_friend(username):
        connection = connect(app.config["DATABASE"])
        try:
            friend = get_user_by_username(connection, username)
            if not friend:
                return jsonify(error="user_not_found"), 404
            remove_friend(connection, current_user_id(), friend["id"])
            connection.commit()
            return jsonify(ok=True)
        finally:
            connection.close()

    @app.route("/api/scores", methods=["GET", "POST"])
    @login_required
    def scores_api():
        if request.method == "POST" and is_guest():
            return jsonify(error="guest_read_only"), 403
        connection = connect(app.config["DATABASE"])
        try:
            if request.method == "POST":
                payload = request.get_json(silent=True) or {}
                try:
                    score = float(payload["score"])
                except (KeyError, TypeError, ValueError):
                    return jsonify(error="invalid_score_payload"), 400
                subject_id = payload.get("subject_id")
                subject = str(payload.get("subject", "")).strip()
                if subject_id is not None:
                    try:
                        selected_subject = get_subject(connection, current_user_id(), int(subject_id))
                    except (TypeError, ValueError):
                        selected_subject = None
                    if not selected_subject:
                        return jsonify(error="subject_not_found"), 404
                    subject_id = int(selected_subject["id"])
                    subject = selected_subject["name"]
                    target = float(selected_subject["target_score"])
                else:
                    selected_subject = get_subject_by_name(connection, current_user_id(), subject) if subject else None
                    if not selected_subject:
                        return jsonify(error="subject_not_found"), 404
                    subject_id = int(selected_subject["id"])
                    subject = selected_subject["name"]
                    target = float(selected_subject["target_score"])
                # The paper-tape UI intentionally exposes 000–199, but the
                # endpoint remains compatible with existing clients and
                # historical score scales that can exceed 199.
                if not subject or score < 0 or target <= 0:
                    return jsonify(error="invalid_score_payload"), 400
                settings = get_settings(connection, current_user_id())
                exam_date = payload.get("exam_date") or _now(settings.get("timezone", "Asia/Shanghai")).date().isoformat()
                connection.execute(
                    "INSERT INTO scores(user_id, subject_id, subject, exam_date, score, target) VALUES (?, ?, ?, ?, ?, ?)",
                    (current_user_id(), subject_id, subject, exam_date, score, target),
                )
                connection.commit()
            return jsonify(scores=score_metrics(list_latest_scores(connection, current_user_id())))
        finally:
            connection.close()

    @app.route("/api/plans", methods=["GET", "POST"])
    @login_required
    def plans_api():
        if request.method == "POST" and is_guest():
            return jsonify(error="guest_read_only"), 403
        connection = connect(app.config["DATABASE"])
        try:
            if request.method == "POST":
                payload = request.get_json(silent=True) or {}
                try:
                    target_minutes = int(payload["target_minutes"])
                    completed_minutes = int(payload.get("completed_minutes", 0))
                except (KeyError, TypeError, ValueError):
                    return jsonify(error="invalid_plan_payload"), 400
                subject_id = payload.get("subject_id")
                subject = str(payload.get("subject", "")).strip()
                if subject_id is not None:
                    try:
                        selected_subject = get_subject(connection, current_user_id(), int(subject_id))
                    except (TypeError, ValueError):
                        selected_subject = None
                    if not selected_subject:
                        return jsonify(error="subject_not_found"), 404
                    subject_id = int(selected_subject["id"])
                    subject = selected_subject["name"]
                elif subject:
                    selected_subject = get_subject_by_name(connection, current_user_id(), subject)
                    if not selected_subject:
                        return jsonify(error="subject_not_found"), 404
                    subject_id = int(selected_subject["id"])
                    subject = selected_subject["name"]
                if not payload.get("week_start") or not subject or not payload.get("title") or target_minutes <= 0 or completed_minutes < 0:
                    return jsonify(error="invalid_plan_payload"), 400
                connection.execute("INSERT INTO plans(user_id, subject_id, week_start, subject, title, target_minutes, completed_minutes) VALUES (?, ?, ?, ?, ?, ?, ?)", (current_user_id(), subject_id, payload["week_start"], subject, payload["title"], target_minutes, completed_minutes))
                connection.commit()
            return jsonify(plans=list_plans(connection, current_user_id()))
        finally:
            connection.close()

    register_main_phases(app, _viewer_user_id, now_provider=_now)
