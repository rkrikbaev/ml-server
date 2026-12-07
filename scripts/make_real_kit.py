"""Build bundles for the real-data backtest (docs/TEST_KIT.md, "Реальные данные").

Usage: python scripts/make_real_kit.py CSV OUT_DIR [--tz-offset-hours 5] [--train-until ISO_UTC]
                                       [--scada-url http://fake-scada:7080]

Writes OUT_DIR/cache (MODEL_REGISTRY_CACHE_DIR), OUT_DIR/models (MODELS_PATH) and
OUT_DIR/real.csv (the series the fake SCADA replays). Every bundle reads its
data from the fake SCADA service at --scada-url.

real_prophet and real_lgbm are trained only on data before --train-until
(default: 14 weeks before the end of the series); the backtest uses cutoffs
after that date.

real_lgbm is trained by lgbm_forecast/src/pipeline.py. Its temperature comes
from the Open-Meteo archive (needs internet on the first build, then
OUT_DIR/weather_cache.json is used) and is written to OUT_DIR/temperature.csv
for the fake SCADA. Without the archive the kit is built without real_lgbm.
"""

import argparse
import importlib.util
import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
LGBM_PIPELINE = ROOT / "lgbm_forecast" / "src" / "pipeline.py"
ARCHIVE = "/root/FP/PROJECT/REAL/load/archives/out_value"
# fake_scada.py serves the temperature series for archives under /temperature/.
TEMPERATURE_ARCHIVE = "/root/FP/PROJECT/REAL/temperature/archives/out_value"
INPUT_RANGE = 336  # two weeks of hourly history
OUTPUT_RANGE = 24
LGBM_VALIDATION_WEEKS = 4  # tail of the training data used for early stopping


def load_hourly(csv_path: str, tz_offset_hours: float) -> pd.Series:
    """Hourly series indexed by naive UTC, as the training notebooks use."""
    frame = pd.read_csv(csv_path, sep=";", header=0, names=["datetime", "value"], decimal=".")
    frame["datetime"] = pd.to_datetime(frame["datetime"])
    frame = frame[frame["datetime"].dt.minute.eq(0) & frame["datetime"].dt.second.eq(0)]
    frame = frame.dropna(subset=["value"])
    utc = frame["datetime"] - pd.Timedelta(hours=tz_offset_hours)
    return pd.Series(frame["value"].astype(float).values, index=utc).sort_index()


def config(model_type: str, scada_url: str, **extra) -> dict:
    return {
        "model_type": model_type,
        "fallback": "none",
        "step": 3600,
        "input_range": INPUT_RANGE,
        "output_range": OUTPUT_RANGE,
        "sources": {
            "historical_data": {
                "type": "historical_data",
                "url": f"{scada_url}/api/v1/read/archives",
                "request": {"archive": [ARCHIVE], "step": 3600, "pattern": "historic"},
            }
        },
        **extra,
    }


def lgbm_config(scada_url: str, weather_points: list) -> dict:
    cfg = config("lgbm_forecast", scada_url, weather_points=weather_points)
    cfg["sources"]["temperature"] = {
        "type": "temperature",
        "url": f"{scada_url}/api/v1/read/archives",
        "request": {"archive": [TEMPERATURE_ARCHIVE]},
    }
    cfg["sources"]["weather"] = {
        "type": "weather",
        "url": f"{scada_url}/api/v1/weather/forecast",
        "hours": 2 * OUTPUT_RANGE,
        "request": {"units": "metric"},
    }
    return cfg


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


def train_lgbm(series: pd.Series, train_until: pd.Timestamp, tz_offset_hours: float,
               points_path: str, out: Path, model_path: Path) -> list:
    """
    Train with the lgbm_forecast pipeline and return its weather points.

    The pipeline works in local time and needs consecutive hours, so it gets
    the series on a full hourly grid (gaps stay empty and are dropped by it).
    """
    if tz_offset_hours != int(tz_offset_hours):
        raise OSError("lgbm_forecast needs a whole-hour UTC offset")
    spec = importlib.util.spec_from_file_location("lgbm_pipeline", LGBM_PIPELINE)
    pipeline = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pipeline)

    # POSIX sign convention: Etc/GMT-5 is UTC+5.
    tz_name = f"Etc/GMT{-int(tz_offset_hours):+d}"
    offset = pd.Timedelta(hours=tz_offset_hours)
    local = pd.Series(series.values, index=series.index + offset)
    local = local[~local.index.duplicated(keep="last")].asfreq("h")

    points = pipeline.load_weather_points(points_path)
    cache = str(out / "weather_cache.json")
    weather = pipeline.get_weather(points, f"{local.index[0]:%Y-%m-%d}", f"{local.index[-1]:%Y-%m-%d}", tz_name, cache)
    weather.dropna().to_csv(out / "temperature.csv", sep=";", index=False)

    train = local[local.index < train_until + offset]
    train_file = out / "lgbm_train.tsv"
    train.rename("Fact").rename_axis("datetime").to_csv(train_file, sep="\t")
    valid_from = train.index[-1] - timedelta(weeks=LGBM_VALIDATION_WEEKS)
    pipeline.train(str(train_file), str(model_path), points, test_cutoff=str(valid_from),
                   weather_cache=cache, timezone=tz_name)
    print(f"real_lgbm: trained on {train.index[0]} .. {train.index[-1]} local, "
          f"early stopping on data from {valid_from}")
    return points


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("csv")
    parser.add_argument("out_dir")
    parser.add_argument("--tz-offset-hours", type=float, default=5)
    parser.add_argument("--train-until", help="naive UTC, e.g. 2026-08-26T00:00")
    parser.add_argument("--scada-url", default="http://fake-scada:7080",
                        help="fake SCADA address as the model server sees it")
    parser.add_argument("--skip-lgbm", action="store_true")
    parser.add_argument("--weather-points", default=str(ROOT / "lgbm_forecast" / "data" / "weather_points.json"))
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

    url = args.scada_url.rstrip("/")
    write_bundle(cache, "real_prophet", config("prophet", url),
                 {"prophet_model.json": train_prophet(series, train_until)})
    write_bundle(cache, "real_ar", config("ar", url, model_parameters={"ar_order": 24}), {})
    write_bundle(cache, "real_naive", config("naive", url), {})
    (models / "none").mkdir(parents=True)
    (models / "none" / "cache_config.json").write_text(json.dumps(config("prophet", url), indent=2))
    built = ["real_prophet", "none", "real_ar", "real_naive"]

    lgbm_model = out / "lgbm_model.pkl"
    try:
        if args.skip_lgbm:
            raise OSError("--skip-lgbm")
        points = train_lgbm(series, train_until, args.tz_offset_hours, args.weather_points, out, lgbm_model)
    except OSError as error:  # no pipeline file, no internet for the weather archive
        print(f"real_lgbm skipped: {error}")
    else:
        write_bundle(cache, "real_lgbm", lgbm_config(url, points), {})
        shutil.move(lgbm_model, cache / "real_lgbm" / "Production" / "1" / "bundle" / "model" / lgbm_model.name)
        built.append("real_lgbm")

    (out / "kit.json").write_text(json.dumps({
        "models": built,
        "train_until_utc": train_until.isoformat(),
        "tz_offset_hours": args.tz_offset_hours,
        "series_first_utc": series.index.min().isoformat(),
        "series_last_utc": series.index.max().isoformat(),
        "points": int(len(series)),
    }, indent=2))
    print(f"Real-data kit written to {out.resolve()} (train_until {train_until} UTC)")


if __name__ == "__main__":
    main()
