"""v2.9.3 회귀 테스트: UI "Google API (Gemini) 사용" 체크박스.

끄면 Gemini 호출(외기 폴백, 일일 리포트 분석)을 하지 않고, Open-Meteo 외기와 결정론적 리포트 요약은 유지한다.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import itss_scada.app.main as main_mod
from itss_scada.app.integrations.google_gemini_advisor import GeminiThermalAdvisor
from itss_scada.app.integrations.google_weather import FallbackWeatherProvider, WeatherSnapshot
from itss_scada.app.main import ItssEngine, create_app, resolve_settings
from test_v27_hardening import FakeHA, FakeNotifier, NoWeather
from test_v291_external_boost import INDEP, _cycle, _house, _wallpad_set


@pytest.fixture(autouse=True)
def _fast_dispatch(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(main_mod, "DEFAULT_RECHECK_DELAY_SEC", 0.0)


class _StubClient:
    """호출 횟수를 세는 외기 클라이언트 (temp=None 이면 실패 흉내)."""

    def __init__(self, temp: float | None, source: str) -> None:
        self.temp, self.source, self.calls = temp, source, 0

    def get_weather(self, now_epoch=None):
        self.calls += 1
        return WeatherSnapshot(self.temp, 1.0 if self.temp is not None else None, "x", self.source, 0.0)

    def set_location(self, _loc):
        pass


class _ToggleWeather(NoWeather):
    def __init__(self) -> None:
        self.flags: list[bool] = []

    def set_gemini_enabled(self, enabled: bool) -> None:
        self.flags.append(enabled)


def test_weather_provider_skips_gemini_when_disabled():
    om = _StubClient(None, "FALLBACK")  # Open-Meteo 실패
    gm = _StubClient(3.5, "GEMINI_SEARCH_GROUNDING")
    p = FallbackWeatherProvider(gemini_client=gm, open_meteo_client=om)
    assert p.get_weather().source == "GEMINI_SEARCH_GROUNDING" and gm.calls == 1

    p.set_gemini_enabled(False)
    w = p.get_weather()
    assert w.outdoor_temp_c is None and gm.calls == 1  # Gemini 호출 안 함
    assert om.calls == 2  # Open-Meteo 는 계속 시도

    # Open-Meteo 정상이면 체크 여부와 무관하게 그대로 사용
    om.temp = -2.0
    assert p.get_weather().outdoor_temp_c == -2.0


def test_daily_report_skips_gemini_when_disabled(tmp_path: Path):
    eng, ha, notifier = _house(tmp_path, floor=19.8, room=21.1)
    _cycle(eng)
    _wallpad_set(ha, INDEP, 24.0)
    _cycle(eng)
    calls: list = []

    def _post(url: str, payload: dict) -> dict:
        calls.append(url)
        return {"candidates": [{"content": {"parts": [{"text": "분석"}]}}]}

    eng.advisor = GeminiThermalAdvisor("test-key", http_post=_post)
    eng.settings["googleApiEnabled"] = False
    res = asyncio.run(eng.create_daily_report(send=True))
    assert calls == [] and res["status"] == "DISABLED" and res["report"] is None
    assert "Google API 사용 꺼짐" in res["text"] and "보일러 가동" in res["text"]
    assert notifier.sent and "일일 리포트" in notifier.sent[-1][0]  # 요약은 발송

    eng.settings["googleApiEnabled"] = True
    assert asyncio.run(eng.create_daily_report())["status"] == "OK" and len(calls) == 1


def test_settings_api_toggle_persists_and_applies(tmp_path: Path):
    weather = _ToggleWeather()
    app = create_app(db_path=str(tmp_path / "a.db"), ha_client=FakeHA(), notifier=FakeNotifier(),
                     weather_client=weather, options={})
    c = TestClient(app)
    st = c.get("/api/v1/status").json()
    assert st["settings"]["googleApiEnabled"] is True and st["googleApiKeyConfigured"] is False
    assert weather.flags == [True]  # 부팅 시 반영

    assert c.patch("/api/v1/settings", json={"googleApiEnabled": False}).json()["googleApiEnabled"] is False
    assert weather.flags[-1] is False
    assert c.patch("/api/v1/settings", json={"googleApiEnabled": "nope"}).status_code == 422

    # 재부팅: UI 저장값 유지
    eng2 = ItssEngine(db_path=str(tmp_path / "a.db"), ha_client=FakeHA(), notifier=FakeNotifier(),
                      weather_client=_ToggleWeather(), options={})
    assert eng2.settings["googleApiEnabled"] is False and eng2.weather_client.flags == [False]


def test_default_is_enabled_for_upgrade():
    settings, _ = resolve_settings({}, {"dryRun": True}, None)  # 기존 저장값에 키 없음
    assert settings["googleApiEnabled"] is True
