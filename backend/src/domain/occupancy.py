"""Censored quantile regression for sleeper-replacement reservations.

Historical replacement orders that were still open at shift handover only reveal a
*lower bound* on how long they ran: the minutes already worked.  Those rows are
right-censored and enter the quantile regression as ``actual_minutes >= worked``.

A reserved tier is only issued when it is stable across the canonical completion
worlds the work-time cap still allows.  :class:`CensoredModel` estimates three:

* ``lower``   - every open row stopped at its worked lower bound (the floor the
                shift already observed);
* ``central`` - Powell's fixed point (the model's own implied completion);
* ``upper``   - every open row runs to the work-time cap (the ceiling).

:meth:`CensoredModel.predict` reports a tier only when all three land on the same
5-minute booking tier; otherwise the order keeps waiting (``determined=False``).
The lower and upper worlds are the two admissible completions of a censored row
(worked floor and the cap); the central world is the estimator's self-consistent
completion, which guards against a tier that only the endpoints happen to agree
on.  Agreement across all three is the condition under which a shift may sign.
"""
import numpy as np
from sklearn.linear_model import QuantileRegressor

from src.domain.algorithm import MAX_WINDOW_MINUTES


FIELDS = ("sleeper_count", "haul_distance_m", "water_depth_cm")
BOOKING_INCREMENT_MINUTES = 5
WORK_LIMIT_MINUTES = MAX_WINDOW_MINUTES
ALPHA = 0.01
MIN_SAMPLE_ROWS = 8
MAX_POWELL_ITERATIONS = 100
POWELL_TOLERANCE = 1e-8
MIN_MINUTES = 5.0
MAX_MINUTES = 600.0


class OccupancyError(ValueError):
    """The sample or a record cannot be estimated as requested."""


def tier_for(value):
    """Round a high-side minute estimate up to the booking tier."""
    step = BOOKING_INCREMENT_MINUTES
    return int(np.ceil(max(float(value), float(step)) / step) * step)


def is_completed(observation):
    """A row is observed when its real minutes are known, otherwise censored."""
    return observation.get("actual_minutes") is not None


def _clean(observations):
    sample = []
    for observation in observations:
        features = {field: float(observation["features"][field]) for field in FIELDS}
        actual = observation.get("actual_minutes")
        worked = observation.get("worked_minutes")
        sample.append({
            "ref": observation["ref"],
            "features": features,
            "actual_minutes": None if actual is None else float(actual),
            "worked_minutes": None if worked is None else float(worked),
        })
    return sample


def validate_sample(observations):
    """Return the cleaned sample or raise when it cannot anchor a censored fit."""
    if not observations:
        raise OccupancyError("The sample is empty.")
    sample = _clean(observations)
    if len({row["ref"] for row in sample}) != len(sample):
        raise OccupancyError("Sample references must be unique.")
    observed = 0
    for row in sample:
        actual, worked = row["actual_minutes"], row["worked_minutes"]
        if actual is None and worked is None:
            raise OccupancyError("An open order must carry the minutes already worked.")
        if worked is not None and not MIN_MINUTES <= worked <= MAX_MINUTES:
            raise OccupancyError("Worked minutes must stay within 5-600.")
        if actual is not None:
            if not MIN_MINUTES <= actual <= MAX_MINUTES:
                raise OccupancyError("Actual minutes must stay within 5-600.")
            if worked is not None and worked > actual:
                raise OccupancyError("Worked minutes cannot exceed the actual minutes of a completed row.")
            observed += 1
    if observed == 0:
        raise OccupancyError("At least one completed observation is required to anchor the fit.")
    if len(sample) < MIN_SAMPLE_ROWS:
        raise OccupancyError(f"At least {MIN_SAMPLE_ROWS} sample rows are required.")
    values = np.asarray([[row["features"][field] for field in FIELDS] for row in sample], dtype=float)
    if np.ptp(values, axis=0).max() <= 0:
        raise OccupancyError("The sample does not vary across any design field.")
    return sample


def _fit(scaled, target, tau):
    return QuantileRegressor(quantile=tau, alpha=ALPHA, solver="highs").fit(scaled, target)


class CensoredModel:
    """Three-world censored quantile fit shared by every target in a batch."""

    def __init__(self, target_quantile, work_limit_minutes, mean, scale, censored, models):
        self.target_quantile = float(target_quantile)
        self.work_limit_minutes = float(work_limit_minutes)
        self.mean = mean
        self.scale = scale
        self.censored_rows = int(np.count_nonzero(censored))
        self.observed_rows = int(censored.size - self.censored_rows)
        self._models = models
        self._mean = mean
        self._scale = scale

    @classmethod
    def fit(cls, observations, target_quantile, work_limit_minutes=WORK_LIMIT_MINUTES):
        sample = validate_sample(observations)
        cap = float(work_limit_minutes)
        if cap < BOOKING_INCREMENT_MINUTES:
            raise OccupancyError("The work-time cap must allow at least one booking increment.")
        design = np.asarray([[row["features"][field] for field in FIELDS] for row in sample], dtype=float)
        mean = design.mean(axis=0)
        scale = np.where(design.std(axis=0) < 1e-12, 1.0, design.std(axis=0))
        scaled = (design - mean) / scale

        completed = np.array([is_completed(row) for row in sample], dtype=bool)
        censored = ~completed
        lower = np.array([
            float(row["actual_minutes"]) if completed[i] else float(row["worked_minutes"])
            for i, row in enumerate(sample)
        ])
        upper = lower.copy()
        for index, row in enumerate(sample):
            if not completed[index]:
                upper[index] = max(float(row["worked_minutes"]), cap)

        lower_model = _fit(scaled, lower, target_quantile)
        upper_model = _fit(scaled, upper, target_quantile)

        central_model = lower_model
        working = lower.copy()
        for _ in range(MAX_POWELL_ITERATIONS):
            predicted = central_model.predict(scaled)
            updated = working.copy()
            updated[censored] = np.clip(predicted[censored], lower[censored], cap)
            converged = np.max(np.abs(updated - working)) <= POWELL_TOLERANCE
            working = updated
            central_model = _fit(scaled, working, target_quantile)
            if converged:
                break

        return cls(target_quantile, cap, mean, scale, censored, (lower_model, central_model, upper_model))

    def _predict(self, features):
        design = np.asarray([[float(features[field]) for field in FIELDS]], dtype=float)
        scaled = (design - self._mean) / self._scale
        return tuple(float(model.predict(scaled)[0]) for model in self._models)

    def predict(self, features):
        """Return the reservation basis for one target described by ``features``."""
        lower, central, upper = self._predict(features)
        lower_tier, central_tier, upper_tier = tier_for(lower), tier_for(central), tier_for(upper)
        determined = lower_tier == central_tier == upper_tier
        return {
            "target_quantile": round(self.target_quantile, 6),
            "work_limit_minutes": int(self.work_limit_minutes),
            "booking_increment_minutes": BOOKING_INCREMENT_MINUTES,
            "observed_rows": self.observed_rows,
            "censored_rows": self.censored_rows,
            "lower_prediction": round(lower, 6),
            "central_prediction": round(central, 6),
            "upper_prediction": round(upper, 6),
            "lower_tier": lower_tier,
            "central_tier": central_tier,
            "upper_tier": upper_tier,
            "determined": bool(determined),
            "reserved_minutes": int(lower_tier) if determined else None,
            "recommended_blocks": int(np.ceil(lower_tier / self.work_limit_minutes)) if determined else None,
        }


def deduct(actual_minutes, worked_minutes, misreported_minutes):
    """Deduct mis-counted minutes from a late stoppage record.

    A stoppage cannot certify less work than the shift already saw (``worked``)
    or the 5-minute floor; a correction that would fall below either contradicts
    the observed record and is rejected rather than silently clamped.
    """
    amount = float(misreported_minutes)
    if amount < 0:
        raise OccupancyError("Mis-counted minutes cannot be negative.")
    documented = float(worked_minutes) if worked_minutes is not None else MIN_MINUTES
    corrected = float(actual_minutes) - amount
    if corrected < max(MIN_MINUTES, documented):
        raise OccupancyError("Deducted minutes fall below the minutes already worked.")
    if corrected > MAX_MINUTES:
        raise OccupancyError("Corrected actual minutes exceed the 600-minute limit.")
    return corrected
