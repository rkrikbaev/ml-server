# Тестовый набор: проверка ml-server без MLflow и SCADA

Набор поднимает сервис на заранее собранных бандлах и синтетических данных SCADA и
прогоняет `/predict` → `/tasks` по каждой тестовой модели. Схема того, что при этом
происходит внутри, — в [ARCHITECTURE.md](ARCHITECTURE.md).

## Как это работает

- MLflow недоступен, поэтому `ModelProvider` берёт последний бандл из кэша
  (`MODEL_REGISTRY_CACHE_DIR`). Набор кладёт туда тестовые бандлы.
- `SCADA_STUB_ENABLED=true`: если SCADA не отвечает, история заменяется синтетическим рядом
  (уровень около 450, синусоида и тренд).
- Онлайн-режим (`model_id=none`) берёт конфиг из `MODELS_PATH/none/cache_config.json`.

Файлы набора:

| Файл | Назначение |
|------|------------|
| `scripts/make_test_kit.py` | Собирает бандлы в `.test_kit/` |
| `docker-compose.test.yml` | Оверлей: заглушка SCADA, `.test_kit/cache` и `.test_kit/models` вместо рабочих томов |
| `scripts/check_test_kit.sh` | Запросы по всем моделям и сверка итогового статуса |

## Тестовые модели

У всех: `step = 3600`, `input_range = 168`, `output_range = 24`, один архив
`/root/FP/PROJECT/TEST/load/archives/out_value`.

| model_id | Бандл | Ожидаемый ответ `/tasks` |
|----------|-------|--------------------------|
| `test_prophet` | `prophet`, модель обучена на 4 неделях синтетики, заканчивающихся в момент сборки | 200, 24 точки |
| `test_ar` | `ar`, `model_parameters.ar_order = 24`, файла модели нет | 200, 24 точки |
| `test_naive` | `naive` | 200, 24 точки |
| `test_fallback` | `prophet` без файла модели, `fallback: naive` | 200 (ответил naive) |
| `none` | онлайн-режим, Prophet обучается на истории запроса | 200, 24 точки |
| `test_no_fallback` | `prophet` без файла модели, `fallback: none` | 500 |
| `test_missing` | бандла нет | 503 |

## Запуск в Docker

```bash
make test-kit
```

```bash
make test-kit-up
```

```bash
make test-kit-check
```

```bash
make test-kit-down
```

- `make test-kit` собирает бандлы внутри образа сервера, чтобы версия Prophet совпадала с сервером.
  Перед повторной сборкой `.test_kit/cache` очищается.
- `make test-kit-up` запускает `redis` и `model-server` с оверлеем `docker-compose.test.yml`.
  После этого сервис доступен на `http://localhost:8030` (порт задаёт `PORT`).
- `make test-kit-check` выводит строку на каждую модель и завершается с ошибкой,
  если какой-то статус не совпал.

Пример вывода `make test-kit-check`:

```
ok   test_prophet: 200  24 points, first [1796439600000, 440.8], last [...]
ok   test_ar: 200  24 points, first [1796439600000, 466.0], last [...]
ok   test_naive: 200  24 points, first [1796439600000, 442.2], last [...]
ok   test_fallback: 200  24 points, first [1796439600000, 442.2], last [...]
ok   none: 200  24 points, first [1796439600000, 455.6], last [...]
ok   test_no_fallback: 500  Internal server error: prophet model file not found and fallback disabled: ...
ok   test_missing: 503  MLFLOW is not available, ... No cached MLflow bundle available for model_id=test_missing ...
```

## Запрос вручную

```bash
curl -s "http://localhost:8030/predict/test_prophet?version_alias=Production&object_ref=/root/FP/PROJECT/TEST/load"
```

Ответ `202` содержит `task_id`. Затем повторять, пока статус не станет отличным от 202:

```bash
curl -s "http://localhost:8030/tasks/<task_id>"
```

Успешный ответ:

```json
{
  "status": 200, "state": "done", "task_id": "...", "object_ref": "/root/FP/PROJECT/TEST/load",
  "data": {"message": "", "output": [[1796439600000, 440.8, null], ...]}
}
```

`object_ref` должен содержать `/` или `\`, иначе запрос не принимается.

## Без Docker

Нужны зависимости из `requirements.txt` и запущенный Redis на `localhost:6379`.

```bash
python scripts/make_test_kit.py .test_kit
```

```bash
export PYTHONPATH=./src SCADA_STUB_ENABLED=true MODEL_REGISTRY_CACHE_DIR=$PWD/.test_kit/cache MODELS_PATH=$PWD/.test_kit/models MLFLOW_TRACKING_URI=http://127.0.0.1:9 MLFLOW_HTTP_REQUEST_MAX_RETRIES=0 REDIS_URL=redis://localhost:6379/0
```

Дальше в двух терминалах запустить `taskiq worker api.broker:broker` и
`python -m uvicorn api.server:app --port 8030`, затем `scripts/check_test_kit.sh`.

## Свои модели

Чтобы проверить настоящий бандл, скопируйте папку `bundle` из
`../local/mlruns/<experiment>/<run>/artifacts/` в
`.test_kit/cache/<model_id>/Production/1/bundle` и запросите `/predict/<model_id>`.
В `cache_config.json` должен быть список архивов в `sources`, иначе ответ — 422
«archives must not be empty».

## Реальные данные: бэктест через сервер

Проверяет точность моделей на настоящем ряду. Фейковый SCADA (`scripts/fake_scada.py`)
отдаёт ряд со сдвигом во времени: «сейчас» на сервере соответствует точке отсечения в прошлом.
Для каждой точки сервер строит прогноз на 24 ч, затем прогноз сравнивается с фактом.

Вход — CSV `datetime;value` с заголовком (из Numbers: Файл → Экспортировать → CSV).
Метки — местное время, сдвиг от UTC задаёт `REAL_TZ_OFFSET` (по умолчанию 5).

```bash
make real-kit REAL_CSV=/path/to/archives.csv
```

```bash
make real-up
```

```bash
make real-backtest
```

```bash
make real-down
```

| Модель | Что это |
|--------|---------|
| `real_prophet` | Prophet (сезонность по суткам и неделе, multiplicative), обучен на данных до `train_until` (по умолчанию за 14 недель до конца ряда) |
| `none` | онлайн-Prophet, обучается на 336 ч истории каждого запроса |
| `real_ar` | AR(24) на 336 ч истории |
| `real_naive` | повтор истории |
| `real_lgbm` | `lgbm_forecast`, обучен пайплайном `lgbm_forecast/src/pipeline.py` на данных до `train_until`; последние 4 недели из них идут на раннюю остановку |
| `ref_day`, `ref_week` | эталоны без сервера: значение сутки и неделю назад |

- Точки отсечения идут с шагом 7 суток назад от текущего часа (`REAL_WEEKS`, по умолчанию 14),
  поэтому час суток и день недели совпадают с «сейчас» сервера. Все точки позже `train_until`.
- Итог в `.test_kit_real/report/`: `report.md` (MAE, RMSE, WAPE, смещение), `backtest.png`,
  `forecasts.csv`. Для графика нужен `matplotlib` (`make real-backtest PYTHON=...`).
- Проверка согласованности: `real_naive` должен совпадать с `ref_day`.
  Если нет, значит, метки прогноза сдвинуты.
- Порт фейкового SCADA на хосте — `FAKE_SCADA_PORT` (по умолчанию 7081),
  `curl localhost:7081/state` показывает текущую точку отсечения.

### `real_lgbm` и температура

- Температуру для обучения `make real-kit` берёт из архива Open-Meteo по точкам
  `lgbm_forecast/data/weather_points.json`. Интернет нужен при первой сборке, дальше используется
  `.test_kit_real/weather_cache.json`. Если архив недоступен, набор собирается без `real_lgbm`.
  Собрать без него намеренно: `make real-kit REAL_CSV=... REAL_KIT_ARGS=--skip-lgbm`.
- Тот же ряд температуры (`.test_kit_real/temperature.csv`) фейковый SCADA отдаёт серверу со сдвигом:
  как архив источника `temperature` и как прогноз источника `weather`.
- Прогноз погоды здесь — записанная температура, а не прогноз, сделанный в момент отсечения.
  В работе ошибка `lgbm_forecast` будет больше на величину ошибки прогноза погоды.
- Для всех `weather_points` отдаётся один и тот же ряд (уже усреднённый по региону),
  так что веса точек этот тест не проверяет.

### Без Docker (Mac на Apple Silicon)

Образ сервера собран под amd64. Под Rosetta импорт `scikit-learn` не завершается, поэтому
`real_lgbm` в Docker на таком Mac не соберётся и не загрузится. Остальные модели работают.
Чтобы прогнать и `real_lgbm`, запустите сервер без Docker; нужны зависимости из `requirements.txt`
и Redis на `localhost:6379` (`docker compose up -d redis`).

```bash
python scripts/make_real_kit.py /path/to/archives.csv .test_kit_real --scada-url http://127.0.0.1:7081
```

```bash
python scripts/fake_scada.py --csv .test_kit_real/real.csv --temperature-csv .test_kit_real/temperature.csv --port 7081
```

```bash
export PYTHONPATH=./src MODEL_REGISTRY_CACHE_DIR=$PWD/.test_kit_real/cache MODELS_PATH=$PWD/.test_kit_real/models MLFLOW_TRACKING_URI=http://127.0.0.1:9 MLFLOW_HTTP_REQUEST_MAX_RETRIES=0 REDIS_URL=redis://localhost:6379/0
```

С этими переменными в двух терминалах запустить `taskiq worker api.broker:broker` и
`python -m uvicorn api.server:app --port 8030`, затем `python scripts/backtest_real.py`.
Набор, собранный с `--scada-url http://127.0.0.1:7081`, для Docker не подходит:
перед `make real-up` пересоберите его через `make real-kit`.
