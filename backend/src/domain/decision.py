"""Handoff criterion for 轨道换枕施工窗口预留."""


RULE = {"metric": 'pinball_holdout', "operator": '<=', "threshold": 15,
        "success_action": 'reserve_track_window', "fallback_action": 'split_long_sleeper_segment'}


def handoff(result):
    value = result["metrics"][RULE["metric"]]
    eligible = value <= RULE["threshold"]
    return {
        **RULE, "observed": value, "eligible": eligible,
        "action": RULE["success_action"] if eligible else RULE["fallback_action"],
        "review_ids": [row["id"] for row in result["records"] if row["review"]],
    }
