"""
Tests for LGBMForecastAdapter (model_type="lgbm_forecast").
"""

import asyncio
import importlib.util
import json
import pickle
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from adapters.adapters import LGBMForecastAdapter, NaiveAdapter
from adapters.base_interface import PredictionInput
from adapters.config import ModelConfig, _parse_model_config_payload
from adapters.inference import predict
from adapters.lgbm_features import make_features
from adapters.model import init_model
from api.broker.tasks import predict as worker

STEP_MS = 3_600_000
BASE_TS = 1_767_225_600_000  # 2026-01-01T00:00:00Z


class StubModel:
    """Returns lag_1h + 1 and records every feature row (picklable)."""

    def __init__(self):
        self.rows = []

    def predict(self, frame):
        self.rows.append(frame.iloc[0].to_dict())
        return np.array([frame["lag_1h"].iloc[0] + 1.0])


FEATURES = ["hour", "lag_1h", "lag_168h", "temp_lag24h"]


def _adapter(**extra):
    return LGBMForecastAdapter(bundle={"model": StubModel(), "features": FEATURES, **extra})


def _input(n_history=200, output_range=3, **metadata):
    return PredictionInput(
        features=np.arange(n_history, dtype=float),
        metadata={
            "step": STEP_MS,
            "output_range": output_range,
            "timestamps": [BASE_TS + i * STEP_MS for i in range(n_history)],
            "temperature_history": [[BASE_TS + i * STEP_MS, -7.0] for i in range(n_history)],
            "weather_data": {
                "hourly": [
                    {"timestamp": BASE_TS + i * STEP_MS, "temperature": 3.0}
                    for i in range(n_history, n_history + output_range)
                ]
            },
            **metadata,
        },
    )


def _hours(timestamps):
    return [(ts - BASE_TS) // STEP_MS for ts in timestamps]


def test_forecast_is_recursive_and_follows_last_observation():
    result = _adapter().predict(_input())
    assert result.predictions == [200.0, 201.0, 202.0]
    assert _hours(result.metadata["timestamps"]) == [200, 201, 202]


def test_trailing_nan_is_forecast_not_observed():
    data = _input()
    data.features[-2:] = np.nan
    result = _adapter().predict(data)
    assert result.predictions == [198.0, 199.0, 200.0]
    assert _hours(result.metadata["timestamps"]) == [198, 199, 200]


def test_calendar_features_use_bundle_timezone():
    adapter = _adapter(timezone="Asia/Qyzylorda")
    adapter.predict(_input(output_range=1))
    utc_hour = pd.to_datetime(BASE_TS + 200 * STEP_MS, unit="ms").hour
    assert adapter.model.rows[0]["hour"] == (utc_hour + 5) % 24


def test_observed_temperature_is_used_for_history():
    adapter = _adapter()
    adapter.predict(_input(output_range=1))
    assert adapter.model.rows[0]["temp_lag24h"] == -7.0


def test_missing_temperature_is_rejected_not_sent_as_nan():
    with pytest.raises(ValueError, match="temp_lag24h"):
        _adapter().predict(_input(temperature_history=None))


def test_model_without_temperature_features_needs_no_weather():
    adapter = LGBMForecastAdapter(bundle={"model": StubModel(), "features": ["lag_1h"]})
    result = adapter.predict(_input(temperature_history=None, weather_data=None))
    assert result.predictions == [200.0, 201.0, 202.0]


def test_short_history_is_rejected():
    with pytest.raises(ValueError, match="at least 168"):
        _adapter().predict(_input(n_history=100))


def test_non_hourly_step_is_rejected():
    with pytest.raises(ValueError, match="hourly"):
        _adapter().predict(_input(step=900_000))


def test_unknown_feature_is_rejected():
    with pytest.raises(ValueError, match="unsupported features"):
        LGBMForecastAdapter(bundle={"model": StubModel(), "features": ["humidity"]})


def test_config_accepts_model_type_and_temperature_source():
    config = ModelConfig(
        model_type="lgbm_forecast",
        sources={"temperature": {"type": "temperature", "request": {"archive": ["/T"], "pattern": "historic"}}},
    )
    assert config.temperature_archives == ["/T"]
    assert config.temperature_request_overrides == {"pattern": "historic"}
    assert config.archives == []


def test_init_model_loads_bundle(tmp_path):
    with open(tmp_path / "lgbm_model.pkl", "wb") as handle:
        pickle.dump({"model": StubModel(), "features": FEATURES}, handle)
    model = init_model(str(tmp_path), STEP_MS, model_type="lgbm_forecast")
    assert isinstance(model, LGBMForecastAdapter)


def test_init_model_uses_fallback_without_file(tmp_path):
    model = init_model(str(tmp_path), STEP_MS, fallback="naive", model_type="lgbm_forecast")
    assert isinstance(model, NaiveAdapter)


def test_inference_uses_adapter_timestamps():
    timestamps = np.array([BASE_TS + i * STEP_MS for i in range(240)])
    data = _input(n_history=240, output_range=24).metadata
    preds, pred_ts, is_matching = predict(
        _adapter(), [timestamps], [np.arange(240, dtype=float)], STEP_MS, 24, online=False,
        weather_data=data["weather_data"], temperature_history=data["temperature_history"],
    )
    assert is_matching
    assert _hours(pred_ts) == list(range(240, 264))
    np.testing.assert_allclose(preds, np.arange(240, 264))


def test_logic_wires_temperature_and_raw_history(monkeypatch, tmp_path):
    """Worker flow: raw gaps are requested and temperature reaches the model."""
    history_ts = np.array([BASE_TS + i * STEP_MS for i in range(200)])
    load = np.arange(200, dtype=float)
    load[-2:] = np.nan
    calls = []

    class FakeHistoricalClient:
        async def fetch_model_data(self, **kwargs):
            calls.append(kwargs)
            is_temperature = kwargs["archives"] == ["/T"]
            series = np.full(200, -7.0) if is_temperature else load.copy()
            return [history_ts], [series]

    class FakeWeatherClient:
        async def get_forecast(self, **kwargs):
            return {"hourly": [
                {"timestamp": BASE_TS + i * STEP_MS, "temperature": 3.0} for i in range(200, 203)
            ]}

    config = ModelConfig(
        model_type="lgbm_forecast",
        output_range=3,
        input_range=200,
        sources={
            "historical_data": {"type": "historical_data", "url": "http://scada", "request": {"archive": ["/P"]}},
            "temperature": {"type": "temperature", "request": {"archive": ["/T"]}},
            "weather": {"type": "weather", "location": {"latitude": 44.8, "longitude": 65.5}},
        },
    )

    class FakeProvider:
        def sync_with_registry(self, model_id, selector):
            return SimpleNamespace(
                bundle_path=tmp_path, model_path=tmp_path, selector="Production",
                model_id=model_id, model_version="1",
            )

    adapter = _adapter()
    monkeypatch.setattr(worker, "get_model_provider", lambda: FakeProvider())
    monkeypatch.setattr(worker, "load_model_config", lambda *a, **k: config)
    monkeypatch.setattr(worker, "init_model", lambda *a, **k: adapter)
    monkeypatch.setattr(worker, "get_historical_data_client", lambda: FakeHistoricalClient())
    monkeypatch.setattr(worker, "get_weather_client", lambda *a: FakeWeatherClient())

    response = asyncio.run(worker.logic("model", online=False, selector=None))

    assert [call["online"] for call in calls] == [True, True]
    assert [call["historical_data_url"] for call in calls] == ["http://scada", "http://scada"]
    output = json.loads(response.body)["data"]["output"] if hasattr(response, "body") else response["data"]["output"]
    assert _hours([row[0] for row in output]) == [198, 199, 200]
    assert [row[1] for row in output] == [198.0, 199.0, 200.0]


def test_logic_ignores_current_and_future_scada_slots(monkeypatch, tmp_path):
    """SCADA may return plan values from the current hour on; they are not facts."""
    now_ms = worker._current_hour_ms()
    history_ts = np.array([now_ms + i * STEP_MS for i in range(-200, 6)])
    load = np.where(history_ts < now_ms, np.arange(206, dtype=float), 999.0)

    class FakeHistoricalClient:
        async def fetch_model_data(self, **kwargs):
            return [history_ts], [load.copy()]

    config = ModelConfig(
        model_type="lgbm_forecast",
        output_range=3,
        input_range=200,
        sources={"historical_data": {"type": "historical_data", "request": {"archive": ["/P"]}}},
    )

    class FakeProvider:
        def sync_with_registry(self, model_id, selector):
            return SimpleNamespace(
                bundle_path=tmp_path, model_path=tmp_path, selector="Production",
                model_id=model_id, model_version="1",
            )

    adapter = LGBMForecastAdapter(bundle={"model": StubModel(), "features": ["lag_1h"]})
    monkeypatch.setattr(worker, "get_model_provider", lambda: FakeProvider())
    monkeypatch.setattr(worker, "load_model_config", lambda *a, **k: config)
    monkeypatch.setattr(worker, "init_model", lambda *a, **k: adapter)
    monkeypatch.setattr(worker, "get_historical_data_client", lambda: FakeHistoricalClient())

    response = asyncio.run(worker.logic("model", online=False, selector=None))

    output = json.loads(response.body)["data"]["output"] if hasattr(response, "body") else response["data"]["output"]
    assert [row[0] for row in output] == [now_ms + i * STEP_MS for i in range(3)]
    assert [row[1] for row in output] == [200.0, 201.0, 202.0]


def _load_pipeline():
    path = ROOT / "lgbm_forecast" / "src" / "pipeline.py"
    if not path.is_file():
        pytest.skip("training pipeline is not present")
    pytest.importorskip("lightgbm")
    pytest.importorskip("sklearn")
    spec = importlib.util.spec_from_file_location("lgbm_pipeline", path)
    pipeline = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pipeline)
    return pipeline


POINTS = [{"lat": 44.8, "lon": 65.5, "weight": 3.0}, {"lat": 46.8, "lon": 61.7, "weight": 1.0}]


def test_server_forecast_is_weighted_over_points(monkeypatch):
    class FakeWeatherClient:
        async def get_forecast(self, lat, **kwargs):
            value = -4.0 if lat == 44.8 else -16.0
            hours = [BASE_TS, BASE_TS + STEP_MS] if lat == 44.8 else [BASE_TS]
            return {"hourly": [{"timestamp": ts, "temperature": value} for ts in hours]}

    config = ModelConfig(model_type="lgbm_forecast", sources={"weather": {}}, weather_points=POINTS)
    monkeypatch.setattr(worker, "get_weather_client", lambda *a: FakeWeatherClient())
    payload = asyncio.run(worker._get_weather_payload(config, 2))
    assert payload == {"hourly": [{"timestamp": BASE_TS, "temperature": -7.0}]}


def test_example_config_keeps_weather_points():
    raw = json.loads((ROOT / "docs/examples/lgbm_forecast_cache_config.json").read_text())
    config = _parse_model_config_payload(raw, "example")
    assert len(config.weather_points) == 4


def test_non_positive_weight_is_rejected():
    with pytest.raises(ValueError):
        ModelConfig(sources={"weather": {}}, weather_points=[{"lat": 0, "lon": 0, "weight": 0}])


def test_pipeline_weighted_weather_and_cache(monkeypatch, tmp_path):
    pipeline = _load_pipeline()
    calls = []

    def fake_point(lat, lon, start, end, timezone):
        calls.append(lat)
        values = [-4.0, -4.0] if lat == 44.8 else [-16.0, np.nan]
        return pd.Series(values, index=pd.date_range(start, periods=2, freq="h"))

    monkeypatch.setattr(pipeline, "fetch_point_weather", fake_point)
    cache = str(tmp_path / "cache.json")
    args = ("2026-01-01", "2026-01-01", "Asia/Qyzylorda", cache)

    weather = pipeline.get_weather(POINTS, *args)
    assert weather["temp"].iloc[0] == -7.0
    assert np.isnan(weather["temp"].iloc[1])

    pipeline.get_weather(POINTS, *args)
    assert len(calls) == 2  # served from cache
    pipeline.get_weather(POINTS[:1], *args)
    assert len(calls) == 3  # other points: cache is not reused


def test_pipeline_reads_points_from_example_config():
    pipeline = _load_pipeline()
    points = pipeline.load_weather_points(str(ROOT / "docs/examples/lgbm_forecast_cache_config.json"))
    assert points == pipeline.load_weather_points(str(ROOT / "lgbm_forecast/data/weather_points.json"))


def test_features_match_training_pipeline():
    path = ROOT / "lgbm_forecast" / "src" / "pipeline.py"
    if not path.is_file():
        pytest.skip("training pipeline is not present")
    pytest.importorskip("lightgbm")
    pytest.importorskip("sklearn")
    spec = importlib.util.spec_from_file_location("lgbm_pipeline", path)
    pipeline = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pipeline)

    rng = np.random.default_rng(0)
    frame = pd.DataFrame({
        "datetime": pd.date_range("2026-01-01", periods=400, freq="h"),
        "y": rng.normal(10, 2, 400),
        "temp": rng.normal(0, 5, 400),
    })
    pd.testing.assert_frame_equal(make_features(frame), pipeline.make_features(frame))
