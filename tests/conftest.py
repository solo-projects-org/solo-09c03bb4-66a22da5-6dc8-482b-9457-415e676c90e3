"""pytest 配置：在导入应用前把 DATA_DIR 指到临时目录、制包延迟置 0。"""

from __future__ import annotations

import os
import tempfile

_TEST_DATA_DIR = tempfile.mkdtemp(prefix="bike-pytest-data-")
os.environ["DATA_DIR"] = _TEST_DATA_DIR
os.environ["PACKAGING_DELAY_SECONDS"] = "0"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def make_csv(date: str, rows: list[tuple[str, str, str, str, object]],
             header: str = "rider_id,station,district,departure_at,duration_seconds") -> str:
    """rows: (rider, station, district, HH:MM:SS 或完整时刻, duration)。"""
    lines = [header]
    for rider, station, district, when, duration in rows:
        if "T" not in when:
            when = f"{date}T{when}Z"
        lines.append(f"{rider},{station},{district},{when},{duration}")
    return "\n".join(lines) + "\n"


def five_rider_group(date: str, station: str, district: str, slot_hm: str) -> list[tuple]:
    """5 名不同骑行者各一趟（满足 >=5 保留条件）。"""
    hh, mm = slot_hm.split(":")
    base = int(hh) * 60 + int(mm)
    rows = []
    for i in range(5):
        minute = base + i
        rows.append(
            (
                f"R{station}-{i}",
                station,
                district,
                f"{date}T{minute // 60:02d}:{minute % 60:02d}:00Z",
                300 + i * 30,
            )
        )
    return rows


def two_rider_group(date: str, station: str, district: str, slot_hm: str) -> list[tuple]:
    return [
        (f"X{station}-1", station, district, f"{date}T{slot_hm}:00Z", 200),
        (f"X{station}-2", station, district, f"{date}T{slot_hm}:05:00Z", 220),
    ]
