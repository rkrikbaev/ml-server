from dataclasses import dataclass
from pathlib import Path
from threading import RLock
from typing import Any, Callable, Dict, Optional, Tuple
import json
import logging

from prophet import Prophet

from adapters.base_interface import BaseModel
from adapters.adapters import (
    ARAdapter,
    LGBMForecastAdapter,
    LinearRegressionAdapter,
    NaiveAdapter,
    ProphetAdapter,
    SolarAdapter,
    WindAdapter,
    XGBoostAdapter,
)

logger = logging.getLogger(__name__)

# ============================================================================
# Single-Entry Model Instance Cache (per worker process)
# ============================================================================
# Cache stores only the most recently requested model version in memory.
# When a new version is requested, the old entry is evicted and replaced.
# Lock protects against concurrent duplicate loads in the same process.
#
# Cache key: (normalized_model_path, model_type) uniquely identifies a model version
#

_MODEL_CACHE: dict[Tuple[str, str], Any] = {}  # { (model_path, type): model_instance }
_MODEL_CACHE_LOCK = RLock()
_CACHE_STATS = {"hits": 0, "misses": 0, "evictions": 0}  # Instrumentation


def _build_cache_key(model_rel_dirpath: Optional[str], model_type: Optional[str]) -> Tuple[str, str]:
    """
    Build a stable cache key from model path and type.
    Normalizes paths to absolute form for consistent identification.

    :param model_rel_dirpath: Path to model (relative or absolute, or 'none')
    :param model_type: Normalized model type ('prophet', 'xgb', 'naive', 'ar')
    :return: Tuple of (normalized_path, model_type) for cache lookup
    """
    key_path = "none" if model_rel_dirpath == "none" else str(_resolve_model_dir(model_rel_dirpath))
    return (key_path, str(model_type or "").strip().lower())


def _resolve_model_dir(model_rel_dirpath: str) -> Path:
    model_path = Path(model_rel_dirpath)
    return model_path if model_path.is_absolute() else Path("/workspace/models") / model_path


# ============================================================================
# Model type registry
# ============================================================================
# Each type lists the files it looks for in bundle/model (empty: no file needed),
# how to build the adapter from the file found, and how to build it as a
# fallback when the primary model cannot be loaded (None: not allowed as fallback).


def _load_step_boosters(manifest_path: Path) -> dict:
    """Load the per-step XGBoost boosters listed in an xgb_model.json manifest."""
    import xgboost as xgb

    with open(manifest_path, "r") as f:
        manifest = json.load(f)

    boosters = {}
    for step_file in manifest.get("steps", []):
        booster = xgb.Booster()
        booster.load_model(str(manifest_path.parent / step_file))
        step_num = int(step_file.split("_")[-1].split(".")[0])
        boosters[step_num] = booster

    if not boosters:
        raise ValueError(f"No step files found in manifest {manifest_path}")
    return boosters


def _step_booster_loader(adapter_cls: type, model_name: str) -> Callable[[Path], BaseModel]:
    def load(model_file: Path) -> BaseModel:
        model = adapter_cls(model_name=model_name, legacy_model=_load_step_boosters(model_file))
        model.load()
        return model
    return load


def _load_lr(model_file: Path) -> BaseModel:
    import joblib

    raw = joblib.load(str(model_file))
    # Either a plain estimator or a dict of step estimators.
    legacy_model = {int(k): v for k, v in raw.items()} if isinstance(raw, dict) else raw
    model = LinearRegressionAdapter(model_name="lr_model", legacy_model=legacy_model)
    model.load()
    return model


def _load_lgbm_forecast(model_file: Path) -> BaseModel:
    import joblib

    return LGBMForecastAdapter(bundle=joblib.load(str(model_file)))


def _load_prophet(model_file: Path) -> BaseModel:
    with open(model_file, "r") as f:
        json.load(f)
    return ProphetAdapter(model_name="prophet_model")


@dataclass(frozen=True)
class ModelType:
    files: Tuple[str, ...]
    load: Callable[[Optional[Path]], BaseModel]
    as_fallback: Optional[Callable[[], BaseModel]]


MODEL_TYPES: Dict[str, ModelType] = {
    "naive": ModelType(
        (),
        lambda _: NaiveAdapter(model_name="naive_model", horizon=24),
        lambda: NaiveAdapter(model_name="naive_fallback", horizon=24),
    ),
    "ar": ModelType(
        (),
        lambda _: ARAdapter(model_name="ar_model"),
        lambda: ARAdapter(model_name="ar_fallback"),
    ),
    "prophet": ModelType(
        ("prophet_model.json", "model.prophet.json"),
        _load_prophet,
        lambda: ProphetAdapter(model_name="prophet_fallback"),
    ),
    "xgb": ModelType(
        ("xgb_model.json",),
        _step_booster_loader(XGBoostAdapter, "xgboost_model"),
        lambda: XGBoostAdapter(model_name="xgb_fallback"),
    ),
    "solar": ModelType(
        ("xgb_model.json",),
        _step_booster_loader(SolarAdapter, "solar_model"),
        lambda: SolarAdapter(model_name="solar_fallback"),
    ),
    "wind": ModelType(
        ("xgb_model.json",),
        _step_booster_loader(WindAdapter, "wind_model"),
        lambda: WindAdapter(model_name="wind_fallback"),
    ),
    "lr": ModelType(
        ("lr_model.pkl",),
        _load_lr,
        lambda: LinearRegressionAdapter(model_name="lr_fallback"),
    ),
    "lgbm_forecast": ModelType(("lgbm_model.pkl",), _load_lgbm_forecast, None),
}

FALLBACK_TYPES = frozenset({"none"} | {name for name, spec in MODEL_TYPES.items() if spec.as_fallback})


def _normalize_model_type(model_type: Optional[str]) -> str:
    """Normalize model type provided by config without deriving it from model_id."""
    normalized = str(model_type or "").strip().lower()
    if normalized in {"", "null"}:
        raise ValueError("model_type must be provided in model config")
    if normalized in MODEL_TYPES:
        return normalized
    raise ValueError(f"Unsupported model_type: {model_type}")


def _normalize_fallback_name(fallback: Optional[str]) -> str:
    """Normalize fallback name to a supported lowercase token."""
    normalized = str(fallback or "none").strip().lower()
    if normalized in {"", "false", "null"}:
        return "none"
    return normalized


def _build_fallback_model(fallback: str) -> Optional[BaseModel]:
    """Create fallback adapter by configured name; return None when disabled."""
    if fallback == "none":
        return None
    if fallback not in FALLBACK_TYPES:
        raise ValueError(f"Unsupported fallback model: {fallback}")
    return MODEL_TYPES[fallback].as_fallback()


def _load_bundle_model(model_type: str, model_dirpath: Path, fallback: str) -> BaseModel:
    """Load a model of the given type from bundle/model, or its fallback."""
    spec = MODEL_TYPES[model_type]
    if not spec.files:
        return spec.load(None)

    model_file = next(
        (model_dirpath / name for name in spec.files if (model_dirpath / name).is_file()),
        None,
    )
    if model_file is None:
        missing = model_dirpath / spec.files[0]
        fallback_model = _build_fallback_model(fallback)
        if fallback_model is None:
            raise FileNotFoundError(f"{model_type} model file not found and fallback disabled: {missing}")
        logger.warning("%s model file not found: %s; using fallback '%s'", model_type, missing, fallback)
        return fallback_model

    try:
        logger.info("Loading %s model from %s", model_type, model_file)
        return spec.load(model_file)
    except Exception as exc:
        fallback_model = _build_fallback_model(fallback)
        if fallback_model is None:
            raise
        logger.error("Failed to load %s model: %s; using fallback '%s'", model_type, exc, fallback)
        return fallback_model


_ONLINE_PROPHET_SEASONALITY = {
    2592000000: {"daily_seasonality": False, "weekly_seasonality": False, "yearly_seasonality": True},  # 30 days
    86400000: {"daily_seasonality": True, "weekly_seasonality": True, "yearly_seasonality": False},  # 1 day
    3600000: {"daily_seasonality": True, "weekly_seasonality": False, "yearly_seasonality": False},  # 1 hour
}


def _build_online_prophet(step: int) -> BaseModel:
    """Prophet for the online flow (model_id == 'none'), trained on the request's inputs."""
    if step not in _ONLINE_PROPHET_SEASONALITY:
        raise ValueError(f"Online prophet does not support step {step} ms")
    prophet_model = Prophet(
        changepoint_prior_scale=0.1,
        changepoint_range=0.9,
        growth="flat",
        n_changepoints=5,
        seasonality_mode="multiplicative",
        seasonality_prior_scale=30.0,
        **_ONLINE_PROPHET_SEASONALITY[step],
    )
    return ProphetAdapter(model_name="prophet_new", legacy_model=prophet_model)


def init_model(
    model_rel_dirpath: Optional[str],
    step: int,
    use_dynamic_normalization: bool = False,
    fallback: str = "none",
    model_type: Optional[str] = None,
) -> Any:
    """
    Return the adapter for a model directory, from the per-process cache or freshly loaded.

    :param str model_rel_dirpath: bundle/model directory, or 'none' for the online flow.
    :param int step: Step in milliseconds.
    :param bool use_dynamic_normalization: Unused, kept for callers.
    :param str fallback: Fallback model type if the primary load fails.
    :param str model_type: One of MODEL_TYPES.

    :raises Exception: If model cannot be loaded and fallback is disabled.
    """
    cache_key = _build_cache_key(model_rel_dirpath, model_type)

    with _MODEL_CACHE_LOCK:
        if cache_key in _MODEL_CACHE:
            _CACHE_STATS["hits"] += 1
            logger.info("Model cache HIT for key=%s (total_hits=%d)", cache_key, _CACHE_STATS["hits"])
            return _MODEL_CACHE[cache_key]

        _CACHE_STATS["misses"] += 1
        logger.info("Model cache LOAD starting for key=%s", cache_key)

        if model_rel_dirpath == "none":
            model = _build_online_prophet(step)
        else:
            try:
                model = _load_bundle_model(
                    _normalize_model_type(model_type),
                    _resolve_model_dir(model_rel_dirpath),
                    _normalize_fallback_name(fallback),
                )
            except Exception as e:
                logger.error(f"Error initializing model: {e}")
                raise

        logger.info(f"Initialized model: {model}")

        # Single-entry cache: the new model replaces the previous one.
        if _MODEL_CACHE:
            old_key = next(iter(_MODEL_CACHE))
            _MODEL_CACHE.pop(old_key)
            _CACHE_STATS["evictions"] += 1
            logger.info("Model cache EVICT key=%s (replaced by %s, total_evictions=%d)", old_key, cache_key, _CACHE_STATS["evictions"])

        _MODEL_CACHE[cache_key] = model
        logger.info("Model cache STORE key=%s (hits=%d, misses=%d)", cache_key, _CACHE_STATS["hits"], _CACHE_STATS["misses"])
        return model
