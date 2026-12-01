"""Input contract for 轨道换枕施工窗口预留."""
from pydantic import BaseModel, ConfigDict, Field


SLUG = 'yangyang-track-possession'
TITLE = '轨道换枕施工窗口预留'
METHOD = '分位数回归'
TEAM = '岩岑轨道工区夜间施工编排岗'
WORKFLOW = '班组用换枕数、推运距离和道床积水推定窗口，平均工时覆盖不了整点交接的晚完工风险。'
DOWNSTREAM = '交接目标分位的预留分钟数、工期余量和需重新拆段的施工单。'
RESOURCE = 'sleeper-work-orders'
SAMPLE_FILE = 'track-possession-w40.csv'
MIN_ROWS = 35


PRIMARY_OUTPUT = 'reserved_minutes'


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False, strict=True)
    id: str = Field(min_length=1, max_length=48, pattern=r"^[A-Za-z0-9._-]+$")
    sleeper_count: int = Field(ge=5, le=250)
    haul_distance_m: float = Field(ge=0, le=1200)
    water_depth_cm: float = Field(ge=0, le=60)
    actual_minutes: float = Field(ge=5, le=600)


class Parameters(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    target_quantile: float = Field(0.85, ge=0.55, le=0.95)


def normalize(rows):
    identifiers = {row["id"] for row in rows}
    if len(identifiers) != len(rows):
        raise ValueError("Observation IDs must be unique within a batch.")
    return rows
