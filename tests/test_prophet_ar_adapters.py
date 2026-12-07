"""prophet loads the bundle's fitted model or fits online; ar is fitted per request."""

import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from adapters import model as M  # noqa: E402
from adapters.adapters import ARAdapter, ProphetAdapter  # noqa: E402
from adapters.base_interface import PredictionInput  # noqa: E402
from adapters.config import _parse_model_config_payload  # noqa: E402
from adapters.inference import predict  # noqa: E402

STEP_MS = 3_600_000
T0 = 1_767_225_600_000  # 2026-01-01T00:00Z
N = 24 * 10


def _series(n=N, noise=0.0):
    ts = np.arange(T0, T0 + n * STEP_MS, STEP_MS, dtype=np.int64)
    hours = np.arange(n)
    y = 100 + 10 * np.sin(2 * np.pi * hours / 24)
    if noise:
        y = y + np.random.default_rng(0).normal(scale=noise, size=n)
    return ts, y


def _truth(ts_ms):
    hours = (np.asarray(ts_ms) - T0) // STEP_MS
    return 100 + 10 * np.sin(2 * np.pi * hours / 24)


@pytest.fixture(autouse=True)
def _clear_cache():
    M._MODEL_CACHE.clear()
    yield
    M._MODEL_CACHE.clear()


def test_bundle_prophet_matches_direct_predict(tmp_path):
    prophet = pytest.importorskip("prophet")
    from prophet.serialize import model_to_json

    ts, y = _series(noise=0.5)
    # Same timestamp handling as the training notebook: UTC, then naive.
    ds = pd.to_datetime(ts, unit="ms", utc=True).tz_localize(None)
    fitted = prophet.Prophet(daily_seasonality=True, weekly_seasonality=False, yearly_seasonality=False)
    fitted.fit(pd.DataFrame({"ds": ds, "y": y}))
    (tmp_path / "prophet_model.json").write_text(model_to_json(fitted))

    model = M.init_model(str(tmp_path), STEP_MS, model_type="prophet")
    preds, pred_ts, ok = predict(model, [ts], [y], STEP_MS, 24, False)

    expected = fitted.predict(pd.DataFrame({"ds": pd.to_datetime(pred_ts, unit="ms")}))["yhat"].to_numpy()
    assert ok
    assert pred_ts[0] == ts[-1] + STEP_MS
    np.testing.assert_allclose(preds, expected, rtol=1e-9)
    np.testing.assert_allclose(preds, _truth(pred_ts), atol=2.0)


def test_legacy_prophet_file_name_is_loaded(tmp_path):
    prophet = pytest.importorskip("prophet")
    from prophet.serialize import model_to_json

    ts, y = _series()
    fitted = prophet.Prophet().fit(pd.DataFrame({"ds": pd.to_datetime(ts, unit="ms"), "y": y}))
    (tmp_path / "model.prophet.json").write_text(model_to_json(fitted))

    model = M.init_model(str(tmp_path), STEP_MS, model_type="prophet")

    assert model.fitted_model is not None


def test_online_prophet_fits_request_history():
    pytest.importorskip("prophet")
    ts, y = _series()

    model = M.init_model("none", STEP_MS, model_type="prophet")
    preds, pred_ts, ok = predict(model, [ts], [y], STEP_MS, 24, True)

    assert ok
    assert np.isfinite(preds).all()
    assert np.corrcoef(preds, _truth(pred_ts))[0, 1] > 0.95


def test_online_prophet_is_refitted_for_each_request():
    pytest.importorskip("prophet")
    ts, y = _series()
    model = M.init_model("none", STEP_MS, model_type="prophet")

    low, _, _ = predict(model, [ts], [y], STEP_MS, 24, True)
    high, _, _ = predict(model, [ts], [y + 1000], STEP_MS, 24, True)

    assert np.nanmean(high) - np.nanmean(low) > 900


def test_prophet_fallback_fits_online(tmp_path):
    pytest.importorskip("prophet")
    ts, y = _series()

    model = M.init_model(str(tmp_path), STEP_MS, fallback="prophet", model_type="xgb")
    preds, _, ok = predict(model, [ts], [y], STEP_MS, 24, False)

    assert isinstance(model, ProphetAdapter) and model.fitted_model is None
    assert ok and np.isfinite(preds).all()


def test_ar_forecasts_a_sinusoid():
    ts, y = _series()

    preds, pred_ts, ok = predict(ARAdapter(), [ts], [y], STEP_MS, 36, False)

    assert ok
    np.testing.assert_allclose(preds, _truth(pred_ts), atol=1e-6)


def test_ar_order_comes_from_model_parameters(tmp_path):
    model = M.init_model(str(tmp_path), STEP_MS, model_type="ar", model_parameters={"ar_order": 3})
    assert model.order == 3

    M._MODEL_CACHE.clear()
    assert M.init_model(str(tmp_path), STEP_MS, model_type="ar").order == ARAdapter.DEFAULT_ORDER


@pytest.mark.parametrize("values", [np.arange(50.0), np.r_[np.arange(100.0), np.nan]])
def test_ar_rejects_short_or_nan_history(values):
    adapter = ARAdapter(order=24)
    with pytest.raises(ValueError):
        adapter.predict(PredictionInput(features=values, metadata={"output_range": 3}))

    ts = T0 + STEP_MS * np.arange(values.size, dtype=np.int64)
    preds, _, ok = predict(adapter, [ts], [values], STEP_MS, 3, False)
    assert not ok and np.isnan(preds).all()


def test_ar_fallback_works_without_parameters(tmp_path):
    ts, y = _series()
    model = M.init_model(str(tmp_path), STEP_MS, fallback="ar", model_type="prophet")
    preds, _, ok = predict(model, [ts], [y], STEP_MS, 24, False)
    assert isinstance(model, ARAdapter) and ok and np.isfinite(preds).all()


def test_config_keeps_model_parameters():
    cfg = _parse_model_config_payload(
        {
            "model_type": "ar",
            "step": 3600,
            "output_range": 24,
            "model_parameters": {"ar_order": 48},
            "sources": {"historical_data": {"type": "historical_data", "url": "http://scada/api"}},
        },
        "test",
    )
    assert cfg.model_parameters == {"ar_order": 48}
