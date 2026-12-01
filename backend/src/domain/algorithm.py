"""Estimate a high-side occupation window for each sleeper replacement segment."""
import numpy as np
from sklearn.linear_model import QuantileRegressor
from sklearn.metrics import mean_pinball_loss
from sklearn.model_selection import train_test_split
from sklearn.preprocessing import StandardScaler

from src.domain.numeric import matrix, number


FIELDS = ("sleeper_count", "haul_distance_m", "water_depth_cm")
MAX_WINDOW_MINUTES = 220


def evaluate(rows, params):
    design = matrix(rows, FIELDS)
    actual = matrix(rows, ["actual_minutes"]).ravel()
    if np.ptp(actual) < 1.0:
        raise ValueError("Observed windows must span at least one minute.")
    train, test = train_test_split(np.arange(len(rows)), test_size=0.30, random_state=44)
    scaler = StandardScaler().fit(design[train])
    scaled_train, scaled_test = scaler.transform(design[train]), scaler.transform(design[test])
    estimate = QuantileRegressor(quantile=params.target_quantile, alpha=0.01, solver="highs")
    median = QuantileRegressor(quantile=0.5, alpha=0.01, solver="highs")
    estimate.fit(scaled_train, actual[train])
    median.fit(scaled_train, actual[train])
    typical = np.maximum(median.predict(scaled_test), 5)
    high_side = np.maximum(estimate.predict(scaled_test), typical)
    reserved = np.ceil(high_side / 5) * 5
    under = reserved < actual[test]
    constant = np.quantile(actual[train], params.target_quantile)
    return {
        "metrics": {
            "pinball_holdout": number(mean_pinball_loss(actual[test], high_side, alpha=params.target_quantile)),
            "observed_coverage": number((~under).mean()),
            "baseline_pinball": number(mean_pinball_loss(
                actual[test], np.full(test.size, constant), alpha=params.target_quantile,
            )),
            "over_window_rows": int(np.count_nonzero(reserved > MAX_WINDOW_MINUTES)),
        },
        "diagnostics": {
            "holdout_rows": int(test.size),
            "target_quantile": params.target_quantile,
            "booking_increment_minutes": 5,
            "single_block_max_minutes": MAX_WINDOW_MINUTES,
            "quantile_coefficients_per_unit": dict(zip(FIELDS, map(number, estimate.coef_ / scaler.scale_))),
        },
        "records": [
            {
                "id": rows[index]["id"],
                "reserved_minutes": int(reserve),
                "normal_work_minutes": number(normal),
                "buffer_minutes": number(reserve - normal),
                "actual_minutes": number(actual[index]),
                "overrun_minutes": number(max(0, actual[index] - reserve)),
                "recommended_blocks": int(np.ceil(reserve / MAX_WINDOW_MINUTES)),
                "review": bool(is_under or reserve > MAX_WINDOW_MINUTES),
            }
            for index, reserve, normal, is_under in zip(test, reserved, typical, under)
        ],
    }
