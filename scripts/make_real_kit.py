"""Build bundles for the real-data backtest (docs/TEST_KIT.md, "Реальные данные").

Usage: python scripts/make_real_kit.py CSV OUT_DIR [--tz-offset-hours 5] [--train-until ISO_UTC]

Writes OUT_DIR/cache (MODEL_REGISTRY_CACHE_DIR), OUT_DIR/models (MODELS_PATH) and
OUT_DIR/real.csv (the series the fake SCADA replays). Every bundle reads its
history from the fake SCADA service at http://fake-scada:7080.

real_prophet is trained only on data before --train-until (default: 14 weeks
before the end of the series); the backtest uses cutoffs after that date.
"""

import argparse
import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

ARCHIVE = "/root/FP/PROJECT/REAL/load/archives/out_value"
SOURCES = {
    "historical_data": {
        "type": "historical_data",
        "url": "http://fake-scada:7080/api/v1/read/archives",
        "request": {"archive": [ARCHIVE], "step": 3600, "pattern": "historic"},
    }
}
INPUT_RANGE = 336  # two weeks of hourly history
OUTPUT_RANGE = 24


def load_hourly(csv_path: str, tz_offset_hours: float) -> pd.Series:
    """Hourly series indexed by naive UTC, as the training notebooks use."""
    frame = pd.read_csv(csv_path, sep=";", header=0, names=["datetime", "value"], decimal=".")
    frame["datetime"] = pd.to_datetime(frame["datetime"])
    frame = frame[frame["datetime"].dt.minute.eq(0) & frame["datetime"].dt.second.eq(0)]
    frame = frame.dropna(subset=["value"])
    utc = frame["datetime"] - pd.Timedelta(hours=tz_offset_hours)
    return pd.Series(frame["value"].astype(float).values, index=utc).sort_index()


def config(model_type: str, **extra) -> dict:
    return {
        "model_type": model_type,
        "fallback": "none",
        "step": 3600,
        "input_range": INPUT_RANGE,
        "output_range": OUTPUT_RANGE,
        "sources": SOURCES,
        **extra,
    }


def write_bundle(cache: Path, model_id: str, cfg: dict, model_files: dict) -> None:
    version_dir = cache / model_id / "Production" / "1"
    (version_dir / "bundle" / "model").mkdir(parents=True)
    (version_dir / "bundle" / "configuration").mkdir(parents=True)
    (version_dir / "bundle" / "configuration" / "cache_config.json").write_text(json.dumps(cfg, indent=2))
    for name, content in model_files.items():
        (version_dir / "bundle" / "model" / name).write_text(content)
    (version_dir / "metadata.json").write_text(json.dumps({
        "model_id": model_id, "selector": "Production", "model_version": "1", "run_id": "real-kit",
        "synced_at": datetime.now(timezone.utc).isoformat(),
    }, indent=2))


def train_prophet(series: pd.Series, train_until: pd.Timestamp) -> str:
    from prophet import Prophet
    from prophet.serialize import model_to_json

    history = series[series.index < train_until]
    params = {"seasonality_mode": "multiplicative", "changepoint_prior_scale": 0.05,
              "daily_seasonality": True, "weekly_seasonality": True, "yearly_seasonality": False}
    model = Prophet(**params)
    model.fit(pd.DataFrame({"ds": history.index, "y": history.values}))
    print(f"real_prophet: trained on {len(history)} points, {history.index.min()} .. {history.index.max()} UTC")
    return model_to_json(model)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("csv")
    parser.add_argument("out_dir")
    parser.add_argument("--tz-offset-hours", type=float, default=5)
    parser.add_argument("--train-until", help="naive UTC, e.g. 2026-08-26T00:00")
    args = parser.parse_args()

    series = load_hourly(args.csv, args.tz_offset_hours)
    train_until = (pd.Timestamp(args.train_until) if args.train_until
                   else (series.index.max() - timedelta(weeks=14)).floor("D"))

    out = Path(args.out_dir)
    cache, models = out / "cache", out / "models"
    for path in (cache, models):
        if path.exists():
            shutil.rmtree(path)
    out.mkdir(parents=True, exist_ok=True)
    if Path(args.csv).resolve() != (out / "real.csv").resolve():
        shutil.copyfile(args.csv, out / "real.csv")

    write_bundle(cache, "real_prophet", config("prophet"), {"prophet_model.json": train_prophet(series, train_until)})
    write_bundle(cache, "real_ar", config("ar", model_parameters={"ar_order": 24}), {})
    write_bundle(cache, "real_naive", config("naive"), {})
    (models / "none").mkdir(parents=True)
    (models / "none" / "cache_config.json").write_text(json.dumps(config("prophet"), indent=2))

    (out / "kit.json").write_text(json.dumps({
        "train_until_utc": train_until.isoformat(),
        "tz_offset_hours": args.tz_offset_hours,
        "series_first_utc": series.index.min().isoformat(),
        "series_last_utc": series.index.max().isoformat(),
        "points": int(len(series)),
    }, indent=2))
    print(f"Real-data kit written to {out.resolve()} (train_until {train_until} UTC)")


if __name__ == "__main__":
    main()
