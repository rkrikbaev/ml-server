"""
Feature engineering for the ``lgbm_forecast`` model type.

Mirrors ``make_features`` from ``lgbm_forecast/src/pipeline.py`` (the training
pipeline is built into its own image and is not available on the server).
Both implementations must stay identical; tests/test_lgbm_forecast_adapter.py
checks the parity.
"""

import numpy as np
import pandas as pd

LOAD_LAGS = (1, 2, 3, 6, 12, 24, 48, 72, 168)
ROLLING_WINDOWS = (6, 24, 48, 168)

# Longest look-back used by any feature (lag_168h and the 168 h rolling windows).
MAX_LOOKBACK = 168


def make_features(df: pd.DataFrame) -> pd.DataFrame:
    """
    Build model features from an hourly frame.

    :param pd.DataFrame df: Columns ``datetime`` (naive local time), ``y`` and
        optionally ``temp``. Rows must be consecutive hours.
    """
    df = df.copy()
    dt = df["datetime"]

    df["hour"] = dt.dt.hour
    df["dayofweek"] = dt.dt.day_of_week
    df["month"] = dt.dt.month
    df["dayofyear"] = dt.dt.day_of_year
    df["is_weekend"] = (df["dayofweek"] >= 5).astype(int)

    df["hour_sin"] = np.sin(2 * np.pi * df["hour"] / 24)
    df["hour_cos"] = np.cos(2 * np.pi * df["hour"] / 24)
    df["month_sin"] = np.sin(2 * np.pi * df["month"] / 12)
    df["month_cos"] = np.cos(2 * np.pi * df["month"] / 12)
    df["dow_sin"] = np.sin(2 * np.pi * df["dayofweek"] / 7)
    df["dow_cos"] = np.cos(2 * np.pi * df["dayofweek"] / 7)

    for lag in LOAD_LAGS:
        df[f"lag_{lag}h"] = df["y"].shift(lag)

    for window in ROLLING_WINDOWS:
        rolled = df["y"].shift(1).rolling(window, min_periods=max(1, window // 4))
        df[f"roll_mean_{window}h"] = rolled.mean()
        df[f"roll_std_{window}h"] = rolled.std()

    df["diff_1h"] = df["y"].shift(1) - df["y"].shift(2)
    df["diff_24h"] = df["y"].shift(1) - df["y"].shift(25)

    if "temp" in df.columns:
        df["temp_lag24h"] = df["temp"].shift(24)
        df["temp_roll24h"] = df["temp"].rolling(24, min_periods=12).mean()
        df["temp_roll168h"] = df["temp"].rolling(168, min_periods=48).mean()
        df["temp_diff1h"] = df["temp"] - df["temp"].shift(1)
        df["heating_dd"] = np.maximum(0, 18 - df["temp"])
        df["cooling_dd"] = np.maximum(0, df["temp"] - 24)

    return df
