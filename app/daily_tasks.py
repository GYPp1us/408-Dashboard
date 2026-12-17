"""Account-scoped daily plans, focus attribution, completion history and Agent keys."""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import unicodedata
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from flask import jsonify, request

from .auth import current_user_id, user_required
from .db import connect, get_focus_item, get_settings, get_subject, list_focus_items, list_subjects
from .focus_reporter import KEY_PATTERN, SOURCE_PATTERN, REPORT_BASE_URL, ReporterError
from .services import current_time


def local_day(conn, user, now):
    return now.astimezone(ZoneInfo(get_settings(conn, user).get('timezone', 'Asia/Shanghai'))).date().isoformat()


def _close_time(value):
    raw = str(value or '22:00').strip()
    try:
        hour_str, minute_str = raw.split(':', 1)
        hour, minute = int(hour_str), int(minute_str)
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return hour, minute
    except (TypeError, ValueError):
        pass
    return 22, 0


def market_close_info(conn, user, now):
    settings = get_settings(conn, user)
    tz_name = settings.get('timezone', 'Asia/Shanghai')
    close_hour, close_minute = _close_time(settings.get('library_close'))
    current = now.astimezone(ZoneInfo(tz_name))
    today = current.date()
    after_close = (current.hour, current.minute) >= (close_hour, close_minute)
    tomorrow = today + timedelta(days=1)
    return {
        'timezone': tz_name,
        'today_date': today.isoformat(),
        'tomorrow_date': tomorrow.isoformat(),
        'default_create_date': tomorrow.isoformat() if after_close else today.isoformat(),
        'after_close': after_close,
        'market_close_time': f'{close_hour:02d}:{close_minute:02d}',
    }


def default_plan_day(conn, user, now):
    return market_close_info(conn, user, now)['default_create_date']


def plan_day(value, fallback):
    if value is None:
        return fallback
    if not isinstance(value, str) or len(value) != 10:
        raise ReporterError('invalid_plan_date')
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise ReporterError('invalid_plan_date')


def source_name(value):
    if not isinstance(value, str) or not SOURCE_PATTERN.fullmatch(value):
        raise ReporterError('invalid_source')
    return value


def text(value, limit, code, required=False):
    if not isinstance(value, str) or len(value.strip()) > limit or required and not value.strip():
        raise ReporterError(code)
    return value.strip()


def completion(conn, user, task, value, source, now):
    if type(value) is not bool:
        raise ReporterError('invalid_completed')
    if bool(task['completed']) == value:
        return False
    at = now.astimezone(timezone.utc).isoformat()
    conn.execute('UPDATE daily_tasks SET completed=?,completed_at=?,revision=revision+1,updated_at=? WHERE id=? AND user_id=?',
                 (int(value), at if value else None, at, task['id'], user))
    conn.execute('INSERT INTO daily_task_events(user_id,task_id,completed,source,accepted_at) VALUES (?,?,?,?,?)',
                 (user, task['id'], int(value), source, at))
    return True


def _normalized_title(value):
    return ' '.join(unicodedata.normalize('NFKC', value or '').casefold().split())


def rollover_overdue_tasks(conn, user, now):
    """Roll uncompleted, non-archived tasks from past dates into today's plan.

    Past rows remain uncompleted on their original dates (linked via
    `rolled_to_task_id`) so historical heatmaps and settled reports stay
    accurate and completed/archived tasks never resurrect.
    """
    today_date = local_day(conn, user, now)
    probe = conn.execute(
        'SELECT 1 FROM daily_tasks '
        'WHERE user_id=? AND plan_date<? AND completed=0 AND archived=0 AND rolled_to_task_id IS NULL '
        'LIMIT 1',
        (user, today_date),
    ).fetchone()
    if not probe:
        return False

    manage_tx = not conn.in_transaction
    if manage_tx:
        conn.execute('BEGIN IMMEDIATE')
    try:
        overdue = conn.execute(
            'SELECT * FROM daily_tasks '
            'WHERE user_id=? AND plan_date<? AND completed=0 AND archived=0 AND rolled_to_task_id IS NULL '
            'ORDER BY plan_date ASC, sort_order ASC, id ASC',
            (user, today_date),
        ).fetchall()
        if not overdue:
            if manage_tx:
                conn.commit()
            return False

        groups = {}
        order_keys = []
        for row in overdue:
            key = (row['source'], row['external_id'])
            origin = row['carried_from_date'] or row['plan_date']
            if key not in groups:
                groups[key] = {'rows': [row], 'latest': row, 'origin': origin}
                order_keys.append(key)
            else:
                group = groups[key]
                group['rows'].append(row)
                group['latest'] = row
                if origin < group['origin']:
                    group['origin'] = origin

        existing_today_rows = conn.execute(
            'SELECT id, source, external_id, title, archived FROM daily_tasks WHERE user_id=? AND plan_date=?',
            (user, today_date),
        ).fetchall()
        by_identity = {(r['source'], r['external_id']): r['id'] for r in existing_today_rows}
        active_manual_titles = {
            _normalized_title(r['title']): r['id']
            for r in existing_today_rows
            if r['source'] == 'manual' and not r['archived']
        }

        next_order_row = conn.execute(
            'SELECT coalesce(max(sort_order), -1) + 1 AS next_order '
            'FROM daily_tasks WHERE user_id=? AND plan_date=? AND archived=0',
            (user, today_date),
        ).fetchone()
        next_order = int(next_order_row['next_order'])
        at = now.astimezone(timezone.utc).isoformat()
        rolled_any = False

        for key in order_keys:
            group = groups[key]
            latest = group['latest']
            target_id = by_identity.get(key)
            if target_id is None and latest['source'] == 'manual':
                target_id = active_manual_titles.get(_normalized_title(latest['title']))

            if target_id is None:
                order = min(next_order, 10000)
                next_order += 1
                cursor = conn.execute(
                    'INSERT INTO daily_tasks('
                    'user_id,plan_date,source,external_id,title,note,subject_id,focus_item_id,'
                    'target_minutes,sort_order,archived,carried_from_date,created_at,updated_at'
                    ') VALUES (?,?,?,?,?,?,?,?,?,?,0,?,?,?)',
                    (
                        user,
                        today_date,
                        latest['source'],
                        latest['external_id'],
                        latest['title'],
                        latest['note'],
                        latest['subject_id'],
                        latest['focus_item_id'],
                        latest['target_minutes'],
                        order,
                        group['origin'],
                        at,
                        at,
                    ),
                )
                target_id = cursor.lastrowid
                by_identity[key] = target_id
                rolled_any = True

            for src in group['rows']:
                conn.execute(
                    'UPDATE daily_tasks SET rolled_to_task_id=? WHERE id=? AND user_id=?',
                    (target_id, src['id'], user),
                )
                rolled_any = True

        if manage_tx:
            conn.commit()
        return rolled_any
    except Exception:
        if manage_tx:
            conn.rollback()
        raise


def catalog(conn, user, now, day=None):
    from .main_phases import sync_main_phase
    phase_ctx = sync_main_phase(conn, user, now)
    close_info = market_close_info(conn, user, now)
    day = plan_day(day, close_info['today_date'])
    if day == close_info['today_date'] and not phase_ctx['is_locked']:
        rollover_overdue_tasks(conn, user, now)
    rows = conn.execute('SELECT * FROM daily_tasks WHERE user_id=? AND plan_date=? AND archived=0 ORDER BY sort_order,id', (user, day)).fetchall()
    tasks = []
    # Reuse the established pause-aware, per-session calculation rather than
    # maintaining a second duration formula for plan completion.
    from .routes import _row
    for row in rows:
        item = dict(row)
        ids = [r['session_id'] for r in conn.execute('SELECT session_id FROM daily_task_focus_links WHERE user_id=? AND task_id=? ORDER BY session_id', (user, row['id']))]
        records = []
        for session_id in ids:
            session = _row(conn, session_id, now)
            if session and session['user_id'] == user:
                records.append({key: session[key] for key in ('id', 'subject', 'started_at', 'ended_at', 'effective_seconds')})
        item.update(completed=bool(item['completed']), archived=bool(item['archived']), focus_seconds=sum(r['effective_seconds'] for r in records), focus_records=records)
        tasks.append(item)
    events = [dict(r, completed=bool(r['completed'])) for r in conn.execute('SELECT e.id,e.task_id,e.completed,e.source,e.accepted_at FROM daily_task_events e JOIN daily_tasks t ON t.id=e.task_id WHERE e.user_id=? AND t.plan_date=? ORDER BY e.id', (user, day))]
    return {
        'date': day,
        'timezone': close_info['timezone'],
        'today_date': close_info['today_date'],
        'tomorrow_date': close_info['tomorrow_date'],
        'default_create_date': close_info['default_create_date'],
        'after_close': close_info['after_close'],
        'market_close_time': close_info['market_close_time'],
        'phase_locked': phase_ctx['is_locked'],
        'frozen_end_date': phase_ctx['frozen_end_date'],
        'tasks': tasks,
        'total': len(tasks),
        'completed': sum(t['completed'] for t in tasks),
        'focus_seconds': sum(t['focus_seconds'] for t in tasks),
        'completion_records': events,
    }


def heatmap(conn, user, now, day_count, dates=None):
    from .main_phases import sync_main_phase
    phase_ctx = sync_main_phase(conn, user, now)
    if not phase_ctx['is_locked']:
        rollover_overdue_tasks(conn, user, now)
    if dates is not None:
        day_keys = [d.isoformat() for d in dates]
        start_iso = day_keys[0] if day_keys else now.date().isoformat()
        end_iso = day_keys[-1] if day_keys else now.date().isoformat()
    else:
        first = now.date() - timedelta(days=max(0, day_count - 1))
        day_keys = [(first + timedelta(days=index)).isoformat() for index in range(day_count)]
        start_iso = first.isoformat()
        end_iso = now.date().isoformat()
    totals = {r['plan_date']: (r['completed'], r['total']) for r in conn.execute(
        """SELECT plan_date, sum(completed) AS completed, count(*) AS total
           FROM daily_tasks WHERE user_id=? AND (archived=0 OR archived_phase_id IS NOT NULL) AND plan_date BETWEEN ? AND ?
           GROUP BY plan_date""", (user, start_iso, end_iso))}
    result = []
    for day in day_keys:
        completed, total = totals.get(day, (0, 0))
        result.append({'date': day, 'completed': completed, 'total': total,
                       'completion': completed / total if total else None})
    return result


def summary(conn, user, now):
    from .main_phases import sync_main_phase
    phase_ctx = sync_main_phase(conn, user, now)
    if not phase_ctx['is_locked']:
        rollover_overdue_tasks(conn, user, now)
    day = local_day(conn, user, now)
    row = conn.execute('SELECT count(*) AS total,coalesce(sum(completed),0) AS completed,coalesce(sum(revision),0) AS revisions,coalesce(max(updated_at),\'\') AS updated FROM daily_tasks WHERE user_id=? AND plan_date=? AND archived=0', (user, day)).fetchone()
    return {
        'date': day,
        'total': row['total'],
        'completed': row['completed'],
        'phase_locked': phase_ctx['is_locked'],
        'revision': f"{day}:{row['total']}:{row['completed']}:{row['revisions']}:{row['updated']}:{int(phase_ctx['is_locked'])}",
    }


def upsert(conn, user, payload, now):
    from .main_phases import sync_main_phase
    if sync_main_phase(conn, user, now)['is_locked']:
        raise ReporterError('main_phase_locked', 409)
    source = source_name(payload.get('source', 'agent'))
    day = plan_day(payload.get('date'), default_plan_day(conn, user, now))
    entries = payload.get('tasks')
    if not isinstance(entries, list) or not 1 <= len(entries) <= 100:
        raise ReporterError('tasks_array_required')
    at = now.astimezone(timezone.utc).isoformat()
    conn.execute('BEGIN IMMEDIATE')
    changed = False
    try:
        if day == local_day(conn, user, now):
            rollover_overdue_tasks(conn, user, now)
        seen = set()
        for position, data in enumerate(entries):
            if not isinstance(data, dict):
                raise ReporterError('invalid_task')
            title = text(data.get('title'), 120, 'invalid_task_title', True)
            identity = data.get('external_id')
            if identity is None:
                normalized = ' '.join(unicodedata.normalize('NFKC', title).casefold().split())
                identity = 'name:' + hashlib.sha256(normalized.encode()).hexdigest()[:24]
            identity = text(identity, 128, 'invalid_external_id', True)
            if identity in seen:
                raise ReporterError('duplicate_external_id')
            seen.add(identity)
            existing = conn.execute('SELECT * FROM daily_tasks WHERE user_id=? AND plan_date=? AND source=? AND external_id=?', (user, day, source, identity)).fetchone()
            values = dict(existing) if existing else {'note': '', 'subject_id': None, 'focus_item_id': None, 'target_minutes': None, 'archived': 0, 'sort_order': position}
            note = text(data.get('note', values['note']), 2000, 'invalid_task_note')
            target = data.get('target_minutes', values['target_minutes'])
            if target is not None and (type(target) is not int or not 0 <= target <= 1440):
                raise ReporterError('invalid_target_minutes')
            subject_id, item_id = data.get('subject_id', values['subject_id']), data.get('focus_item_id', values['focus_item_id'])
            if item_id is not None:
                item = get_focus_item(conn, user, item_id) if type(item_id) is int else None
                if not item or subject_id is not None and item['subject_id'] != subject_id:
                    raise ReporterError('focus_item_not_found', 404)
                subject_id = item['subject_id']
            if subject_id is not None and (type(subject_id) is not int or not get_subject(conn, user, subject_id)):
                raise ReporterError('subject_not_found', 404)
            archived = data.get('archived', bool(values['archived']))
            order = data.get('sort_order', values['sort_order'])
            if type(archived) is not bool or type(order) is not int or not -10000 <= order <= 10000:
                raise ReporterError('invalid_task_order_or_archive')
            fields = (title, note, subject_id, item_id, target, order, int(archived))
            if existing:
                previous = tuple(existing[k] for k in ('title','note','subject_id','focus_item_id','target_minutes','sort_order','archived'))
                if fields != previous:
                    conn.execute('UPDATE daily_tasks SET title=?,note=?,subject_id=?,focus_item_id=?,target_minutes=?,sort_order=?,archived=?,revision=revision+1,updated_at=? WHERE id=?', (*fields, at, existing['id']))
                    changed = True
                task_id = existing['id']
            else:
                cursor = conn.execute('INSERT INTO daily_tasks(user_id,plan_date,source,external_id,title,note,subject_id,focus_item_id,target_minutes,sort_order,archived,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)', (user, day, source, identity, *fields, at, at))
                task_id = cursor.lastrowid
                changed = True
            if 'completed' in data:
                task = conn.execute('SELECT * FROM daily_tasks WHERE id=?', (task_id,)).fetchone()
                changed = completion(conn, user, task, data['completed'], source, now) or changed
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {'ok': True, 'changed': changed, **catalog(conn, user, now, day)}


def connection_details(conn, user, now, rotate=False):
    conn.execute('BEGIN IMMEDIATE')
    try:
        row = conn.execute('SELECT token FROM daily_task_reporter_keys WHERE user_id=?', (user,)).fetchone()
        if row is None or rotate:
            token = f'{user}.{secrets.token_hex(32)}'
            conn.execute('INSERT INTO daily_task_reporter_keys(user_id,token,created_at) VALUES (?,?,?) ON CONFLICT(user_id) DO UPDATE SET token=excluded.token,created_at=excluded.created_at', (user, token, now.isoformat()))
        else:
            token = row['token']
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    base = f'{REPORT_BASE_URL}/api/daily-plan-reporter/{token}'
    details = {'report_url': base + '/frame', 'today_url': base + '/today', 'catalog_url': base + '/today', 'completion_url': base + '/complete', 'protocol': 'daily-plan.v1'}
    details['prompt'] = agent_prompt(details)
    return details



def agent_prompt(details):
    return "\n".join([
        "请按 daily-plan.v1 协议接入 Mutsumi Focus，每日计划以本端数据口径为准。",
        f"1. GET {details['today_url']} 读取账户时区下的今日 tasks、completed/total、focus_seconds、completion_records，以及 subjects/focus_items 目录。可选 ?date=YYYY-MM-DD 读取指定计划日。",
        f"2. POST {details['report_url']}，Content-Type: application/json。最简 JSON：" + '{"tasks":[{"title":"完成一套数学模拟"}]}。',
        '完整示例：{"source":"my_agent","date":"2026-10-24","tasks":[{"external_id":"math-paper-01","title":"完成一套数学模拟","note":"先限时，再订正","target_minutes":120,"subject_id":1,"focus_item_id":2}]}。',
        "source 可省略，默认 agent，建议每个系统固定一个英文标识。date 可省略，收盘前使用服务端账户今日，收盘后自动归入明日。external_id 可省略，按规范化任务名生成；需要改名时应固定 external_id。相同来源、日期及外部 ID 幂等更新，省略项不会删除旧任务。",
        "subject_id/focus_item_id 使用 GET 返回的本账户目录 ID，可省略；有项目时科目需匹配。target_minutes 为 0–1440 整数，可省略；note 可省略。archived=true 移出任务但保留历史；省略 completed 不会重置完成状态。",
        f"3. GET {details['today_url']} 可随时查看用户在 APP 中归类的真实专注记录与完成状态。一个任务可关联多段专注，focus_seconds 自动扣除暂停，重复保存不重复计时。",
        f"确需主动更正完成状态时，POST {details['completion_url']}，JSON " + '{"task_id":目录中的数字ID,"completed":true,"expected_revision":读取到的revision}。false 可撤销完成；409 daily_task_changed 时重新读取，不盲目覆盖。',
        "4. 准备一个公网 HTTPS JSON 接收接口，在 APP 每日计划接入设置中填写地址，以及可选的双方约定鉴权密钥。结算后本端主动 POST，不要求接收方轮询等待。",
        '推送示例：{"protocol":"daily-plan.v1","event":"daily_settlement.completed","event_id":"稳定事件ID","date":"2026-10-24","settled_at":"ISO时间","timezone":"Asia/Shanghai","tasks":{"date":"2026-10-24","total":2,"completed":1,"focus_seconds":7200,"tasks":[...],"completion_records":[...]}}。',
        "请求头 Idempotency-Key 与 event_id 相同；配置密钥时带 Authorization: Bearer <双方约定密钥>。校验并持久保存后返回任意 2xx，勿依赖响应正文。",
        "推送至少一次，可能重试；同一 event_id 的结算快照保持不变，接收端必须按 event_id 去重。不得因重复推送重复累加时长或完成次数。结算后的任务修改可通过今日接口读取，不会改写已结算快照。",
        '用户取消已推送或结果不确定的结算时，还会收到 {"protocol":"daily-plan.v1","event":"daily_settlement.cancelled","event_id":"撤销事件ID","retracts_event_id":"原结算事件ID","date":"YYYY-MM-DD","cancelled_at":"ISO时间"}，请按 retracts_event_id 撤销对应快照。新的重新结算使用新事件 ID。',
        "5. key 长期有效，只有在 APP 手动更换后旧链接失效；与专注上报、打卡 key 独立。链接含密钥，按密码保护，不写公开仓库或日志。401 表示 key 无效；404 表示任务/项目不属于本账户；409 表示状态冲突。不要用模拟数据回报真实任务已完成。",
    ])


def authenticate(conn, key):
    match = KEY_PATTERN.fullmatch(key)
    if not match:
        return None
    user = int(match.group(1))
    row = conn.execute('SELECT token FROM daily_task_reporter_keys WHERE user_id=?', (user,)).fetchone()
    return user if row and hmac.compare_digest(row['token'], key) else None


def complete_task(conn, user, data, now, source='app'):
    from .main_phases import sync_main_phase
    if sync_main_phase(conn, user, now)['is_locked']:
        raise ReporterError('main_phase_locked', 409)
    task_id = data.get('task_id')
    if type(task_id) is not int:
        raise ReporterError('task_id_required')
    conn.execute('BEGIN IMMEDIATE')
    try:
        task = conn.execute('SELECT * FROM daily_tasks WHERE id=? AND user_id=?', (task_id, user)).fetchone()
        if not task:
            raise ReporterError('daily_task_not_found', 404)
        if 'expected_revision' in data and (type(data['expected_revision']) is not int or data['expected_revision'] != task['revision']):
            raise ReporterError('daily_task_changed', 409)
        changed = completion(conn, user, task, data.get('completed'), source, now)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {'ok': True, 'changed': changed, **catalog(conn, user, now, task['plan_date'])}


def assign_focus(conn, user, session_id, data, now):
    conn.execute('BEGIN IMMEDIATE')
    try:
        session = conn.execute('SELECT * FROM focus_sessions WHERE id=? AND user_id=?', (session_id, user)).fetchone()
        if not session:
            raise ReporterError('focus_session_not_found', 404)
        if session['status'] == 'active' or not session['ended_at']:
            raise ReporterError('focus_session_not_ended', 409)
        task_id = data.get('task_id')
        task = None
        if task_id is not None:
            if type(task_id) is not int:
                raise ReporterError('invalid_task_id')
            task = conn.execute('SELECT * FROM daily_tasks WHERE id=? AND user_id=? AND archived=0', (task_id, user)).fetchone()
            if not task:
                raise ReporterError('daily_task_not_found', 404)
            if 'expected_revision' in data and (type(data['expected_revision']) is not int or data['expected_revision'] != task['revision']):
                raise ReporterError('daily_task_changed', 409)
        elif 'completed' in data:
            raise ReporterError('task_required_for_completion')
        before = conn.execute('SELECT task_id FROM daily_task_focus_links WHERE session_id=? AND user_id=?', (session_id, user)).fetchone()
        changed = (before['task_id'] if before else None) != task_id
        at = now.astimezone(timezone.utc).isoformat()
        if changed:
            conn.execute('DELETE FROM daily_task_focus_links WHERE session_id=? AND user_id=?', (session_id, user))
            if task_id is not None:
                conn.execute('INSERT INTO daily_task_focus_links(session_id,task_id,user_id,updated_at) VALUES (?,?,?,?)', (session_id, task_id, user, at))
            for affected in {before['task_id'] if before else None, task_id} - {None}:
                conn.execute('UPDATE daily_tasks SET revision=revision+1,updated_at=? WHERE id=? AND user_id=?', (at, affected, user))
        if task is not None and 'completed' in data:
            changed = completion(conn, user, task, data['completed'], 'app', now) or changed
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {'ok': True, 'changed': changed, 'session_id': session_id, 'task_id': task_id}


def _validate_target_minutes(value):
    if value is None or value == '':
        return None
    if type(value) is not int or not 0 <= value <= 1440:
        raise ReporterError('invalid_target_minutes')
    return value


def _validate_subject_item(conn, user, subject_id, item_id):
    if item_id == '':
        item_id = None
    if subject_id == '':
        subject_id = None
    if item_id is not None:
        item = get_focus_item(conn, user, item_id) if type(item_id) is int else None
        if not item or subject_id is not None and item['subject_id'] != subject_id:
            raise ReporterError('focus_item_not_found', 404)
        subject_id = item['subject_id']
    if subject_id is not None and (type(subject_id) is not int or not get_subject(conn, user, subject_id)):
        raise ReporterError('subject_not_found', 404)
    return subject_id, item_id


def create_manual_task(conn, user, data, now):
    from .main_phases import sync_main_phase
    if sync_main_phase(conn, user, now)['is_locked']:
        raise ReporterError('main_phase_locked', 409)
    day = plan_day(data.get('date'), default_plan_day(conn, user, now))
    title = text(data.get('title'), 120, 'invalid_task_title', True)
    note = text(data.get('note', ''), 2000, 'invalid_task_note')
    target = _validate_target_minutes(data.get('target_minutes'))
    subject_id, item_id = _validate_subject_item(conn, user, data.get('subject_id'), data.get('focus_item_id'))
    at = now.astimezone(timezone.utc).isoformat()
    conn.execute('BEGIN IMMEDIATE')
    try:
        if day == local_day(conn, user, now):
            rollover_overdue_tasks(conn, user, now)
        order = data.get('sort_order')
        if order is None:
            row = conn.execute('SELECT coalesce(max(sort_order), -1) + 1 AS next_order FROM daily_tasks WHERE user_id=? AND plan_date=? AND archived=0', (user, day)).fetchone()
            order = int(row['next_order'])
        elif type(order) is not int or not -10000 <= order <= 10000:
            raise ReporterError('invalid_task_order_or_archive')
        identity = 'manual:' + secrets.token_hex(12)
        cursor = conn.execute(
            'INSERT INTO daily_tasks(user_id,plan_date,source,external_id,title,note,subject_id,focus_item_id,target_minutes,sort_order,archived,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (user, day, 'manual', identity, title, note, subject_id, item_id, target, order, 0, at, at),
        )
        task_id = cursor.lastrowid
        if data.get('completed') is True:
            task = conn.execute('SELECT * FROM daily_tasks WHERE id=?', (task_id,)).fetchone()
            completion(conn, user, task, True, 'app', now)
        elif 'completed' in data and type(data.get('completed')) is not bool:
            raise ReporterError('invalid_completed')
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    result = catalog(conn, user, now, day)
    created = next((t for t in result['tasks'] if t['id'] == task_id), None)
    return {'ok': True, 'task': created, **result}


def update_task(conn, user, task_id, data, now):
    from .main_phases import sync_main_phase
    if sync_main_phase(conn, user, now)['is_locked']:
        raise ReporterError('main_phase_locked', 409)
    at = now.astimezone(timezone.utc).isoformat()
    conn.execute('BEGIN IMMEDIATE')
    try:
        task = conn.execute('SELECT * FROM daily_tasks WHERE id=? AND user_id=? AND archived=0', (task_id, user)).fetchone()
        if not task:
            raise ReporterError('daily_task_not_found', 404)
        if 'expected_revision' in data and (type(data['expected_revision']) is not int or data['expected_revision'] != task['revision']):
            raise ReporterError('daily_task_changed', 409)
        title = text(data['title'], 120, 'invalid_task_title', True) if 'title' in data else task['title']
        note = text(data['note'], 2000, 'invalid_task_note') if 'note' in data else task['note']
        target = _validate_target_minutes(data['target_minutes']) if 'target_minutes' in data else task['target_minutes']
        if 'subject_id' in data or 'focus_item_id' in data:
            next_item = data.get('focus_item_id') if 'focus_item_id' in data else (None if 'subject_id' in data and data.get('subject_id') != task['subject_id'] else task['focus_item_id'])
            next_subject = data.get('subject_id') if 'subject_id' in data else (None if next_item is not None else task['subject_id'])
            subject_id, item_id = _validate_subject_item(conn, user, next_subject, next_item)
        else:
            subject_id, item_id = task['subject_id'], task['focus_item_id']
        order = data.get('sort_order', task['sort_order'])
        if type(order) is not int or not -10000 <= order <= 10000:
            raise ReporterError('invalid_task_order_or_archive')
        archived = data.get('archived', bool(task['archived']))
        if type(archived) is not bool:
            raise ReporterError('invalid_task_order_or_archive')
        fields = (title, note, subject_id, item_id, target, order, int(archived))
        previous = tuple(task[k] for k in ('title', 'note', 'subject_id', 'focus_item_id', 'target_minutes', 'sort_order', 'archived'))
        changed = False
        if fields != previous:
            conn.execute(
                'UPDATE daily_tasks SET title=?,note=?,subject_id=?,focus_item_id=?,target_minutes=?,sort_order=?,archived=?,revision=revision+1,updated_at=? WHERE id=? AND user_id=?',
                (*fields, at, task_id, user),
            )
            changed = True
        if 'completed' in data:
            refreshed = conn.execute('SELECT * FROM daily_tasks WHERE id=?', (task_id,)).fetchone()
            changed = completion(conn, user, refreshed, data['completed'], 'app', now) or changed
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {'ok': True, 'changed': changed, **catalog(conn, user, now, task['plan_date'])}


def archive_task(conn, user, task_id, data, now):
    at = now.astimezone(timezone.utc).isoformat()
    conn.execute('BEGIN IMMEDIATE')
    try:
        task = conn.execute('SELECT * FROM daily_tasks WHERE id=? AND user_id=? AND archived=0', (task_id, user)).fetchone()
        if not task:
            raise ReporterError('daily_task_not_found', 404)
        if data and 'expected_revision' in data and (type(data['expected_revision']) is not int or data['expected_revision'] != task['revision']):
            raise ReporterError('daily_task_changed', 409)
        conn.execute('UPDATE daily_tasks SET archived=1,revision=revision+1,updated_at=? WHERE id=? AND user_id=?', (at, task_id, user))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {'ok': True, **catalog(conn, user, now, task['plan_date'])}


def register_daily_tasks(app):
    def run(callback):
        conn = connect(app.config['DATABASE'])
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
            raise ReporterError('json_object_required')
        return data

    @app.route('/api/daily-tasks', methods=['GET', 'POST'])
    @user_required
    def daily_tasks_catalog():
        if request.method == 'POST':
            return run(lambda c: (jsonify(create_manual_task(c, current_user_id(), payload(), current_time('UTC'))), 201))
        return run(lambda c: jsonify(catalog(c, current_user_id(), current_time('UTC'), request.args.get('date'))))

    @app.route('/api/daily-tasks/<int:task_id>', methods=['PUT', 'DELETE'])
    @user_required
    def daily_task_item(task_id):
        if request.method == 'DELETE':
            body = request.get_json(silent=True)
            data = body if isinstance(body, dict) else {}
            return run(lambda c: jsonify(archive_task(c, current_user_id(), task_id, data, current_time('UTC'))))
        return run(lambda c: jsonify(update_task(c, current_user_id(), task_id, payload(), current_time('UTC'))))

    @app.post('/api/daily-tasks/complete')
    @user_required
    def daily_task_complete():
        return run(lambda c: jsonify(complete_task(c, current_user_id(), payload(), current_time('UTC'))))

    @app.route('/api/focus/<int:session_id>/daily-task', methods=['GET', 'PUT'])
    @user_required
    def daily_task_focus(session_id):
        def handle(c):
            user, now = current_user_id(), current_time('UTC')
            if request.method == 'PUT':
                return jsonify(assign_focus(c, user, session_id, payload(), now))
            from .routes import _row
            session = _row(c, session_id, now)
            if not session or session['user_id'] != user:
                raise ReporterError('focus_session_not_found', 404)
            row = c.execute('SELECT task_id FROM daily_task_focus_links WHERE session_id=? AND user_id=?', (session_id, user)).fetchone()
            return jsonify(session=session, task_id=row['task_id'] if row else None)
        return run(handle)

    @app.post('/api/daily-plan-reporter/connection')
    @app.post('/api/daily-plan-reporter/connection/rotate')
    @user_required
    def daily_plan_connection():
        return run(lambda c: jsonify(connection_details(c, current_user_id(), current_time('UTC'), request.path.endswith('/rotate'))))

    def external(key, callback):
        def handle(c):
            user = authenticate(c, key)
            if user is None:
                raise ReporterError('invalid_reporter_key', 401)
            return callback(c, user, current_time('UTC'))
        return run(handle)

    @app.get('/api/daily-plan-reporter/<key>/today')
    def daily_plan_external_today(key):
        return external(key, lambda c, u, n: jsonify(**catalog(c, u, n, request.args.get('date')), subjects=list_subjects(c, u), focus_items=list_focus_items(c, u)))

    @app.post('/api/daily-plan-reporter/<key>/frame')
    def daily_plan_external_frame(key):
        return external(key, lambda c, u, n: jsonify(upsert(c, u, payload(), n)))

    @app.post('/api/daily-plan-reporter/<key>/complete')
    def daily_plan_external_complete(key):
        return external(key, lambda c, u, n: jsonify(complete_task(c, u, payload(), n, 'agent')))

    from .daily_task_push import register_push_routes
    register_push_routes(app, run, payload)
