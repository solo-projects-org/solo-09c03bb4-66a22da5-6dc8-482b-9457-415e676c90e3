"""行程 CSV 的解析、校验与签发 CSV 的写出。

输入 CSV 表头支持英文规范名与常见中文别名；时间一律按 UTC 解释并校验属于
路径指定的 UTC 日期；耗时以秒为单位（也接受 mm:ss / hh:mm:ss 与“秒”后缀）。
"""

from __future__ import annotations

import csv
import io
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import config
from .analytics import bucket_start, format_duration, iso_z, parse_utc

CANONICAL_HEADERS = (
    "rider_id",
    "station",
    "district",
    "departure_at",
    "duration_seconds",
)

# 表头别名：统一去空白、转小写后匹配
HEADER_ALIASES: dict[str, set[str]] = {
    "rider_id": {
        "rider_id", "riderid", "rider", "rider_no", "rider_number",
        "cyclist_id", "cyclist", "user_id",
        "骑行者号", "骑行者id", "骑行者编号", "骑手编号", "骑手号", "骑行者",
    },
    "station": {
        "station", "station_name", "departure_station", "start_station",
        "station_id", "station_name_en",
        "出发站", "出发站点", "起点站", "站点", "车站",
    },
    "district": {
        "district", "area", "region", "zone", "borough", "district_name",
        "所属片区", "片区", "所属区域", "区域", "行政区", "商圈片区",
    },
    "departure_at": {
        "departure_at", "departure_time", "start_time", "started_at",
        "trip_start", "departure_datetime",
        "出发时刻", "出发时间", "出发日期时间", "骑行开始时间", "开始时刻",
    },
    "duration_seconds": {
        "duration_seconds", "duration_sec", "duration_secs", "duration_s",
        "duration", "duration_time", "trip_duration", "elapsed_seconds",
        "耗时", "骑行耗时", "耗时(秒)", "耗时（秒）", "时长", "骑行时长",
    },
}


class CsvValidationError(Exception):
    """整份 CSV 校验失败；errors 为逐项问题（行号 + 原因）。"""

    def __init__(self, errors: list[dict[str, Any]]):
        self.errors = errors
        messages = "; ".join(f"第{e['row']}行: {e['message']}" for e in errors[:5])
        super().__init__(f"CSV 校验失败（{len(errors)} 个问题）: {messages}")


@dataclass
class ParsedTrip:
    rider_id: str
    station: str
    district: str
    departure_utc: str
    bucket_15m: str
    bucket_60m: str
    duration_seconds: float

    def as_db_tuple(self, date: str, seq: int) -> tuple[Any, ...]:
        return (
            date,
            seq,
            self.rider_id,
            self.station,
            self.district,
            self.departure_utc,
            self.bucket_15m,
            self.bucket_60m,
            self.duration_seconds,
        )


def _decode_raw(raw: bytes) -> str:
    """优先 UTF-8（含 BOM），失败再尝试 GB18030（Excel 导出的中文 CSV）。"""
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _normalize_header(name: str | None) -> str:
    if name is None:
        return ""
    return re.sub(r"\s+", "", name).strip().lower().replace("（", "(").replace("）", ")")


def _resolve_columns(fieldnames: list[str]) -> dict[str, str]:
    """把实际表头映射到规范字段；返回 {canonical: 实际表头原文}。"""
    normalized = {_normalize_header(h): h for h in fieldnames if h is not None}
    mapping: dict[str, str] = {}
    for canonical, aliases in HEADER_ALIASES.items():
        for alias in aliases:
            key = _normalize_header(alias)
            if key in normalized:
                mapping[canonical] = normalized[key]
                break
    return mapping


def parse_duration(value: str) -> float:
    """解析耗时：纯数字按秒；支持 12:34（mm:ss）、1:02:03（hh:mm:ss）与后缀。"""
    text = value.strip().lower()
    if not text:
        raise ValueError("耗时为空")
    # 去掉常见单位后缀
    text = re.sub(r"(秒|秒钟|secs?|seconds?|s)$", "", text).strip()
    if ":" in text:
        parts = text.split(":")
        if not 2 <= len(parts) <= 3 or any(not p.strip() for p in parts):
            raise ValueError(f"无法解析耗时: {value!r}")
        numbers = [float(p) for p in parts]
        if any(n < 0 for n in numbers):
            raise ValueError(f"耗时不能为负: {value!r}")
        if len(numbers) == 2:  # mm:ss
            return numbers[0] * 60 + numbers[1]
        return numbers[0] * 3600 + numbers[1] * 60 + numbers[2]
    try:
        seconds = float(text)
    except ValueError as exc:
        raise ValueError(f"无法解析耗时: {value!r}") from exc
    if not (seconds >= 0 and seconds == seconds and seconds != float("inf")):
        raise ValueError(f"耗时必须是非负有限数: {value!r}")
    return seconds


def parse_trips_csv(raw: bytes, date: str) -> list[ParsedTrip]:
    """解析并整份校验某 UTC 日的行程 CSV；任何一行出错都抛出 CsvValidationError。"""
    if len(raw) > config.MAX_CSV_BYTES:
        raise CsvValidationError(
            [{"row": 0, "message": f"文件超过上限 {config.MAX_CSV_BYTES} 字节"}]
        )

    text = _decode_raw(raw)
    reader = csv.DictReader(io.StringIO(text))
    if reader.fieldnames is None:
        raise CsvValidationError([{"row": 1, "message": "CSV 缺少表头"}])

    columns = _resolve_columns(reader.fieldnames)
    missing = [c for c in CANONICAL_HEADERS if c not in columns]
    if missing:
        expected = ", ".join(CANONICAL_HEADERS)
        raise CsvValidationError(
            [
                {
                    "row": 1,
                    "message": (
                        f"缺少必需列 {missing}；规范表头为 [{expected}]，"
                        "亦支持中文别名（骑行者号/出发站/所属片区/出发时刻/耗时）"
                    ),
                }
            ]
        )

    errors: list[dict[str, Any]] = []
    trips: list[ParsedTrip] = []
    date_obj = None
    try:
        from datetime import date as _date

        date_obj = _date.fromisoformat(date)
    except ValueError:
        raise CsvValidationError([{"row": 0, "message": f"日期格式必须为 YYYY-MM-DD: {date!r}"}])

    for record_index, row in enumerate(reader, start=2):
        def cell(canonical: str) -> str:
            return (row.get(columns[canonical]) or "").strip()

        rider_id = cell("rider_id")
        station = cell("station")
        district = cell("district")
        departure_raw = cell("departure_at")
        duration_raw = cell("duration_seconds")

        row_errors: list[str] = []
        if not rider_id:
            row_errors.append("骑行者号为空")
        if not station:
            row_errors.append("出发站为空")
        if not district:
            row_errors.append("所属片区为空")

        departure_dt = None
        if not departure_raw:
            row_errors.append("出发时刻为空")
        else:
            try:
                departure_dt = parse_utc(departure_raw)
                if departure_dt.date() != date_obj:
                    row_errors.append(
                        f"出发时刻 {departure_raw} 的 UTC 日期为 "
                        f"{departure_dt.date().isoformat()}，与路径日期 {date} 不一致"
                    )
            except ValueError as exc:
                row_errors.append(str(exc))

        duration_seconds = None
        if not duration_raw:
            row_errors.append("耗时为空")
        else:
            try:
                duration_seconds = parse_duration(duration_raw)
            except ValueError as exc:
                row_errors.append(str(exc))

        if row_errors:
            errors.append({"row": record_index, "message": "；".join(row_errors)})
            continue

        assert departure_dt is not None and duration_seconds is not None
        trips.append(
            ParsedTrip(
                rider_id=rider_id,
                station=station,
                district=district,
                departure_utc=iso_z(departure_dt),
                bucket_15m=iso_z(bucket_start(departure_dt, 15)),
                bucket_60m=iso_z(bucket_start(departure_dt, 60)),
                duration_seconds=duration_seconds,
            )
        )

    if errors:
        # 最多回传 20 条，避免响应过大
        raise CsvValidationError(errors[:20])

    if not trips:
        raise CsvValidationError([{"row": 1, "message": "CSV 没有任何数据行"}])

    return trips


def write_package_csv(output_rows: list[dict[str, Any]]) -> bytes:
    """把试算保留行写成签发包 CSV：恰好三列 地点,时段,耗时。

    使用 utf-8-sig（带 BOM），便于 Excel 直接打开中文地点；换行用 CRLF。
    """
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(["location", "time_slot", "duration_seconds"])
    for row in output_rows:
        writer.writerow(
            [
                str(row["location"]),
                str(row["time_slot"]),
                format_duration(float(row["duration_seconds"])),
            ]
        )
    # utf-8-sig 会在开头写入 BOM，便于 Excel 直接识别中文地点
    return buffer.getvalue().encode("utf-8-sig")


def save_raw_dataset(date: str, raw: bytes) -> Path:
    """把导入的原始 CSV 原子写入 datasets/{date}.csv（整份替换）。"""
    target = config.DATASETS_DIR / f"{date}.csv"
    config.DATASETS_DIR.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{date}.", suffix=".csv.tmp", dir=str(config.DATASETS_DIR)
    )
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target
