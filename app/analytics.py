"""时段分桶与试算分组逻辑（纯函数，便于测试）。"""

from __future__ import annotations

from datetime import datetime, timezone
from statistics import median
from typing import Any, Iterable

BUCKET_MINUTES_CHOICES = (15, 60)
LOCATION_TYPES = ("station", "district")

MIN_DISTINCT_RIDERS = 5


def parse_utc(value: str) -> datetime:
    """把常见时间表示解析为 aware UTC datetime；naive 时间按 UTC 处理。"""
    text = value.strip()
    if not text:
        raise ValueError("空时间")
    candidate = text[:-1] if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(candidate)
    except ValueError:
        fmts = (
            "%Y/%m/%d %H:%M:%S",
            "%Y/%m/%d %H:%M",
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M",
            "%Y%m%d%H%M%S",
            "%Y%m%d%H%M",
        )
        dt = None
        for fmt in fmts:
            try:
                dt = datetime.strptime(candidate, fmt)
                break
            except ValueError:
                continue
        if dt is None:
            raise ValueError(f"无法解析时间: {value!r}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def bucket_start(dt: datetime, bucket_minutes: int) -> datetime:
    """返回 dt 所属时段的起点（UTC，整点/整 15 分钟对齐）。"""
    dt = dt.astimezone(timezone.utc)
    if bucket_minutes == 15:
        return dt.replace(
            minute=(dt.minute // 15) * 15, second=0, microsecond=0
        )
    if bucket_minutes == 60:
        return dt.replace(minute=0, second=0, microsecond=0)
    raise ValueError(f"不支持的时段粒度: {bucket_minutes}")


def iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def format_duration(value: float) -> str:
    """耗时写回 CSV 时的紧凑格式：整数不带小数点。"""
    if value is None:
        return ""
    if abs(value - round(value)) < 1e-9:
        return str(int(round(value)))
    return format(value, ".10g")


def _round(value: float, digits: int = 2) -> float:
    return round(float(value) + 0.0, digits)


def compute_trial(
    trips: Iterable[dict[str, Any]],
    location_type: str,
    bucket_minutes: int,
    min_distinct_riders: int = MIN_DISTINCT_RIDERS,
) -> dict[str, Any]:
    """按 (地点, 时段) 分组并执行“不同骑行者 < 5 整组剔除”。

    输入 trips 为 db.list_trips 返回的行（含 station/district/
    bucket_15m/bucket_60m/duration_seconds）。

    返回：
      groups        每个分组的统计（含 kept 标记），按首次出现顺序
      output_rows   保留行的签发明细，仅 location/time_slot/duration_seconds
      total/retained/removed 行数
    """
    if location_type not in LOCATION_TYPES:
        raise ValueError(f"location_type 必须是 {LOCATION_TYPES}")
    if bucket_minutes not in BUCKET_MINUTES_CHOICES:
        raise ValueError(f"bucket_minutes 必须是 {BUCKET_MINUTES_CHOICES}")

    location_key = "station" if location_type == "station" else "district"
    bucket_col = "bucket_15m" if bucket_minutes == 15 else "bucket_60m"

    groups: dict[tuple[str, str], dict[str, Any]] = {}
    order: list[tuple[str, str]] = []

    for row in trips:
        location = str(row[location_key]).strip()
        slot = str(row[bucket_col])
        key = (location, slot)
        group = groups.get(key)
        if group is None:
            group = {
                "location": location,
                "time_slot": slot,
                "row_count": 0,
                "rider_ids": set(),
                "durations": [],
            }
            groups[key] = group
            order.append(key)
        group["row_count"] += 1
        group["rider_ids"].add(str(row["rider_id"]).strip())
        group["durations"].append(float(row["duration_seconds"]))

    summary_groups: list[dict[str, Any]] = []
    kept_keys: set[tuple[str, str]] = set()
    retained_rows = 0
    removed_rows = 0

    for key in order:
        g = groups[key]
        durations = g["durations"]
        distinct_riders = len(g["rider_ids"])
        kept = distinct_riders >= min_distinct_riders
        if kept:
            kept_keys.add(key)
            retained_rows += g["row_count"]
        else:
            removed_rows += g["row_count"]
        total_duration = sum(durations)
        summary_groups.append(
            {
                "location": g["location"],
                "time_slot": g["time_slot"],
                "row_count": g["row_count"],
                "distinct_riders": distinct_riders,
                "kept": kept,
                "filter_rule": f"distinct_riders >= {min_distinct_riders}",
                "duration_seconds": {
                    "count": len(durations),
                    "sum": _round(total_duration, 3),
                    "avg": _round(total_duration / len(durations)),
                    "median": _round(median(durations)),
                    "min": _round(min(durations), 3),
                    "max": _round(max(durations), 3),
                },
            }
        )

    output_rows: list[dict[str, Any]] = []
    total_rows = 0
    for row in trips:
        total_rows += 1
        key = (str(row[location_key]).strip(), str(row[bucket_col]))
        if key in kept_keys:
            output_rows.append(
                {
                    "location": key[0],
                    "time_slot": key[1],
                    "duration_seconds": float(row["duration_seconds"]),
                }
            )

    return {
        "location_type": location_type,
        "bucket_minutes": bucket_minutes,
        "min_distinct_riders": min_distinct_riders,
        "total_rows": total_rows,
        "retained_rows": retained_rows,
        "removed_rows": removed_rows,
        "groups": summary_groups,
        "output_rows": output_rows,
    }
