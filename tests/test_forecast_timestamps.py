"""
Forecast labels versus the history window the server itself requests.

Labels start one step after the last observed slot. Slots SCADA returns at or
after the current hour are not observations and must not move them.
"""

import asyncio
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from adapters.base_interface import BaseModel, PredictionInput, PredictionOutput
from adapters.inference import predict
from api.collector import historical_client

STEP_MS = 3_600_000
INPUT_RANGE = 72
OUTPUT_RANGE = 24
NOW = datetime(2026, 3, 10, 14, 25, tzinfo=timezone.utc)
CURRENT_HOUR_MS = int(NOW.replace(minute=0).timestamp() * 1000)


class _FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW if tz is None else NOW.astimezone(tz)


class _FlatModel(BaseModel):
    def __init__(self):
        super().__init__("flat")

    def load(self) -> None:
        pass

    def predict(self, input_data: PredictionInput) -> PredictionOutput:
        return PredictionOutput(predictions=[1.0] * input_data.metadata["output_range"], metadata={})


@pytest.fixture
def frozen_clock(monkeypatch):
    monkeypatch.setattr(historical_client, "datetime", _FrozenDatetime)


def _forecast_for_requested_window(include_to: bool, request_overrides=None):
    """Answer the real request with one point per step, then run predict()."""
    request = historical_client.HistoricalDataClient.build_request(
        ["load"], STEP_MS, INPUT_RANGE, OUTPUT_RANGE, request_overrides=request_overrides
    )
    end = request["to"] + (STEP_MS if include_to else 0)
    timestamps = np.arange(request["from"], end, request["step"] * 1000, dtype=np.int64)
    values = np.full(timestamps.size, 100.0)

    _, labels, ok = predict(_FlatModel(), [timestamps], [values], STEP_MS, OUTPUT_RANGE, online=False)
    assert ok
    return request, timestamps, labels


def _hours_from_now(timestamp_ms) -> int:
    return int((int(timestamp_ms) - CURRENT_HOUR_MS) // STEP_MS)


@pytest.mark.parametrize("overrides", [None, {"range_size": 168}])
def test_requested_window_has_no_future_slots(frozen_clock, overrides):
    request, _, _ = _forecast_for_requested_window(False, overrides)

    assert request["to"] == CURRENT_HOUR_MS


@pytest.mark.parametrize("include_to", [False, True], ids=["to_exclusive", "to_inclusive"])
def test_first_label_follows_last_observation(frozen_clock, include_to):
    _, timestamps, labels = _forecast_for_requested_window(include_to)

    first, last = _hours_from_now(labels[0]), _hours_from_now(labels[-1])
    observed = _hours_from_now(timestamps[-1])
    assert first == observed + 1, (
        f"last observation at now{observed:+d}h, forecast labelled now{first:+d}h..now{last:+d}h"
    )


@pytest.mark.parametrize("online", [False, True])
@pytest.mark.parametrize("future_value", [None, 999.0], ids=["placeholders", "plan"])
def test_slots_from_current_hour_are_not_history(frozen_clock, monkeypatch, online, future_value):
    client = historical_client.HistoricalDataClient()

    async def scada(request_data, callback, error_handler):
        rows = [[ts, 100.0] for ts in range(request_data["from"], CURRENT_HOUR_MS, STEP_MS)]
        rows += [[CURRENT_HOUR_MS + i * STEP_MS, future_value] for i in range(OUTPUT_RANGE)]
        return callback({"load": rows})

    monkeypatch.setattr(client, "post_with_callback", scada)

    timestamps, values = asyncio.run(
        client.fetch_model_data(["load"], STEP_MS, INPUT_RANGE, OUTPUT_RANGE, online=online)
    )
    _, labels, ok = predict(_FlatModel(), timestamps, values, STEP_MS, OUTPUT_RANGE, online=online)

    assert ok
    assert timestamps[0].size == INPUT_RANGE
    assert np.all(values[0] == 100.0)
    assert _hours_from_now(labels[0]) == 0
    assert _hours_from_now(labels[-1]) == OUTPUT_RANGE - 1
