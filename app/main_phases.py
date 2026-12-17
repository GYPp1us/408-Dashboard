"""Main-phase lifecycle, off-season freezing, archiving, and settlement showcase data."""
from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Iterable, Sequence
from zoneinfo import ZoneInfo

from flask import jsonify, request

from .auth import current_user_id, is_guest, login_required, user_required
from .db import connect, get_settings, get_user
from .focus_reporter import ReporterError
from .services import current_time, seconds_until_exam

DEFAULT_PHASE_NAME = "考研"
MAX_PHASE_NAME_LENGTH = 32


def _set_user_setting(conn: sqlite3.Connection, user_id: int, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO user_settings(user_id, key, value) VALUES (?, ?, ?) "
        "ON CONFLICT(user_id, key) DO UPDATE SET value = excluded.value",
        (user_id, key, str(value)),
    )


def _zone(timezone_name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(timezone_name or "Asia/Shanghai")
    except Exception:
        return ZoneInfo("Asia/Shanghai")


def _local_now(conn: sqlite3.Connection, user_id: int, now: datetime) -> tuple[datetime, dict[str, Any]]:
    settings = get_settings(conn, user_id)
    return now.astimezone(_zone(settings.get("timezone"))), settings


def _parse_iso_date(value: Any, code: str = "invalid_target_date") -> date:
    if not isinstance(value, str) or len(value.strip()) != 10:
        raise ReporterError(code, 400)
    try:
        parsed = date.fromisoformat(value.strip())
    except ValueError as exc:
        raise ReporterError(code, 400) from exc
    if parsed.isoformat() != value.strip():
        raise ReporterError(code, 400)
    return parsed


def _parse_phase_name(value: Any) -> str:
    if not isinstance(value, str):
        raise ReporterError("invalid_phase_name", 400)
    cleaned = " ".join(value.strip().split())
    if not 1 <= len(cleaned) <= MAX_PHASE_NAME_LENGTH:
        raise ReporterError("invalid_phase_name", 400)
    return cleaned


def compute_excluded_ranges(phases: Sequence[dict[str, Any]]) -> tuple[tuple[date, date], ...]:
    """Return closed off-season calendar intervals (inclusive) between consecutive phases."""
    ordered = sorted(phases, key=lambda row: int(row["id"]))
    ranges: list[tuple[date, date]] = []
    for previous, current in zip(ordered, ordered[1:]):
        if previous.get("status") != "ended" or not previous.get("frozen_end_date"):
            continue
        try:
            gap_start = date.fromisoformat(previous["frozen_end_date"]) + timedelta(days=1)
            gap_end = date.fromisoformat(current["started_date"]) - timedelta(days=1)
        except (TypeError, ValueError):
            continue
        if gap_start <= gap_end:
            ranges.append((gap_start, gap_end))
    return tuple(ranges)


def is_date_excluded(day: date, excluded_ranges: Sequence[tuple[date, date]] = ()) -> bool:
    return any(start <= day <= end for start, end in excluded_ranges)


def active_heatmap_dates(
    first_day: date,
    end_day: date,
    excluded_ranges: Sequence[tuple[date, date]] = (),
    *,
    min_columns: int = 25,
) -> list[date]:
    """Build ascending calendar dates up to ``end_day`` while skipping off-season gaps."""
    if end_day < first_day:
        first_day = end_day
    dates: list[date] = []
    cursor = first_day
    while cursor <= end_day:
        if not is_date_excluded(cursor, excluded_ranges):
            dates.append(cursor)
        cursor += timedelta(days=1)
    backfill = first_day - timedelta(days=1)
    while len(dates) < max(1, min_columns):
        if not is_date_excluded(backfill, excluded_ranges):
            dates.insert(0, backfill)
        backfill -= timedelta(days=1)
    return dates


def _earliest_user_date(conn: sqlite3.Connection, user_id: int, tz: ZoneInfo, fallback: date) -> date:
    candidates: list[date] = []
    row = conn.execute(
        "SELECT min(started_at) FROM focus_sessions WHERE user_id=?",
        (user_id,),
    ).fetchone()
    if row and row[0]:
        try:
            candidates.append(datetime.fromisoformat(row[0]).astimezone(tz).date())
        except ValueError:
            pass
    for query in (
        "SELECT min(plan_date) FROM daily_tasks WHERE user_id=? AND archived=0",
        "SELECT min(created_day) FROM checkin_rules WHERE user_id=?",
        "SELECT min(settlement_date) FROM daily_settlements WHERE user_id=?",
    ):
        try:
            value = conn.execute(query, (user_id,)).fetchone()
            if value and value[0]:
                candidates.append(date.fromisoformat(str(value[0])[:10]))
        except (sqlite3.OperationalError, ValueError):
            pass
    earliest = min(candidates, default=fallback)
    return min(earliest, fallback)


def _ensure_initial_phase(conn: sqlite3.Connection, user_id: int, now: datetime) -> None:
    exists = conn.execute(
        "SELECT 1 FROM main_phases WHERE user_id=? LIMIT 1",
        (user_id,),
    ).fetchone()
    if exists:
        return
    local_now, settings = _local_now(conn, user_id, now)
    today = local_now.date()
    raw_target = str(settings.get("exam_date") or "2026-12-26")[:10]
    try:
        target = date.fromisoformat(raw_target)
    except ValueError:
        target = today + timedelta(days=30)
    earliest = _earliest_user_date(conn, user_id, local_now.tzinfo, today)
    if earliest >= target:
        earliest = min(earliest, target - timedelta(days=1))
    at = now.astimezone(timezone.utc).isoformat()
    manage_tx = not conn.in_transaction
    if manage_tx:
        conn.execute("BEGIN IMMEDIATE")
    try:
        still_missing = conn.execute(
            "SELECT 1 FROM main_phases WHERE user_id=? LIMIT 1",
            (user_id,),
        ).fetchone()
        if not still_missing:
            conn.execute(
                """INSERT INTO main_phases(
                    user_id, name, target_date, started_date, started_at, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'active', ?, ?)""",
                (user_id, DEFAULT_PHASE_NAME, target.isoformat(), earliest.isoformat(), at, at, at),
            )
        if manage_tx:
            conn.commit()
    except Exception:
        if manage_tx:
            conn.rollback()
        raise


def _effective_focus_segments_for_phase(
    conn: sqlite3.Connection,
    user_id: int,
    *,
    start_day: date,
    end_day: date,
    tz: ZoneInfo,
    now_local: datetime,
    excluded_ranges: Sequence[tuple[date, date]],
) -> tuple[list[tuple[str, datetime, datetime]], int, int]:
    """Return pause-aware segments clipped to [start_day, end_day] plus session count and longest session."""
    range_start = datetime.combine(start_day, time.min, tzinfo=tz)
    range_end = min(datetime.combine(end_day + timedelta(days=1), time.min, tzinfo=tz), now_local)
    if range_end <= range_start:
        return [], 0, 0
    rows = conn.execute(
        "SELECT id, subject, started_at, ended_at, status FROM focus_sessions WHERE user_id=? ORDER BY id",
        (user_id,),
    ).fetchall()
    if not rows:
        return [], 0, 0
    pauses_by_session: dict[int, list[tuple[datetime, datetime]]] = {}
    for pause in conn.execute(
        """SELECT p.session_id, p.started_at, p.ended_at
           FROM focus_pauses p
           JOIN focus_sessions s ON s.id = p.session_id
           WHERE s.user_id = ?
           ORDER BY p.id""",
        (user_id,),
    ).fetchall():
        p_start = datetime.fromisoformat(pause["started_at"]).astimezone(tz)
        p_end = datetime.fromisoformat(pause["ended_at"]).astimezone(tz) if pause["ended_at"] else now_local
        if p_end > p_start:
            pauses_by_session.setdefault(int(pause["session_id"]), []).append((p_start, p_end))

    clipped_segments: list[tuple[str, datetime, datetime]] = []
    session_count = 0
    longest_session = 0
    for row in rows:
        s_start = datetime.fromisoformat(row["started_at"]).astimezone(tz)
        s_end = datetime.fromisoformat(row["ended_at"]).astimezone(tz) if row["ended_at"] else now_local
        if s_end <= range_start or s_start >= range_end or s_end <= s_start:
            continue
        cursor = max(s_start, range_start)
        limit = min(s_end, range_end)
        session_seconds = 0
        for p_start, p_end in pauses_by_session.get(int(row["id"]), ()):
            if p_end <= cursor:
                continue
            if p_start >= limit:
                break
            if p_start > cursor:
                seg_end = min(p_start, limit)
                if not is_date_excluded(cursor.date(), excluded_ranges):
                    clipped_segments.append((row["subject"], cursor, seg_end))
                    session_seconds += int((seg_end - cursor).total_seconds())
            cursor = max(cursor, min(p_end, limit))
        if cursor < limit:
            if not is_date_excluded(cursor.date(), excluded_ranges):
                clipped_segments.append((row["subject"], cursor, limit))
                session_seconds += int((limit - cursor).total_seconds())
        if session_seconds > 0:
            session_count += 1
            if session_seconds > longest_session:
                longest_session = session_seconds
    return clipped_segments, session_count, longest_session


def _build_phase_settlement(
    conn: sqlite3.Connection,
    user_id: int,
    phase: dict[str, Any],
    *,
    frozen_end_date: str,
    end_reason: str,
    now: datetime,
    settings: dict[str, Any],
    excluded_ranges: Sequence[tuple[date, date]],
) -> dict[str, Any]:
    tz_name = settings.get("timezone", "Asia/Shanghai")
    tz = _zone(tz_name)
    now_local = now.astimezone(tz)
    start_day = date.fromisoformat(phase["started_date"])
    end_day = date.fromisoformat(frozen_end_date)
    if end_day < start_day:
        start_day = end_day

    segments, session_count, longest_session = _effective_focus_segments_for_phase(
        conn,
        user_id,
        start_day=start_day,
        end_day=end_day,
        tz=tz,
        now_local=now_local,
        excluded_ranges=excluded_ranges,
    )

    day_totals: dict[str, int] = {}
    subject_totals_map: dict[str, int] = {}
    for subject, seg_start, seg_end in segments:
        cursor = seg_start
        while cursor < seg_end:
            next_midnight = cursor.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
            piece_end = min(next_midnight, seg_end)
            secs = max(0, int((piece_end - cursor).total_seconds()))
            if secs > 0 and not is_date_excluded(cursor.date(), excluded_ranges):
                day_key = cursor.date().isoformat()
                day_totals[day_key] = day_totals.get(day_key, 0) + secs
                subject_totals_map[subject] = subject_totals_map.get(subject, 0) + secs
            cursor = piece_end

    total_seconds = sum(day_totals.values())
    active_days = len(day_totals)
    span_days = max(1, (end_day - start_day).days + 1)
    daily_average_seconds = total_seconds // active_days if active_days else 0

    peak_day = None
    if day_totals:
        best_day, best_secs = max(day_totals.items(), key=lambda item: (item[1], item[0]))
        peak_day = {"date": best_day, "seconds": best_secs}

    # Longest consecutive active study streak inside this phase.
    longest_streak = 0
    current_streak = 0
    prev_day: date | None = None
    for day_str in sorted(day_totals):
        cur = date.fromisoformat(day_str)
        if prev_day is not None and (cur - prev_day).days == 1:
            current_streak += 1
        else:
            current_streak = 1
        if current_streak > longest_streak:
            longest_streak = current_streak
        prev_day = cur

    subject_totals = [
        {
            "subject": subj,
            "seconds": secs,
            "percent": round(secs / total_seconds * 100, 1) if total_seconds else 0.0,
        }
        for subj, secs in sorted(subject_totals_map.items(), key=lambda item: (-item[1], item[0]))
    ]

    # Focus Index phase summary (frozen at frozen_end_date).
    from .focus_kline import (
        FocusKlineParameters,
        INITIAL_INDEX,
        SETTING_KEYS,
        build_cached_focus_klines,
        trading_sessions_from_settings,
    )

    try:
        kline_params = FocusKlineParameters(
            a_low=float(settings.get(SETTING_KEYS["a_low_hours"], 4)),
            a_mid=float(settings.get(SETTING_KEYS["a_mid_hours"], 7)),
            a_high=float(settings.get(SETTING_KEYS["a_high_hours"], 9)),
            k_low=float(settings.get(SETTING_KEYS["k_low_percent_per_hour"], 3.333333)) / 100,
            k_high=float(settings.get(SETTING_KEYS["k_high_percent_per_hour"], 5)) / 100,
        )
    except (TypeError, ValueError):
        kline_params = FocusKlineParameters()

    freeze_moment = min(
        datetime.combine(end_day, time(23, 59, 59), tzinfo=tz),
        now_local if now_local.date() == end_day else datetime.combine(end_day, time(23, 59, 59), tzinfo=tz),
    )
    candles = build_cached_focus_klines(
        conn,
        user_id,
        now=freeze_moment,
        timezone_name=tz_name,
        parameters=kline_params,
        trading_sessions=trading_sessions_from_settings(settings),
        intraday_date=None,
        commit=False,
        end_date=end_day,
        excluded_ranges=excluded_ranges,
    )
    phase_candles = [c for c in candles if start_day.isoformat() <= c["date"] <= end_day.isoformat()]
    if phase_candles:
        start_val = float(phase_candles[0].get("previous_close") or phase_candles[0]["open"])
        end_val = float(phase_candles[-1]["close"])
        high_candle = max(phase_candles, key=lambda c: float(c["high"]))
        low_candle = min(phase_candles, key=lambda c: float(c["low"]))
        ret_pct = round((end_val - start_val) / start_val * 100, 2) if start_val else 0.0
        index_summary = {
            "start": round(start_val, 3),
            "end": round(end_val, 3),
            "high": round(float(high_candle["high"]), 3),
            "high_date": high_candle["date"],
            "low": round(float(low_candle["low"]), 3),
            "low_date": low_candle["date"],
            "return_percent": ret_pct,
            "trading_days": len(phase_candles),
            "series": [
                {
                    "date": c["date"],
                    "open": round(float(c["open"]), 3),
                    "high": round(float(c["high"]), 3),
                    "low": round(float(c["low"]), 3),
                    "close": round(float(c["close"]), 3),
                }
                for c in phase_candles
            ],
        }
    else:
        index_summary = {
            "start": INITIAL_INDEX,
            "end": INITIAL_INDEX,
            "high": INITIAL_INDEX,
            "high_date": end_day.isoformat(),
            "low": INITIAL_INDEX,
            "low_date": start_day.isoformat(),
            "return_percent": 0.0,
            "trading_days": 0,
            "series": [],
        }

    # Daily tasks summary in this phase (aggregate only, guest-safe).
    task_row = conn.execute(
        """SELECT count(*) AS total, coalesce(sum(completed), 0) AS completed
           FROM daily_tasks
           WHERE user_id=? AND (archived=0 OR archived_phase_id=?) AND plan_date BETWEEN ? AND ?""",
        (user_id, phase["id"], start_day.isoformat(), end_day.isoformat()),
    ).fetchone()
    archived_uncompleted = conn.execute(
        "SELECT count(*) FROM daily_tasks WHERE user_id=? AND archived=0 AND completed=0",
        (user_id,),
    ).fetchone()[0]
    task_total = int(task_row["total"] or 0)
    task_completed = int(task_row["completed"] or 0)
    daily_tasks_summary = {
        "total": task_total,
        "completed": task_completed,
        "completion_percent": round(task_completed / task_total * 100, 1) if task_total else 0.0,
        "archived_uncompleted": int(archived_uncompleted or 0),
    }

    # Check-ins summary in this phase.
    rule_rows = conn.execute(
        """SELECT r.id, r.name, r.nfc_enabled, r.archived_at,
                  (SELECT count(*) FROM checkin_records c
                   WHERE c.user_id=r.user_id AND c.rule_id=r.id
                     AND c.local_day BETWEEN ? AND ?) AS hits
           FROM checkin_rules r
           WHERE r.user_id=?
             AND (r.archived_at IS NULL OR r.archived_phase_id=?
                  OR EXISTS (SELECT 1 FROM checkin_records c
                             WHERE c.user_id=r.user_id AND c.rule_id=r.id
                               AND c.local_day BETWEEN ? AND ?))
           ORDER BY hits DESC, r.id ASC""",
        (start_day.isoformat(), end_day.isoformat(), user_id, phase["id"], start_day.isoformat(), end_day.isoformat()),
    ).fetchall()
    checkin_rules_summary = [
        {
            "id": int(r["id"]),
            "name": r["name"],
            "count": int(r["hits"] or 0),
            "nfc_enabled": bool(r["nfc_enabled"]),
        }
        for r in rule_rows
    ]
    checkins_summary = {
        "rule_count": len(checkin_rules_summary),
        "archived_rules": sum(1 for r in rule_rows if r["archived_at"] is None),
        "total_records": sum(item["count"] for item in checkin_rules_summary),
        "rules": checkin_rules_summary,
    }

    # Mock exam score growth in this phase.
    score_rows = conn.execute(
        """SELECT subject, exam_date, score, target
           FROM scores
           WHERE user_id=? AND substr(exam_date, 1, 10) BETWEEN ? AND ?
           ORDER BY exam_date ASC, id ASC""",
        (user_id, start_day.isoformat(), end_day.isoformat()),
    ).fetchall()
    scores_by_subject: dict[str, list[dict[str, Any]]] = {}
    for row in score_rows:
        scores_by_subject.setdefault(row["subject"], []).append(dict(row))
    score_progress = []
    for subj, entries in scores_by_subject.items():
        first_score = float(entries[0]["score"])
        latest_score = float(entries[-1]["score"])
        best_score = max(float(e["score"]) for e in entries)
        target_score = float(entries[-1]["target"])
        score_progress.append({
            "subject": subj,
            "count": len(entries),
            "first": round(first_score, 1),
            "latest": round(latest_score, 1),
            "best": round(best_score, 1),
            "target": round(target_score, 1),
            "delta": round(latest_score - first_score, 1),
        })
    scores_summary = {
        "count": len(score_rows),
        "by_subject": score_progress,
    }

    user = get_user(conn, user_id)
    return {
        "version": 1,
        "phase_id": int(phase["id"]),
        "name": phase["name"],
        "started_date": start_day.isoformat(),
        "target_date": phase["target_date"],
        "frozen_end_date": end_day.isoformat(),
        "end_reason": end_reason,
        "settled_at": now.astimezone(timezone.utc).isoformat(),
        "timezone": tz_name,
        "username": user["username"] if user else None,
        "span_days": span_days,
        "active_days": active_days,
        "total_seconds": total_seconds,
        "session_count": session_count,
        "daily_average_seconds": daily_average_seconds,
        "longest_session_seconds": longest_session,
        "longest_streak_days": longest_streak,
        "peak_day": peak_day,
        "subject_totals": subject_totals,
        "index": index_summary,
        "daily_tasks": daily_tasks_summary,
        "checkins": checkins_summary,
        "scores": scores_summary,
    }


def _finalize_phase(
    conn: sqlite3.Connection,
    user_id: int,
    phase: dict[str, Any],
    now: datetime,
    *,
    end_reason: str,
    frozen_end_date: str,
    excluded_ranges: Sequence[tuple[date, date]],
) -> dict[str, Any]:
    _, settings = _local_now(conn, user_id, now)
    at = now.astimezone(timezone.utc).isoformat()
    archive_day = (date.fromisoformat(frozen_end_date) + timedelta(days=1)).isoformat()

    manage_tx = not conn.in_transaction
    if manage_tx:
        conn.execute("BEGIN IMMEDIATE")
    try:
        fresh = conn.execute(
            "SELECT * FROM main_phases WHERE id=? AND user_id=?",
            (phase["id"], user_id),
        ).fetchone()
        if not fresh or fresh["status"] != "active":
            if manage_tx:
                conn.commit()
            return json.loads(fresh["settlement_json"]) if fresh and fresh["settlement_json"] else {}

        settlement = _build_phase_settlement(
            conn,
            user_id,
            dict(fresh),
            frozen_end_date=frozen_end_date,
            end_reason=end_reason,
            now=now,
            settings=settings,
            excluded_ranges=excluded_ranges,
        )
        conn.execute(
            """UPDATE main_phases
               SET status='ended', ended_at=?, frozen_end_date=?, end_reason=?,
                   settlement_json=?, updated_at=?
               WHERE id=? AND user_id=? AND status='active'""",
            (
                at,
                frozen_end_date,
                end_reason,
                json.dumps(settlement, ensure_ascii=False, separators=(",", ":")),
                at,
                fresh["id"],
                user_id,
            ),
        )
        # Archive all remaining active uncompleted daily tasks so none spill over into off-season/next phase.
        conn.execute(
            """UPDATE daily_tasks
               SET archived=1, archived_phase_id=?, revision=revision+1, updated_at=?
               WHERE user_id=? AND archived=0 AND completed=0""",
            (fresh["id"], at, user_id),
        )
        # Archive all active checkin rules while keeping history intact up to frozen_end_date.
        conn.execute(
            """UPDATE checkin_rules
               SET archived_at=?, archived_day=?, archived_phase_id=?
               WHERE user_id=? AND archived_at IS NULL""",
            (at, archive_day, fresh["id"], user_id),
        )
        if manage_tx:
            conn.commit()
        return settlement
    except Exception:
        if manage_tx:
            conn.rollback()
        raise


def _reusable_checkins(conn: sqlite3.Connection, user_id: int, phase_id: int | None) -> list[dict[str, Any]]:
    if not phase_id:
        return []
    rows = conn.execute(
        """SELECT r.id, r.name, r.time_start, r.time_end, r.place_label, r.latitude, r.longitude,
                  r.radius_meters, r.nfc_enabled,
                  (SELECT count(*) FROM checkin_nfc_tags t
                   WHERE t.user_id=r.user_id AND t.rule_id=r.id AND t.revoked_at IS NULL) AS nfc_tag_count
           FROM checkin_rules r
           WHERE r.user_id=? AND r.archived_phase_id=? AND r.archived_at IS NOT NULL
           ORDER BY r.id ASC""",
        (user_id, phase_id),
    ).fetchall()
    return [
        {
            "id": int(r["id"]),
            "name": r["name"],
            "time_start": r["time_start"],
            "time_end": r["time_end"],
            "place_label": r["place_label"] or "",
            "has_location": r["latitude"] is not None and r["longitude"] is not None,
            "nfc_enabled": bool(r["nfc_enabled"]),
            "nfc_tag_count": int(r["nfc_tag_count"] or 0),
        }
        for r in rows
    ]


def _serialize_phase(row: dict[str, Any], *, include_settlement: bool = False) -> dict[str, Any]:
    item = {
        "id": int(row["id"]),
        "name": row["name"],
        "target_date": row["target_date"],
        "started_date": row["started_date"],
        "started_at": row["started_at"],
        "status": row["status"],
        "ended_at": row["ended_at"],
        "frozen_end_date": row["frozen_end_date"],
        "end_reason": row["end_reason"],
    }
    if include_settlement and row.get("settlement_json"):
        try:
            item["settlement"] = json.loads(row["settlement_json"])
        except (TypeError, ValueError):
            item["settlement"] = None
    return item


def sync_main_phase(conn: sqlite3.Connection, user_id: int | None, now: datetime) -> dict[str, Any]:
    """Ensure initial phase exists, auto-finalize expired active phase, and return full phase context."""
    if user_id is None:
        return {
            "state": "active",
            "is_locked": False,
            "active_phase": None,
            "ended_phase": None,
            "latest_phase": None,
            "frozen_end_date": None,
            "excluded_ranges": (),
            "phases": [],
            "reusable_checkins": [],
        }

    _ensure_initial_phase(conn, user_id, now)
    local_now, _ = _local_now(conn, user_id, now)
    today = local_now.date()

    rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM main_phases WHERE user_id=? ORDER BY id ASC",
            (user_id,),
        ).fetchall()
    ]
    excluded_ranges = compute_excluded_ranges(rows)

    latest = rows[-1] if rows else None
    if latest and latest["status"] == "active":
        target_day = date.fromisoformat(latest["target_date"])
        if today >= target_day:
            frozen_end = (target_day - timedelta(days=1)).isoformat()
            _finalize_phase(
                conn,
                user_id,
                latest,
                now,
                end_reason="completed",
                frozen_end_date=frozen_end,
                excluded_ranges=excluded_ranges,
            )
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM main_phases WHERE user_id=? ORDER BY id ASC",
                    (user_id,),
                ).fetchall()
            ]
            excluded_ranges = compute_excluded_ranges(rows)
            latest = rows[-1] if rows else None

    active_row = next((r for r in reversed(rows) if r["status"] == "active"), None)
    ended_rows = [r for r in rows if r["status"] == "ended"]
    latest_ended = ended_rows[-1] if ended_rows else None
    is_locked = active_row is None and latest_ended is not None

    return {
        "state": "off_season" if is_locked else "active",
        "is_locked": is_locked,
        "active_phase": _serialize_phase(active_row) if active_row else None,
        "ended_phase": _serialize_phase(latest_ended, include_settlement=True) if latest_ended else None,
        "latest_phase": _serialize_phase(latest, include_settlement=bool(latest and latest["status"] == "ended")) if latest else None,
        "frozen_end_date": latest_ended["frozen_end_date"] if is_locked and latest_ended else None,
        "excluded_ranges": excluded_ranges,
        "phases": [_serialize_phase(r) for r in reversed(rows)],
        "reusable_checkins": _reusable_checkins(conn, user_id, latest_ended["id"] if latest_ended else None) if is_locked else [],
    }


def public_phase_context(ctx: dict[str, Any], *, viewer_is_owner: bool) -> dict[str, Any]:
    """Serialize phase context for API responses (omitting internal tuple objects)."""
    return {
        "state": ctx["state"],
        "is_locked": ctx["is_locked"],
        "active_phase": ctx["active_phase"],
        "ended_phase": ctx["ended_phase"],
        "frozen_end_date": ctx["frozen_end_date"],
        "phases": ctx["phases"],
        "reusable_checkins": ctx["reusable_checkins"] if viewer_is_owner else [],
    }


def exam_payload_from_phase(ctx: dict[str, Any], settings: dict[str, Any], now_local: datetime) -> dict[str, Any]:
    active = ctx.get("active_phase")
    ended = ctx.get("ended_phase")
    if active:
        target_date = active["target_date"]
        return {
            "date": target_date,
            "name": active["name"],
            "status": "active",
            "phase_id": active["id"],
            "remaining_seconds": seconds_until_exam(now_local, target_date),
        }
    if ended:
        return {
            "date": ended["target_date"],
            "name": ended["name"],
            "status": "ended",
            "phase_id": ended["id"],
            "frozen_end_date": ended["frozen_end_date"],
            "remaining_seconds": 0,
        }
    fallback_date = settings.get("exam_date", "2026-12-26")
    return {
        "date": fallback_date,
        "name": DEFAULT_PHASE_NAME,
        "status": "active",
        "phase_id": None,
        "remaining_seconds": seconds_until_exam(now_local, fallback_date),
    }


def start_next_phase(conn: sqlite3.Connection, user_id: int, payload: dict[str, Any], now: datetime) -> dict[str, Any]:
    ctx = sync_main_phase(conn, user_id, now)
    local_now, _ = _local_now(conn, user_id, now)
    today = local_now.date()

    name = _parse_phase_name(payload.get("name"))
    target_day = _parse_iso_date(payload.get("target_date"), "invalid_target_date")
    if target_day <= today:
        raise ReporterError("target_date_must_be_future", 400)

    restore_ids = payload.get("restore_checkin_ids", [])
    if restore_ids is None:
        restore_ids = []
    if not isinstance(restore_ids, list) or any(type(item) is not int for item in restore_ids):
        raise ReporterError("invalid_restore_checkin_ids", 400)
    restore_ids = list(dict.fromkeys(restore_ids))

    end_current = bool(payload.get("end_current", False))
    if ctx["active_phase"] and not end_current:
        raise ReporterError("main_phase_still_active", 409)
    if ctx["active_phase"] and end_current:
        active_focus = conn.execute(
            "SELECT 1 FROM focus_sessions WHERE user_id=? AND status='active' LIMIT 1",
            (user_id,),
        ).fetchone()
        if active_focus:
            raise ReporterError("focus_session_active", 409)
        _finalize_phase(
            conn,
            user_id,
            ctx["active_phase"],
            now,
            end_reason="manual",
            frozen_end_date=today.isoformat(),
            excluded_ranges=ctx["excluded_ranges"],
        )

    at = now.astimezone(timezone.utc).isoformat()
    restored_count = 0
    conn.execute("BEGIN IMMEDIATE")
    try:
        cursor = conn.execute(
            """INSERT INTO main_phases(
                user_id, name, target_date, started_date, started_at, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'active', ?, ?)""",
            (user_id, name, target_day.isoformat(), today.isoformat(), at, at, at),
        )
        new_phase_id = cursor.lastrowid
        _set_user_setting(conn, user_id, "exam_date", target_day.isoformat())

        if restore_ids:
            placeholders = ",".join("?" for _ in restore_ids)
            archived_rules = conn.execute(
                f"""SELECT * FROM checkin_rules
                    WHERE user_id=? AND archived_at IS NOT NULL AND id IN ({placeholders})
                    ORDER BY id ASC""",
                (user_id, *restore_ids),
            ).fetchall()
            for rule in archived_rules:
                new_rule_cursor = conn.execute(
                    """INSERT INTO checkin_rules(
                        user_id, name, time_start, time_end, place_label, latitude, longitude,
                        radius_meters, nfc_enabled, created_day, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        user_id,
                        rule["name"],
                        rule["time_start"],
                        rule["time_end"],
                        rule["place_label"],
                        rule["latitude"],
                        rule["longitude"],
                        rule["radius_meters"],
                        rule["nfc_enabled"],
                        today.isoformat(),
                        at,
                    ),
                )
                new_rule_id = new_rule_cursor.lastrowid
                # Preserve physical NFC sticker bindings seamlessly across phases.
                conn.execute(
                    """UPDATE checkin_nfc_tags
                       SET rule_id=?
                       WHERE user_id=? AND rule_id=? AND revoked_at IS NULL""",
                    (new_rule_id, user_id, rule["id"]),
                )
                restored_count += 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    updated = sync_main_phase(conn, user_id, now)
    return {
        "ok": True,
        "phase_id": new_phase_id,
        "restored_checkins": restored_count,
        "main_phase": public_phase_context(updated, viewer_is_owner=True),
    }


def update_current_phase(conn: sqlite3.Connection, user_id: int, payload: dict[str, Any], now: datetime) -> dict[str, Any]:
    ctx = sync_main_phase(conn, user_id, now)
    active = ctx["active_phase"]
    if not active:
        raise ReporterError("main_phase_not_active", 409)
    local_now, _ = _local_now(conn, user_id, now)
    today = local_now.date()

    name = _parse_phase_name(payload["name"]) if "name" in payload else active["name"]
    target_date = _parse_iso_date(payload["target_date"], "invalid_target_date").isoformat() if "target_date" in payload else active["target_date"]
    if "target_date" in payload and date.fromisoformat(target_date) <= today:
        raise ReporterError("target_date_must_be_future", 400)

    at = now.astimezone(timezone.utc).isoformat()
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "UPDATE main_phases SET name=?, target_date=?, updated_at=? WHERE id=? AND user_id=?",
            (name, target_date, at, active["id"], user_id),
        )
        if "target_date" in payload:
            _set_user_setting(conn, user_id, "exam_date", target_date)
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    updated = sync_main_phase(conn, user_id, now)
    return {
        "ok": True,
        "main_phase": public_phase_context(updated, viewer_is_owner=True),
    }


def sync_active_phase_from_settings(
    conn: sqlite3.Connection,
    user_id: int,
    *,
    exam_date: str | None = None,
    phase_name: str | None = None,
    now: datetime,
) -> None:
    """Keep the active main phase synchronized when legacy /api/settings updates exam_date or phase_name."""
    _ensure_initial_phase(conn, user_id, now)
    row = conn.execute(
        "SELECT * FROM main_phases WHERE user_id=? AND status='active' ORDER BY id DESC LIMIT 1",
        (user_id,),
    ).fetchone()
    if not row:
        return
    next_name = _parse_phase_name(phase_name) if phase_name is not None else row["name"]
    next_target = _parse_iso_date(exam_date, "invalid_exam_date").isoformat() if exam_date is not None else row["target_date"]
    at = now.astimezone(timezone.utc).isoformat()
    conn.execute(
        "UPDATE main_phases SET name=?, target_date=?, updated_at=? WHERE id=? AND user_id=?",
        (next_name, next_target, at, row["id"], user_id),
    )


def end_current_phase(conn: sqlite3.Connection, user_id: int, now: datetime) -> dict[str, Any]:
    ctx = sync_main_phase(conn, user_id, now)
    active = ctx["active_phase"]
    if not active:
        raise ReporterError("main_phase_not_active", 409)
    active_focus = conn.execute(
        "SELECT 1 FROM focus_sessions WHERE user_id=? AND status='active' LIMIT 1",
        (user_id,),
    ).fetchone()
    if active_focus:
        raise ReporterError("focus_session_active", 409)
    local_now, _ = _local_now(conn, user_id, now)
    today_iso = local_now.date().isoformat()
    settlement = _finalize_phase(
        conn,
        user_id,
        active,
        now,
        end_reason="manual",
        frozen_end_date=today_iso,
        excluded_ranges=ctx["excluded_ranges"],
    )
    updated = sync_main_phase(conn, user_id, now)
    return {
        "ok": True,
        "settlement": settlement,
        "main_phase": public_phase_context(updated, viewer_is_owner=True),
    }


def phase_settlement_for_viewer(conn: sqlite3.Connection, viewer_id: int | None, phase_id: int) -> dict[str, Any]:
    if viewer_id is None:
        raise ReporterError("main_phase_not_found", 404)
    row = conn.execute(
        "SELECT * FROM main_phases WHERE id=? AND user_id=? AND status='ended'",
        (phase_id, viewer_id),
    ).fetchone()
    if not row or not row["settlement_json"]:
        raise ReporterError("main_phase_not_found", 404)
    return {
        "phase": _serialize_phase(dict(row), include_settlement=True),
    }


def register_main_phases(app, viewer_resolver, now_provider=None) -> None:
    clock = now_provider or current_time

    def run(callback):
        conn = connect(app.config["DATABASE"])
        try:
            return callback(conn)
        except ReporterError as error:
            conn.rollback()
            return jsonify(error=error.code), error.status
        finally:
            conn.close()

    def payload():
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise ReporterError("json_object_required", 400)
        return data

    @app.route("/api/main-phases", methods=["GET", "POST"])
    @login_required
    def main_phases_collection():
        if request.method == "POST":
            if is_guest() or current_user_id() is None:
                return jsonify(error="guest_read_only"), 403
            return run(lambda c: (jsonify(start_next_phase(c, current_user_id(), payload(), clock("UTC"))), 201))

        def handle_get(c):
            viewer_id = viewer_resolver(c)
            ctx = sync_main_phase(c, viewer_id, clock("UTC"))
            own = viewer_id is not None and viewer_id == current_user_id() and not is_guest()
            return jsonify(public_phase_context(ctx, viewer_is_owner=own))

        return run(handle_get)

    @app.patch("/api/main-phases/current")
    @user_required
    def main_phase_update_current():
        return run(lambda c: jsonify(update_current_phase(c, current_user_id(), payload(), clock("UTC"))))

    @app.post("/api/main-phases/current/end")
    @user_required
    def main_phase_end_current():
        return run(lambda c: jsonify(end_current_phase(c, current_user_id(), clock("UTC"))))

    @app.get("/api/main-phases/<int:phase_id>/settlement")
    @login_required
    def main_phase_settlement(phase_id: int):
        def handle(c):
            viewer_id = viewer_resolver(c)
            sync_main_phase(c, viewer_id, clock("UTC"))
            return jsonify(phase_settlement_for_viewer(c, viewer_id, phase_id))

        return run(handle)
