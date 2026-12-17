"""Focus K-line calculation and persistence.

The dashboard records focus sessions rather than market ticks.  This module
turns those sessions into a deterministic, market-shaped daily OHLC series.
It intentionally has no Flask or template dependency so callers can refresh
the complete history whenever a session changes or a model parameter changes.

Prices are stored as index points (starting at 100.000) with a 0.001 tick.
The daily fundamental move is bounded to +/-10% by :func:`close_return` and
is settled at the configured market close. By default the market is open
08:00–12:00 and 13:30–22:00 in the configured local timezone. Focus from
00:00 to the morning open creates a high-open gap; focus in the
lunch break creates the afternoon reopening gap; post-close focus is ignored
by the same day's settlement and is not carried into the next day.
Intraday prices add deliberately visible focus/idle momentum, state-switch
shocks, and seeded mean-reverting noise; the seed makes historical charts
stable while retaining a different path for each user/date.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import sqlite3
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .db import FOCUS_DYNAMICS_EFFECTIVE_KEY, FOCUS_EXCHANGE_EFFECTIVE_KEY, REPORTER_HEARTBEAT_TIMEOUT_SECONDS
from .focus_exchange import ENGINE_REVISION as EXCHANGE_REVISION, ExchangeParameters, MODEL as EXCHANGE_MODEL, simulate_day
from .focus_challenge import CHALLENGE_LIMIT, challenge_decisions, challenge_payload, limit_at, limit_policy, policy_fingerprint


INITIAL_INDEX = 100.0
PRICE_TICK = 0.001
PRICE_FLOOR = 10.0
LIMIT_RETURN = 0.10
DEFAULT_TIMEZONE = "Asia/Shanghai"
DEFAULT_BAR_MINUTES = 1
MODEL_VERSION = "focus-kline-v7"

# The app's existing study windows define the market clock.  Focus outside
# these windows can move an opening quote, but is never rendered as a
# continuous intraday point.
DEFAULT_TRADING_SESSIONS = (
    ("morning", "08:00", "12:00"),
    ("afternoon", "13:30", "22:00"),
)

# Gap moves are deliberately gentler than the daily close anchors.  The
# larger, visible short-term character comes from the intraday momentum and
# Ornstein-Uhlenbeck noise constants below.
GAP_FOCUS_PER_HOUR = 0.012
GAP_LIMIT = 0.08
MOMENTUM_DECAY = 0.82
# A 20% reduction tempers nonlinear focus/idle overshoots without changing
# the user-configurable K slopes that determine each day's fundamental close.
MOMENTUM_IMPULSE = 0.0036
MOMENTUM_SWITCH_IMPULSE = 0.0060
NOISE_MEAN_REVERSION = 0.42
NOISE_VOLATILITY = 0.009
NOISE_SWITCH_VOLATILITY = 0.022
LIMIT_TOUCH_PROBABILITY = 0.12
LIMIT_REBOUND_DECAY = 0.72
LIMIT_REBOUND_NOISE = 0.0016
NOISE_CLOSE_TAPER_FRACTION = 0.08
DYNAMICS_SCALE = 0.90


def dynamics_effective_at(connection: sqlite3.Connection) -> datetime | None:
    """Read the durable rollout boundary without writing from chart GETs."""
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'").fetchone():
        return None
    row = connection.execute("SELECT value FROM settings WHERE key=?", (FOCUS_DYNAMICS_EFFECTIVE_KEY,)).fetchone()
    try:
        value = datetime.fromisoformat(row[0]) if row else None
        return value if value and value.tzinfo else None
    except (TypeError, ValueError):
        return None


def exchange_effective_at(connection: sqlite3.Connection) -> datetime | None:
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'").fetchone():
        return None
    row = connection.execute("SELECT value FROM settings WHERE key=?", (FOCUS_EXCHANGE_EFFECTIVE_KEY,)).fetchone()
    try:
        value = datetime.fromisoformat(row[0]) if row else None
        return value if value and value.tzinfo else None
    except (TypeError, ValueError):
        return None


def exchange_parameters_for(connection, user_id):
    from .db import get_settings
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'").fetchone():
        return ExchangeParameters()
    return ExchangeParameters.from_settings(get_settings(connection,user_id))

# Settings are persisted by the existing user-settings store.  The values in
# storage use percentage points for K values because that is friendlier to a
# numeric settings form; the algorithm itself uses decimal returns.
SETTING_KEYS = {
    "a_low_hours": "focus_kline_a_low",
    "a_mid_hours": "focus_kline_a_mid",
    "a_high_hours": "focus_kline_a_high",
    "k_low_percent_per_hour": "focus_kline_k_low_percent",
    "k_high_percent_per_hour": "focus_kline_k_high_percent",
    "support_percent": "focus_kline_support_percent",
    "resistance_percent": "focus_kline_resistance_percent",
    "switch_minutes": "focus_kline_switch_minutes",
}


@dataclass(frozen=True)
class FocusKlineParameters:
    """The five user-facing model parameters.

    ``k_low`` and ``k_high`` are decimal returns per hour.  For example,
    ``0.0333333333`` means 3.33%/hour.  Omitting either value derives the
    default linear slope from its two anchors.
    """

    a_low: float = 4.0
    a_mid: float = 7.0
    a_high: float = 9.0
    k_low: float | None = None
    k_high: float | None = None

    def __post_init__(self) -> None:
        anchors = (self.a_low, self.a_mid, self.a_high)
        if not all(math.isfinite(float(value)) for value in anchors):
            raise ValueError("focus_kline_anchors_must_be_finite")
        if not (0 <= self.a_low < self.a_mid < self.a_high):
            raise ValueError("focus_kline_anchors_must_be_strictly_increasing")
        low_slope = LIMIT_RETURN / (self.a_mid - self.a_low)
        high_slope = LIMIT_RETURN / (self.a_high - self.a_mid)
        if self.k_low is None:
            object.__setattr__(self, "k_low", low_slope)
        if self.k_high is None:
            object.__setattr__(self, "k_high", high_slope)
        if not all(math.isfinite(float(value)) and float(value) >= 0 for value in (self.k_low, self.k_high)):
            raise ValueError("focus_kline_slopes_must_be_finite_and_non_negative")

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any] | None) -> "FocusKlineParameters":
        """Create parameters from a persisted/user payload.

        Unknown keys are ignored deliberately: only the five documented
        controls should affect the model.
        """

        if not value:
            return cls()
        fields = {"a_low", "a_mid", "a_high", "k_low", "k_high"}
        payload = {key: value[key] for key in fields if key in value and value[key] is not None}
        return cls(**payload)

    def to_mapping(self) -> dict[str, float]:
        return {
            "a_low": float(self.a_low),
            "a_mid": float(self.a_mid),
            "a_high": float(self.a_high),
            "k_low": float(self.k_low),
            "k_high": float(self.k_high),
        }


# A short alias keeps integrations readable without exposing implementation
# details in a route or template.
FocusKlineConfig = FocusKlineParameters


def _as_parameters(parameters: FocusKlineParameters | Mapping[str, Any] | None) -> FocusKlineParameters:
    if isinstance(parameters, FocusKlineParameters):
        return parameters
    return FocusKlineParameters.from_mapping(parameters)


def _parameters_from_settings(settings: Mapping[str, Any] | None) -> FocusKlineParameters:
    values = settings or {}

    def number(key: str, default: float) -> float:
        try:
            value = float(values.get(key, default))
        except (TypeError, ValueError):
            value = default
        return value

    return FocusKlineParameters(
        a_low=number(SETTING_KEYS["a_low_hours"], 4.0),
        a_mid=number(SETTING_KEYS["a_mid_hours"], 7.0),
        a_high=number(SETTING_KEYS["a_high_hours"], 9.0),
        k_low=number(SETTING_KEYS["k_low_percent_per_hour"], 3.333333) / 100.0,
        k_high=number(SETTING_KEYS["k_high_percent_per_hour"], 5.0) / 100.0,
    )


def validate_setting_payload(payload: Mapping[str, Any], current: Mapping[str, Any] | None = None) -> dict[str, str]:
    """Validate the five public settings and return DB-ready strings."""

    source = dict(current or {})
    aliases = {
        "a_low_hours": ("a_low", "a_low_hours", SETTING_KEYS["a_low_hours"]),
        "a_mid_hours": ("a_mid", "a_mid_hours", SETTING_KEYS["a_mid_hours"]),
        "a_high_hours": ("a_high", "a_high_hours", SETTING_KEYS["a_high_hours"]),
        "k_low_percent_per_hour": ("k_low", "k_low_percent", "k_low_percent_per_hour", SETTING_KEYS["k_low_percent_per_hour"]),
        "k_high_percent_per_hour": ("k_high", "k_high_percent", "k_high_percent_per_hour", SETTING_KEYS["k_high_percent_per_hour"]),
        "support_percent": ("support_percent", SETTING_KEYS["support_percent"]),
        "resistance_percent": ("resistance_percent", SETTING_KEYS["resistance_percent"]),
        "switch_minutes": ("switch_minutes", SETTING_KEYS["switch_minutes"]),
    }

    def read(field: str, default: float) -> float:
        keys = aliases[field]
        raw = next((payload[key] for key in keys if key in payload), None)
        if raw is None:
            raw = next((source[key] for key in keys if key in source), default)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            raise ValueError(f"invalid_{field}") from None
        if not math.isfinite(value):
            raise ValueError(f"invalid_{field}")
        return value

    a_low = read("a_low_hours", 4.0)
    a_mid = read("a_mid_hours", 7.0)
    a_high = read("a_high_hours", 9.0)
    k_low = read("k_low_percent_per_hour", 3.333333)
    k_high = read("k_high_percent_per_hour", 5.0)
    if not (0 <= a_low < a_mid < a_high <= 24):
        raise ValueError("invalid_focus_kline_anchors")
    if not (0 <= k_low <= 20 and 0 <= k_high <= 20):
        raise ValueError("invalid_focus_kline_slopes")
    exchange=ExchangeParameters(support_percent=read("support_percent",1.2),
        resistance_percent=read("resistance_percent",1.2),switch_minutes=read("switch_minutes",8))
    return {
        SETTING_KEYS["a_low_hours"]: f"{a_low:g}",
        SETTING_KEYS["a_mid_hours"]: f"{a_mid:g}",
        SETTING_KEYS["a_high_hours"]: f"{a_high:g}",
        SETTING_KEYS["k_low_percent_per_hour"]: f"{k_low:g}",
        SETTING_KEYS["k_high_percent_per_hour"]: f"{k_high:g}",
        SETTING_KEYS["support_percent"]: f"{exchange.support_percent:g}",
        SETTING_KEYS["resistance_percent"]: f"{exchange.resistance_percent:g}",
        SETTING_KEYS["switch_minutes"]: f"{exchange.switch_minutes:g}",
    }


def close_return(focus_hours: float, parameters: FocusKlineParameters | Mapping[str, Any] | None = None) -> float:
    """Return the daily fundamental move for ``focus_hours``.

    The result is a decimal return (``0.05`` means +5%).  It follows the
    specified -10% / 0% / +10% piecewise curve and never exceeds either limit.
    """

    config = _as_parameters(parameters)
    try:
        hours = max(0.0, float(focus_hours))
    except (TypeError, ValueError):
        hours = 0.0
    if not math.isfinite(hours):
        hours = 0.0 if hours < 0 else config.a_high
    if hours <= config.a_low:
        value = -LIMIT_RETURN
    elif hours < config.a_mid:
        value = -LIMIT_RETURN + float(config.k_low) * (hours - config.a_low)
    elif hours < config.a_high:
        value = float(config.k_high) * (hours - config.a_mid)
    else:
        value = LIMIT_RETURN
    return max(-LIMIT_RETURN, min(LIMIT_RETURN, value))


def _extended_return(focus_hours: float, parameters: FocusKlineParameters) -> float:
    """Continue the configured K segments without reclaiming old clipping."""
    if focus_hours < parameters.a_mid:
        return -LIMIT_RETURN + float(parameters.k_low) * (focus_hours - parameters.a_low)
    return float(parameters.k_high) * (focus_hours - parameters.a_mid)


def _challenge_activation(policy, day_start, market_close):
    return next((event["at"].astimezone(day_start.tzinfo) for event in policy
                 if day_start < event["at"] < market_close and event["limit_return"] == CHALLENGE_LIMIT), None)


def _fundamental_return(hours, parameters, *, full_challenge, activation_hours=None):
    if full_challenge:
        return max(-CHALLENGE_LIMIT, min(CHALLENGE_LIMIT, _extended_return(hours, parameters)))
    if activation_hours is not None:
        earned = close_return(activation_hours, parameters)
        future = _extended_return(hours, parameters) - _extended_return(activation_hours, parameters)
        return max(-CHALLENGE_LIMIT, min(CHALLENGE_LIMIT, earned + future))
    return close_return(hours, parameters)


def _zone(timezone_name: str) -> Any:
    try:
        return ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        return timezone(timedelta(hours=8)) if timezone_name == DEFAULT_TIMEZONE else timezone.utc


def _coerce_datetime(value: datetime | str, target_zone: Any) -> datetime:
    if isinstance(value, datetime):
        result = value
    else:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        result = datetime.fromisoformat(text)
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result.astimezone(target_zone)


def _coerce_now(now: datetime | None, target_zone: Any) -> datetime:
    value = now or datetime.now(timezone.utc)
    return _coerce_datetime(value, target_zone)


def _price(value: float, *, floor: float = PRICE_TICK) -> float:
    """Round to the 0.001 index tick without binary tail noise."""

    if not math.isfinite(value):
        value = floor
    value = max(floor, float(value))
    return float(f"{round(value / PRICE_TICK) * PRICE_TICK:.3f}")


def _date_key(value: date | str) -> str:
    if isinstance(value, date):
        return value.isoformat()
    return date.fromisoformat(str(value)[:10]).isoformat()


def _day_start(day: date, target_zone: Any) -> datetime:
    return datetime.combine(day, time.min, tzinfo=target_zone)


def _clock(value: str | time) -> time:
    if isinstance(value, time):
        return value.replace(second=0, microsecond=0)
    text = str(value).strip()
    hour, minute = (int(part) for part in text.split(":", 1))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("invalid_trading_session_clock")
    return time(hour, minute)


def normalize_trading_sessions(
    sessions: Sequence[Sequence[str | time] | Mapping[str, Any]] | None = None,
) -> tuple[dict[str, Any], ...]:
    """Normalize market windows to named, same-day local-time sessions.

    Accepted tuple forms are ``(start, end)`` and ``(name, start, end)``;
    mappings accept ``name``, ``start`` and ``end``.  The default clock is
    08:00–12:00 and 13:30–22:00 (Asia/Shanghai by default).
    """

    source = sessions or DEFAULT_TRADING_SESSIONS
    result: list[dict[str, Any]] = []
    for index, item in enumerate(source):
        if isinstance(item, Mapping):
            name = str(item.get("name") or f"session-{index + 1}")
            start_value = item.get("start")
            end_value = item.get("end")
        else:
            values = list(item)
            if len(values) == 2:
                name = f"session-{index + 1}"
                start_value, end_value = values
            elif len(values) == 3:
                name, start_value, end_value = values
                name = str(name)
            else:
                raise ValueError("invalid_trading_session")
        start = _clock(start_value)
        end = _clock(end_value)
        if start >= end:
            raise ValueError("trading_session_must_be_same_day_and_increasing")
        result.append({"name": str(name), "start": start, "end": end})
    if not result:
        raise ValueError("trading_sessions_required")
    result.sort(key=lambda item: (item["start"], item["end"], item["name"]))
    for previous, current in zip(result, result[1:]):
        if current["start"] < previous["end"]:
            raise ValueError("trading_sessions_must_not_overlap")
    return tuple(result)


def trading_sessions_from_settings(settings: Mapping[str, Any] | None = None) -> tuple[dict[str, Any], ...]:
    """Read the existing dashboard study-window settings as market hours."""

    values = settings or {}
    return normalize_trading_sessions(
        (
            ("morning", values.get("morning_start", "08:00"), values.get("lunch_start", "12:00")),
            ("afternoon", values.get("library_open", "13:30"), values.get("library_close", "22:00")),
        )
    )


def trading_session_windows(
    day: date,
    sessions: Sequence[Sequence[str | time] | Mapping[str, Any]] | None = None,
    *,
    target_zone: Any = timezone.utc,
) -> tuple[dict[str, Any], ...]:
    """Return concrete timezone-aware datetime windows for one local day."""

    return tuple(
        {
            "name": item["name"],
            "start": datetime.combine(day, item["start"], tzinfo=target_zone),
            "end": datetime.combine(day, item["end"], tzinfo=target_zone),
        }
        for item in normalize_trading_sessions(sessions)
    )


def _focus_seconds_between(
    segments: Sequence[tuple[datetime, datetime]],
    start: datetime,
    end: datetime,
) -> int:
    return sum(
        max(0, int((min(segment_end, end) - max(segment_start, start)).total_seconds()))
        for segment_start, segment_end in segments
        if segment_end > start and segment_start < end
    )


def _gap_return(focus_seconds: int, window_seconds: int) -> float:
    """Translate effective off-market focus into a bounded positive gap.

    Normal sleep/rest in a pre-open or lunch window is neutral.  Negative
    short-term pressure belongs to the in-session idle momentum model; a gap
    exists only when effective focus was recorded outside the market window.
    """

    if window_seconds <= 0:
        return 0.0
    focused_hours = max(0, focus_seconds) / 3600.0
    value = focused_hours * GAP_FOCUS_PER_HOUR
    return max(-GAP_LIMIT, min(GAP_LIMIT, value))


def _session_segments(
    row: Mapping[str, Any],
    pauses: Sequence[Mapping[str, Any]],
    now: datetime,
    target_zone: Any,
) -> list[tuple[datetime, datetime]]:
    """Return effective (non-paused) segments for one DB session."""

    try:
        start = _coerce_datetime(row["started_at"], target_zone)
    except (KeyError, TypeError, ValueError):
        return []
    raw_end = row.get("ended_at")
    try:
        end = _coerce_datetime(raw_end, target_zone) if raw_end else now
    except (TypeError, ValueError):
        end = now
    if not raw_end and row.get("reporter_source") and row.get("last_foreground_at"):
        try:
            last_seen = _coerce_datetime(row["last_foreground_at"], target_zone)
            end = min(end, last_seen + timedelta(seconds=REPORTER_HEARTBEAT_TIMEOUT_SECONDS))
        except (TypeError, ValueError):
            pass
    end = min(end, now)
    if end <= start:
        return []
    cursor = start
    result: list[tuple[datetime, datetime]] = []
    ordered_pauses = sorted(pauses, key=lambda item: str(item.get("started_at", "")))
    for pause in ordered_pauses:
        try:
            pause_start = _coerce_datetime(pause["started_at"], target_zone)
        except (KeyError, TypeError, ValueError):
            continue
        try:
            pause_end = _coerce_datetime(pause["ended_at"], target_zone) if pause.get("ended_at") else end
        except (TypeError, ValueError):
            pause_end = end
        if pause_end <= cursor or pause_start >= end:
            continue
        pause_start = max(start, pause_start)
        pause_end = min(end, pause_end)
        if pause_start > cursor:
            result.append((cursor, pause_start))
        cursor = max(cursor, pause_end)
    if cursor < end:
        result.append((cursor, end))
    return result


def _load_effective_segments(
    connection: sqlite3.Connection,
    user_id: int,
    now: datetime,
    target_zone: Any,
) -> list[tuple[datetime, datetime]]:
    rows = connection.execute(
        "SELECT id, started_at, ended_at, status, reporter_source, last_foreground_at FROM focus_sessions WHERE user_id = ? ORDER BY started_at, id",
        (user_id,),
    ).fetchall()
    pauses: dict[int, list[dict[str, Any]]] = defaultdict(list)
    if rows:
        pause_rows = connection.execute(
            "SELECT p.session_id, p.started_at, p.ended_at FROM focus_pauses p "
            "JOIN focus_sessions s ON s.id=p.session_id WHERE s.user_id=? ORDER BY p.started_at",
            (user_id,),
        ).fetchall()
        for pause in pause_rows:
            pauses[int(pause["session_id"])].append(dict(pause))
    segments: list[tuple[datetime, datetime]] = []
    for row in rows:
        segments.extend(_session_segments(dict(row), pauses[int(row["id"])], now, target_zone))
    return sorted(segments, key=lambda item: item[0])


def group_focus_segments_by_day(
    segments: Iterable[tuple[datetime, datetime]],
) -> tuple[dict[str, int], dict[str, list[tuple[datetime, datetime]]]]:
    """Split effective segments across local calendar days.

    Returns ``(seconds_by_day, segments_by_day)``.  The latter is used for
    state transitions and intraday path generation.
    """

    seconds: dict[str, int] = defaultdict(int)
    by_day: dict[str, list[tuple[datetime, datetime]]] = defaultdict(list)
    for raw_start, raw_end in segments:
        if raw_end <= raw_start:
            continue
        cursor = raw_start
        while cursor < raw_end:
            next_day = _day_start(cursor.date() + timedelta(days=1), cursor.tzinfo)
            segment_end = min(next_day, raw_end)
            day_key = cursor.date().isoformat()
            duration = max(0, int((segment_end - cursor).total_seconds()))
            if duration:
                seconds[day_key] += duration
                by_day[day_key].append((cursor, segment_end))
            cursor = segment_end
    return dict(seconds), dict(by_day)


def _contains_focus(segments: Sequence[tuple[datetime, datetime]], at: datetime) -> bool:
    return any(start <= at < end for start, end in segments)


def _seed_for(user_key: int | str, day_key: str) -> int:
    digest = hashlib.sha256(f"{user_key}:{day_key}:{MODEL_VERSION}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big")


def _live_slope(path: Sequence[Mapping[str, Any]], reference_price: float) -> float:
    """Continue recent ordinary motion, without repeating a discrete shock."""
    if len(path) < 2 or path[-1].get("floor_reset") or path[-1].get("limit_policy_changed"):
        return 0.0
    session = path[-1]["session"]
    for index in range(len(path) - 1, max(0, len(path) - 13), -1):
        point, previous = path[index], path[index - 1]
        if point["session"] != session or previous["session"] != session:
            break
        if point.get("changed") or point.get("floor_reset") or point.get("limit_policy_changed"):
            continue
        elapsed = (datetime.fromisoformat(point["timestamp"]) - datetime.fromisoformat(previous["timestamp"])).total_seconds()
        move = point["price"] - previous["price"]
        if elapsed > 0 and abs(move) <= reference_price * 0.005:
            return round(move / elapsed * 0.35, 9)
    return 0.0


def _reflect_limit_price(
    value: float,
    *,
    reference_price: float,
    lower_bound: float,
    upper_bound: float,
    noise: float,
    momentum: float,
    rng: random.Random,
    rebound_state: float,
    bar_units: float,
    close_taper: float,
) -> tuple[float, float]:
    """Keep limit prices alive with sparse, seeded inside-band bounces.

    The fundamental close can still be exactly at a limit.  This helper only
    applies to noisy intraday points.  Touches are stochastic rather than
    periodic, while ``rebound_state`` is an OU-like memory so several nearby
    bars move together instead of making a synthetic saw-tooth wave.
    """

    if upper_bound <= lower_bound:
        return lower_bound, rebound_state
    if value <= lower_bound:
        target_state = min(
            0.006,
            0.0004 + abs(noise) * 0.08 + abs(momentum) * 0.12 + abs(rng.gauss(0.0, LIMIT_REBOUND_NOISE)),
        )
        rebound_decay = LIMIT_REBOUND_DECAY**bar_units
        rebound_state = max(0.0, min(0.006, rebound_state * rebound_decay + target_state * (1.0 - rebound_decay)))
        if rng.random() < 1.0 - (1.0 - LIMIT_TOUCH_PROBABILITY) ** bar_units:
            return lower_bound, rebound_state
        rebound_pct = (0.0008 + rebound_state) * close_taper
        return min(upper_bound, _price(lower_bound + reference_price * rebound_pct)), rebound_state
    if value >= upper_bound:
        target_state = min(
            0.006,
            0.0004 + abs(noise) * 0.08 + abs(momentum) * 0.12 + abs(rng.gauss(0.0, LIMIT_REBOUND_NOISE)),
        )
        rebound_decay = LIMIT_REBOUND_DECAY**bar_units
        rebound_state = max(0.0, min(0.006, rebound_state * rebound_decay + target_state * (1.0 - rebound_decay)))
        if rng.random() < 1.0 - (1.0 - LIMIT_TOUCH_PROBABILITY) ** bar_units:
            return upper_bound, rebound_state
        rebound_pct = (0.0008 + rebound_state) * close_taper
        return max(lower_bound, _price(upper_bound - reference_price * rebound_pct)), rebound_state
    return value, rebound_state * (0.55**bar_units)


def _intraday_path(
    *,
    day: date,
    reference_price: float,
    open_price: float,
    target_close: float,
    parameters: FocusKlineParameters,
    segments: Sequence[tuple[datetime, datetime]],
    now: datetime,
    user_key: int | str,
    bar_minutes: int,
    sessions: Sequence[Sequence[str | time] | Mapping[str, Any]],
    lunch_gap_return: float,
    complete_day: bool,
    aggregate_focus_seconds: int | None,
    policy: Sequence[Mapping[str, Any]] = (),
    dynamics_at: datetime | None = None,
) -> list[dict[str, Any]]:
    """Generate points only inside market windows.

    The fundamental anchor interpolates from each session's actual opening
    quote toward the projected daily close, using elapsed *market* time only.
    Momentum and noise are fractional returns from ``reference_price`` (the
    prior daily close). A lunch gap resets the afternoon origin; no point is
    emitted between sessions.
    """

    target_zone = now.tzinfo
    windows = trading_session_windows(day, sessions, target_zone=target_zone)
    day_start = _day_start(day, target_zone)
    day_end = windows[-1]["end"]
    cutoff = now if day == now.date() else day_end
    total_market_seconds = sum((window["end"] - window["start"]).total_seconds() for window in windows)
    step = timedelta(minutes=max(1, int(bar_minutes)))
    rng = random.Random(_seed_for(user_key, day.isoformat()))
    path: list[dict[str, Any]] = []
    previous_state = "idle"
    momentum = 0.0
    noise = 0.0
    previous_at = day_start
    previous_price = _price(open_price)
    limit_rebound_state = 0.0
    full_challenge = limit_at(policy, day_start) == CHALLENGE_LIMIT
    activation = None if full_challenge else _challenge_activation(policy, day_start, day_end)
    activation_hours = ((_focus_seconds_between(segments, day_start, activation) if aggregate_focus_seconds is None else aggregate_focus_seconds) / 3600.0) if activation else None
    checkpoint = None

    for window_index, window in enumerate(windows):
        if cutoff <= window["start"]:
            continue
        window_end = min(window["end"], cutoff)
        if window_end < window["end"]:
            # Persist only complete minute bars. The browser may render
            # second-level quote ticks inside the latest minute, but those
            # transient trades must never become historical source data.
            elapsed_seconds = max(0.0, (window_end - window["start"]).total_seconds())
            completed_steps = math.floor(elapsed_seconds / step.total_seconds())
            window_end = window["start"] + step * completed_steps
        timestamps: list[datetime] = [window["start"]]
        cursor = window["start"] + step
        while cursor < window_end:
            timestamps.append(cursor)
            cursor += step
        if timestamps[-1] != window_end:
            timestamps.append(window_end)
        # Existing completed bars at the exact decision time come first. A
        # same-price checkpoint then changes only future calculations, without
        # consuming randomness or overwriting an already emitted price.
        entries = [(at, False) for at in timestamps]
        if activation and window["start"] <= activation < window["end"] and activation <= cutoff:
            entries.append((activation, True))
        entries.sort(key=lambda item: (item[0], item[1]))
        prefix_end = window_end
        if activation and window["start"] < activation <= window["end"] and activation <= cutoff:
            prefix_end = min(window_end, window["start"] + step * math.floor((activation - window["start"]).total_seconds() / step.total_seconds()))

        if window_index == 0:
            session_open = _price(open_price)
        else:
            session_open = _price(previous_price * (1.0 + lunch_gap_return))
            opening_limit = limit_at(policy, window["start"])
            session_open = max(
                PRICE_TICK,
                min(
                    _price(reference_price * (1.0 + opening_limit), floor=0.001),
                    max(_price(reference_price * (1.0 - opening_limit), floor=0.001), session_open),
                ),
            )
        elapsed_before_session = sum(
            (earlier["end"] - earlier["start"]).total_seconds()
            for earlier in windows[:window_index]
        )
        origin_progress = elapsed_before_session / total_market_seconds
        origin_return = (session_open / reference_price) - 1.0

        if activation and activation < window["start"] and checkpoint is None:
            checkpoint = {"price": session_open, "elapsed": elapsed_before_session}
            momentum = noise = limit_rebound_state = 0.0
            previous_at = window["start"]

        for index, (at, policy_changed) in enumerate(entries):
            if policy_changed:
                # Enabling between bars freezes the currently published quote.
                # At a bar boundary the preceding ordinary bar is retained too.
                checkpoint = {"price": previous_price, "elapsed": elapsed_before_session + (at - window["start"]).total_seconds()}
                momentum = noise = limit_rebound_state = 0.0
                path.append({"timestamp": at.isoformat(), "price": previous_price, "state": previous_state,
                             "session": window["name"], "changed": False, "limit_policy_changed": True})
                previous_at = at
                continue
            focus_cutoff = prefix_end if at <= prefix_end else window_end
            focused = _contains_focus(segments, min(at, focus_cutoff - timedelta(microseconds=1)))
            state = "focus" if focused else "idle"
            changed = bool(path) and index > 0 and state != previous_state
            bar_units = max(1.0 / 600.0, (at - previous_at).total_seconds() / 600.0)
            sign = 1.0 if focused else -1.0
            momentum *= MOMENTUM_DECAY**bar_units
            noise *= max(0.03, 1.0 - NOISE_MEAN_REVERSION) ** bar_units
            switch_shock = 0.0
            if index > 0:
                # Scale only newly introduced pressure/shocks. The pre-cutover
                # state and RNG stream remain intact, with no policy price jump.
                scale = DYNAMICS_SCALE if dynamics_at and at > dynamics_at else 1.0
                momentum += sign * MOMENTUM_IMPULSE * bar_units * scale
                if changed:
                    momentum += sign * MOMENTUM_SWITCH_IMPULSE * scale
                    switch_shock = NOISE_SWITCH_VOLATILITY * scale
                noise += rng.gauss(
                    0.0,
                    NOISE_VOLATILITY * math.sqrt(bar_units) * scale + switch_shock,
                )

            if index == 0:
                value = session_open
            else:
                elapsed_market_seconds = elapsed_before_session + (at - window["start"]).total_seconds()
                progress = max(0.0, min(1.0, elapsed_market_seconds / total_market_seconds))
                if aggregate_focus_seconds is None:
                    focused_market_seconds = sum(
                        _focus_seconds_between(segments, item["start"], min(at, item["end"]))
                        for item in windows if at > item["start"]
                    )
                    focused_off_market_seconds = max(
                        0, _focus_seconds_between(segments, day_start, at) - focused_market_seconds
                    )
                    projected_seconds = focused_off_market_seconds + (
                        focused_market_seconds * total_market_seconds / elapsed_market_seconds
                    )
                else:
                    # Aggregate-only imports have no timing information.  Use
                    # their known daily total instead of fabricating an idle day
                    # followed by an artificial closing spike.
                    projected_seconds = aggregate_focus_seconds
                projected_hours = max(0.0, min(24.0, projected_seconds / 3600.0))
                session_progress = (progress - origin_progress) / max(1e-9, 1.0 - origin_progress)
                if checkpoint is not None:
                    actual_hours = (_focus_seconds_between(segments, day_start, at) if aggregate_focus_seconds is None else aggregate_focus_seconds) / 3600.0
                    earned_target = _fundamental_return(actual_hours, parameters, full_challenge=False, activation_hours=activation_hours)
                    remaining_progress = max(0.0, min(1.0, (elapsed_market_seconds - checkpoint["elapsed"]) / max(1.0, total_market_seconds - checkpoint["elapsed"])))
                    baseline_return = checkpoint["price"] / reference_price - 1.0
                    anchor = baseline_return + remaining_progress * (earned_target - baseline_return)
                else:
                    anchor = origin_return + session_progress * (
                        _fundamental_return(projected_hours, parameters, full_challenge=full_challenge) - origin_return
                    )
                # Momentum and news-like noise remain visible intraday, but
                # cannot create a one-bar settlement jump at the close.
                taper = min(1.0, ((1.0 - progress) / NOISE_CLOSE_TAPER_FRACTION) ** 2)
                point_limit = limit_at(policy, at - timedelta(microseconds=1) if activation == at else at)
                market_return = max(-point_limit, min(point_limit, anchor + (momentum + noise) * taper))
                value = _price(reference_price * (1.0 + market_return))
                lower_bound = max(PRICE_TICK, _price(reference_price * (1.0 - point_limit)))
                upper_bound = _price(reference_price * (1.0 + point_limit), floor=0.001)
                value = min(max(value, lower_bound), upper_bound)
                value, limit_rebound_state = _reflect_limit_price(
                    value,
                    reference_price=reference_price,
                    lower_bound=lower_bound,
                    upper_bound=upper_bound,
                    noise=noise,
                    momentum=momentum,
                    rng=rng,
                    rebound_state=limit_rebound_state,
                    bar_units=bar_units,
                    close_taper=taper,
                )
            path.append(
                {
                    "timestamp": at.isoformat(),
                    "price": _price(value),
                    "state": state,
                    "session": window["name"],
                    "changed": changed,
                }
            )
            previous_state = state
            previous_at = at
            previous_price = _price(value)

    # Only a completed trading day receives the fundamental close.  For the
    # current partial day, the latest visible market point is the close.
    if path and complete_day:
        path[-1]["price"] = _price(target_close)
    return path


def build_focus_klines(
    daily_focus_seconds: Mapping[date | str, int | float],
    *,
    daily_segments: Mapping[date | str, Sequence[tuple[datetime, datetime]]] | None = None,
    now: datetime | None = None,
    user_key: int | str = 0,
    parameters: FocusKlineParameters | Mapping[str, Any] | None = None,
    bar_minutes: int = DEFAULT_BAR_MINUTES,
    initial_price: float = INITIAL_INDEX,
    trading_sessions: Sequence[Sequence[str | time] | Mapping[str, Any]] | None = None,
    policy: Sequence[Mapping[str, Any]] = (),
    dynamics_at: datetime | None = None,
    exchange_at: datetime | None = None,
    exchange_parameters: ExchangeParameters | None = None,
    end_date: date | str | None = None,
    excluded_ranges: Sequence[tuple[date, date]] = (),
) -> list[dict[str, Any]]:
    """Build a complete chronological daily OHLC series from aggregated data.

    Missing dates between the first recorded date and ``now.date()`` are
    treated as zero-focus days. A supplied ``daily_segments`` map is used to
    settle F at market close, split morning/lunch gap influence, and exclude
    post-close focus. This is intentional: a historical refresh does not
    rely only on the most recent session.
    """

    config = _as_parameters(parameters)
    target_zone = now.tzinfo if now and now.tzinfo else timezone.utc
    current = _coerce_now(now, target_zone)
    # Durable rollout timestamps are UTC. The legacy prefix must still use
    # the account's local market windows on the rollout day.
    exchange_at = _coerce_datetime(exchange_at,target_zone) if exchange_at is not None else None
    normalized_sessions = normalize_trading_sessions(trading_sessions)
    normalized_seconds = {_date_key(key): max(0, int(float(value))) for key, value in daily_focus_seconds.items()}
    normalized_segments: dict[str, Sequence[tuple[datetime, datetime]]] = {
        _date_key(key): value for key, value in (daily_segments or {}).items()
    }
    def _is_excluded(day_val: date) -> bool:
        return bool(excluded_ranges) and any(start <= day_val <= end for start, end in excluded_ranges)

    active_keys = [
        key for key in normalized_seconds
        if not _is_excluded(date.fromisoformat(key))
    ]
    last_day = min(current.date(), date.fromisoformat(_date_key(end_date))) if end_date is not None else current.date()
    while last_day > date(1970, 1, 1) and _is_excluded(last_day):
        last_day -= timedelta(days=1)
    first_key = min(active_keys or [last_day.isoformat()])
    first_day = date.fromisoformat(first_key)
    if first_day > last_day:
        first_day = last_day
    result: list[dict[str, Any]] = []
    previous_close = _price(initial_price)

    day = first_day
    while day <= last_day:
        if _is_excluded(day):
            day += timedelta(days=1)
            continue
        key = day.isoformat()
        segments = list(normalized_segments.get(key, ()))
        windows = trading_session_windows(day, normalized_sessions, target_zone=target_zone)
        day_start = _day_start(day, target_zone)
        market_close = windows[-1]["end"]
        market_open = windows[0]["start"]
        has_segment_detail = key in normalized_segments
        if day == current.date():
            market_cutoff = min(current, market_close)
        else:
            market_cutoff = market_close
        if has_segment_detail:
            focus_seconds = _focus_seconds_between(segments, day_start, market_cutoff)
            pre_open_seconds = _focus_seconds_between(segments, day_start, market_open)
            lunch_start = windows[0]["end"]
            lunch_end = windows[1]["start"] if len(windows) > 1 else lunch_start
            lunch_seconds = _focus_seconds_between(segments, lunch_start, lunch_end)
            after_close_seconds = _focus_seconds_between(segments, market_close, day_start + timedelta(days=1))
        else:
            focus_seconds = normalized_seconds.get(key, 0)
            pre_open_seconds = lunch_seconds = after_close_seconds = 0
        focus_hours = focus_seconds / 3600.0
        pre_open_window_seconds = max(0, int((market_open - day_start).total_seconds()))
        lunch_window_seconds = max(0, int((windows[1]["start"] - windows[0]["end"]).total_seconds())) if len(windows) > 1 else 0
        pre_open_gap = _gap_return(pre_open_seconds, pre_open_window_seconds) if has_segment_detail else 0.0
        lunch_gap = _gap_return(lunch_seconds, lunch_window_seconds) if has_segment_detail else 0.0
        complete_day = day < current.date() or current >= market_close
        # The previous candle has already settled any floor reset at market
        # close. Today's reference price must be its actual stored close.
        reference_price = _price(previous_close)
        day_limit = limit_at(policy, current if day == current.date() else day_start + timedelta(days=1, microseconds=-1))
        lower_bound = _price(reference_price * (1.0 - day_limit))
        upper_bound = _price(reference_price * (1.0 + day_limit))
        opening_limit = limit_at(policy, market_open)
        open_price = _price(reference_price * (1.0 + pre_open_gap))
        open_price = min(max(open_price, _price(reference_price * (1.0 - opening_limit))), _price(reference_price * (1.0 + opening_limit)))
        full_challenge = limit_at(policy, day_start) == CHALLENGE_LIMIT
        activation = None if full_challenge else _challenge_activation(policy, day_start, market_close)
        activation_hours = ((_focus_seconds_between(segments, day_start, activation) if has_segment_detail else focus_seconds) / 3600.0) if activation else None
        fundamental_return = _fundamental_return(focus_hours, config, full_challenge=full_challenge, activation_hours=activation_hours)
        target_close = min(max(_price(reference_price * (1.0 + fundamental_return)), lower_bound), upper_bound)
        exchange_enabled=exchange_at is not None and exchange_at<market_close and market_cutoff>exchange_at
        exchange_start=max(market_open,exchange_at) if exchange_enabled else None
        path = _intraday_path(
            day=day,
            reference_price=reference_price,
            open_price=open_price,
            target_close=target_close,
            parameters=config,
            segments=segments,
            now=min(current,exchange_start) if exchange_enabled else current,
            user_key=user_key,
            bar_minutes=bar_minutes,
            sessions=normalized_sessions,
            lunch_gap_return=lunch_gap,
            complete_day=False if exchange_enabled else complete_day,
            aggregate_focus_seconds=None if has_segment_detail else focus_seconds,
            policy=policy,
            dynamics_at=dynamics_at,
        )
        exchange=None
        if exchange_enabled:
            exchange=simulate_day(windows=windows,segments=segments,cutoff=market_cutoff,start=exchange_start,
                price=path[-1]["price"] if path else open_price,reference=reference_price,market_open=open_price,
                lunch_gap=lunch_gap,legacy=path,user_key=f'{user_key}:{key}',
                parameters=exchange_parameters or ExchangeParameters(),config_key=tuple(config.to_mapping().items()),
                fundamental=lambda hours,full,activated: _fundamental_return(hours,config,full_challenge=full,activation_hours=activated),
                limit_events=[(event['at'],event['limit_return']) for event in policy],activation=activation,
                aggregate_focus_seconds=None if has_segment_detail else focus_seconds)
            samples=exchange.pop('samples')
            sample_origins={w['name']:w['start'] for w in windows}
            for point in samples:
                at=datetime.fromtimestamp(point.pop('timestamp_ms')/1000,target_zone)
                elapsed_sample=(at-sample_origins[point['session']]).total_seconds()
                if not any(point.get(flag) for flag in ('changed','opening_auction','session_close')) and elapsed_sample%(max(1,int(bar_minutes))*60):
                    continue
                point['timestamp']=at.isoformat()
                if path and point['timestamp']==path[-1]['timestamp'] and point['price']==path[-1]['price']:
                    continue
                path.append(point)
            if complete_day:
                # Daily value settlement is a closing auction, distinct from
                # continuous single-tick executions and existing floor resets.
                path.append({'timestamp':market_close.isoformat(),'price':target_close,'state':path[-1]['state'] if path else 'idle',
                             'session':windows[-1]['name'],'changed':False,'closing_auction':True})
                exchange['direction']=1 if target_close>exchange['price'] else -1 if target_close<exchange['price'] else exchange['direction']
                exchange['last_trade_ms']=int(market_close.timestamp()*1000)
                exchange['price']=target_close
                exchange['closing_auction']=True
        close = exchange['price'] if exchange is not None else _price(path[-1]["price"]) if path else open_price
        if complete_day:
            close = target_close
            if path:
                path[-1]["price"] = close
        below_reset_threshold = complete_day and close < PRICE_FLOOR
        if below_reset_threshold:
            # Settle the reset in this day's closing auction, so the next
            # candle's previous_close equals the visible preceding close.
            close = _price(PRICE_FLOOR)
            if path:
                path[-1]["price"] = close
                path[-1]["floor_reset"] = True
            if exchange is not None:
                exchange['direction']=1 if close>exchange['price'] else -1 if close<exchange['price'] else exchange['direction']
                exchange['price']=close
        if below_reset_threshold:
            status = "below_floor"
        elif day != current.date():
            status = "closed"
        elif not path:
            status = "pre_open"
        elif current < windows[0]["end"]:
            status = "active"
        elif len(windows) > 1 and current < windows[1]["start"]:
            status = "break"
        elif current < windows[-1]["end"]:
            status = "active"
        else:
            status = "closed"
        prices = [float(point["price"]) for point in path] or [open_price, close]
        if exchange is not None: prices.extend([exchange['high'],exchange['low'],close])
        low = min(max(_price(min(prices)), lower_bound), open_price, close)
        high = max(min(_price(max(prices)), upper_bound), open_price, close)
        change = _price(abs(close - reference_price), floor=0.001) if close != reference_price else 0.0
        if close < reference_price:
            change = -change
        change_pct = ((close / reference_price) - 1.0) * 100.0 if reference_price else 0.0
        result.append(
            {
                "date": key,
                "open": _price(open_price),
                "high": _price(high),
                "low": _price(low),
                "close": _price(close),
                "previous_close": _price(reference_price),
                "change": round(change, 3),
                "change_pct": round(change_pct, 3),
                "focus_seconds": int(focus_seconds),
                "focus_hours": round(focus_hours, 3),
                "pre_open_focus_seconds": int(pre_open_seconds),
                "lunch_focus_seconds": int(lunch_seconds),
                "after_close_focus_seconds": int(after_close_seconds),
                "pre_open_gap_pct": round(pre_open_gap * 100.0, 3),
                "lunch_gap_pct": round(lunch_gap * 100.0, 3),
                "status": status,
                "delisted": bool(below_reset_threshold),
                "limit_up": upper_bound,
                "limit_down": lower_bound,
                "trading_sessions": [
                    {"name": item["name"], "start": item["start"].isoformat(), "end": item["end"].isoformat()}
                    for item in windows
                ],
                "intraday": path,
                **({'exchange':exchange} if exchange is not None else {}),
            }
        )
        previous_close = _price(close)
        day += timedelta(days=1)
    return result


def ensure_focus_kline_schema(connection: sqlite3.Connection) -> None:
    """Create the derived K-line cache table if the database lacks it."""

    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS focus_klines (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            trading_date TEXT NOT NULL,
            open REAL NOT NULL,
            high REAL NOT NULL,
            low REAL NOT NULL,
            close REAL NOT NULL,
            previous_close REAL NOT NULL DEFAULT 100,
            change REAL NOT NULL,
            change_pct REAL NOT NULL,
            focus_seconds INTEGER NOT NULL,
            focus_hours REAL NOT NULL,
            pre_open_focus_seconds INTEGER NOT NULL DEFAULT 0,
            lunch_focus_seconds INTEGER NOT NULL DEFAULT 0,
            after_close_focus_seconds INTEGER NOT NULL DEFAULT 0,
            pre_open_gap_pct REAL NOT NULL DEFAULT 0,
            lunch_gap_pct REAL NOT NULL DEFAULT 0,
            status TEXT NOT NULL,
            delisted INTEGER NOT NULL DEFAULT 0,
            limit_up REAL NOT NULL,
            limit_down REAL NOT NULL,
            intraday_json TEXT NOT NULL DEFAULT '[]',
            trading_sessions_json TEXT NOT NULL DEFAULT '[]',
            challenge_policy_json TEXT NOT NULL DEFAULT '[]',
            model_version TEXT NOT NULL,
            parameters_json TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            source_fingerprint TEXT NOT NULL DEFAULT '',
            cache_fingerprint TEXT NOT NULL DEFAULT '',
            content_fingerprint TEXT NOT NULL DEFAULT '',
            UNIQUE(user_id, trading_date)
        )
        """
    )
    columns = {row[1] for row in connection.execute("PRAGMA table_info(focus_klines)").fetchall()}
    migrations = {
        "previous_close": "REAL NOT NULL DEFAULT 100",
        "pre_open_focus_seconds": "INTEGER NOT NULL DEFAULT 0",
        "lunch_focus_seconds": "INTEGER NOT NULL DEFAULT 0",
        "after_close_focus_seconds": "INTEGER NOT NULL DEFAULT 0",
        "pre_open_gap_pct": "REAL NOT NULL DEFAULT 0",
        "lunch_gap_pct": "REAL NOT NULL DEFAULT 0",
        "trading_sessions_json": "TEXT NOT NULL DEFAULT '[]'",
        "challenge_policy_json": "TEXT NOT NULL DEFAULT '[]'",
        "source_fingerprint": "TEXT NOT NULL DEFAULT ''",
        "cache_fingerprint": "TEXT NOT NULL DEFAULT ''",
        "content_fingerprint": "TEXT NOT NULL DEFAULT ''",
    }
    for name, definition in migrations.items():
        if name not in columns:
            connection.execute(f"ALTER TABLE focus_klines ADD COLUMN {name} {definition}")
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_focus_klines_user_date ON focus_klines(user_id, trading_date)"
    )


def recompute_focus_klines(
    connection: sqlite3.Connection,
    user_id: int,
    *,
    now: datetime | None = None,
    timezone_name: str = DEFAULT_TIMEZONE,
    parameters: FocusKlineParameters | Mapping[str, Any] | None = None,
    bar_minutes: int = DEFAULT_BAR_MINUTES,
    initial_price: float = INITIAL_INDEX,
    trading_sessions: Sequence[Sequence[str | time] | Mapping[str, Any]] | None = None,
    commit: bool = True,
) -> list[dict[str, Any]]:
    """Rebuild *all* derived rows for one user from source sessions.

    The delete-and-insert operation is deliberate.  It makes changes to old
    sessions, pauses, or model parameters immediately affect every later
    candle, instead of leaving stale derived values in the cache.
    """

    target_zone = _zone(timezone_name)
    current = _coerce_now(now, target_zone)
    segments = _load_effective_segments(connection, int(user_id), current, target_zone)
    seconds_by_day, segments_by_day = group_focus_segments_by_day(segments)
    decisions = challenge_decisions(connection, user_id)
    policy = limit_policy(decisions)
    if decisions:
        first_policy_day = _coerce_datetime(decisions[0]["changed_at"], target_zone).date().isoformat()
        seconds_by_day.setdefault(first_policy_day, 0)
    rows = build_focus_klines(
        seconds_by_day,
        daily_segments=segments_by_day,
        now=current,
        user_key=int(user_id),
        parameters=parameters,
        bar_minutes=bar_minutes,
        initial_price=initial_price,
        trading_sessions=trading_sessions,
        policy=policy,
        dynamics_at=dynamics_effective_at(connection),
        exchange_at=exchange_effective_at(connection),
        exchange_parameters=exchange_parameters_for(connection,int(user_id)),
    )
    ensure_focus_kline_schema(connection)
    connection.execute("DELETE FROM focus_klines WHERE user_id = ?", (int(user_id),))
    config = _as_parameters(parameters)
    updated_at = current.isoformat()
    for row in rows:
        connection.execute(
            """
            INSERT INTO focus_klines(
                user_id, trading_date, open, high, low, close, previous_close,
                change, change_pct, focus_seconds, focus_hours,
                pre_open_focus_seconds, lunch_focus_seconds, after_close_focus_seconds,
                pre_open_gap_pct, lunch_gap_pct, status, delisted, limit_up, limit_down,
                intraday_json, trading_sessions_json, model_version, parameters_json, updated_at, challenge_policy_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(user_id),
                row["date"],
                row["open"],
                row["high"],
                row["low"],
                row["close"],
                row["previous_close"],
                row["change"],
                row["change_pct"],
                row["focus_seconds"],
                row["focus_hours"],
                row["pre_open_focus_seconds"],
                row["lunch_focus_seconds"],
                row["after_close_focus_seconds"],
                row["pre_open_gap_pct"],
                row["lunch_gap_pct"],
                row["status"],
                int(bool(row["delisted"])),
                row["limit_up"],
                row["limit_down"],
                json.dumps(row["intraday"], ensure_ascii=False, separators=(",", ":")),
                json.dumps(row["trading_sessions"], ensure_ascii=False, separators=(",", ":")),
                MODEL_VERSION,
                json.dumps(config.to_mapping(), ensure_ascii=False, separators=(",", ":")),
                updated_at,
                json.dumps(policy_fingerprint(policy, _day_start(date.fromisoformat(row["date"]) + timedelta(days=1), target_zone) - timedelta(microseconds=1)), separators=(",", ":")),
            ),
        )
    if commit:
        connection.commit()
    return rows


_CACHE_VERSION = "focus-history-cache-v1"
_CANDLE_FIELDS = (
    "open", "high", "low", "close", "previous_close", "change", "change_pct",
    "focus_seconds", "focus_hours", "pre_open_focus_seconds", "lunch_focus_seconds",
    "after_close_focus_seconds", "pre_open_gap_pct", "lunch_gap_pct", "status",
    "delisted", "limit_up", "limit_down",
)
_CACHE_CONTENT_FIELDS = (
    "user_id", "trading_date", *_CANDLE_FIELDS, "intraday_json", "trading_sessions_json",
    "challenge_policy_json", "model_version", "parameters_json", "updated_at",
    "source_fingerprint", "cache_fingerprint",
)


def _compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _fingerprint(value: Any) -> str:
    return hashlib.sha256(_compact_json(value).encode("utf-8")).hexdigest()


def _cache_content_fingerprint(row: Mapping[str, Any]) -> str:
    """Check raw cached paths without inflating hundreds of historical arrays."""
    digest = hashlib.sha256()
    for field in _CACHE_CONTENT_FIELDS:
        value = row[field]
        data = (value if isinstance(value, str) else _compact_json(value)).encode("utf-8")
        digest.update(str(len(data)).encode("ascii"))
        digest.update(b":")
        digest.update(data)
    return digest.hexdigest()


def _cached_candle(row: Mapping[str, Any], *, intraday: bool) -> dict[str, Any]:
    result = {field: row[field] for field in _CANDLE_FIELDS}
    result["date"] = row["trading_date"]
    result["delisted"] = bool(result["delisted"])
    result["trading_sessions"] = json.loads(row["trading_sessions_json"])
    result["intraday"] = json.loads(row["intraday_json"]) if intraday else []
    return result


def build_cached_focus_klines(
    connection: sqlite3.Connection,
    user_id: int,
    *,
    now: datetime | None = None,
    timezone_name: str = DEFAULT_TIMEZONE,
    parameters: FocusKlineParameters | Mapping[str, Any] | None = None,
    bar_minutes: int = DEFAULT_BAR_MINUTES,
    initial_price: float = INITIAL_INDEX,
    trading_sessions: Sequence[Sequence[str | time] | Mapping[str, Any]] | None = None,
    intraday_date: date | str | None = None,
    commit: bool = True,
    end_date: date | str | None = None,
    excluded_ranges: Sequence[tuple[date, date]] = (),
) -> list[dict[str, Any]]:
    """Reuse a validated settled prefix and rebuild only its changed suffix.

    Effective source segments, rather than write counters, fingerprint each
    day. Heartbeats and elapsed active time only affect the days they actually
    change; old SQL edits, pause corrections, and imports are still detected.
    Today's candle is generated from the same source snapshot but stays out of
    the durable settled cache. A selected intraday date avoids decoding other
    daily paths. ``intraday_date="latest_available"`` selects the latest
    nonempty path, including yesterday before today's open; an unavailable
    date uses that same fallback. Explicitly selecting today keeps its empty
    pre-open path.

    Cache maintenance and source reads share a SQLite transaction so another
    worker cannot associate a stale candle with a newer source fingerprint.
    An existing business transaction is never committed or rolled back here.
    Owned transactions commit before today's calculation and path decoding.
    With ``commit=False`` the caller owns the newly opened transaction too.
    """
    user_id = int(user_id)
    target_zone = _zone(timezone_name)
    current = _coerce_now(now, target_zone)
    def _is_excluded_day(day_val: date) -> bool:
        return bool(excluded_ranges) and any(start <= day_val <= end for start, end in excluded_ranges)

    today = current.date()
    if end_date is not None:
        capped = date.fromisoformat(_date_key(end_date))
        if capped < today:
            today = capped
            current = _day_start(today + timedelta(days=1), target_zone) - timedelta(microseconds=1)
    while today > date(1970, 1, 1) and _is_excluded_day(today):
        today -= timedelta(days=1)
        current = _day_start(today + timedelta(days=1), target_zone) - timedelta(microseconds=1)
    today_key = today.isoformat()
    config = _as_parameters(parameters)
    sessions = normalize_trading_sessions(trading_sessions)
    owned_transaction = not connection.in_transaction
    if owned_transaction:
        connection.execute("BEGIN IMMEDIATE")
    connection.execute("SAVEPOINT focus_history_cache")
    savepoint_active = True
    try:
        ensure_focus_kline_schema(connection)
        segments = _load_effective_segments(connection, user_id, current, target_zone)
        seconds_by_day, segments_by_day = group_focus_segments_by_day(segments)
        if excluded_ranges:
            seconds_by_day = {k: v for k, v in seconds_by_day.items() if not _is_excluded_day(date.fromisoformat(k))}
            segments_by_day = {k: v for k, v in segments_by_day.items() if not _is_excluded_day(date.fromisoformat(k))}
        decisions = challenge_decisions(connection, user_id)
        policy = limit_policy(decisions)
        if decisions:
            first_policy_day = _coerce_datetime(decisions[0]["changed_at"], target_zone).date()
            if first_policy_day <= today and not _is_excluded_day(first_policy_day):
                seconds_by_day.setdefault(first_policy_day.isoformat(), 0)
        first_key = min(min(seconds_by_day or {today_key}), today_key)
        dynamics_at = dynamics_effective_at(connection)
        exchange_at = exchange_effective_at(connection)
        exchange_config = exchange_parameters_for(connection,user_id)
        stored = [dict(row) for row in connection.execute(
            "SELECT * FROM focus_klines WHERE user_id=? ORDER BY trading_date", (user_id,)
        )]
        by_date = {row["trading_date"]: row for row in stored}
        prefix: list[dict[str, Any]] = []
        fingerprints: dict[str, tuple[str, str]] = {}
        previous_close = _price(initial_price)
        dirty_day = None
        day = date.fromisoformat(first_key)
        while day < today:
            if _is_excluded_day(day):
                day += timedelta(days=1)
                continue
            key = day.isoformat()
            windows = trading_session_windows(day, sessions, target_zone=target_zone)
            day_end = _day_start(day + timedelta(days=1), target_zone) - timedelta(microseconds=1)
            source_hash = _fingerprint({
                "seconds": seconds_by_day.get(key, 0),
                "detail": key in segments_by_day,
                "segments": [(start.isoformat(), end.isoformat()) for start, end in segments_by_day.get(key, ())],
            })
            # Cutovers after this day's close are equivalent to the legacy
            # model; later policy decisions likewise leave the prefix intact.
            dynamics_key = None if dynamics_at is None or dynamics_at >= windows[-1]["end"] else dynamics_at.isoformat()
            cache_hash = _fingerprint({
                "cache_version": _CACHE_VERSION, "model_version": MODEL_VERSION,
                "parameters": config.to_mapping(), "bar_minutes": max(1, int(bar_minutes)),
                "initial_price": _price(initial_price), "timezone": timezone_name,
                "windows": [{"name": item["name"], "start": item["start"].isoformat(), "end": item["end"].isoformat()} for item in windows],
                "policy": policy_fingerprint(policy, day_end), "dynamics_at": dynamics_key,
                **({'exchange':{'model':EXCHANGE_MODEL,'revision':EXCHANGE_REVISION,'at':exchange_at.isoformat(),'parameters':asdict(exchange_config)}}
                   if exchange_at is not None and exchange_at<windows[-1]['end'] else {}),
            })
            fingerprints[key] = (source_hash, cache_hash)
            cached = by_date.get(key)
            valid = False
            if dirty_day is None and cached is not None:
                try:
                    valid = (
                        cached["source_fingerprint"] == source_hash
                        and cached["cache_fingerprint"] == cache_hash
                        and cached["model_version"] == MODEL_VERSION
                        and cached["previous_close"] == previous_close
                        and _coerce_datetime(cached["updated_at"], target_zone) >= windows[-1]["end"]
                        and cached["content_fingerprint"] == _cache_content_fingerprint(cached)
                    )
                except (TypeError, ValueError, KeyError):
                    valid = False
            if valid:
                prefix.append(cached)
                previous_close = _price(cached["close"])
            elif dirty_day is None:
                dirty_day = day
            day += timedelta(days=1)

        # Source deletion, a timezone change, off-season gaps, or an earlier `now`
        # can shrink the series. Remove only rows outside its finalized active dates.
        stale_dates = [
            row["trading_date"]
            for row in stored
            if row["trading_date"] < first_key
            or row["trading_date"] >= today_key
            or _is_excluded_day(date.fromisoformat(row["trading_date"]))
        ]
        if stale_dates:
            connection.executemany(
                "DELETE FROM focus_klines WHERE user_id=? AND trading_date=?",
                [(user_id, d) for d in stale_dates],
            )
        if dirty_day is not None:
            dirty_key = dirty_day.isoformat()
            suffix_seconds = {key: count for key, count in seconds_by_day.items() if dirty_key <= key < today_key}
            suffix_seconds.setdefault(dirty_key, 0)
            suffix = build_focus_klines(
                suffix_seconds,
                daily_segments={key: value for key, value in segments_by_day.items() if dirty_key <= key < today_key},
                now=current, user_key=user_id, parameters=config, bar_minutes=bar_minutes,
                initial_price=previous_close, trading_sessions=sessions, policy=policy,
                dynamics_at=dynamics_at, end_date=today - timedelta(days=1),
                exchange_at=exchange_at, exchange_parameters=exchange_config,
                excluded_ranges=excluded_ranges,
            )
            columns = (*_CACHE_CONTENT_FIELDS, "content_fingerprint")
            update_columns = [field for field in columns if field not in {"user_id", "trading_date"}]
            query = (
                f"INSERT INTO focus_klines ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)}) "
                "ON CONFLICT(user_id, trading_date) DO UPDATE SET "
                + ",".join(f"{field}=excluded.{field}" for field in update_columns)
            )
            writes = []
            for candle in suffix:
                key = candle["date"]
                row = {field: candle[field] for field in _CANDLE_FIELDS}
                row.update({
                    "user_id": user_id, "trading_date": key, "delisted": int(bool(candle["delisted"])),
                    "intraday_json": _compact_json(candle["intraday"]),
                    "trading_sessions_json": _compact_json(candle["trading_sessions"]),
                    "challenge_policy_json": _compact_json(policy_fingerprint(policy, _day_start(date.fromisoformat(key) + timedelta(days=1), target_zone) - timedelta(microseconds=1))),
                    "model_version": MODEL_VERSION, "parameters_json": _compact_json(config.to_mapping()),
                    "updated_at": current.isoformat(), "source_fingerprint": fingerprints[key][0],
                    "cache_fingerprint": fingerprints[key][1],
                })
                row["content_fingerprint"] = _cache_content_fingerprint(row)
                writes.append(tuple(row[field] for field in columns))
                prefix.append(row)
            connection.executemany(query, writes)
            if suffix:
                previous_close = suffix[-1]["close"]
        connection.execute("RELEASE SAVEPOINT focus_history_cache")
        savepoint_active = False
        if owned_transaction and commit:
            connection.commit()
    except Exception:
        if savepoint_active:
            connection.execute("ROLLBACK TO SAVEPOINT focus_history_cache")
            connection.execute("RELEASE SAVEPOINT focus_history_cache")
        if owned_transaction:
            connection.rollback()
        raise

    latest = build_focus_klines(
        {today_key: seconds_by_day.get(today_key, 0)},
        daily_segments={today_key: segments_by_day[today_key]} if today_key in segments_by_day else {},
        now=current, user_key=user_id, parameters=config, bar_minutes=bar_minutes,
        initial_price=previous_close, trading_sessions=sessions, policy=policy, dynamics_at=dynamics_at,
        exchange_at=exchange_at, exchange_parameters=exchange_config,
    )[0]
    selected = (intraday_date if intraday_date == "latest_available" else _date_key(intraday_date)) if intraday_date is not None else None
    if selected == "latest_available" or (selected is not None and not (first_key <= selected <= today_key)):
        selected = today_key if latest["intraday"] else next(
            (row["trading_date"] for row in reversed(prefix) if row["intraday_json"] != "[]"), today_key,
        )
    candles = [_cached_candle(row, intraday=selected is None or row["trading_date"] == selected) for row in prefix]
    if selected is not None and selected != today_key:
        latest["intraday"] = []
    candles.append(latest)
    return candles


def current_focus_state(connection: sqlite3.Connection, user_id: int) -> dict[str, bool | str]:
    """Read the user's live focus state from source rows.

    The latest intraday point is a market-clock sample and can be stale during
    lunch, after close, or when a session starts outside a market window.  The
    standalone payload therefore derives the live state from the active source
    session and its open pause instead.
    """

    active = connection.execute(
        "SELECT id, reporter_source, last_foreground_at FROM focus_sessions WHERE user_id = ? AND status = 'active' "
        "ORDER BY id DESC LIMIT 1",
        (int(user_id),),
    ).fetchone()
    if not active:
        return {"state": "rest", "is_focusing": False, "is_paused": False}
    if active["reporter_source"] and active["last_foreground_at"]:
        last_seen = datetime.fromisoformat(active["last_foreground_at"]).astimezone(timezone.utc)
        if datetime.now(timezone.utc) >= last_seen + timedelta(seconds=REPORTER_HEARTBEAT_TIMEOUT_SECONDS):
            return {"state": "rest", "is_focusing": False, "is_paused": False}
    paused = connection.execute(
        "SELECT 1 FROM focus_pauses WHERE session_id = ? AND ended_at IS NULL LIMIT 1",
        (int(active["id"]),),
    ).fetchone() is not None
    return {
        "state": "rest" if paused else "focus",
        "is_focusing": not paused,
        "is_paused": paused,
    }


def build_focus_kline(
    connection: sqlite3.Connection,
    user_id: int,
    timezone_name: str = DEFAULT_TIMEZONE,
    settings: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compatibility facade for the standalone page/API integration.

    Calls reuse the validated settled history from raw ``focus_sessions``. The
    result includes a compact public parameter payload and daily candles; the
    latest candle also exposes the day's intraday path for the分时 chart.
    """

    config = _parameters_from_settings(settings)
    sessions = trading_sessions_from_settings(settings)
    candles = build_cached_focus_klines(
        connection,
        int(user_id),
        timezone_name=timezone_name,
        parameters=config,
        trading_sessions=sessions,
    )
    public_parameters = {
        "a_low_hours": config.a_low,
        "a_mid_hours": config.a_mid,
        "a_high_hours": config.a_high,
        "k_low_percent_per_hour": round(float(config.k_low) * 100.0, 6),
        "k_high_percent_per_hour": round(float(config.k_high) * 100.0, 6),
    }
    latest = candles[-1] if candles else None
    public_parameters.update((latest.get('exchange',{}).get('parameters') if latest else None) or ExchangeParameters.from_settings(settings).public())
    previous_close = candles[-2]["close"] if len(candles) > 1 else INITIAL_INDEX
    focus = current_focus_state(connection, int(user_id))
    latest_status = focus["state"]
    return {
        "parameters": public_parameters,
        "challenge": challenge_payload(challenge_decisions(connection, user_id), datetime.now(_zone(timezone_name)), timezone_name),
        "trading_sessions": [
            {"name": item["name"], "start": item["start"].strftime("%H:%M"), "end": item["end"].strftime("%H:%M")}
            for item in sessions
        ],
        "candles": candles,
        "daily": candles,
        "today": latest or {},
        "intraday": (latest or {}).get("intraday", []),
        "index": {"current": latest["close"] if latest else INITIAL_INDEX},
        "previous_close": previous_close,
        "today_focus_seconds": latest["focus_seconds"] if latest else 0,
        "status": latest_status,
        "focus_state": focus["state"],
        "is_focusing": focus["is_focusing"],
        "is_paused": focus["is_paused"],
        "limit_down": latest["limit_down"] if latest else INITIAL_INDEX * (1.0 - LIMIT_RETURN),
        "limit_up": latest["limit_up"] if latest else INITIAL_INDEX * (1.0 + LIMIT_RETURN),
        "updated_at": latest.get("updated_at") if latest else datetime.now(timezone.utc).isoformat(),
        "latest": latest,
        "current": latest,
        "model_version": EXCHANGE_MODEL if latest and latest.get('exchange') else MODEL_VERSION,
        **({'exchange':latest['exchange']} if latest and latest.get('exchange') else {}),
        "initial_index": INITIAL_INDEX,
        "price_tick": PRICE_TICK,
        "intraday_bar_minutes": DEFAULT_BAR_MINUTES,
        "price_floor": PRICE_TICK,
        "reset_open_price": PRICE_FLOOR,
    }


def build_live_focus_kline(
    connection: sqlite3.Connection,
    user_id: int | None,
    *,
    now: datetime,
    timezone_name: str = DEFAULT_TIMEZONE,
    parameters: FocusKlineParameters | Mapping[str, Any] | None = None,
    trading_sessions: Sequence[Sequence[str | time] | Mapping[str, Any]] | None = None,
    end_date: date | str | None = None,
    excluded_ranges: Sequence[tuple[date, date]] = (),
    phase_locked: bool = False,
) -> dict[str, Any]:
    """Return today's minute path and a bounded, client-interpolated quote.

    Historical settlement uses the same source-validated cache as full chart
    requests. Normal polls only generate today's path from the cached close.
    """

    current = _coerce_now(now, _zone(timezone_name))
    config = _as_parameters(parameters)
    sessions = normalize_trading_sessions(trading_sessions)
    today = current.date()
    decisions = challenge_decisions(connection, user_id)
    policy = limit_policy(decisions)
    challenge = challenge_payload(decisions, current, timezone_name)
    if user_id is None:
        return {
            "challenge": challenge,
            "generated_at": current.isoformat(), "updated_at": current.isoformat(),
            "intraday_date": today.isoformat(), "intraday": [],
            "index": {"current": INITIAL_INDEX}, "previous_close": INITIAL_INDEX,
            "limit_down": INITIAL_INDEX * (1.0 - LIMIT_RETURN),
            "limit_up": INITIAL_INDEX * (1.0 + LIMIT_RETURN),
            "today_focus_seconds": 0, "market_active": False,
            "market_status": "pre_open", "status": "rest", "focus_state": "rest",
            "is_focusing": False, "is_paused": False,
            "live_tick": {"value_at": INITIAL_INDEX, "timestamp": current.isoformat(),
                          "per_second": 0.0, "active": False},
            "model_version": MODEL_VERSION,
        }
    rows = build_cached_focus_klines(
        connection, int(user_id), now=current, timezone_name=timezone_name,
        parameters=config, trading_sessions=sessions,
        intraday_date="latest_available" if phase_locked else today,
        end_date=end_date,
        excluded_ranges=excluded_ranges,
    )
    latest = rows[-1]
    path = latest["intraday"]
    if phase_locked:
        frozen_day = _date_key(end_date) if end_date is not None else latest["date"]
        return {
            "challenge": challenge,
            "generated_at": current.isoformat(),
            "updated_at": current.isoformat(),
            "intraday_date": latest["date"],
            "intraday": path,
            "index": {"current": latest["close"]},
            "previous_close": latest["previous_close"],
            "limit_down": latest["limit_down"],
            "limit_up": latest["limit_up"],
            "today_focus_seconds": latest["focus_seconds"],
            "today": {key: latest[key] for key in ("date", "open", "high", "low", "close", "trading_sessions")},
            "market_active": False,
            "market_status": "phase_locked",
            "phase_locked": True,
            "frozen_end_date": frozen_day,
            "status": "rest",
            "focus_state": "rest",
            "is_focusing": False,
            "is_paused": False,
            "live_tick": {
                "value_at": latest["close"],
                "timestamp": current.isoformat(),
                "per_second": 0.0,
                "active": False,
            },
            "model_version": MODEL_VERSION,
        }
    market_active = any(window["start"] <= current < window["end"] for window in trading_session_windows(today, sessions, target_zone=current.tzinfo))
    focus = current_focus_state(connection, int(user_id))
    exchange=latest.get('exchange')
    quote = ({'timestamp':datetime.fromtimestamp(exchange['timestamp_ms']/1000,current.tzinfo).isoformat(),'price':exchange['price']}
             if exchange else path[-1] if path else {"timestamp": current.isoformat(), "price": latest["open"]})
    per_second = 0.0
    if market_active and not exchange:
        per_second = _live_slope(path, latest["previous_close"])
    return {
        "challenge": challenge,
        "generated_at": current.isoformat(),
        "updated_at": current.isoformat(),
        "intraday_date": today.isoformat(),
        "intraday": path,
        "index": {"current": quote["price"]},
        "previous_close": latest["previous_close"],
        "limit_down": latest["limit_down"],
        "limit_up": latest["limit_up"],
        "today_focus_seconds": latest["focus_seconds"],
        "today": {key:latest[key] for key in ("date", "open", "high", "low", "close", "trading_sessions")},
        "market_active": market_active,
        "market_status": latest["status"],
        "status": focus["state"],
        "focus_state": focus["state"],
        "is_focusing": focus["is_focusing"],
        "is_paused": focus["is_paused"],
        "live_tick": {
            "value_at": quote["price"], "timestamp": quote["timestamp"],
            "per_second": per_second, "active": market_active,
            **({'kind':'executions','price_tick':PRICE_TICK,'minimum_trade_interval_ms':100,'direction':exchange['direction']} if exchange else {}),
        },
        "model_version": EXCHANGE_MODEL if exchange else MODEL_VERSION,
        **({'exchange':{k:v for k,v in exchange.items() if k!='trades'},'trades':exchange['trades']} if exchange else {}),
    }


def list_focus_klines(
    connection: sqlite3.Connection,
    user_id: int,
    *,
    start_date: date | str | None = None,
    end_date: date | str | None = None,
    ensure_schema: bool = True,
) -> list[dict[str, Any]]:
    """Read cached rows in chart order, decoding the intraday path."""

    if ensure_schema:
        ensure_focus_kline_schema(connection)
    clauses = ["user_id = ?"]
    params: list[Any] = [int(user_id)]
    if start_date is not None:
        clauses.append("trading_date >= ?")
        params.append(_date_key(start_date))
    if end_date is not None:
        clauses.append("trading_date <= ?")
        params.append(_date_key(end_date))
    where_clause = " AND ".join(clauses)
    rows = connection.execute(
        f"SELECT * FROM focus_klines WHERE {where_clause} ORDER BY trading_date",
        tuple(params),
    ).fetchall()
    result = []
    for row in rows:
        payload = dict(row)
        payload["date"] = payload.get("trading_date")
        payload["delisted"] = bool(payload.get("delisted"))
        try:
            payload["intraday"] = json.loads(payload.pop("intraday_json", "[]"))
        except (TypeError, ValueError, json.JSONDecodeError):
            payload["intraday"] = []
        try:
            payload["parameters"] = json.loads(payload.pop("parameters_json", "{}"))
        except (TypeError, ValueError, json.JSONDecodeError):
            payload["parameters"] = {}
        try:
            payload["trading_sessions"] = json.loads(payload.pop("trading_sessions_json", "[]"))
        except (TypeError, ValueError, json.JSONDecodeError):
            payload["trading_sessions"] = []
        result.append(payload)
    return result


# Naming aliases make it clear to callers that a refresh is a full historical
# operation, not an append-only calculation.
refresh_focus_klines = recompute_focus_klines
get_focus_klines = list_focus_klines


__all__ = [
    "DEFAULT_BAR_MINUTES",
    "DEFAULT_TIMEZONE",
    "DEFAULT_TRADING_SESSIONS",
    "FocusKlineConfig",
    "FocusKlineParameters",
    "INITIAL_INDEX",
    "LIMIT_RETURN",
    "MODEL_VERSION",
    "PRICE_FLOOR",
    "PRICE_TICK",
    "SETTING_KEYS",
    "build_focus_kline",
    "build_cached_focus_klines",
    "build_focus_klines",
    "build_live_focus_kline",
    "close_return",
    "current_focus_state",
    "ensure_focus_kline_schema",
    "get_focus_klines",
    "group_focus_segments_by_day",
    "list_focus_klines",
    "normalize_trading_sessions",
    "recompute_focus_klines",
    "refresh_focus_klines",
    "trading_session_windows",
    "trading_sessions_from_settings",
    "validate_setting_payload",
]
