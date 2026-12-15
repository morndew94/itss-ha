"""v2.9.2 도시가스 사용량: 누적 계량값 센서(예: sensor.kocom_gas_usage)로 일간/주간/월간 사용량을 계산한다.

원칙
- 센서 값은 누적 계량값(또는 월/일 단위로 0 으로 돌아가는 누적값)으로 보고, 증가분만 사용량으로 센다.
- 값이 줄거나(계량기 교체·월 초기화) 비정상적으로 튀면 바로 믿지 않는다. 연속 GAS_ANOMALY_CONFIRM 회 확인되면
  새 기준점(reset)으로 삼고, 그 점프는 사용량에 더하지 않는다. 한 번 튀었다 돌아온 값(통신 오류)은 무시한다.
- 두 판독 사이 증가분은 그 시간 동안 고르게 쓴 것으로 보고, 기간 경계(자정·주 시작·월 기준일)에 시간 비율로 나눈다.
  애드온 정지 등으로 공백이 생겨도 사용량이 한쪽 날짜에 몰리지 않는다. 공백이 길면 '추정'으로 표시한다.
- 제어에는 반영하지 않는다 (표시·리포트 전용).
"""

from __future__ import annotations

import bisect
import calendar
import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from .const import (
    GAS_ANOMALY_CONFIRM,
    GAS_GAP_ESTIMATE_H,
    GAS_HEARTBEAT_MIN,
    GAS_MAX_RATE_M3_PER_H,
    GAS_SPIKE_MIN_M3,
    KST,
)

WEEKDAY_KO = "월화수목금토일"
_EPS = 1e-6


def to_float(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _parse(ts: Any) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(str(ts))
    except ValueError:
        return None


# ---------------------------------------------------------------- 센서 판독
def parse_meter_state(raw: dict[str, Any] | None) -> dict[str, Any]:
    """HA state -> {value, unit, stateClass, deviceClass, status, warning}."""
    if raw is None:
        return {"value": None, "status": "NO_DATA", "unit": None}
    attrs = raw.get("attributes") or {}
    out: dict[str, Any] = {
        "unit": attrs.get("unit_of_measurement") or "m³",
        "stateClass": attrs.get("state_class"),
        "deviceClass": attrs.get("device_class"),
        "name": attrs.get("friendly_name"),
        "warning": None,
    }
    if out["stateClass"] == "measurement":
        out["warning"] = "state_class=measurement: 누적값이 아니라 순간값(유량)일 수 있습니다. 누적 계량값 센서인지 확인하세요."
    state = raw.get("state")
    if state in (None, "", "unknown", "unavailable"):
        return {**out, "value": None, "status": "UNAVAILABLE"}
    v = to_float(state)
    if v is None:
        return {**out, "value": None, "status": "NOT_NUMERIC", "raw": str(state)[:40]}
    return {**out, "value": v, "status": "OK"}


def ingest(
    state: dict[str, Any],
    value: float,
    at: datetime,
    *,
    heartbeat_min: float | None = GAS_HEARTBEAT_MIN,
) -> tuple[str, dict[str, Any]]:
    """판독 1건의 저장 여부 판정 (순수 함수, state 는 복사본을 돌려줌).

    action
      STORE   : 값 증가 또는 하트비트 주기 경과 -> 저장
      SKIP    : 값 변화 없음 -> 저장 안 함
      PENDING : 감소/급증 -> 보류 (연속 확인 대기, 저장 안 함)
      RESET   : 같은 방향 감소/급증이 GAS_ANOMALY_CONFIRM 회 연속 -> 새 기준점으로 저장 (증가분 0 처리)
    """
    st = dict(state)
    at_iso = at.isoformat(timespec="seconds")
    last_v = to_float(st.get("lastValue"))
    last_at = _parse(st.get("lastAt"))
    if last_v is None or last_at is None:
        st.update(lastValue=value, lastAt=at_iso, lastStoredAt=at_iso, pendingDir=None, pendingCount=0)
        return "STORE", st

    delta = value - last_v
    hours = max((at - last_at).total_seconds() / 3600.0, 1.0 / 60.0)
    allowed = max(GAS_SPIKE_MIN_M3, GAS_MAX_RATE_M3_PER_H * hours)
    if -_EPS <= delta <= allowed:
        st["pendingDir"] = None
        st["pendingCount"] = 0
        if delta > _EPS:
            st.update(lastValue=value, lastAt=at_iso, lastStoredAt=at_iso)
            return "STORE", st
        # 변화 없음: lastAt = 이 값이 마지막으로 확인된 시각 (급증 판정 기준 시간)
        st["lastAt"] = at_iso
        stored = _parse(st.get("lastStoredAt"))
        if heartbeat_min is not None and (stored is None or (at - stored).total_seconds() >= heartbeat_min * 60.0):
            st["lastStoredAt"] = at_iso
            return "STORE", st
        return "SKIP", st

    direction = "DOWN" if delta < 0 else "UP"
    if st.get("pendingDir") == direction:
        st["pendingCount"] = int(st.get("pendingCount") or 0) + 1
    else:
        st.update(pendingDir=direction, pendingCount=1, pendingSince=at_iso)
    if int(st["pendingCount"]) >= GAS_ANOMALY_CONFIRM:
        st.update(
            lastValue=value, lastAt=at_iso, lastStoredAt=at_iso, pendingDir=None, pendingCount=0,
            lastResetAt=at_iso, lastResetFrom=last_v, lastResetTo=value,
        )
        return "RESET", st
    return "PENDING", st


# ---------------------------------------------------------------- 사용량 적분
@dataclass
class GasSeries:
    """판독 시계열 -> 임의 시각까지의 누적 사용량 U(t) (두 판독 사이 선형 보간)."""

    times: list[float] = field(default_factory=list)     # epoch 초 (오름차순)
    prefix: list[float] = field(default_factory=list)    # 각 판독 시점까지 누적 사용량
    pair_delta: list[float] = field(default_factory=list)  # [i] = 판독 i-1 -> i 증가분 (reset/감소면 0)
    gaps: list[tuple[float, float]] = field(default_factory=list)

    @classmethod
    def from_rows(cls, rows: Iterable[tuple[datetime, float, bool]]) -> GasSeries:
        s = cls()
        prev_t: float | None = None
        prev_v: float | None = None
        for t, v, reset in rows:
            ts = t.timestamp()
            d = 0.0
            if prev_v is not None and not reset:
                d = max(0.0, float(v) - prev_v)
            if prev_t is not None and ts - prev_t >= GAS_GAP_ESTIMATE_H * 3600.0:
                s.gaps.append((prev_t, ts))
            s.times.append(ts)
            s.pair_delta.append(d)
            s.prefix.append((s.prefix[-1] if s.prefix else 0.0) + d)
            prev_t, prev_v = ts, float(v)
        return s

    def cum(self, t: float) -> float:
        if not self.times or t <= self.times[0]:
            return 0.0
        if t >= self.times[-1]:
            return self.prefix[-1]
        i = bisect.bisect_right(self.times, t)  # times[i-1] <= t < times[i]
        t0, t1 = self.times[i - 1], self.times[i]
        frac = (t - t0) / (t1 - t0) if t1 > t0 else 1.0
        return self.prefix[i - 1] + self.pair_delta[i] * frac

    def usage(
        self, start: datetime, end: datetime, now: datetime, known_until: datetime | None = None
    ) -> dict[str, Any]:
        """[start, end) 사용량. 진행 중 기간은 now 까지. known_until = 마지막으로 값이 확인된 시각."""
        s = start.timestamp()
        e = min(end, now).timestamp()
        if e <= s:
            return {"usage": None, "coverage": 0.0, "estimated": False, "partial": False, "status": "FUTURE"}
        if not self.times:
            return {"usage": None, "coverage": 0.0, "estimated": True, "partial": True, "status": "NO_DATA"}
        first = self.times[0]
        last = max(self.times[-1], known_until.timestamp() if known_until else self.times[-1])
        if e <= first or s >= last:
            return {"usage": None, "coverage": 0.0, "estimated": True, "partial": True, "status": "NO_DATA"}
        used = self.cum(e) - self.cum(s)
        coverage = max(0.0, min(e, last) - max(s, first)) / (e - s)
        gap_hit = any(g0 < e and g1 > s for g0, g1 in self.gaps)
        return {
            "usage": round(used, 3),
            "coverage": round(coverage, 3),
            "estimated": bool(gap_hit or coverage < 0.98),
            "partial": first > s + 60.0,
            "status": "OK",
        }


# ---------------------------------------------------------------- 기간 경계
def day_start(t: datetime) -> datetime:
    return t.replace(hour=0, minute=0, second=0, microsecond=0)


def _shift_month(year: int, month: int, k: int) -> tuple[int, int]:
    m0 = year * 12 + (month - 1) + k
    return m0 // 12, m0 % 12 + 1


def _billing_anchor(year: int, month: int, billing_day: int, tz: Any) -> datetime:
    """해당 월의 기준일 00:00 (기준일이 그 달 말일보다 크면 말일)."""
    d = max(1, min(int(billing_day), calendar.monthrange(year, month)[1]))
    return datetime(year, month, d, tzinfo=tz)


def day_period(now: datetime, offset: int = 0) -> tuple[datetime, datetime]:
    s = day_start(now) + timedelta(days=offset)
    return s, s + timedelta(days=1)


def week_period(now: datetime, week_start: int = 0, offset: int = 0) -> tuple[datetime, datetime]:
    """week_start: 0=월 ... 6=일."""
    d0 = day_start(now) - timedelta(days=(now.weekday() - int(week_start)) % 7)
    s = d0 + timedelta(weeks=offset)
    return s, s + timedelta(days=7)


def month_period(now: datetime, billing_day: int = 1, offset: int = 0) -> tuple[datetime, datetime]:
    """기준일(검침일)부터 다음 달 기준일 전날까지."""
    tz = now.tzinfo or KST
    anchor = _billing_anchor(now.year, now.month, billing_day, tz)
    y, m = (now.year, now.month) if now >= anchor else _shift_month(now.year, now.month, -1)
    y, m = _shift_month(y, m, offset)
    ny, nm = _shift_month(y, m, 1)
    return _billing_anchor(y, m, billing_day, tz), _billing_anchor(ny, nm, billing_day, tz)


def _label(kind: str, start: datetime, end: datetime) -> str:
    if kind == "day":
        return f"{start:%m/%d}({WEEKDAY_KO[start.weekday()]})"
    last = end - timedelta(days=1)
    return f"{start:%m/%d}~{last:%m/%d}"


def period_usage(
    series: GasSeries, kind: str, start: datetime, end: datetime, now: datetime, known_until: datetime | None
) -> dict[str, Any]:
    u = series.usage(start, end, now, known_until)
    elapsed_days = max(0.0, (min(end, now) - start).total_seconds() / 86400.0)
    total_days = (end - start).total_seconds() / 86400.0
    out: dict[str, Any] = {
        "kind": kind,
        "label": _label(kind, start, end),
        "start": start.isoformat(timespec="minutes"),
        "end": end.isoformat(timespec="minutes"),
        "inProgress": start <= now < end,
        **u,
    }
    if kind != "day" and u["usage"] is not None and elapsed_days >= 0.25:
        out["dailyAvg"] = round(u["usage"] / elapsed_days, 3)
        if out["inProgress"]:
            # 단순 선형 외삽 (기온·난방 변화 미반영 — 참고용)
            out["projected"] = round(out["dailyAvg"] * total_days, 2)
    return out


def summarize(
    series: GasSeries,
    now: datetime,
    *,
    billing_day: int = 1,
    week_start: int = 0,
    known_until: datetime | None = None,
) -> dict[str, Any]:
    """오늘/어제, 이번 주/지난 주, 이번 달/지난 달 (월은 기준일 기준)."""
    def _p(kind: str, bounds: tuple[datetime, datetime]) -> dict[str, Any]:
        return period_usage(series, kind, bounds[0], bounds[1], now, known_until)

    return {
        "today": _p("day", day_period(now, 0)),
        "yesterday": _p("day", day_period(now, -1)),
        "thisWeek": _p("week", week_period(now, week_start, 0)),
        "lastWeek": _p("week", week_period(now, week_start, -1)),
        "thisMonth": _p("month", month_period(now, billing_day, 0)),
        "lastMonth": _p("month", month_period(now, billing_day, -1)),
    }


def history(
    series: GasSeries,
    now: datetime,
    kind: str,
    count: int,
    *,
    billing_day: int = 1,
    week_start: int = 0,
    known_until: datetime | None = None,
) -> list[dict[str, Any]]:
    """최근 count 개 기간 (오래된 순, 마지막이 진행 중 기간)."""
    out: list[dict[str, Any]] = []
    for off in range(-(count - 1), 1):
        if kind == "day":
            b = day_period(now, off)
        elif kind == "week":
            b = week_period(now, week_start, off)
        else:
            b = month_period(now, billing_day, off)
        out.append(period_usage(series, kind, b[0], b[1], now, known_until))
    return out
