from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app import create_app
from app.db import connect


def _make_env(tmp_path, monkeypatch, initial_iso="2026-12-23T15:00:00+08:00"):
    clock = {"now": datetime.fromisoformat(initial_iso)}
    for module in ["app.routes", "app.daily_tasks", "app.daily_task_push", "app.checkins", "app.main_phases"]:
        attr = "_now" if module == "app.routes" else "current_time"
        monkeypatch.setattr(module + "." + attr, lambda zone="UTC": clock["now"].astimezone(ZoneInfo(zone)))
    app = create_app({
        "TESTING": True,
        "DATABASE": str(tmp_path / "main-phases.sqlite3"),
        "SECRET_KEY": "test",
        "ADMIN_PASSWORD": "test-password",
        "COOKIE_SECURE": False,
    })
    client = app.test_client()
    assert client.post("/login", data={"password": "test-password"}).status_code == 302
    return app, client, clock


def _seed_focus(app, user_id, subject, start_iso, end_iso):
    conn = connect(app.config["DATABASE"])
    conn.execute(
        "INSERT INTO focus_sessions(user_id, subject, mode, planned_minutes, started_at, ended_at, status) "
        "VALUES (?, ?, '学习', 60, ?, ?, 'completed')",
        (user_id, subject, start_iso, end_iso),
    )
    conn.commit()
    conn.close()


def test_main_phase_lifecycle_freeze_archive_and_seamless_continuation(tmp_path, monkeypatch):
    app, client, clock = _make_env(tmp_path, monkeypatch, "2026-12-23T18:00:00+08:00")

    # Initial bootstrap from exam_date (2026-12-26)
    dash = client.get("/api/dashboard").get_json()
    assert dash["main_phase"]["state"] == "active"
    assert dash["main_phase"]["is_locked"] is False
    assert dash["exam"]["name"] == "考研"
    assert dash["exam"]["date"] == "2026-12-26"
    phase1_id = dash["main_phase"]["active_phase"]["id"]

    # Rename active phase via settings & verify synchronization
    res = client.patch("/api/settings", json={"phase_name": "考研初试", "exam_date": "2026-12-26"})
    assert res.status_code == 200
    assert res.get_json()["main_phase"]["active_phase"]["name"] == "考研初试"

    # Seed focus sessions across Dec 23–25
    _seed_focus(app, 1, "408", "2026-12-23T09:00:00+08:00", "2026-12-23T11:30:00+08:00")
    _seed_focus(app, 1, "数学", "2026-12-24T09:00:00+08:00", "2026-12-24T12:00:00+08:00")
    _seed_focus(app, 1, "408", "2026-12-25T14:00:00+08:00", "2026-12-25T19:00:00+08:00")

    # Seed daily tasks on Dec 25: 1 completed, 1 uncompleted
    clock["now"] = datetime.fromisoformat("2026-12-25T19:30:00+08:00")
    t_done = client.post("/api/daily-tasks", json={"title": "408 押题卷复盘"}).get_json()["task"]
    assert client.post("/api/daily-tasks/complete", json={"task_id": t_done["id"], "completed": True}).status_code == 200
    assert client.post("/api/daily-tasks", json={"title": "政治大题背诵（未完成）"}).status_code == 201

    # Seed an NFC checkin rule, bind a physical sticker, and record 1 hit on Dec 25
    rule_id = client.post("/api/checkins", json={"name": "图书馆开盘卡", "nfc_enabled": True}).get_json()["id"]
    issued = client.post(f"/api/checkins/{rule_id}/nfc-tags", json={"label": "桌角贴纸"}).get_json()
    tag_token = issued["token"]
    assert client.patch(f"/api/checkins/nfc-tags/{issued['id']}", json={"tag_uid": "04AABBCC112233"}).status_code == 200
    tap_ok = client.post("/api/checkins/nfc/tap", json={"token": tag_token, "tag_uid": "04AABBCC112233"})
    assert tap_ok.status_code == 200

    # Record mock scores
    assert client.post("/api/scores", json={"subject": "408", "score": 108, "target": 125, "exam_date": "2026-12-23"}).status_code in (200, 201)
    assert client.post("/api/scores", json={"subject": "408", "score": 122, "target": 125, "exam_date": "2026-12-25"}).status_code in (200, 201)

    # Capture Dec 25 closing index after close
    clock["now"] = datetime.fromisoformat("2026-12-25T22:30:00+08:00")
    pre_end_kline = client.get("/api/focus-kline").get_json()
    dec25_close = pre_end_kline["candles"][-1]["close"]
    assert pre_end_kline["candles"][-1]["date"] == "2026-12-25"

    # === 1. Countdown expires on 2026-12-26 00:05 -> automatic freeze, archive & settlement ===
    clock["now"] = datetime.fromisoformat("2026-12-26T00:05:00+08:00")
    off_dash = client.get("/api/dashboard").get_json()
    assert off_dash["main_phase"]["state"] == "off_season"
    assert off_dash["main_phase"]["is_locked"] is True
    assert off_dash["main_phase"]["frozen_end_date"] == "2026-12-25"
    assert off_dash["exam"]["status"] == "ended"
    assert off_dash["can_settle_today"] is False

    settlement = off_dash["main_phase"]["ended_phase"]["settlement"]
    assert settlement["name"] == "考研初试"
    assert settlement["end_reason"] == "completed"
    assert settlement["frozen_end_date"] == "2026-12-25"
    assert settlement["active_days"] == 3
    assert settlement["total_seconds"] == int((2.5 + 3.0 + 5.0) * 3600)
    assert settlement["peak_day"] == {"date": "2026-12-25", "seconds": 5 * 3600}
    assert settlement["daily_tasks"]["total"] == 2
    assert settlement["daily_tasks"]["completed"] == 1
    assert settlement["daily_tasks"]["archived_uncompleted"] == 1
    assert settlement["checkins"]["total_records"] == 1
    assert settlement["checkins"]["archived_rules"] == 1
    assert settlement["scores"]["count"] == 2
    assert settlement["scores"]["by_subject"][0]["delta"] == 14.0
    assert settlement["index"]["end"] == dec25_close

    # Jump 15 days into off-season (2027-01-10): index & heatmap MUST stay frozen on 2026-12-25!
    clock["now"] = datetime.fromisoformat("2027-01-10T15:00:00+08:00")
    mid_dash = client.get("/api/dashboard").get_json()
    assert mid_dash["heatmap_dates"][-1] == "2026-12-25"
    assert mid_dash["daily_task_heatmap"][-1] == {"date": "2026-12-25", "completed": 1, "total": 2, "completion": 0.5}
    assert mid_dash["checkin_heatmap"][-1] == {"date": "2026-12-25", "completed": 1, "total": 1, "completion": 1.0}

    frozen_kline = client.get("/api/focus-kline").get_json()
    assert frozen_kline["phase_locked"] is True
    assert frozen_kline["market_status"] == "phase_locked"
    assert frozen_kline["candles"][-1]["date"] == "2026-12-25"
    assert frozen_kline["index"]["current"] == dec25_close

    frozen_live = client.get("/api/focus-kline/live").get_json()
    assert frozen_live["phase_locked"] is True
    assert frozen_live["market_active"] is False
    assert frozen_live["index"]["current"] == dec25_close

    # Daily tasks & checkins are archived and write-locked during off-season
    assert client.get("/api/daily-tasks").get_json()["tasks"] == []
    assert client.get("/api/daily-tasks").get_json()["phase_locked"] is True
    assert client.post("/api/daily-tasks", json={"title": "休赛期不可建"}).status_code == 409
    assert client.get("/api/checkins").get_json()["checkin_items"] == []
    assert client.post("/api/checkins", json={"name": "休赛期打卡"}).status_code == 409
    assert client.post("/api/checkins/nfc/tap", json={"token": tag_token, "tag_uid": "04AABBCC112233"}).status_code == 409
    assert client.post("/api/daily-settlement", json={"expected_date": "2027-01-10"}).status_code == 409
    assert client.patch("/api/focus-kline/challenge", json={"enabled": True}).status_code == 409

    # Reusable checkins are offered to owner (and hidden from guest)
    reusable = mid_dash["main_phase"]["reusable_checkins"]
    assert len(reusable) == 1 and reusable[0]["id"] == rule_id and reusable[0]["nfc_tag_count"] == 1
    guest = app.test_client()
    guest.get("/guest")
    assert guest.get("/api/main-phases").get_json()["reusable_checkins"] == []
    assert guest.get(f"/api/main-phases/{phase1_id}/settlement").status_code == 200
    assert guest.post("/api/main-phases", json={"name": "访客", "target_date": "2027-03-01"}).status_code == 403

    # === 2. Register next main phase on 2027-01-15 -> skips off-season seamlessly & reuses NFC sticker ===
    clock["now"] = datetime.fromisoformat("2027-01-15T09:00:00+08:00")
    started = client.post("/api/main-phases", json={
        "name": "考研复试",
        "target_date": "2027-03-20",
        "restore_checkin_ids": [rule_id],
    })
    assert started.status_code == 201
    start_payload = started.get_json()
    assert start_payload["restored_checkins"] == 1
    assert start_payload["main_phase"]["is_locked"] is False
    assert start_payload["main_phase"]["active_phase"]["name"] == "考研复试"

    # Focus Index skips Dec 26 .. Jan 14 and opens Jan 15 right off Dec 25's frozen close!
    resumed_kline = client.get("/api/focus-kline").get_json()
    assert resumed_kline["phase_locked"] is False
    candle_dates = [c["date"] for c in resumed_kline["candles"]]
    assert "2026-12-25" in candle_dates and "2027-01-15" in candle_dates
    assert "2026-12-26" not in candle_dates and "2027-01-14" not in candle_dates
    jan15_candle = resumed_kline["candles"][-1]
    assert jan15_candle["date"] == "2027-01-15"
    assert jan15_candle["previous_close"] == dec25_close

    # Heatmap skips Dec 26 .. Jan 14 seamlessly!
    resumed_dash = client.get("/api/dashboard").get_json()
    assert resumed_dash["heatmap_dates"][-2:] == ["2026-12-25", "2027-01-15"]
    assert resumed_dash["exam"]["name"] == "考研复试"
    assert resumed_dash["exam"]["status"] == "active"

    # Archived daily tasks from Phase 1 do NOT roll over into Phase 2
    assert client.get("/api/daily-tasks").get_json()["tasks"] == []

    # Reused NFC sticker works immediately on Phase 2 without rewriting!
    tap_phase2 = client.post("/api/checkins/nfc/tap", json={"token": tag_token, "tag_uid": "04AABBCC112233"})
    assert tap_phase2.status_code == 200
    assert tap_phase2.get_json()["ok"] is True


def test_manual_early_end_blocks_active_focus_and_supports_multi_phase_history(tmp_path, monkeypatch):
    app, client, clock = _make_env(tmp_path, monkeypatch, "2026-10-20T10:00:00+08:00")
    item = client.get("/api/focus-items").get_json()["focus_items"][0]

    # Active focus session blocks manual early end
    start = client.post("/api/focus/start", json={"focus_item_id": item["id"], "mode": "专注", "planned_minutes": 45})
    assert start.status_code == 201
    assert client.post("/api/main-phases/current/end").status_code == 409

    # End focus session, then manually end Phase 1
    clock["now"] = datetime.fromisoformat("2026-10-20T10:45:00+08:00")
    assert client.post("/api/focus/end", json={}).status_code == 200
    ended = client.post("/api/main-phases/current/end")
    assert ended.status_code == 200
    payload = ended.get_json()
    assert payload["settlement"]["end_reason"] == "manual"
    assert payload["settlement"]["frozen_end_date"] == "2026-10-20"
    assert payload["settlement"]["total_seconds"] == 45 * 60
    assert payload["main_phase"]["is_locked"] is True

    # Cannot end again while already in off-season
    assert client.post("/api/main-phases/current/end").status_code == 409
