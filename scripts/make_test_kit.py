"""Build a bundle cache for checking ml-server by hand, without MLflow or SCADA.

Usage: python scripts/make_test_kit.py OUT_DIR

Writes
  OUT_DIR/cache/<model_id>/Production/1/bundle/...  -> mount at MODEL_REGISTRY_CACHE_DIR
  OUT_DIR/models/none/cache_config.json             -> mount at MODELS_PATH (online flow)

With MLflow unreachable the server uses these cached bundles, and with
SCADA_STUB_ENABLED=true it answers history requests with synthetic data.
See docs/TEST_KIT.md.
"""

import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

ARCHIVE = "/root/FP/PROJECT/TEST/load/archives/out_value"
SOURCES = {
    "historical_data": {
        "type": "historical_data",
        "url": "http://127.0.0.1:7080/api/v1/read/archives",
        "request": {"archive": [ARCHIVE], "step": 3600, "pattern": "historic"},
    }
}


def _config(model_type: str, fallback: str = "none", **extra) -> dict:
    return {
        "model_type": model_type,
        "fallback": fallback,
        "step": 3600,
        "input_range": 168,
        "output_range": 24,
        "sources": SOURCES,
        **extra,
    }


def _train_prophet() -> str:
    """Prophet trained on four weeks of synthetic hourly load ending now."""
    from prophet import Prophet
    from prophet.serialize import model_to_json

    end = pd.Timestamp.now(tz="UTC").floor("h")
    ds = pd.date_range(end=end, periods=24 * 28, freq="h")
    hours = np.arange(len(ds))
    y = 450 + 35 * np.sin(2 * np.pi * hours / 24) + np.random.default_rng(0).normal(scale=5, size=len(ds))
    # Same timestamp handling as the training notebooks: UTC, then naive.
    frame = pd.DataFrame({"ds": ds.tz_localize(None), "y": y})
    model = Prophet(daily_seasonality=True, weekly_seasonality=True, yearly_seasonality=False)
    model.fit(frame)
    return model_to_json(model)


def _write_bundle(cache: Path, model_id: str, config: dict, model_files: dict) -> None:
    version_dir = cache / model_id / "Production" / "1"
    model_dir = version_dir / "bundle" / "model"
    config_dir = version_dir / "bundle" / "configuration"
    model_dir.mkdir(parents=True)
    config_dir.mkdir(parents=True)

    (config_dir / "cache_config.json").write_text(json.dumps(config, indent=2, ensure_ascii=False))
    for name, content in model_files.items():
        (model_dir / name).write_text(content)
    (version_dir / "metadata.json").write_text(json.dumps({
        "model_id": model_id,
        "selector": "Production",
        "model_version": "1",
        "run_id": "test-kit",
        "synced_at": datetime.now(timezone.utc).isoformat(),
    }, indent=2))


def main(out_dir: str) -> None:
    out = Path(out_dir)
    cache, models = out / "cache", out / "models"
    for path in (cache, models):
        if path.exists():
            shutil.rmtree(path)

    _write_bundle(cache, "test_prophet", _config("prophet"), {"prophet_model.json": _train_prophet()})
    _write_bundle(cache, "test_ar", _config("ar", model_parameters={"ar_order": 24}), {})
    _write_bundle(cache, "test_naive", _config("naive"), {})
    # The prophet file is missing on purpose: the naive fallback answers.
    _write_bundle(cache, "test_fallback", _config("prophet", fallback="naive"), {})
    # The prophet file is missing and there is no fallback: the request fails.
    _write_bundle(cache, "test_no_fallback", _config("prophet"), {})

    (models / "none").mkdir(parents=True)
    (models / "none" / "cache_config.json").write_text(json.dumps(_config("prophet"), indent=2))

    print(f"Test kit written to {out.resolve()}")
    for path in sorted(cache.iterdir()):
        print(f"  {path.name}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
