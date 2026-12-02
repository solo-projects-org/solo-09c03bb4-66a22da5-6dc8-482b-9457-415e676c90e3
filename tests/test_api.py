"""关键操作自测：导入校验、试算过滤、签发下载、单日一份、换表竞态、中文表头。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from app import config, db, packaging
from tests.conftest import five_rider_group, make_csv, two_rider_group

DEMO_DIR = Path(__file__).resolve().parent.parent / "demo"
sys.path.insert(0, str(DEMO_DIR))
from sample_data import HAPPY_CSV, HAPPY_DATE  # noqa: E402


def _wait_terminal(client, package_id: str, tries: int = 30) -> dict:
    for _ in range(tries):
        j = client.get(f"/api/issues/{package_id}").json()
        if j.get("status") in ("succeeded", "failed"):
            return j
    raise AssertionError(f"package {package_id} did not reach terminal state")


def test_health_and_root(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"
    assert client.get("/").status_code == 200
    assert client.get("/docs").status_code == 200


def test_invalid_csv_is_rejected_and_table_untouched(client):
    d = "2026-02-01"
    client.delete(f"/api/days/{d}")

    # 行内 UTC 日期与路径日期不一致
    bad = make_csv(d, [("A1", "站A", "片区A", f"{d}T08:00:00Z", 100)])
    bad = bad.replace(d + "T08:00:00Z", "2026-02-02T08:00:00Z")
    r = client.put(f"/api/days/{d}/dataset", content=bad,
                   headers={"Content-Type": "text/csv"})
    assert r.status_code == 400
    body = r.json()
    assert body["error"]["code"] == "CSV_INVALID"
    assert any("不一致" in e["message"] for e in body["error"]["details"])
    assert client.get(f"/api/days/{d}").status_code == 404

    # 缺少必需列
    r = client.put(f"/api/days/{d}/dataset", content="foo,bar\n1,2\n",
                   headers={"Content-Type": "text/csv"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "CSV_INVALID"

    # 非法日期路径
    r = client.put("/api/days/not-a-date/dataset", content="x",
                   headers={"Content-Type": "text/csv"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_DATE"


def test_happy_sample_trial_counts_and_group_filter(client):
    client.delete(f"/api/days/{HAPPY_DATE}")
    r = client.put(f"/api/days/{HAPPY_DATE}/dataset", content=HAPPY_CSV,
                   headers={"Content-Type": "text/csv"})
    assert r.status_code == 201, r.text
    meta = r.json()
    assert meta["revision"] == 1 and meta["row_count"] == 27

    r = client.post("/api/trials", json={
        "date": HAPPY_DATE, "location_type": "station", "bucket_minutes": 15})
    assert r.status_code == 201, r.text
    t = r.json()
    assert (t["total_rows"], t["retained_rows"], t["removed_rows"]) == (27, 20, 7)
    assert t["retained_rows"] + t["removed_rows"] == t["total_rows"]
    dropped = {(g["location"], g["time_slot"][11:16], g["distinct_riders"])
               for g in t["groups"] if not g["kept"]}
    assert dropped == {("南湖站", "08:00", 3), ("老街站", "10:30", 4)}
    kept = {(g["location"], g["time_slot"][11:16]) for g in t["groups"] if g["kept"]}
    assert ("东湖站", "08:00") in kept and ("东湖站", "08:15") in kept
    assert ("科技园站", "09:00") in kept
    # 分组统计含耗时比较指标
    east = next(g for g in t["groups"] if g["location"] == "东湖站" and g["time_slot"][11:16] == "08:00")
    assert east["row_count"] == 8 and east["distinct_riders"] == 6
    assert east["duration_seconds"]["avg"] > 0

    # 片区 × 整小时口径
    r2 = client.post("/api/trials", json={
        "date": HAPPY_DATE, "location_type": "district", "bucket_minutes": 60})
    assert r2.status_code == 201
    t2 = r2.json()
    assert (t2["total_rows"], t2["retained_rows"], t2["removed_rows"]) == (27, 20, 7)
    east_district = next(g for g in t2["groups"] if g["location"] == "东湖片区")
    assert east_district["time_slot"].endswith("T08:00:00Z")
    assert east_district["row_count"] == 13  # 08:00 与 08:15 两个 15m 组合并到小时

    # 参数校验
    r = client.post("/api/trials", json={
        "date": HAPPY_DATE, "location_type": "bus", "bucket_minutes": 15})
    assert r.status_code == 422
    r = client.post("/api/trials", json={
        "date": HAPPY_DATE, "location_type": "station", "bucket_minutes": 30})
    assert r.status_code == 422

    # 未导入的日期不能试算
    r = client.post("/api/trials", json={
        "date": "2099-01-01", "location_type": "station", "bucket_minutes": 15})
    assert r.status_code == 404 and r.json()["error"]["code"] == "DATASET_NOT_FOUND"


def test_replace_bumps_revision_and_marks_old_trials_stale(client):
    d = "2026-06-01"
    client.delete(f"/api/days/{d}")
    v1 = make_csv(d, five_rider_group(d, "甲站", "甲片区", "08:00")
                  + two_rider_group(d, "乙站", "乙片区", "08:00"))
    assert client.put(f"/api/days/{d}/dataset", content=v1,
                     headers={"Content-Type": "text/csv"}).status_code == 201
    t1 = client.post("/api/trials", json={
        "date": d, "location_type": "station", "bucket_minutes": 15}).json()
    assert t1["revision"] == 1 and t1["retained_rows"] == 5

    v2 = make_csv(d, five_rider_group(d, "甲站", "甲片区", "08:00"))
    r = client.put(f"/api/days/{d}/dataset", content=v2,
                   headers={"Content-Type": "text/csv"})
    assert r.status_code == 201 and r.json()["revision"] == 2 and r.json()["row_count"] == 5

    got = client.get(f"/api/trials/{t1['trial_id']}").json()
    assert got["stale"] is True and got["current_revision"] == 2
    # 原始 CSV 取回的是替换后的表
    raw = client.get(f"/api/days/{d}/dataset").content.decode("utf-8-sig")
    assert "乙站" not in raw and "甲站" in raw


def test_issue_success_download_and_one_package_per_day(client):
    d = "2026-03-01"
    client.delete(f"/api/days/{d}")
    csv_text = make_csv(
        d,
        five_rider_group(d, "东站", "东片区", "08:00")
        + two_rider_group(d, "西站", "西片区", "08:00"),
    )
    assert client.put(f"/api/days/{d}/dataset", content=csv_text,
                     headers={"Content-Type": "text/csv"}).status_code == 201
    t = client.post("/api/trials", json={
        "date": d, "location_type": "station", "bucket_minutes": 15}).json()
    assert (t["retained_rows"], t["removed_rows"]) == (5, 2)

    r = client.post(f"/api/trials/{t['trial_id']}/issue")
    assert r.status_code == 202, r.text
    pid = r.json()["package_id"]
    assert pid.startswith(f"PKG-{d.replace('-', '')}-")

    final = _wait_terminal(client, pid)
    assert final["status"] == "succeeded", final
    assert final["row_count"] == 5 and final["download_url"] is not None

    dl = client.get(f"/api/packages/{pid}/download")
    assert dl.status_code == 200
    assert dl.headers["content-type"].startswith("text/csv")
    assert dl.headers["content-disposition"].startswith(f'attachment; filename="{pid}.csv"')
    text = dl.content.decode("utf-8-sig")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    assert lines[0] == "location,time_slot,duration_seconds"
    assert len(lines) == 6  # 表头 + 5 趟
    assert all(len(ln.split(",")) == 3 for ln in lines[1:])
    assert "西站" not in text  # 被剔除组整组不进包
    assert "东站" in text
    # 凭包号重复重取，字节一致
    assert client.get(f"/api/packages/{pid}/download").content == dl.content
    # 包元数据
    meta = client.get(f"/api/packages/{pid}").json()
    assert meta["content_sha256"] == db.get_issue(pid)["content_sha256"]

    # 每个数据日只签发一份：重复签发（同一试算或新试算）均 409
    r = client.post(f"/api/trials/{t['trial_id']}/issue")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "DAY_ALREADY_ISSUED"
    assert r.json()["error"]["details"]["package_id"] == pid

    t2 = client.post("/api/trials", json={
        "date": d, "location_type": "district", "bucket_minutes": 60}).json()
    r = client.post(f"/api/trials/{t2['trial_id']}/issue")
    assert r.status_code == 409 and r.json()["error"]["code"] == "DAY_ALREADY_ISSUED"

    # 不存在的包
    assert client.get("/api/packages/NOPE/download").status_code == 404
    assert client.get("/api/issues/NOPE").status_code == 404


def test_swap_during_packaging_fails_no_package_and_redo_succeeds(client):
    d = "2026-04-01"
    client.delete(f"/api/days/{d}")
    v1 = make_csv(
        d,
        five_rider_group(d, "甲站", "甲片区", "08:00")
        + two_rider_group(d, "乙站", "乙片区", "08:00"),
    )
    client.put(f"/api/days/{d}/dataset", content=v1,
               headers={"Content-Type": "text/csv"})
    t1 = client.post("/api/trials", json={
        "date": d, "location_type": "station", "bucket_minutes": 15}).json()

    # 直接建一个 packaging 记录（模拟已受理、worker 尚未提交）
    pid_old = f"PKG-{d.replace('-', '')}-RACEOLD"
    db.create_issue(pid_old, t1["trial_id"], d, revision=1)

    # 制包窗口内同日换表 v2（revision=2）
    v2_rows = (
        five_rider_group(d, "甲站", "甲片区", "08:00")  # 5 行保留
        + five_rider_group(d, "丙站", "丙片区", "09:00")  # 5 行保留
        + two_rider_group(d, "丁站", "丁片区", "10:00")  # 2 行剔除
    )
    v2 = make_csv(d, v2_rows)
    r = client.put(f"/api/days/{d}/dataset", content=v2,
                   headers={"Content-Type": "text/csv"})
    assert r.json()["revision"] == 2

    # 执行后台制包
    packaging.run_packaging(pid_old, delay_seconds=0)
    issue = db.get_issue(pid_old)
    assert issue["status"] == "failed"
    assert issue["failure_code"] == packaging.CODE_DATASET_CHANGED
    # 失败不留包文件
    assert not (config.PACKAGES_DIR / f"{pid_old}.csv").exists()
    assert not (config.PACKAGES_DIR / f".{pid_old}.tmp").exists()

    # 下载失败包 -> 404，明确“没有新包可下载”
    dl = client.get(f"/api/packages/{pid_old}/download")
    assert dl.status_code == 404
    err = dl.json()["error"]
    assert err["code"] == "ISSUE_FAILED_NO_PACKAGE"
    assert "更换" in err["details"]["failure_message"]

    # 旧试算 stale；直接再签发被拒
    assert db.get_trial(t1["trial_id"])["stale"] == 1
    r = client.post(f"/api/trials/{t1['trial_id']}/issue")
    assert r.status_code == 409 and r.json()["error"]["code"] == "TRIAL_STALE"

    # 基于 v2 重做试算（保留 10、剔除 2）并签发成功
    t2 = client.post("/api/trials", json={
        "date": d, "location_type": "station", "bucket_minutes": 15}).json()
    assert t2["revision"] == 2
    assert (t2["retained_rows"], t2["removed_rows"]) == (10, 2)

    r = client.post(f"/api/trials/{t2['trial_id']}/issue")
    assert r.status_code == 202, r.text
    pid_new = r.json()["package_id"]
    final = _wait_terminal(client, pid_new)
    assert final["status"] == "succeeded", final

    dl = client.get(f"/api/packages/{pid_new}/download")
    assert dl.status_code == 200
    text = dl.content.decode("utf-8-sig")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    assert len(lines) == 11  # 表头 + 10 趟
    assert "甲站" in text and "丙站" in text
    assert "乙站" not in text and "丁站" not in text

    # 旧失败包仍然 404；当日成功包唯一
    assert client.get(f"/api/packages/{pid_old}/download").status_code == 404
    day_issues = client.get(f"/api/days/{d}/issues").json()["issues"]
    succeeded = [i for i in day_issues if i["status"] == "succeeded"]
    assert len(succeeded) == 1 and succeeded[0]["package_id"] == pid_new


def test_multipart_upload_and_chinese_headers(client):
    d = "2026-05-01"
    client.delete(f"/api/days/{d}")
    csv_text = (
        "骑行者号,出发站,所属片区,出发时刻,耗时(秒)\n"
        f"Z1,中文站,中文片区,{d}T08:01:00+00:00,12:30\n"   # 12分30秒 = 750s
        f"Z2,中文站,中文片区,{d}T08:03:00+00:00,45\n"
        f"Z3,中文站,中文片区,{d}T08:05:00+00:00,60\n"
        f"Z4,中文站,中文片区,{d}T08:07:00+00:00,90\n"
        f"Z5,中文站,中文片区,{d}T08:09:00+00:00,120\n"
        f"Z6,冷门站,冷门片区,{d}T08:02:00+00:00,30\n"
    )
    r = client.post(
        f"/api/days/{d}/dataset/upload",
        files={"file": ("trips.csv", csv_text.encode("utf-8"), "text/csv")},
    )
    assert r.status_code == 201, r.text
    assert r.json()["row_count"] == 6
    t = client.post("/api/trials", json={
        "date": d, "location_type": "station", "bucket_minutes": 15}).json()
    # 中文站组 5 名骑行者保留（耗时 750 解析正确）；冷门站 1 人剔除
    assert t["retained_rows"] == 5 and t["removed_rows"] == 1
    group = next(g for g in t["groups"] if g["location"] == "中文站")
    assert group["duration_seconds"]["max"] == 750.0
    assert group["time_slot"] == f"{d}T08:00:00Z"


def test_delete_day_clears_everything(client):
    d = "2026-07-01"
    client.delete(f"/api/days/{d}")
    csv_text = make_csv(d, five_rider_group(d, "站", "片区", "08:00"))
    client.put(f"/api/days/{d}/dataset", content=csv_text,
               headers={"Content-Type": "text/csv"})
    t = client.post("/api/trials", json={
        "date": d, "location_type": "station", "bucket_minutes": 15}).json()
    r = client.post(f"/api/trials/{t['trial_id']}/issue")
    pid = r.json()["package_id"]
    _wait_terminal(client, pid)
    assert client.get(f"/api/packages/{pid}/download").status_code == 200

    r = client.delete(f"/api/days/{d}")
    assert r.status_code == 200
    deleted = r.json()["deleted"]
    assert deleted["datasets"] == 1 and deleted["trips"] == 5
    assert deleted["trials"] == 1 and deleted["issues"] == 1
    assert client.get(f"/api/days/{d}").status_code == 404
    assert client.get(f"/api/packages/{pid}/download").status_code == 404
    assert not (config.PACKAGES_DIR / f"{pid}.csv").exists()
