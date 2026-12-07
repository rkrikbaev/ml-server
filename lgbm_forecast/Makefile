# ── LightGBM Forecast Pipeline ───────────────────────────────────────────────
# Переменные окружения с дефолтами
INPUT_FILE  ?= archives.csv
MODEL_FILE  ?= lgbm.pkl
OUTPUT_FILE ?= predictions.csv
POINTS_FILE ?= weather_points.json
CUTOFF      ?= 2026-10-01

.PHONY: build train predict clean help

## Собрать Docker-образ
build:
	docker compose build

## Обучить модель
## Пример: make train INPUT_FILE=archives.04.12.2026.csv
train: build
	INPUT_FILE=$(INPUT_FILE) MODEL_FILE=$(MODEL_FILE) \
	POINTS_FILE=$(POINTS_FILE) CUTOFF=$(CUTOFF) \
	docker compose --profile train run --rm train

## Предсказать на новом CSV
## Пример: make predict INPUT_FILE=new_data.csv OUTPUT_FILE=out.csv
predict: build
	INPUT_FILE=$(INPUT_FILE) MODEL_FILE=$(MODEL_FILE) OUTPUT_FILE=$(OUTPUT_FILE) \
	docker compose --profile predict run --rm predict

## Удалить собранный образ
clean:
	docker compose down --rmi local

## Помощь
help:
	@echo ""
	@echo "  make build                        — собрать образ"
	@echo "  make train  INPUT_FILE=data.csv   — обучить модель"
	@echo "  make predict INPUT_FILE=new.csv   — предсказать"
	@echo ""
	@echo "Данные кладите в ./data/, модели сохраняются в ./models/"
	@echo "Точки погоды и веса: data/weather_points.json"
	@echo "Погода скачивается автоматически и кешируется в data/weather_cache.json"
	@echo ""
