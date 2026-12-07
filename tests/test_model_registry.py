"""The model type registry drives init_model and the ModelConfig validators."""

import json
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from adapters import adapters as A  # noqa: E402
from adapters import model as M  # noqa: E402
from adapters.config import ModelConfig  # noqa: E402

STEP_MS = 3_600_000
SOURCES = {"historical_data": {"type": "historical_data", "url": "http://scada/api"}}

ADAPTER_CLASSES = {
    "naive": A.NaiveAdapter,
    "ar": A.ARAdapter,
    "prophet": A.ProphetAdapter,
    "xgb": A.XGBoostAdapter,
    "solar": A.SolarAdapter,
    "wind": A.WindAdapter,
    "lr": A.LinearRegressionAdapter,
    "lgbm_forecast": A.LGBMForecastAdapter,
}


@pytest.fixture(autouse=True)
def _clear_cache():
    M._MODEL_CACHE.clear()
    yield
    M._MODEL_CACHE.clear()


def _init(path, model_type, fallback="none"):
    return M.init_model(str(path), STEP_MS, fallback=fallback, model_type=model_type)


def test_registry_covers_every_adapter():
    assert set(M.MODEL_TYPES) == set(ADAPTER_CLASSES)


@pytest.mark.parametrize("model_type", sorted(ADAPTER_CLASSES))
def test_config_accepts_every_registered_type(model_type):
    cfg = ModelConfig(model_type=model_type.upper(), step=3600, output_range=24, sources=SOURCES)
    assert cfg.model_type == model_type


@pytest.mark.parametrize("fallback", sorted(M.FALLBACK_TYPES))
def test_config_accepts_every_fallback(fallback):
    cfg = ModelConfig(model_type="xgb", fallback=fallback, step=3600, output_range=24, sources=SOURCES)
    assert cfg.fallback == fallback


def test_lgbm_forecast_is_not_a_fallback():
    assert "lgbm_forecast" not in M.FALLBACK_TYPES
    with pytest.raises(ValueError):
        ModelConfig(model_type="xgb", fallback="lgbm_forecast", step=3600, output_range=24, sources=SOURCES)


@pytest.mark.parametrize("fallback", sorted(M.FALLBACK_TYPES - {"none"}))
def test_missing_file_uses_each_fallback(tmp_path, fallback):
    assert isinstance(_init(tmp_path, "xgb", fallback), ADAPTER_CLASSES[fallback])


@pytest.mark.parametrize("model_type", sorted(t for t, spec in M.MODEL_TYPES.items() if spec.files))
def test_missing_file_without_fallback_raises(tmp_path, model_type):
    with pytest.raises(FileNotFoundError):
        _init(tmp_path, model_type)


@pytest.mark.parametrize("model_type", ["naive", "ar"])
def test_types_without_files_need_no_bundle(tmp_path, model_type):
    assert isinstance(_init(tmp_path, model_type), ADAPTER_CLASSES[model_type])


def test_unknown_type_and_fallback_are_rejected(tmp_path):
    with pytest.raises(ValueError):
        _init(tmp_path, "foo")
    with pytest.raises(ValueError):
        _init(tmp_path, "xgb", "bogus")


def test_broken_file_uses_fallback_or_raises(tmp_path):
    (tmp_path / "xgb_model.json").write_text("not json")
    assert isinstance(_init(tmp_path, "xgb", "naive"), A.NaiveAdapter)
    M._MODEL_CACHE.clear()
    with pytest.raises(ValueError):
        _init(tmp_path, "xgb")


@pytest.mark.parametrize("model_type", ["xgb", "solar", "wind"])
def test_step_boosters_load_for_xgb_family(tmp_path, model_type):
    xgb = pytest.importorskip("xgboost")
    rng = np.random.default_rng(0)
    features = rng.normal(size=(50, 8))
    steps = []
    for step in (1, 2):
        booster = xgb.train({"max_depth": 2}, xgb.DMatrix(features, label=features.sum(axis=1)), num_boost_round=2)
        booster.save_model(str(tmp_path / f"step_{step}.json"))
        steps.append(f"step_{step}.json")
    (tmp_path / "xgb_model.json").write_text(json.dumps({"steps": steps}))

    model = _init(tmp_path, model_type)

    assert type(model) is ADAPTER_CLASSES[model_type]
    assert sorted(model.legacy_model) == [1, 2]
