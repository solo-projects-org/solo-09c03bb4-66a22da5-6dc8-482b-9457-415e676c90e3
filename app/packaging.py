"""制包后台任务。

状态机与一致性规则：
1. 签发请求先建 packaging 记录并立即返回包号；制包在后台进行（期间换表接口照常可用）。
2. 真正落盘前再次比对“试算所基于的数据集 revision”与当前 revision：
   - 若同日换表已生效 -> 本包判失败（DATASET_CHANGED_DURING_PACKAGING），
     旧试算标记 stale，不写任何包文件；调用方必须基于新表重新试算、重新签发。
3. 落盘采用 临时文件 + os.replace 原子发布；成功后才把 issue 置为 succeeded。
4. 任何异常都把 issue 置为 failed；失败包在下载接口统一表现为 404（没有新包可下载）。
"""

from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import time
from typing import Any

from . import config, db
from .csv_io import write_package_csv

logger = logging.getLogger("bike.packaging")

CODE_DATASET_CHANGED = "DATASET_CHANGED_DURING_PACKAGING"
CODE_DAY_ALREADY_ISSUED = "DAY_ALREADY_ISSUED"
CODE_PACKAGING_ERROR = "PACKAGING_ERROR"


def _fail(package_id: str, code: str, message: str, *, trial_id: str | None = None,
          stale_trial: bool = False) -> None:
    logger.warning("package %s failed: %s %s", package_id, code, message)
    if stale_trial and trial_id:
        db.mark_trial_stale(trial_id)
    db.fail_issue(package_id, code, message)


def run_packaging(package_id: str, delay_seconds: float | None = None) -> None:
    """BackgroundTasks 入口：在工作线程中执行制包。"""
    if delay_seconds is None:
        delay_seconds = config.PACKAGING_DELAY_SECONDS

    tmp_path = config.PACKAGES_DIR / f".{package_id}.tmp"
    final_path = config.PACKAGES_DIR / f"{package_id}.csv"
    try:
        issue = db.get_issue(package_id)
        if issue is None:
            logger.error("packaging task for unknown package %s", package_id)
            return
        db.mark_issue_started(package_id)

        # 留出“制包期间换表”的窗口（演示与测试可设为 0）
        if delay_seconds and delay_seconds > 0:
            time.sleep(delay_seconds)

        # 重新读取状态（等待期间可能已被其他流程更新）
        issue = db.get_issue(package_id)

        trial = db.get_trial(issue["trial_id"])
        if trial is None:
            _fail(package_id, CODE_PACKAGING_ERROR,
                  f"试算 {issue['trial_id']} 不存在，无法制包")
            return

        dataset = db.get_dataset(issue["date"])
        current_revision = dataset["revision"] if dataset else None

        # 关键一致性检查：换表若先于签发（落盘提交）生效，旧试算必须重做
        if dataset is None or current_revision != issue["revision"]:
            _fail(
                package_id,
                CODE_DATASET_CHANGED,
                (
                    f"制包期间 {issue['date']} 的行程表已更换："
                    f"试算基于 revision={issue['revision']}，"
                    f"当前 revision={current_revision}。"
                    "旧试算已作废，请基于最新数据表重新试算并签发。"
                ),
                trial_id=trial["id"],
                stale_trial=True,
            )
            return

        # 双保险：每个数据日只允许一份成功包
        existing = db.get_succeeded_issue(issue["date"])
        if existing is not None and existing["package_id"] != package_id:
            _fail(
                package_id,
                CODE_DAY_ALREADY_ISSUED,
                f"数据日 {issue['date']} 已有成功签发的包 {existing['package_id']}，"
                "每个数据日只签发一份。",
            )
            return

        output_rows = db.trial_output_rows(trial)
        csv_bytes = write_package_csv(output_rows)

        # 原子发布：先写临时文件再 rename，失败不会在目标路径留下半成品
        config.PACKAGES_DIR.mkdir(parents=True, exist_ok=True)
        tmp_path.write_bytes(csv_bytes)
        os.replace(tmp_path, final_path)

        sha256 = hashlib.sha256(csv_bytes).hexdigest()
        try:
            db.succeed_issue(
                package_id,
                row_count=len(output_rows),
                content_sha256=sha256,
                byte_size=len(csv_bytes),
                file_name=final_path.name,
            )
        except sqlite3.IntegrityError:
            # 并发情况下另一个包抢先成为该日唯一成功包
            try:
                final_path.unlink()
            except OSError:
                pass
            _fail(
                package_id,
                CODE_DAY_ALREADY_ISSUED,
                f"数据日 {issue['date']} 已有成功签发的包（唯一约束），本包未发布。",
            )
            return

        logger.info(
            "package %s succeeded: %d rows, %d bytes, sha256=%s",
            package_id, len(output_rows), len(csv_bytes), sha256[:12],
        )

    except Exception as exc:  # noqa: BLE001 - 后台任务必须收口为 failed 状态
        logger.exception("packaging crashed for %s", package_id)
        for stray in (tmp_path,):
            try:
                if stray.exists():
                    stray.unlink()
            except OSError:
                pass
        try:
            _fail(
                package_id,
                CODE_PACKAGING_ERROR,
                f"{type(exc).__name__}: {exc}",
                trial_id=None,
            )
        except Exception:  # noqa: BLE001
            logger.exception("failed to record packaging failure for %s", package_id)


def issue_public_dict(issue: dict[str, Any]) -> dict[str, Any]:
    """把 issues 行转成对外 JSON（附下载地址与状态说明）。"""
    status = issue["status"]
    return {
        "package_id": issue["package_id"],
        "trial_id": issue["trial_id"],
        "date": issue["date"],
        "revision": issue["revision"],
        "status": status,
        "failure_code": issue["failure_code"],
        "failure_message": issue["failure_message"],
        "row_count": issue["row_count"],
        "content_sha256": issue["content_sha256"],
        "byte_size": issue["byte_size"],
        "created_at": issue["created_at"],
        "started_at": issue["started_at"],
        "finished_at": issue["finished_at"],
        "download_url": (
            f"/api/packages/{issue['package_id']}/download"
            if status == "succeeded"
            else None
        ),
    }
