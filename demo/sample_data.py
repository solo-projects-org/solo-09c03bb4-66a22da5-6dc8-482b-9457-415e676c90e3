"""演示用确定性行程 CSV 与期望计数（demo.py 与 requests.http 共用）。

场景设计（行数/骑行者数均可手工核对）：
- HAPPY_DATE 2026-11-15：
  试算口径 出发站 × 15 分钟。
  * 东湖站 08:00 组：8 行 / 6 名骑行者（R001、R002 各 2 趟）-> 保留
  * 南湖站 08:00 组：3 行 / 3 名骑行者               -> 整组剔除
  * 东湖站 08:15 组：5 行 / 5 名骑行者               -> 保留
  * 科技园站 09:00 组：7 行 / 7 名骑行者             -> 保留
  * 老街站 10:30 组：4 行 / 4 名骑行者               -> 整组剔除
  合计 27 行：保留 20，剔除 7。
- RACE_DATE 2026-11-16（换表竞态）：
  v1：甲站 08:00 为 5 行/5 人（保留）；乙站 08:00 为 2 行/2 人（剔除）
      合计 7：保留 5 / 剔除 2。
  v2（制包期间整份替换）：甲站 08:00 扩为 6 行/6 人；新增丙站 09:00
      5 行/5 人；丁站 10:00 2 行/2 人被剔除。
      合计 13：保留 11 / 剔除 2。
"""

from __future__ import annotations

from pathlib import Path

HAPPY_DATE = "2026-11-15"
RACE_DATE = "2026-11-16"
BAD_DATE = "2026-11-17"

HEADER = "rider_id,station,district,departure_at,duration_seconds"

HAPPY_CSV = f"""{HEADER}
R001,东湖站,东湖片区,{HAPPY_DATE}T08:02:10Z,420
R001,东湖站,东湖片区,{HAPPY_DATE}T08:10:05Z,380
R002,东湖站,东湖片区,{HAPPY_DATE}T08:03:20Z,510
R002,东湖站,东湖片区,{HAPPY_DATE}T08:12:40Z,460
R003,东湖站,东湖片区,{HAPPY_DATE}T08:05:00Z,600
R004,东湖站,东湖片区,{HAPPY_DATE}T08:06:30Z,300
R005,东湖站,东湖片区,{HAPPY_DATE}T08:08:15Z,720
R006,东湖站,东湖片区,{HAPPY_DATE}T08:13:00Z,540
R101,南湖站,南湖片区,{HAPPY_DATE}T08:04:00Z,240
R102,南湖站,南湖片区,{HAPPY_DATE}T08:07:00Z,300
R103,南湖站,南湖片区,{HAPPY_DATE}T08:09:00Z,200
R001,东湖站,东湖片区,{HAPPY_DATE}T08:16:00Z,400
R007,东湖站,东湖片区,{HAPPY_DATE}T08:18:00Z,520
R008,东湖站,东湖片区,{HAPPY_DATE}T08:20:00Z,350
R009,东湖站,东湖片区,{HAPPY_DATE}T08:22:00Z,610
R010,东湖站,东湖片区,{HAPPY_DATE}T08:25:00Z,480
R201,科技园站,高新片区,{HAPPY_DATE}T09:01:00Z,260
R202,科技园站,高新片区,{HAPPY_DATE}T09:03:00Z,300
R203,科技园站,高新片区,{HAPPY_DATE}T09:05:00Z,340
R204,科技园站,高新片区,{HAPPY_DATE}T09:07:00Z,380
R205,科技园站,高新片区,{HAPPY_DATE}T09:09:00Z,420
R206,科技园站,高新片区,{HAPPY_DATE}T09:11:00Z,460
R207,科技园站,高新片区,{HAPPY_DATE}T09:13:00Z,500
R301,老街站,老城片区,{HAPPY_DATE}T10:32:00Z,180
R302,老街站,老城片区,{HAPPY_DATE}T10:35:00Z,220
R303,老街站,老城片区,{HAPPY_DATE}T10:38:00Z,260
R304,老街站,老城片区,{HAPPY_DATE}T10:41:00Z,300
"""

RACE_V1_CSV = f"""{HEADER}
RA1,甲站,甲片区,{RACE_DATE}T08:01:00Z,300
RA2,甲站,甲片区,{RACE_DATE}T08:03:00Z,360
RA3,甲站,甲片区,{RACE_DATE}T08:05:00Z,420
RA4,甲站,甲片区,{RACE_DATE}T08:07:00Z,480
RA5,甲站,甲片区,{RACE_DATE}T08:09:00Z,540
RB1,乙站,乙片区,{RACE_DATE}T08:02:00Z,200
RB2,乙站,乙片区,{RACE_DATE}T08:06:00Z,220
"""

RACE_V2_CSV = f"""{HEADER}
RA1,甲站,甲片区,{RACE_DATE}T08:01:00Z,310
RA2,甲站,甲片区,{RACE_DATE}T08:03:00Z,370
RA3,甲站,甲片区,{RACE_DATE}T08:05:00Z,430
RA4,甲站,甲片区,{RACE_DATE}T08:07:00Z,490
RA5,甲站,甲片区,{RACE_DATE}T08:09:00Z,550
RA6,甲站,甲片区,{RACE_DATE}T08:11:00Z,610
RC1,丙站,丙片区,{RACE_DATE}T09:02:00Z,280
RC2,丙站,丙片区,{RACE_DATE}T09:05:00Z,320
RC3,丙站,丙片区,{RACE_DATE}T09:08:00Z,360
RC4,丙站,丙片区,{RACE_DATE}T09:11:00Z,400
RC5,丙站,丙片区,{RACE_DATE}T09:14:00Z,440
RD1,丁站,丁片区,{RACE_DATE}T10:02:00Z,150
RD2,丁站,丁片区,{RACE_DATE}T10:05:00Z,180
"""

BAD_DATE_CSV = f"""{HEADER}
X1,错峰站,错片区,{BAD_DATE}T08:00:00Z,120
X2,错峰站,错片区,{RACE_DATE}T08:00:00Z,120
"""

SAMPLES = {
    "day_happy_2026-11-15.csv": HAPPY_CSV,
    "day_race_v1_2026-11-16.csv": RACE_V1_CSV,
    "day_race_v2_2026-11-16.csv": RACE_V2_CSV,
    "day_bad_2026-11-17.csv": BAD_DATE_CSV,
}

EXPECTED = {
    HAPPY_DATE: {"total": 27, "retained": 20, "removed": 7},
    f"{RACE_DATE}#v1": {"total": 7, "retained": 5, "removed": 2},
    f"{RACE_DATE}#v2": {"total": 13, "retained": 11, "removed": 2},
}


def write_sample_files(target_dir: str | Path | None = None) -> Path:
    target = Path(target_dir) if target_dir else Path(__file__).resolve().parent / "data"
    target.mkdir(parents=True, exist_ok=True)
    for name, content in SAMPLES.items():
        (target / name).write_text(content, encoding="utf-8")
    return target


if __name__ == "__main__":
    out = write_sample_files()
    print(f"sample CSVs written to {out}")
    for name in SAMPLES:
        print(" -", name)
