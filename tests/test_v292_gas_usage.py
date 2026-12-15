"""v2.9.2 회귀 테스트: 도시가스 누적 계량값(sensor.kocom_gas_usage) -> 일간/주간/월간 사용량, 월 기준일·주 시작 요일.

검증 포인트
- 기간 경계: 월 기준일(검침일, 말일 초과 시 말일 클램프), 주 시작 요일
- 판독 사이 증가분을 시간 비율로 기간 경계에 배분 (자정 걸침, 오프라인 공백)
- 감소/급증 값: 1회 튐은 무시, 연속 3회면 새 기준점(reset) — 점프는 사용량 제외
- HA 이력(backfill)으로 처음 연결 시 과거 구간 채움
- 가스 센서 오류가 HA 엔티티 오류 표시(last_state_error)를 덮지 않음
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_v27_hardening import FakeHA, FakeNotifier, NoWeather

from itss_scada.app import gas
from itss_scada.app.const import GAS_DEFAULT_ENTITY, KST
from itss_scada.app.integrations.google_gemini_advisor import format_daily_report_text
from itss_scada.app.main import ItssEngine, create_app

ENT = GAS_DEFAULT_ENTITY
NOW = datetime(2026, 12, 7, 10, 0, tzinfo=KST)  # 월요일


class GasHA(FakeHA):
    """가스 센서 state/attributes + recorder 이력을 제공하는 가짜 HA."""

    def __init__(self) -> None:
        super().__init__()
        self.last_state_error = None
        self.gas: dict[str, dict] = {}
        self.history: list[tuple[datetime, str]] = []
        self.history_calls: list[tuple[str, datetime, datetime | None]] = []

    def set_gas(self, value, *, entity: str = ENT, unit: str = "m³", state_class: str = "total_increasing") -> None:
        self.gas[entity] = {
            "state": str(value),
            "attributes": {"unit_of_measurement": unit, "state_class": state_class, "device_class": "gas"},
        }

    async def get_state(self, entity_id: str):
        if entity_id.startswith("sensor."):
            if entity_id in self.gas:
                return self.gas[entity_id]
            self.last_state_error = f"Entity not found (404): {entity_id}"
            return None
        return await super().get_state(entity_id)

    async def get_history(self, entity_id, start, end=None):
        self.history_calls.append((entity_id, start, end))
        return [(t, s) for t, s in self.history if t >= start and (end is None or t < end)]


def _engine(tmp_path: Path, ha: GasHA | None = None, options: dict | None = None) -> tuple[ItssEngine, GasHA]:
    ha = ha or GasHA()
    eng = ItssEngine(db_path=str(tmp_path / "g.db"), ha_client=ha, notifier=FakeNotifier(),
                     weather_client=NoWeather(), options=options or {})
    return eng, ha


def _sample(eng: ItssEngine, ha: GasHA, value, at: datetime) -> dict:
    ha.set_gas(value)
    return asyncio.run(eng.sample_gas_meter(at))


def _t(day: int, hh: int, mm: int = 0) -> datetime:
    return datetime(2026, 12, day, hh, mm, tzinfo=KST)


# ---------------------------------------------------------------- 기간 경계
def test_period_bounds_billing_day_and_week_start():
    assert gas.month_period(NOW, 15) == (datetime(2026, 11, 15, tzinfo=KST), datetime(2026, 12, 15, tzinfo=KST))
    assert gas.month_period(NOW, 15, -1) == (datetime(2026, 10, 15, tzinfo=KST), datetime(2026, 11, 15, tzinfo=KST))
    assert gas.month_period(NOW, 1) == (datetime(2026, 12, 1, tzinfo=KST), datetime(2027, 1, 1, tzinfo=KST))
    # 기준일 31일: 2월은 말일(28일)로 클램프
    assert gas.month_period(datetime(2027, 2, 27, 12, tzinfo=KST), 31) == (
        datetime(2027, 1, 31, tzinfo=KST), datetime(2027, 2, 28, tzinfo=KST))
    assert gas.month_period(datetime(2027, 2, 28, 12, tzinfo=KST), 31)[0] == datetime(2027, 2, 28, tzinfo=KST)
    # 주 시작: 월요일(0) / 일요일(6)
    assert gas.week_period(NOW, 0) == (_t(7, 0), _t(14, 0))
    assert gas.week_period(NOW, 6) == (_t(6, 0), _t(13, 0))
    assert gas.week_period(NOW, 0, -1)[0] == datetime(2026, 11, 30, tzinfo=KST)


# ---------------------------------------------------------------- 사용량 적분
def test_usage_splits_across_midnight_and_ignores_reset_jump():
    rows = [
        (_t(6, 23, 0), 100.0, False),
        (_t(6, 23, 30), 100.0, False),
        (_t(7, 0, 30), 101.0, False),   # 23:30~00:30 의 1.0 -> 어제 0.5 / 오늘 0.5
        (_t(7, 6, 0), 101.0, False),    # 5.5시간 공백 -> 오늘 '추정'
        (_t(7, 7, 0), 103.0, False),    # +2.0
        (_t(7, 8, 0), 5.0, True),       # 계량기 교체/초기화 -> 기준점 (점프 제외)
        (_t(7, 9, 0), 5.5, False),      # +0.5
    ]
    s = gas.GasSeries.from_rows(rows)
    summ = gas.summarize(s, NOW, billing_day=1, week_start=0, known_until=NOW)
    assert summ["today"]["usage"] == pytest.approx(3.0)
    assert summ["today"]["estimated"] is True
    assert summ["yesterday"]["usage"] == pytest.approx(0.5)
    assert summ["yesterday"]["partial"] is True  # 기록이 23:00 부터 시작
    assert summ["thisWeek"]["usage"] == pytest.approx(3.0)  # 월요일 시작 주
    assert summ["thisMonth"]["usage"] == pytest.approx(3.5)
    assert summ["thisMonth"]["label"] == "12/01~12/31"
    # 판독 없는 과거 기간
    assert summ["lastMonth"]["usage"] is None


def test_ingest_ignores_glitch_and_confirms_reset_after_three_reads():
    t0 = _t(7, 9, 0)
    a, st = gas.ingest({}, 100.0, t0)
    assert a == "STORE"
    a, st = gas.ingest(st, 100.0, t0 + timedelta(minutes=1))
    assert a == "SKIP"
    # 1회 0 으로 튐(통신 오류) -> 보류 후 정상값 복귀 시 무시
    a, st = gas.ingest(st, 0.0, t0 + timedelta(minutes=2))
    assert a == "PENDING"
    a, st = gas.ingest(st, 100.01, t0 + timedelta(minutes=3))
    assert a == "STORE" and st["pendingDir"] is None
    # 1분 만에 +500 (단위 오류 등) -> 보류, 다음 정상값에서 해제
    a, st = gas.ingest(st, 600.0, t0 + timedelta(minutes=4))
    assert a == "PENDING" and st["pendingDir"] == "UP"
    a, st = gas.ingest(st, 100.02, t0 + timedelta(minutes=5))
    assert a == "STORE" and st["lastValue"] == 100.02
    # 감소가 3회 연속 -> 새 기준점
    a, st = gas.ingest(st, 3.0, t0 + timedelta(minutes=6))
    assert a == "PENDING" and st["pendingDir"] == "DOWN"
    a, st = gas.ingest(st, 3.0, t0 + timedelta(minutes=7))
    assert a == "PENDING" and st["pendingCount"] == 2
    a, st = gas.ingest(st, 3.01, t0 + timedelta(minutes=8))
    assert a == "RESET" and st["lastValue"] == 3.01 and st["lastResetFrom"] == 100.02
    # 하트비트: 변화 없어도 30분마다 저장
    a, st = gas.ingest(st, 3.01, t0 + timedelta(minutes=20))
    assert a == "SKIP"
    a, st = gas.ingest(st, 3.01, t0 + timedelta(minutes=39))
    assert a == "STORE"
    # 정수 단위 계량값(1 m³ 증가)과 긴 공백 후 큰 증가는 정상
    a, st = gas.ingest(st, 4.01, t0 + timedelta(minutes=40))
    assert a == "STORE"
    a, st = gas.ingest(st, 34.01, t0 + timedelta(hours=6))
    assert a == "STORE"


# ---------------------------------------------------------------- 엔진 판독/저장
def test_engine_sampling_splits_midnight_and_keeps_ha_error(tmp_path: Path):
    eng, ha = _engine(tmp_path)
    assert eng.settings["gasUsageEntity"] == ENT  # 기본값 = sensor.kocom_gas_usage
    assert _sample(eng, ha, "1234.5", _t(6, 23, 50))["status"] == "OK"
    assert ha.history_calls and ha.history_calls[0][0] == ENT  # 첫 판독 전 HA 이력 조회
    _sample(eng, ha, "1234.5", _t(6, 23, 51))   # 변화 없음 -> 저장 안 함
    _sample(eng, ha, "1234.9", _t(7, 0, 10))    # 23:50~00:10 의 0.4 -> 어제 0.2 / 오늘 0.2
    _sample(eng, ha, "1235.4", _t(7, 0, 20))    # 오늘 +0.5
    assert eng.db.gas_reading_bounds(ENT)["count"] == 3
    s = eng.gas_summary(_t(7, 0, 20))
    assert s["today"]["usage"] == pytest.approx(0.7)
    assert s["yesterday"]["usage"] == pytest.approx(0.2)
    assert s["lastValue"] == 1235.4 and s["unit"] == "m³"

    # 센서 미존재: 가스 상태만 NO_DATA, HA 엔티티 오류 표시는 그대로(None)
    ha.gas.clear()
    ha.last_state_error = None
    live = asyncio.run(eng.sample_gas_meter(_t(7, 0, 21)))
    assert live["status"] == "NO_DATA" and ha.last_state_error is None

    # 순간값 센서 경고
    ha.set_gas("1235.4", state_class="measurement")
    assert "순간값" in asyncio.run(eng.sample_gas_meter(_t(7, 0, 22)))["warning"]


def test_backfill_from_ha_history_on_first_connect(tmp_path: Path):
    ha = GasHA()
    ha.history = [
        (_t(5, 10, 0), "1000.0"),
        (_t(6, 8, 0), "1002.0"),
        (_t(6, 20, 0), "1004.5"),
        (_t(6, 21, 0), "unavailable"),
        (_t(7, 9, 0), "1005.0"),
    ]
    eng, _ = _engine(tmp_path, ha)
    _sample(eng, ha, "1005.2", NOW)
    rec = eng.db.get_kv("gas_backfill")[ENT]
    assert rec["status"] == "OK" and rec["rows"] == 4
    assert ha.history_calls[0][2] == NOW  # 기존 판독이 없으면 지금까지
    s = eng.gas_summary(NOW)
    # 어제: 2.0 x 8/22 + 2.5 + 0.5 x 4/13
    assert s["yesterday"]["usage"] == pytest.approx(2.0 * 8 / 22 + 2.5 + 0.5 * 4 / 13, abs=0.002)
    # 오늘: 0.5 x 9/13 + 0.2 (실시간 판독이 이력의 마지막 값에서 이어짐)
    assert s["today"]["usage"] == pytest.approx(0.5 * 9 / 13 + 0.2, abs=0.002)
    assert s["yesterday"]["estimated"] is True  # 3시간 이상 공백


def test_prune_thins_old_readings_and_keeps_resets(tmp_path: Path):
    eng, _ = _engine(tmp_path)
    old = NOW - timedelta(days=40)
    rows = [((old + timedelta(minutes=i)).isoformat(timespec="seconds"), 100.0 + i * 0.01, False, "POLL") for i in range(50)]
    rows.append(((old + timedelta(minutes=55)).isoformat(timespec="seconds"), 1.0, True, "POLL"))
    rows.append(((NOW - timedelta(days=900)).isoformat(timespec="seconds"), 50.0, False, "POLL"))
    rows += [((NOW - timedelta(minutes=10 - i)).isoformat(timespec="seconds"), 200.0 + i, False, "POLL") for i in range(5)]
    eng.db.add_gas_readings(ENT, rows)
    deleted, thinned = eng.prune_gas_readings(NOW)
    assert deleted == 1
    # 40일 전 1시간 구간: 시간당 마지막 1건(reset 행) 만 남음 -> 50건 삭제
    assert thinned == 50
    assert eng.db.gas_reading_bounds(ENT)["count"] == 1 + 5


# ---------------------------------------------------------------- 설정/API/리포트
def test_gas_settings_options_and_api(tmp_path: Path):
    ha = GasHA()
    app = create_app(db_path=str(tmp_path / "a.db"), ha_client=ha, notifier=FakeNotifier(),
                     weather_client=NoWeather(), options={"gas_billing_day": 20})
    c = TestClient(app)
    st = c.get("/api/v1/status").json()
    assert st["settings"]["gasUsageEntity"] == ENT and st["settings"]["gasBillingDay"] == 20
    assert st["gas"]["entity"] == ENT and st["gas"]["billingDay"] == 20

    assert c.patch("/api/v1/settings", json={"gasBillingDay": 0}).status_code == 422
    assert c.patch("/api/v1/settings", json={"gasBillingDay": 32}).status_code == 422
    assert c.patch("/api/v1/settings", json={"gasWeekStart": 7}).status_code == 422
    assert c.patch("/api/v1/settings", json={"gasUsageEntity": "Bad Entity"}).status_code == 422
    s = c.patch("/api/v1/settings", json={"gasBillingDay": 15, "gasWeekStart": 6}).json()
    assert s["gasBillingDay"] == 15 and s["gasWeekStart"] == 6

    ha.set_gas("321.123")
    r = c.post("/api/v1/gas/sample").json()
    assert r["live"]["status"] == "OK" and r["live"]["value"] == 321.123
    assert r["summary"]["lastValue"] == 321.123 and r["summary"]["weekStartLabel"] == "일"

    h = c.get("/api/v1/gas/usage?days=3&weeks=2&months=4").json()
    assert len(h["daily"]) == 3 and len(h["weekly"]) == 2 and len(h["monthly"]) == 4
    assert h["daily"][-1]["inProgress"] is True
    assert all(m["start"][8:10] == "15" for m in h["monthly"])  # 기준일 15일
    assert c.get("/api/v1/gas/usage?days=0").status_code == 422

    # 센서 변경 -> 추적 초기화, 사용 안 함("")
    s = c.patch("/api/v1/settings", json={"gasUsageEntity": ""}).json()
    assert s["gasUsageEntity"] == ""
    assert c.get("/api/v1/status").json()["gas"]["entity"] is None
    assert c.post("/api/v1/gas/backfill").status_code == 409


def test_daily_report_contains_gas_line(tmp_path: Path):
    eng, ha = _engine(tmp_path)
    _sample(eng, ha, "500.00", NOW - timedelta(hours=26))
    _sample(eng, ha, "500.40", NOW - timedelta(hours=20))
    _sample(eng, ha, "501.60", NOW - timedelta(minutes=5))
    ctx = eng.build_daily_report_context(NOW)
    g = ctx["gas"]
    assert g["unit"] == "m³" and g["billingDay"] == 1
    # 24시간 창(-24h ~ 지금): 0.4 x 4/6 + 1.2
    assert g["last24hM3"] == pytest.approx(0.4 * 4 / 6 + 1.2, abs=0.002)
    assert g["m3PerHeatingHour"] is None  # 보일러 가동 기록 없음
    text = format_daily_report_text(ctx, None)
    assert "⛽ 도시가스 24시간 1.47m³" in text and "이번 달(12/01~12/31)" in text

    # 가스 센서 미설정이면 줄 없음
    eng.settings["gasUsageEntity"] = ""
    assert eng.build_daily_report_context(NOW)["gas"] is None
