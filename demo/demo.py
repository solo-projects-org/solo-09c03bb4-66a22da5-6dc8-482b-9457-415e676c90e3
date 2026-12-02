#!/usr/bin/env python3
"""端到端演示：试算 + 签发 + 制包期间换表竞态 + 凭包号重取。

仅使用 Python 标准库。用法：
    python demo/demo.py                 # 默认 http://127.0.0.1:8000
    BASE_URL=http://host:8000 python demo/demo.py

推荐先启动服务（见 README），并让制包延迟留出口子：
    docker compose up --build
    # 或本地：PACKAGING_DELAY_SECONDS=2 .venv/bin/uvicorn app.main:app --port 8000

脚本会先 DELETE 演示日期做幂等重置，可反复运行。
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from sample_data import (  # noqa: E402
    BAD_DATE,
    BAD_DATE_CSV,
    HAPPY_CSV,
    HAPPY_DATE,
    RACE_V1_CSV,
    RACE_V2_CSV,
    RACE_DATE,
    write_sample_files,
)

BASE_URL = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
TIMEOUT = 30

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), detail))
    flag = "PASS" if ok else "FAIL"
    print(f"  [{flag}] {name}" + (f" -- {detail}" if detail else ""))


@dataclass
class Resp:
    status: int
    body: bytes
    headers: Any = None

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8-sig"))


def call(
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    raw_csv: str | bytes | None = None,
    timeout: int = TIMEOUT,
) -> Resp:
    url = f"{BASE_URL}{path}"
    headers = {"Accept": "application/json"}
    data: bytes | None = None
    if raw_csv is not None:
        data = raw_csv.encode("utf-8") if isinstance(raw_csv, str) else raw_csv
        headers["Content-Type"] = "text/csv; charset=utf-8"
    elif payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return Resp(resp.status, resp.read(), resp.headers)
    except urllib.error.HTTPError as exc:
        return Resp(exc.code, exc.read(), exc.headers)


def wait_terminal(package_id: str, timeout: float = 25.0) -> dict[str, Any]:
    deadline = time.time() + timeout
    last: dict[str, Any] = {}
    while time.time() < deadline:
        r = call("GET", f"/api/issues/{package_id}")
        last = r.json() if r.body else {}
        if last.get("status") in ("succeeded", "failed"):
            return last
        time.sleep(0.15)
    raise RuntimeError(f"等待包 {package_id} 终态超时，最后状态: {last}")


def section(title: str) -> None:
    print("\n" + "=" * 72)
    print(title)
    print("=" * 72)


def print_groups(trial: dict[str, Any], limit: int = 12) -> None:
    print(
        f"  试算 {trial['trial_id']}  date={trial['date']} rev={trial['revision']} "
        f"口径={trial['location_type']}/{trial['bucket_minutes']}m "
        f"总行={trial['total_rows']} 保留={trial['retained_rows']} 剔除={trial['removed_rows']}"
    )
    for g in trial["groups"][:limit]:
        stat = g["duration_seconds"]
        mark = "保留" if g["kept"] else "剔除"
        print(
            f"    [{mark}] {g['location']:<6} {g['time_slot']} "
            f"rows={g['row_count']:<2} riders={g['distinct_riders']:<2} "
            f"avg={stat['avg']}s min={stat['min']} max={stat['max']}"
        )
    if len(trial["groups"]) > limit:
        print(f"    ... 其余 {len(trial['groups']) - limit} 组省略")


def main() -> int:
    write_sample_files()
    print(f"演示目标服务: {BASE_URL}")

    health = call("GET", "/health")
    if health.status != 200:
        print(f"无法连接服务 {BASE_URL} (GET /health -> {health.status})，"
              "请先 docker compose up --build 或启动 uvicorn。")
        return 2
    print("健康检查:", health.json())

    # ------------------------------------------------------------ 0. 重置
    section("步骤 0  幂等重置两个演示日期（DELETE /api/days/{date}）")
    for d in (HAPPY_DATE, RACE_DATE, BAD_DATE):
        r = call("DELETE", f"/api/days/{d}")
        check(f"重置 {d}", r.status == 200, r.body.decode("utf-8", "replace")[:160])

    # ------------------------------------------------------------ 1. 正常流
    section(f"步骤 1  导入 {HAPPY_DATE} 行程 CSV（PUT 原始 CSV，导入即整份替换）")
    r = call("PUT", f"/api/days/{HAPPY_DATE}/dataset", raw_csv=HAPPY_CSV)
    check("导入返回 201", r.status == 201, f"status={r.status} body={r.body[:200]!r}")
    ds = r.json() if r.status == 201 else {}
    check("revision=1 且 27 行", ds.get("revision") == 1 and ds.get("row_count") == 27,
          f"revision={ds.get('revision')} rows={ds.get('row_count')} sha={ds.get('content_sha256','')[:12]}")

    r = call("GET", f"/api/days/{HAPPY_DATE}/dataset")
    check("可取回原始 CSV", r.status == 200 and r.body.decode("utf-8-sig").startswith("rider_id,"),
          f"status={r.status} bytes={len(r.body)}")

    section("步骤 2  试算：出发站 × 15 分钟，<5 名不同骑行者整组剔除")
    r = call("POST", "/api/trials",
             payload={"date": HAPPY_DATE, "location_type": "station", "bucket_minutes": 15})
    check("试算返回 201", r.status == 201, f"status={r.status} body={r.body[:200]!r}")
    t_happy = r.json()
    print_groups(t_happy)
    check("总行数 27", t_happy.get("total_rows") == 27, str(t_happy.get("total_rows")))
    check("保留行数 20", t_happy.get("retained_rows") == 20, str(t_happy.get("retained_rows")))
    check("剔除行数 7", t_happy.get("removed_rows") == 7, str(t_happy.get("removed_rows")))
    check("保留+剔除=总数",
          t_happy["retained_rows"] + t_happy["removed_rows"] == t_happy["total_rows"])
    dropped = [g for g in t_happy["groups"] if not g["kept"]]
    check("被剔除组为 南湖站08:00(3人) 与 老街站10:30(4人)",
          {(g["location"], g["time_slot"][11:16], g["distinct_riders"]) for g in dropped}
          == {("南湖站", "08:00", 3), ("老街站", "10:30", 4)},
          str([(g["location"], g["time_slot"], g["distinct_riders"]) for g in dropped]))

    section("步骤 2b  另一口径试算：所属片区 × 整小时（只预览，不签发）")
    r = call("POST", "/api/trials",
             payload={"date": HAPPY_DATE, "location_type": "district", "bucket_minutes": 60})
    t_district = r.json()
    check("片区/小时试算 201 且保留 20 剔除 7",
          r.status == 201 and t_district.get("retained_rows") == 20
          and t_district.get("removed_rows") == 7,
          f"status={r.status} ret={t_district.get('retained_rows')} rem={t_district.get('removed_rows')}")
    print_groups(t_district, limit=6)

    section("步骤 3  选定站/15m 试算签发（POST /api/trials/{id}/issue）")
    r = call("POST", f"/api/trials/{t_happy['trial_id']}/issue")
    check("签发受理返回 202", r.status == 202, f"status={r.status} body={r.body[:200]!r}")
    p1 = r.json()
    pid1 = p1["package_id"]
    check("得到包号 PKG-20261115-*", pid1.startswith("PKG-20261115-"), pid1)
    check("初始状态 packaging", p1.get("status") == "packaging", p1.get("status"))

    p1_final = wait_terminal(pid1)
    check("正常签发终态 succeeded", p1_final["status"] == "succeeded",
          f"status={p1_final['status']} rows={p1_final.get('row_count')} "
          f"sha={str(p1_final.get('content_sha256'))[:12]}")

    section("步骤 4  凭包号重取原件并核对三列内容")
    r = call("GET", f"/api/packages/{pid1}/download")
    check("下载 200 且为 CSV", r.status == 200 and "text/csv" in r.headers.get("Content-Type", ""),
          f"status={r.status} ctype={r.headers.get('Content-Type')}")
    pkg1_bytes = r.body
    pkg1_text = pkg1_bytes.decode("utf-8-sig")
    lines1 = [ln for ln in pkg1_text.splitlines() if ln.strip()]
    check("表头恰好 location,time_slot,duration_seconds",
          lines1[0] == "location,time_slot,duration_seconds", lines1[0])
    check("数据行数=保留行数 20", len(lines1) - 1 == 20, f"实际 {len(lines1) - 1}")
    cols_ok = all(len(ln.split(",")) == 3 for ln in lines1[1:])
    check("每趟恰好三列（地点/时段/耗时）", cols_ok)
    check("被剔除站点不出现在包中",
          "南湖站" not in pkg1_text and "老街站" not in pkg1_text)
    check("保留站点均在包中", "东湖站" in pkg1_text and "科技园站" in pkg1_text)
    print("  包前 6 行预览：")
    for ln in lines1[:6]:
        print("    " + ln)

    r2 = call("GET", f"/api/packages/{pid1}/download")
    check("凭包号重复重取字节一致", r2.status == 200 and r2.body == pkg1_bytes)
    rmeta = call("GET", f"/api/packages/{pid1}")
    check("包元数据可查且 sha 一致",
          rmeta.status == 200 and rmeta.json().get("content_sha256")
          == p1_final.get("content_sha256"))

    section("步骤 5  每个数据日只签发一份：同日再次签发被拒")
    r = call("POST", f"/api/trials/{t_happy['trial_id']}/issue")
    check("对已签发试算再次签发 -> 409 DAY_ALREADY_ISSUED",
          r.status == 409 and r.json()["error"]["code"] == "DAY_ALREADY_ISSUED",
          f"status={r.status} body={r.body[:180]!r}")
    r = call("POST", f"/api/trials/{t_district['trial_id']}/issue")
    check("同日换另一试算签发 -> 409（仍指向已有包号）",
          r.status == 409 and r.json()["error"].get("details", {}).get("package_id") == pid1,
          f"status={r.status} body={r.body[:180]!r}")

    # ------------------------------------------------------------ 2. 竞态流
    section(f"步骤 6  竞态演示：导入 {RACE_DATE} v1 并试算（保留 5/剔除 2）")
    r = call("PUT", f"/api/days/{RACE_DATE}/dataset", raw_csv=RACE_V1_CSV)
    check("v1 导入 201 rev=1", r.status == 201 and r.json().get("revision") == 1,
          f"status={r.status} body={r.body[:160]!r}")
    r = call("POST", "/api/trials",
             payload={"date": RACE_DATE, "location_type": "station", "bucket_minutes": 15})
    t_race_v1 = r.json()
    print_groups(t_race_v1)
    check("v1 试算 保留5/剔除2",
          r.status == 201 and t_race_v1["retained_rows"] == 5 and t_race_v1["removed_rows"] == 2,
          f"ret={t_race_v1.get('retained_rows')} rem={t_race_v1.get('removed_rows')}")

    section("步骤 7  签发后【立刻】整份换表为 v2（制包期间仍可换表）")
    r = call("POST", f"/api/trials/{t_race_v1['trial_id']}/issue")
    check("竞态包受理 202", r.status == 202, f"status={r.status} body={r.body[:160]!r}")
    pid_race_old = r.json()["package_id"]
    print(f"  旧包号 {pid_race_old} 已进入制包；立即 PUT v2 换表 ...")
    t0 = time.time()
    rswap = call("PUT", f"/api/days/{RACE_DATE}/dataset", raw_csv=RACE_V2_CSV)
    swap_ms = int((time.time() - t0) * 1000)
    check("制包期间换表成功（不阻塞）", rswap.status == 201
          and rswap.json().get("revision") == 2,
          f"status={rswap.status} rev={rswap.json().get('revision')} 耗时 {swap_ms}ms")

    section("步骤 8  轮询旧包：换表先于签发生效 -> 旧试算重做，签发失败且无包")
    old_final = wait_terminal(pid_race_old)
    print("  旧包终态:", json.dumps(old_final, ensure_ascii=False, indent=2))
    check("旧包 status=failed", old_final["status"] == "failed", old_final.get("status"))
    check("失败码 DATASET_CHANGED_DURING_PACKAGING",
          old_final.get("failure_code") == "DATASET_CHANGED_DURING_PACKAGING",
          str(old_final.get("failure_code")))

    r = call("GET", f"/api/packages/{pid_race_old}/download")
    check("失败包下载 -> 404 ISSUE_FAILED_NO_PACKAGE（没有新包可下载）",
          r.status == 404 and r.json()["error"]["code"] == "ISSUE_FAILED_NO_PACKAGE",
          f"status={r.status} body={r.body[:180]!r}")

    r = call("GET", f"/api/trials/{t_race_v1['trial_id']}")
    check("旧试算被标记 stale（必须重做）",
          r.status == 200 and r.json().get("stale") is True,
          f"stale={r.json().get('stale')} current_rev={r.json().get('current_revision')}")

    r = call("POST", f"/api/trials/{t_race_v1['trial_id']}/issue")
    check("尝试直接签发旧试算 -> 409 TRIAL_STALE",
          r.status == 409 and r.json()["error"]["code"] == "TRIAL_STALE",
          f"status={r.status} code={r.json().get('error', {}).get('code')}")

    section("步骤 9  基于 v2 重新试算并签发（新试算 -> 新包，当日唯一成功包）")
    r = call("POST", "/api/trials",
             payload={"date": RACE_DATE, "location_type": "station", "bucket_minutes": 15})
    t_race_v2 = r.json()
    print_groups(t_race_v2)
    check("v2 新试算 rev=2 保留11/剔除2",
          r.status == 201 and t_race_v2["revision"] == 2
          and t_race_v2["retained_rows"] == 11 and t_race_v2["removed_rows"] == 2,
          f"rev={t_race_v2.get('revision')} ret={t_race_v2.get('retained_rows')} rem={t_race_v2.get('removed_rows')}")

    r = call("POST", f"/api/trials/{t_race_v2['trial_id']}/issue")
    check("新试算签发 202", r.status == 202, f"status={r.status} body={r.body[:160]!r}")
    pid_race_new = r.json()["package_id"]
    new_final = wait_terminal(pid_race_new)
    check("新包 succeeded", new_final["status"] == "succeeded",
          f"status={new_final['status']} code={new_final.get('failure_code')}")

    r = call("GET", f"/api/packages/{pid_race_new}/download")
    check("新包下载 200", r.status == 200, f"status={r.status}")
    pkg2_bytes = r.body
    pkg2_text = pkg2_bytes.decode("utf-8-sig")
    lines2 = [ln for ln in pkg2_text.splitlines() if ln.strip()]
    check("新包表头三列", lines2[0] == "location,time_slot,duration_seconds", lines2[0])
    check("新包 11 行明细", len(lines2) - 1 == 11, f"实际 {len(lines2) - 1}")
    check("v2 保留地点 甲站/丙站 入包", "甲站" in pkg2_text and "丙站" in pkg2_text)
    check("v2 被剔除的 乙站/丁站 不在包中", "乙站" not in pkg2_text and "丁站" not in pkg2_text)
    check("新包内容确为 v2 耗时（含 610/440）", "610" in pkg2_text and "440" in pkg2_text)
    print("  新包全部内容：")
    for ln in lines2:
        print("    " + ln)

    r = call("GET", f"/api/packages/{pid_race_new}/download")
    check("凭新包号重取字节一致", r.status == 200 and r.body == pkg2_bytes)

    r = call("POST", f"/api/trials/{t_race_v2['trial_id']}/issue")
    check("RACE 日已有成功包后再签发 -> 409 且指向新包号",
          r.status == 409
          and r.json()["error"]["code"] == "DAY_ALREADY_ISSUED"
          and r.json()["error"]["details"]["package_id"] == pid_race_new,
          f"status={r.status} body={r.body[:180]!r}")

    section("步骤 10  异常请求：日期与行内 UTC 日期不一致 -> 400 且原表不受影响")
    r = call("PUT", f"/api/days/{BAD_DATE}/dataset", raw_csv=BAD_DATE_CSV)
    check("非法 CSV 返回 400 CSV_INVALID",
          r.status == 400 and r.json()["error"]["code"] == "CSV_INVALID",
          f"status={r.status} body={r.body[:220]!r}")
    r = call("GET", f"/api/days/{BAD_DATE}")
    check("校验失败后该日无表（未发生部分替换）", r.status == 404, f"status={r.status}")

    r = call("POST", "/api/trials",
             payload={"date": HAPPY_DATE, "location_type": "bus", "bucket_minutes": 15})
    check("非法地点口径 -> 422", r.status == 422, f"status={r.status}")
    r = call("GET", "/api/trials/NO-SUCH-TRIAL")
    check("不存在试算 -> 404", r.status == 404 and r.json()["error"]["code"] == "TRIAL_NOT_FOUND")
    r = call("GET", "/api/packages/NO-SUCH-PKG/download")
    check("不存在包号下载 -> 404", r.status == 404 and r.json()["error"]["code"] == "PACKAGE_NOT_FOUND")

    # ------------------------------------------------------------ 汇总
    section("演示汇总")
    passed = sum(1 for _, ok, _ in CHECKS if ok)
    failed = len(CHECKS) - passed
    for name, ok, detail in CHECKS:
        if not ok:
            print(f"  FAILED: {name} -- {detail}")
    print(f"\n共 {len(CHECKS)} 项检查：通过 {passed}，失败 {failed}")
    print(f"演示包号：HAPPY={pid1} | RACE_OLD(failed)={pid_race_old} | RACE_NEW={pid_race_new}")
    print("可在 http://localhost:8000/docs 查看交互式 API；")
    print("也可用 demo/requests.http 或 demo/curl_demo.sh 手动复现。")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n演示中断。")
        sys.exit(130)
