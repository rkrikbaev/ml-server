"""
LightGBM Forecast Pipeline
===========================
Загрузка данных → feature engineering → обучение → оценка → сохранение модели.

Поддерживает два режима:
  train   — обучает модель и сохраняет в MODEL_PATH
  predict — загружает модель и предсказывает на новом CSV

CLI:
  python pipeline.py train  --input data.csv --model models/lgbm.pkl \
                            --weather-points data/weather_points.json
  python pipeline.py predict --input new.csv --model models/lgbm.pkl --output out.csv
"""

from __future__ import annotations
import argparse
import json
import logging
import pickle
import urllib.parse
import urllib.request
from pathlib import Path

import numpy as np
import pandas as pd
import lightgbm as lgb
from sklearn.metrics import mean_absolute_error, mean_squared_error

logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(levelname)s  %(message)s")
log = logging.getLogger(__name__)

# Часовой пояс данных: в нём записан datetime в CSV и запрашивается погода.
DEFAULT_TIMEZONE = "Asia/Qyzylorda"
DEFAULT_POINTS_FILE = "data/weather_points.json"

LGBM_PARAMS: dict = dict(
    objective="regression",
    metric="mae",
    n_estimators=1500,
    learning_rate=0.04,
    num_leaves=63,
    min_child_samples=20,
    feature_fraction=0.8,
    bagging_fraction=0.8,
    bagging_freq=5,
    reg_alpha=0.1,
    reg_lambda=0.1,
    n_jobs=-1,
    verbose=-1,
)


# ── Weather ───────────────────────────────────────────────────────────────────

def load_weather_points(path: str) -> list[dict]:
    """
    Читает точки погоды: список [{lat, lon, weight}] или объект с ключом
    ``weather_points`` (можно передать cache_config.json модели).
    """
    with open(path, encoding="utf-8") as f:
        payload = json.load(f)
    if isinstance(payload, dict):
        payload = payload.get("weather_points")
    if not payload:
        raise ValueError(f"{path}: список weather_points пуст")

    points = [{key: float(p[key]) for key in ("lat", "lon", "weight")} for p in payload]
    if any(p["weight"] <= 0 for p in points):
        raise ValueError(f"{path}: weight должен быть больше 0")
    return points


def fetch_point_weather(lat: float, lon: float, start: str, end: str,
                        timezone: str) -> pd.Series:
    """Почасовая температура одной точки из Open-Meteo (бесплатно, без ключа)."""
    query = urllib.parse.urlencode({
        "latitude": lat, "longitude": lon, "start_date": start, "end_date": end,
        "hourly": "temperature_2m", "timezone": timezone,
    })
    url = f"https://archive-api.open-meteo.com/v1/archive?{query}"
    log.info("Загружаю погоду: %s", url)
    with urllib.request.urlopen(url, timeout=30) as r:
        data = json.loads(r.read())
    index = pd.to_datetime(data["hourly"]["time"])
    return pd.Series(data["hourly"]["temperature_2m"], index=index, dtype=float)


def fetch_weather(points: list[dict], start: str, end: str,
                  timezone: str = DEFAULT_TIMEZONE) -> pd.DataFrame:
    """
    Средневзвешенная температура региона: Σ(T_i × W_i) / Σ(W_i).

    Если хотя бы в одной точке значения нет, час остаётся пустым: среднее по
    части точек было бы другой величиной.
    """
    total = sum(p["weight"] for p in points)
    weighted = sum(
        fetch_point_weather(p["lat"], p["lon"], start, end, timezone) * (p["weight"] / total)
        for p in points
    )
    log.info("Получено %d часов погоды по %d точкам", len(weighted), len(points))
    return pd.DataFrame({"datetime": weighted.index, "temp": weighted.to_numpy()})


def get_weather(points: list[dict], start: str, end: str, timezone: str,
                cache_path: str | None = None) -> pd.DataFrame:
    """Погода из кэша, если он построен по тем же точкам и покрывает период."""
    key = {"points": points, "timezone": timezone}
    if cache_path and Path(cache_path).exists():
        with open(cache_path) as f:
            w = json.load(f)
        if (all(w.get(k) == v for k, v in key.items())
                and w.get("start", "9999") <= start and w.get("end", "") >= end):
            log.info("Погода из кэша: %s", cache_path)
            return pd.DataFrame({"datetime": pd.to_datetime(w["time"]), "temp": w["temp"]})
        log.info("Кэш %s не подходит (другие точки или период), загружаю заново", cache_path)

    weather = fetch_weather(points, start, end, timezone)
    if cache_path:
        with open(cache_path, "w") as f:
            json.dump({**key, "start": start, "end": end,
                       "time": weather["datetime"].dt.strftime("%Y-%m-%dT%H:%M").tolist(),
                       "temp": weather["temp"].tolist()}, f)
    return weather


# ── Feature engineering ───────────────────────────────────────────────────────

def make_features(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    dt = df["datetime"]

    # Календарные
    df["hour"]       = dt.dt.hour
    df["dayofweek"]  = dt.dt.dayofweek
    df["month"]      = dt.dt.month
    df["dayofyear"]  = dt.dt.dayofyear
    df["is_weekend"] = (df["dayofweek"] >= 5).astype(int)

    df["hour_sin"]  = np.sin(2 * np.pi * df["hour"] / 24)
    df["hour_cos"]  = np.cos(2 * np.pi * df["hour"] / 24)
    df["month_sin"] = np.sin(2 * np.pi * df["month"] / 12)
    df["month_cos"] = np.cos(2 * np.pi * df["month"] / 12)
    df["dow_sin"]   = np.sin(2 * np.pi * df["dayofweek"] / 7)
    df["dow_cos"]   = np.cos(2 * np.pi * df["dayofweek"] / 7)

    # Лаги нагрузки (ключевые — устраняют фазовый сдвиг)
    for lag in [1, 2, 3, 6, 12, 24, 48, 72, 168]:
        df[f"lag_{lag}h"] = df["y"].shift(lag)

    # Rolling-статистики
    for w in [6, 24, 48, 168]:
        s = df["y"].shift(1).rolling(w, min_periods=max(1, w // 4))
        df[f"roll_mean_{w}h"] = s.mean()
        df[f"roll_std_{w}h"]  = s.std()

    df["diff_1h"]  = df["y"].shift(1) - df["y"].shift(2)
    df["diff_24h"] = df["y"].shift(1) - df["y"].shift(25)

    # Температура (если есть)
    if "temp" in df.columns:
        df["temp_lag24h"]   = df["temp"].shift(24)
        df["temp_roll24h"]  = df["temp"].rolling(24, min_periods=12).mean()
        df["temp_roll168h"] = df["temp"].rolling(168, min_periods=48).mean()
        df["temp_diff1h"]   = df["temp"] - df["temp"].shift(1)
        df["heating_dd"]    = np.maximum(0, 18 - df["temp"])
        df["cooling_dd"]    = np.maximum(0, df["temp"] - 24)

    return df


def get_feature_cols(df: pd.DataFrame) -> list[str]:
    return [c for c in df.columns if c not in ("datetime", "y", "baseline", "temp")]


# ── Метрики ───────────────────────────────────────────────────────────────────

def mape(y_true: np.ndarray, y_pred: np.ndarray, eps: float = 0.5) -> float:
    mask = np.abs(y_true) > eps
    return float(np.mean(np.abs((y_true[mask] - y_pred[mask]) / y_true[mask])) * 100)


def print_metrics(label: str, y_true, y_pred) -> None:
    yt, yp = np.array(y_true), np.array(y_pred)
    mae  = mean_absolute_error(yt, yp)
    rmse = np.sqrt(mean_squared_error(yt, yp))
    mp   = mape(yt, yp)
    bias = float(np.mean(yt - yp))
    log.info("%-26s  MAE=%.3f  RMSE=%.3f  MAPE=%.1f%%  Bias=%+.3f",
             label, mae, rmse, mp, bias)


# ── Train ─────────────────────────────────────────────────────────────────────

def train(
    input_path: str,
    model_path: str,
    weather_points: list[dict],
    test_cutoff: str = "2026-10-01",
    weather_cache: str | None = None,
    timezone: str = DEFAULT_TIMEZONE,
):
    log.info("▶ TRAIN  input=%s", input_path)

    # 1. Данные
    df = pd.read_csv(input_path, sep="\t", parse_dates=["datetime"])
    df = df.rename(columns={"Fact": "y", "Model": "baseline"})
    df = df.sort_values("datetime").reset_index(drop=True)
    log.info("Загружено %d точек  %s – %s", len(df),
             df["datetime"].min().date(), df["datetime"].max().date())

    # 2. Погода
    start = df["datetime"].min().strftime("%Y-%m-%d")
    end   = df["datetime"].max().strftime("%Y-%m-%d")
    weather = get_weather(weather_points, start, end, timezone, weather_cache)
    df = df.merge(weather, on="datetime", how="left")
    df["temp"] = df["temp"].interpolate(method="linear", limit=5)

    # 3. Features
    df = make_features(df)
    FEATURES = get_feature_cols(df)
    log.info("Признаков: %d", len(FEATURES))

    # 4. Split
    cutoff = pd.Timestamp(test_cutoff)
    train_df = df[df["datetime"] < cutoff].dropna(subset=FEATURES + ["y"])
    test_df  = df[df["datetime"] >= cutoff].dropna(subset=FEATURES + ["y"])
    log.info("Train: %d  Test: %d", len(train_df), len(test_df))

    X_tr, y_tr = train_df[FEATURES], train_df["y"]
    X_te, y_te = test_df[FEATURES],  test_df["y"]

    # 5. Обучение
    model = lgb.LGBMRegressor(**LGBM_PARAMS)
    model.fit(
        X_tr, y_tr,
        eval_set=[(X_te, y_te)],
        callbacks=[lgb.early_stopping(80, verbose=False), lgb.log_evaluation(period=100)],
    )
    log.info("Best iteration: %d", model.best_iteration_)

    # 6. Метрики
    pred = model.predict(X_te)
    print_metrics("LightGBM (test)", y_te, pred)
    if "baseline" in test_df.columns:
        bl = test_df["baseline"].ffill().values
        print_metrics("Baseline (test)", y_te, bl)

    # 7. Сохранение
    Path(model_path).parent.mkdir(parents=True, exist_ok=True)
    with open(model_path, "wb") as f:
        pickle.dump({"model": model, "features": FEATURES,
                     "weather_points": weather_points, "timezone": timezone}, f)
    log.info("Модель сохранена → %s", model_path)
    return model, FEATURES


# ── Predict ───────────────────────────────────────────────────────────────────

def predict(
    input_path: str,
    model_path: str,
    output_path: str,
    weather_cache: str | None = None,
):
    log.info("▶ PREDICT  input=%s", input_path)

    # Загружаем модель
    with open(model_path, "rb") as f:
        bundle = pickle.load(f)
    model: lgb.LGBMRegressor = bundle["model"]
    FEATURES: list[str] = bundle["features"]
    # Старые модели хранят одну точку в lat/lon.
    points = bundle.get("weather_points") or [
        {"lat": bundle["lat"], "lon": bundle["lon"], "weight": 1.0}
    ]
    timezone: str = bundle.get("timezone", DEFAULT_TIMEZONE)
    log.info("Модель загружена: %d признаков", len(FEATURES))

    # Данные
    df = pd.read_csv(input_path, sep="\t", parse_dates=["datetime"])
    if "Fact" in df.columns:
        df = df.rename(columns={"Fact": "y"})
    elif "y" not in df.columns:
        # нет факта — создаём пустую колонку для создания признаков
        df["y"] = np.nan

    df = df.sort_values("datetime").reset_index(drop=True)

    # Погода
    start = df["datetime"].min().strftime("%Y-%m-%d")
    end   = df["datetime"].max().strftime("%Y-%m-%d")
    weather = get_weather(points, start, end, timezone, weather_cache)
    df = df.merge(weather, on="datetime", how="left")
    df["temp"] = df["temp"].interpolate(method="linear", limit=5)

    df = make_features(df)

    # Предсказываем только там где есть все признаки
    valid = df.dropna(subset=FEATURES)
    preds = model.predict(valid[FEATURES])
    valid = valid.copy()
    valid["prediction"] = preds

    out_cols = ["datetime", "prediction"]
    if "y" in valid.columns:
        out_cols.insert(1, "y")
    if "baseline" in valid.columns:
        out_cols.append("baseline")
        print_metrics("Baseline", valid["y"].dropna(), valid["baseline"].dropna())
    if valid["y"].notna().any():
        print_metrics("LightGBM", valid["y"].dropna(),
                      valid.loc[valid["y"].notna(), "prediction"])

    valid[out_cols].to_csv(output_path, index=False)
    log.info("Предсказания → %s  (%d строк)", output_path, len(valid))


# ── CLI ───────────────────────────────────────────────────────────────────────

def main():
    p = argparse.ArgumentParser(description="LightGBM forecast pipeline")
    sub = p.add_subparsers(dest="cmd", required=True)

    tr = sub.add_parser("train")
    tr.add_argument("--input",   required=True)
    tr.add_argument("--model",   default="models/lgbm.pkl")
    tr.add_argument("--weather-points", default=DEFAULT_POINTS_FILE,
                    help="JSON: [{lat, lon, weight}] или cache_config.json")
    tr.add_argument("--timezone", default=DEFAULT_TIMEZONE)
    tr.add_argument("--cutoff",  default="2026-10-01")
    tr.add_argument("--weather-cache", default="data/weather_cache.json")

    pr = sub.add_parser("predict")
    pr.add_argument("--input",   required=True)
    pr.add_argument("--model",   default="models/lgbm.pkl")
    pr.add_argument("--output",  default="data/predictions.csv")
    pr.add_argument("--weather-cache", default="data/weather_cache.json")

    args = p.parse_args()
    if args.cmd == "train":
        train(args.input, args.model, load_weather_points(args.weather_points),
              args.cutoff, args.weather_cache, args.timezone)
    else:
        predict(args.input, args.model, args.output, args.weather_cache)


if __name__ == "__main__":
    main()
