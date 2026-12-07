# Схема решения ml-server

Как устроен сервис инференса после упрощения структуры. Требования описаны в
[MAIN INSTRUCTION.md](MAIN%20INSTRUCTION.md), типы моделей — в §4.4 того же документа.
Проверка без MLflow и SCADA — в [TEST_KIT.md](TEST_KIT.md).

## 1. Компоненты

```mermaid
flowchart LR
    client["SCADA / клиент"]

    subgraph container["контейнер model-server"]
        api["FastAPI<br/>api/server.py"]
        worker["TaskIQ worker × 8<br/>broker/tasks/predict.py · logic()"]
        provider["ModelProvider<br/>adapters/provider.py"]
        registry["init_model · MODEL_TYPES<br/>adapters/model.py"]
        adapters["адаптеры<br/>adapters/adapters.py"]
        dq["оценка качества данных<br/>lib/pipeline.py"]
        collectors["коллекторы<br/>api/collector/"]
    end

    redis[("Redis<br/>очередь + результаты")]
    mlflow[("MLflow Registry<br/>(вне compose)")]
    cache[("кэш бандлов<br/>MODEL_REGISTRY_CACHE_DIR")]
    scada[("SCADA архивы<br/>история, температура")]
    weather[("погодный API")]

    client -- "GET /predict/{model_id}" --> api
    client -- "GET /tasks/{task_id}" --> api
    api -- "задача" --> redis
    redis -- "задача" --> worker
    worker -- "результат" --> redis
    api -- "результат" --> redis

    worker --> provider
    provider -- "alias → версия, загрузка бандла" --> mlflow
    provider <--> cache
    worker --> collectors
    collectors --> scada
    collectors --> weather
    worker --> dq
    worker --> registry
    registry --> adapters
```

## 2. Запрос прогноза

```mermaid
sequenceDiagram
    autonumber
    participant C as Клиент
    participant A as FastAPI
    participant R as Redis
    participant W as Worker
    participant P as ModelProvider
    participant S as SCADA / погода

    C->>A: GET /predict/{model_id}?version_alias=Production&object_ref=...
    A->>R: поставить задачу api_predict
    A-->>C: 202 + task_id
    R->>W: задача
    W->>P: sync_with_registry(model_id, alias)
    P-->>W: путь к бандлу (MLflow или кэш)
    W->>W: cache_config.json → ModelConfig
    W->>S: история за input_range шагов (+ погода, температура)
    S-->>W: ряды
    W->>W: качество данных, init_model, predict
    W->>R: результат
    C->>A: GET /tasks/{task_id}
    A->>R: результат готов?
    A-->>C: 202 (в работе) или 200 / 422 / 500 / 503
```

## 3. Что делает воркер

```mermaid
flowchart TD
    start(["logic(model_id)"]) --> online{"model_id = none?"}

    online -- да --> cfg_local["конфиг из MODELS_PATH/none/cache_config.json"]
    online -- нет --> sync["ModelProvider.sync_with_registry"]
    sync --> mlflow_ok{"MLflow отвечает?"}
    mlflow_ok -- да --> download["скачать или взять версию из кэша"]
    mlflow_ok -- нет --> cached{"есть бандл в кэше?"}
    cached -- нет --> e503["503"]
    cached -- да --> bundle["последний закэшированный бандл"]
    download --> bundle
    bundle --> cfg["bundle/configuration/cache_config.json → ModelConfig"]
    cfg -- "конфиг невалиден" --> e422["422"]
    cfg_local -- "файла нет" --> e422

    cfg --> history
    cfg_local --> history["история из SCADA<br/>слоты с текущего часа и позже отбрасываются"]
    history -- "данных нет" --> e422
    history --> interp{"онлайн или lgbm_forecast?"}
    interp -- нет --> fill["пропуски интерполируются"]
    interp -- да --> raw["ряд как есть"]
    fill --> dq["оценка качества данных"]
    raw --> dq

    dq --> init["init_model(model_type, fallback, model_parameters)"]
    init --> found{"файл модели есть<br/>и загружается?"}
    found -- да --> adapter["адаптер типа"]
    found -- нет --> fb{"fallback задан?"}
    fb -- да --> fbadapter["адаптер fallback"]
    fb -- нет --> e500["500"]
    adapter --> predict
    fbadapter --> predict["predict: прогноз на output_range шагов<br/>с шага после последнего наблюдения"]
    predict --> ok["200: output [[ts_ms, value, null], ...]"]
```

## 4. Выбор адаптера

`MODEL_TYPES` в `src/adapters/model.py` — единственное место, где перечислены типы.
`ModelConfig` берёт оттуда допустимые `model_type` и `fallback`.

```mermaid
flowchart LR
    mt["model_type"] --> prophet["prophet<br/>prophet_model.json"]
    mt --> xgb["xgb / solar / wind<br/>xgb_model.json + бустеры шагов"]
    mt --> lr["lr<br/>lr_model.pkl"]
    mt --> lgbm["lgbm_forecast<br/>lgbm_model.pkl"]
    mt --> ar["ar<br/>файла нет"]
    mt --> naive["naive<br/>файла нет"]

    prophet --> p1["обученная модель предсказывает<br/>на метках прогноза"]
    xgb --> x1["один бустер на шаг"]
    lr --> l1["estimator или {шаг: estimator}"]
    lgbm --> g1["рекурсивный часовой прогноз,<br/>метки задаёт модель"]
    ar --> a1["AR(ar_order) по МНК<br/>на истории запроса"]
    naive --> n1["повтор истории"]

    online["model_id = none<br/>или fallback: prophet"] --> po["Prophet обучается заново<br/>на истории запроса"]
```

`lgbm_forecast` не может быть fallback: ему нужен файл модели.

## 5. Раскладка кода

```
src/
  api/
    server.py              HTTP: /predict, /tasks, /ui/* (JSON), /data-quality/assess
    broker/broker.py       TaskIQ: Redis или InMemory (TEST_MODE)
    broker/tasks/predict.py logic(): весь путь воркера (раздел 3)
    collector/             SCADA (история, температура), погода, CMMS (не подключён)
    data/predict.py        PredictCreateSchema: model_id, version_alias, object_ref
    data_quality/router.py POST /data-quality/assess
    message.py             тела HTTP-ответов
    task_monitor.py        состояние задач для /ui/tasks
    utils/timestamps.py    метки прогноза
  adapters/
    provider.py            MLflow → кэш бандлов, откат на кэш
    config.py              ModelConfig, нормализация cache_config.json
    model.py               MODEL_TYPES, init_model, кэш одной модели на процесс
    adapters.py            адаптеры всех типов
    lgbm_features.py       признаки lgbm_forecast
    inference.py           predict(): вход адаптера, метки, NaN при ошибке
    base_interface.py      BaseModel, PredictionInput, PredictionOutput
  lib/pipeline.py          оценка качества данных (общая с ноутбуками)
```

## 6. Бандл модели

```
$MODEL_REGISTRY_CACHE_DIR/<model_id>/<alias>/<version>/
  metadata.json                    версия, run_id, время синхронизации
  bundle/
    model/                         файл(ы) модели по таблице MODEL_TYPES
    configuration/cache_config.json паспорт данных: step, input_range, output_range,
                                    model_type, fallback, model_parameters, sources
```
