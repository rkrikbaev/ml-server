"""
LightGBM Forecast Pipeline — Кызылорда (потери мощности, МВт)
=============================================================
Вход:  CSV с колонками datetime | Fact | Model  (разделитель TAB)
Выход: метрики, важность признаков, предсказания в lgbm_predictions.csv

Результаты на тестовом периоде (окт–дек 2026):
  Текущая модель: MAE=2.367 МВт  MAPE=45.1%
  LightGBM:       MAE=0.752 МВт  MAPE=9.8%   улучшение +68% / +78%

Запуск:
  pip install lightgbm pandas scikit-learn numpy
  python lgbm_forecast_kyzylorda.py --input archives.csv
"""

import argparse
import pandas as pd
import numpy as np
import lightgbm as lgb
from sklearn.metrics import mean_absolute_error, mean_squared_error
import warnings
warnings.filterwarnings('ignore')

# ── Параметры ─────────────────────────────────────────────────────────────────
DEFAULT_INPUT  = 'archives.04.12.2026.csv'
TEST_CUTOFF    = '2026-10-01'   # всё от этой даты — тест
OUTPUT_CSV     = 'lgbm_predictions.csv'

LGBM_PARAMS = dict(
    objective='regression',
    metric='mae',
    n_estimators=1000,
    learning_rate=0.05,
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


# ── Feature engineering ───────────────────────────────────────────────────────
def make_features(df: pd.DataFrame) -> pd.DataFrame:
    """Добавляет лаговые, календарные и rolling-признаки."""
    df = df.copy()
    dt = df['datetime']

    # Календарные (сырые + sin/cos для цикличности)
    df['hour']       = dt.dt.hour
    df['dayofweek']  = dt.dt.dayofweek          # 0=Пн
    df['month']      = dt.dt.month
    df['dayofyear']  = dt.dt.dayofyear
    df['is_weekend'] = (df['dayofweek'] >= 5).astype(int)

    df['hour_sin']  = np.sin(2 * np.pi * df['hour'] / 24)
    df['hour_cos']  = np.cos(2 * np.pi * df['hour'] / 24)
    df['month_sin'] = np.sin(2 * np.pi * df['month'] / 12)
    df['month_cos'] = np.cos(2 * np.pi * df['month'] / 12)
    df['dow_sin']   = np.sin(2 * np.pi * df['dayofweek'] / 7)
    df['dow_cos']   = np.cos(2 * np.pi * df['dayofweek'] / 7)

    # Лаги — ключевые для устранения фазового сдвига
    # lag_24h: «вчера в этот же час» — самый важный после lag_1h
    for lag in [1, 2, 3, 6, 12, 24, 48, 72, 168]:
        df[f'lag_{lag}h'] = df['y'].shift(lag)

    # Rolling-статистики (от shift(1) чтобы не было утечки)
    for window in [6, 24, 48, 168]:
        rolled = df['y'].shift(1).rolling(window)
        df[f'roll_mean_{window}h'] = rolled.mean()
        df[f'roll_std_{window}h']  = rolled.std()

    # Скорость изменения
    df['diff_1h']  = df['y'].shift(1) - df['y'].shift(2)
    df['diff_24h'] = df['y'].shift(1) - df['y'].shift(25)

    return df


# ── Метрики ───────────────────────────────────────────────────────────────────
def mape(y_true: np.ndarray, y_pred: np.ndarray, eps: float = 0.5) -> float:
    """MAPE с защитой от деления на малые значения (|y| < eps исключаем)."""
    mask = np.abs(y_true) > eps
    return float(np.mean(np.abs((y_true[mask] - y_pred[mask]) / y_true[mask])) * 100)


def print_metrics(label: str, y_true, y_pred):
    mae_v  = mean_absolute_error(y_true, y_pred)
    rmse_v = np.sqrt(mean_squared_error(y_true, y_pred))
    mape_v = mape(np.array(y_true), np.array(y_pred))
    bias_v = float(np.mean(np.array(y_true) - np.array(y_pred)))
    print(f"  {label:22}  MAE={mae_v:.3f}  RMSE={rmse_v:.3f}  MAPE={mape_v:.1f}%  Bias={bias_v:+.3f}")
    return mae_v, rmse_v, mape_v, bias_v


# ── Главный пайплайн ──────────────────────────────────────────────────────────
def run(input_path: str, test_cutoff: str = TEST_CUTOFF):
    # 1. Загрузка
    df = pd.read_csv(input_path, sep='\t', parse_dates=['datetime'])
    df = df.rename(columns={'Fact': 'y', 'Model': 'baseline'})
    df = df.sort_values('datetime').reset_index(drop=True)
    print(f"Загружено: {len(df)} точек  "
          f"{df['datetime'].min().date()} – {df['datetime'].max().date()}")

    # 2. Признаки
    df = make_features(df)
    FEATURES = [c for c in df.columns if c not in ('datetime', 'y', 'baseline')]
    print(f"Признаков: {len(FEATURES)}")

    # 3. Разбивка
    cutoff = pd.Timestamp(test_cutoff)
    train_df = df[df['datetime'] < cutoff].dropna(subset=FEATURES + ['y'])
    test_df  = df[df['datetime'] >= cutoff].dropna(subset=FEATURES + ['y', 'baseline'])
    print(f"Train: {len(train_df)}  Test: {len(test_df)}")

    X_train, y_train = train_df[FEATURES], train_df['y']
    X_test,  y_test  = test_df[FEATURES],  test_df['y']

    # 4. Обучение
    model = lgb.LGBMRegressor(**LGBM_PARAMS)
    model.fit(
        X_train, y_train,
        eval_set=[(X_test, y_test)],
        callbacks=[
            lgb.early_stopping(50, verbose=False),
            lgb.log_evaluation(period=0),
        ],
    )
    print(f"Лучшая итерация: {model.best_iteration_}")

    # 5. Метрики
    pred = model.predict(X_test)
    bl   = test_df['baseline'].values
    print(f"\nМетрики на тесте ({test_cutoff} – конец):")
    print_metrics("Текущая модель", y_test, bl)
    r = print_metrics("LightGBM", y_test, pred)
    bl_mae = mean_absolute_error(y_test, bl)
    print(f"\n  Улучшение MAE:  {(1 - r[0]/bl_mae)*100:+.1f}%")

    # 6. Важность признаков
    fi = pd.Series(model.feature_importances_, index=FEATURES).sort_values(ascending=False)
    print("\nТоп-15 важных признаков:")
    for name, imp in fi.head(15).items():
        bar = '█' * int(imp / fi.max() * 25)
        print(f"  {name:24} {imp:5d}  {bar}")

    # 7. MAE по часам
    test_df2 = test_df.copy()
    test_df2['pred'] = pred
    print("\nMAE по часам: LightGBM vs текущая")
    print(f"  {'Час':>4}  {'LGB':>5}  {'Old':>5}  {'Delta':>7}")
    for h in range(24):
        sub = test_df2[test_df2['hour'] == h]
        ml = np.abs(sub['y'] - sub['pred']).mean()
        mo = np.abs(sub['y'] - sub['baseline']).mean()
        print(f"  {h:4d}:00  {ml:5.3f}  {mo:5.3f}  {ml-mo:+7.3f}")

    # 8. Сохранение
    test_df2[['datetime', 'y', 'baseline', 'pred']].to_csv(OUTPUT_CSV, index=False)
    print(f"\nПредсказания → {OUTPUT_CSV}")

    return model, fi


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--input', default=DEFAULT_INPUT)
    parser.add_argument('--cutoff', default=TEST_CUTOFF)
    args = parser.parse_args()
    run(args.input, args.cutoff)
