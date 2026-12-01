"""Deterministic simulated observations for the documented workflow."""
import numpy as np


def observation(i, rng):
    sleepers = int(rng.integers(12, 162))
    haul = rng.uniform(60, 850)
    water = rng.uniform(0, 34)
    delay = rng.gamma(shape=1.7, scale=8.0 + 0.25 * water)
    duration = 14 + 1.19 * sleepers + 0.048 * haul + 0.73 * water + delay
    return {"sleeper_count": sleepers, "haul_distance_m": haul,
            "water_depth_cm": water, "actual_minutes": duration}


def sample_rows():
    rng = np.random.default_rng(559)
    rows = []
    for i in range(180):
        observation_data = observation(i, rng)
        values = {key: value.item() if isinstance(value, np.generic) else value
                  for key, value in observation_data.items()}
        rows.append({"id": f"track-poss-{i + 1:03d}", **values})
    return rows
