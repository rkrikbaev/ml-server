# 20??.??.??, ??, ?? ?M
"""
Model inference module using base model interface with adapters.
Deprecated: fpforecast module. Using base_interface + adapters pattern.
"""

from typing import List, Tuple, Any, Optional, Dict

from adapters.base_interface import BaseModel, PredictionInput, PredictionOutput

from api.utils import get_pred_timestamps

import numpy as np
import pandas as pd
import logging

logger = logging.getLogger(__name__)


def predict(
    model: BaseModel,
    timestamps: List[np.ndarray],
    y: List[np.ndarray],
    step: int,
    output_range: int,
    online: bool,
    df_rz_melt: Optional[pd.DataFrame] = None,
    weather_data: Optional[Dict[str, Any]] = None,
    temperature_history: Optional[List[Any]] = None,
) -> Tuple[Any]:
    """
    Run model prediction using base model interface.

    :param BaseModel model: Model instance (ARAdapter, ProphetAdapter, etc.)
    :param List[np.ndarray] timestamps: List of timestamps.
    :param List[np.ndarray] y: List of values.
    :param int step: Step size.
    :param int output_range: Output range.
    :param bool online: Whether to use online mode.
    :param Optional[pd.DataFrame] df_rz_melt: Optional RZ data for merging.
    :param Optional[Dict[str, Any]] weather_data: Optional weather payload.
    :param Optional[List[Any]] temperature_history: Optional observed
        ``[timestamp_ms, value]`` pairs.

    :return: 3 parameters: forecast, timestamps, and distribution-match flag
    :rtype: Tuple[np.ndarray, np.ndarray, bool]
    """

    # По умолчанию считаем, что данные соответствуют распределению
    is_matching = True

    try:
        # Prepare prediction timestamps
        _, pred_timestamps = get_pred_timestamps(timestamps[0], step, output_range)
        
        # Create prediction input
        prediction_input = PredictionInput(
            features=y[0],
            metadata={
                "step": step,
                "output_range": output_range,
                "online": online,
                "rz_data": df_rz_melt is not None,
                "weather_data": weather_data,
                "temperature_history": temperature_history,
                "timestamps": timestamps[0].tolist() if hasattr(timestamps[0], "tolist") else timestamps[0],
                "pred_timestamps": np.asarray(pred_timestamps).tolist(),
            }
        )
        
        # Get prediction from adapter model
        prediction_output = model.predict(prediction_input)
        
        y_pred = np.asarray(prediction_output.predictions).reshape(-1)[:output_range]
        
        # Pad with NaN if necessary
        if y_pred.size < output_range:
            y_pred = np.pad(y_pred, (0, output_range - y_pred.size), constant_values=np.nan)

        model_type = None
        if prediction_output.metadata:
            model_type = prediction_output.metadata.get("model_type")
            # An adapter may define its own horizon timestamps (lgbm_forecast).
            own_timestamps = prediction_output.metadata.get("timestamps")
            if own_timestamps is not None:
                pred_timestamps = np.asarray(own_timestamps, dtype=np.int64)
        logger.info(f"Prediction successful: {len(y_pred)} values, model_type={model_type or type(model).__name__}")
        
        return y_pred, pred_timestamps, is_matching
        
    except Exception as e:
        logger.error(f"Prediction failed: {str(e)}")
        # Return NaN predictions on failure
        y_pred = np.full(output_range, np.nan)
        _, pred_timestamps = get_pred_timestamps(timestamps[0], step, output_range)
        return y_pred, pred_timestamps, False
