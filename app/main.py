"""FastAPI 供数 API：UTC 日行程 CSV 导入/替换、试算、签发与包重取。

启动：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
或：docker compose up --build
"""

from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
from contextlib import asynccontextmanager
from datetime import date as date_cls
from typing import Any
from uuid import uuid4

from fastapi import BackgroundTasks, FastAPI, File, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError

from . import config, db
from .analytics import compute_trial
from .csv_io import CsvValidationError, parse_trips_csv, save_raw_dataset
from .packaging import issue_public_dict, run_packaging
from .schemas import IssueCreate, TrialCreate

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("bike.api")

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class ApiError(Exception):
    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: Any | None = None,
    ):
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details
        super().__init__(message)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    config.ensure_dirs()
    db.init_db()
    logger.info(
        "bike-trial-api started | DATA_DIR=%s | packaging_delay=%ss",
        config.DATA_DIR,
        config.PACKAGING_DELAY_SECONDS,
    )
    yield


app = FastAPI(
    title=config.API_TITLE,
    version=config.API_VERSION,
    description=(
        "研究组比较不同出发地点骑行耗时的供数/试算/签发服务。\n\n"
        "- 每个 UTC 数据日一份行程 CSV，可导入或整份替换；\n"
        "- 试算按 出发站/片区 × 15分钟/整小时 分组，"
        "不同骑行者少于 5 的组整组剔除，并返回保留/剔除行数；\n"
        "- 选定试算签发仅含 地点/时段/耗时 三列的 CSV；\n"
        "- 制包期间仍可换表；换表先于签发生效则旧试算作废需重做；\n"
        "- 签发失败不产生可下载包；每个数据日仅一份成功包，凭包号重取。"
    ),
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ----------------------------------------------------------------- handlers

@app.exception_handler(ApiError)
async def api_error_handler(_request: Request, exc: ApiError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "error": {
                "code": exc.code,
                "message": exc.message,
                **({"details": exc.details} if exc.details is not None else {}),
            }
        },
    )


@app.exception_handler(CsvValidationError)
async def csv_error_handler(_request: Request, exc: CsvValidationError) -> JSONResponse:
    return JSONResponse(
        status_code=400,
        content={
            "error": {
                "code": "CSV_INVALID",
                "message": "CSV 校验未通过，原数据表保持不变（整份替换为原子操作）。",
                "details": exc.errors,
            }
        },
    )


@app.exception_handler(RequestValidationError)
async def validation_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={
            "error": {
                "code": "REQUEST_VALIDATION_FAILED",
                "message": "请求参数校验失败。",
                "details": exc.errors(),
            }
        },
    )


@app.exception_handler(ValidationError)
async def pydantic_validation_handler(_request: Request, exc: ValidationError) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={
            "error": {
                "code": "REQUEST_VALIDATION_FAILED",
                "message": "请求参数校验失败。",
                "details": exc.errors(),
            }
        },
    )


# ----------------------------------------------------------------- helpers

def validate_date_path(date: str) -> str:
    if not DATE_RE.match(date):
        raise ApiError(400, "INVALID_DATE", f"日期必须是 YYYY-MM-DD 形式: {date!r}")
    try:
        date_cls.fromisoformat(date)
    except ValueError as exc:
        raise ApiError(400, "INVALID_DATE", f"非法日历日期: {date!r}") from exc
    return date


def dataset_public(ds: dict[str, Any]) -> dict[str, Any]:
    return {
        "date": ds["date"],
        "revision": ds["revision"],
        "row_count": ds["row_count"],
        "content_sha256": ds["content_sha256"],
        "source_filename": ds["source_filename"],
        "imported_at": ds["imported_at"],
        "raw_csv_url": f"/api/days/{ds['date']}/dataset",
    }


def trial_public(trial: dict[str, Any]) -> dict[str, Any]:
    dataset = db.get_dataset(trial["date"])
    current_revision = dataset["revision"] if dataset else None
    stale = bool(trial["stale"]) or (
        current_revision is not None and current_revision != trial["revision"]
    )
    return {
        "trial_id": trial["id"],
        "date": trial["date"],
        "revision": trial["revision"],
        "current_revision": current_revision,
        "stale": stale,
        "location_type": trial["location_type"],
        "bucket_minutes": trial["bucket_minutes"],
        "total_rows": trial["total_rows"],
        "retained_rows": trial["retained_rows"],
        "removed_rows": trial["removed_rows"],
        "groups": db.trial_groups(trial),
        "created_at": trial["created_at"],
        "issue_url": f"/api/trials/{trial['id']}/issue",
    }


def import_dataset(date: str, raw: bytes, filename: str | None) -> dict[str, Any]:
    if len(raw) == 0:
        raise ApiError(400, "EMPTY_CSV", "上传内容为空。")
    if len(raw) > config.MAX_CSV_BYTES:
        raise ApiError(
            413,
            "CSV_TOO_LARGE",
            f"CSV 超过大小上限 {config.MAX_CSV_BYTES} 字节。",
        )
    # 先完整解析校验；失败则任何现有表/文件都不动
    trips = parse_trips_csv(raw, date)
    sha256 = hashlib.sha256(raw).hexdigest()
    save_raw_dataset(date, raw)
    meta = db.replace_dataset(
        date=date,
        trips=trips,
        content_sha256=sha256,
        row_count=len(trips),
        source_filename=filename,
    )
    logger.info(
        "dataset %s replaced: revision=%d rows=%d sha=%s",
        date, meta["revision"], len(trips), sha256[:12],
    )
    return dataset_public(meta)


def create_issue_for_trial(trial_id: str, background: BackgroundTasks) -> dict[str, Any]:
    trial = db.get_trial(trial_id)
    if trial is None:
        raise ApiError(404, "TRIAL_NOT_FOUND", f"试算不存在: {trial_id}")

    dataset = db.get_dataset(trial["date"])
    current_revision = dataset["revision"] if dataset else None
    if dataset is None or current_revision != trial["revision"] or trial["stale"]:
        raise ApiError(
            409,
            "TRIAL_STALE",
            "该试算基于旧版行程表；同日换表已生效，旧试算须重做。"
            "请用最新数据重新调用 POST /api/trials 后再签发。",
            details={
                "trial_id": trial_id,
                "trial_revision": trial["revision"],
                "current_revision": current_revision,
            },
        )

    in_progress = db.get_packaging_issue(trial["date"])
    if in_progress is not None:
        raise ApiError(
            409,
            "ISSUE_IN_PROGRESS",
            f"数据日 {trial['date']} 已有正在制包的签发 {in_progress['package_id']}，请先轮询其结果。",
            details={"package_id": in_progress["package_id"],
                     "status_url": f"/api/issues/{in_progress['package_id']}"},
        )

    succeeded = db.get_succeeded_issue(trial["date"])
    if succeeded is not None:
        raise ApiError(
            409,
            "DAY_ALREADY_ISSUED",
            f"每个数据日只签发一份包；{trial['date']} 已有成功包 "
            f"{succeeded['package_id']}，请凭包号重取原件。",
            details={
                "package_id": succeeded["package_id"],
                "download_url": f"/api/packages/{succeeded['package_id']}/download",
            },
        )

    package_id = f"PKG-{trial['date'].replace('-', '')}-{uuid4().hex[:8].upper()}"
    try:
        issue = db.create_issue(
            package_id=package_id,
            trial_id=trial_id,
            date=trial["date"],
            revision=trial["revision"],
        )
    except sqlite3.IntegrityError as exc:
        # 并发下命中“同日唯一在制包/成功包”索引
        in_prog = db.get_packaging_issue(trial["date"])
        done = db.get_succeeded_issue(trial["date"])
        if done is not None:
            raise ApiError(
                409, "DAY_ALREADY_ISSUED",
                f"数据日 {trial['date']} 已存在成功包 {done['package_id']}。",
                details={"package_id": done["package_id"]},
            ) from exc
        if in_prog is not None:
            raise ApiError(
                409, "ISSUE_IN_PROGRESS",
                f"数据日 {trial['date']} 已有在制包 {in_prog['package_id']}。",
                details={"package_id": in_prog["package_id"]},
            ) from exc
        raise ApiError(409, "ISSUE_CONFLICT", "签发冲突，请重试。") from exc

    # 后台制包：响应先返回包号，客户端轮询状态；期间换表接口不受阻
    background.add_task(run_packaging, package_id, config.PACKAGING_DELAY_SECONDS)
    logger.info("issue accepted: %s for trial %s", package_id, trial_id)
    return issue_public_dict(issue)  # type: ignore[arg-type]


# ----------------------------------------------------------------- meta

@app.get("/health", tags=["meta"])
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "bike-trial-supply-api",
        "version": config.API_VERSION,
        "time": db.now_iso(),
    }


@app.get("/", tags=["meta"])
def root() -> dict[str, Any]:
    return {
        "service": config.API_TITLE,
        "version": config.API_VERSION,
        "docs": "/docs",
        "health": "/health",
        "endpoints": {
            "import_or_replace_csv_raw": "PUT /api/days/{date}/dataset (text/csv body)",
            "import_or_replace_csv_upload": "POST /api/days/{date}/dataset/upload (multipart file)",
            "get_dataset_meta": "GET /api/days/{date}",
            "get_raw_dataset_csv": "GET /api/days/{date}/dataset",
            "reset_day_demo": "DELETE /api/days/{date}",
            "create_trial": "POST /api/trials",
            "get_trial": "GET /api/trials/{trial_id}",
            "list_day_trials": "GET /api/days/{date}/trials",
            "issue_trial": "POST /api/trials/{trial_id}/issue",
            "issue_by_body": "POST /api/issues",
            "get_issue_status": "GET /api/issues/{package_id}",
            "get_package_meta": "GET /api/packages/{package_id}",
            "download_package": "GET /api/packages/{package_id}/download",
            "list_day_issues": "GET /api/days/{date}/issues",
        },
    }


# ----------------------------------------------------------------- datasets

@app.put("/api/days/{date}/dataset", tags=["dataset"], status_code=201)
async def put_dataset_raw(date: str, request: Request) -> dict[str, Any]:
    """导入或整份替换单个 UTC 日的行程 CSV（请求体即 CSV 文本）。"""
    validate_date_path(date)
    raw = await request.body()
    return import_dataset(date, raw, filename=None)


@app.post("/api/days/{date}/dataset/upload", tags=["dataset"], status_code=201)
async def post_dataset_upload(
    date: str, file: UploadFile = File(..., description="行程 CSV 文件")
) -> dict[str, Any]:
    """导入或整份替换单个 UTC 日的行程 CSV（multipart 上传）。"""
    validate_date_path(date)
    raw = await file.read()
    return import_dataset(date, raw, filename=file.filename)


@app.get("/api/days/{date}", tags=["dataset"])
def get_day(date: str) -> dict[str, Any]:
    validate_date_path(date)
    ds = db.get_dataset(date)
    if ds is None:
        raise ApiError(404, "DATASET_NOT_FOUND", f"数据日 {date} 尚未导入行程 CSV。")
    trials = db.list_trials(date)
    issues = db.list_issues(date)
    return {
        **dataset_public(ds),
        "trial_count": len(trials),
        "issue_count": len(issues),
        "succeeded_package": next(
            (issue_public_dict(i) for i in issues if i["status"] == "succeeded"), None
        ),
    }


@app.get("/api/days/{date}/dataset", tags=["dataset"])
def get_raw_dataset(date: str) -> Response:
    """取回该日当前生效的原始 CSV（整份替换后的最新表）。"""
    validate_date_path(date)
    ds = db.get_dataset(date)
    if ds is None:
        raise ApiError(404, "DATASET_NOT_FOUND", f"数据日 {date} 尚未导入行程 CSV。")
    path = config.DATASETS_DIR / f"{date}.csv"
    if not path.exists():
        raise ApiError(404, "RAW_CSV_MISSING", "原始 CSV 文件缺失。")
    data = path.read_bytes()
    return Response(
        content=data,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'inline; filename="trips_{date}.csv"'},
    )


@app.delete("/api/days/{date}", tags=["dataset"])
def reset_day(date: str) -> dict[str, Any]:
    """演示/维护用：清除某 UTC 日的表、试算、签发记录与包文件。"""
    validate_date_path(date)
    issues = db.list_issues(date)
    removed_files: list[str] = []
    for issue in issues:
        if issue["file_name"]:
            p = config.PACKAGES_DIR / issue["file_name"]
            try:
                if p.exists():
                    p.unlink()
                    removed_files.append(p.name)
            except OSError:
                logger.warning("could not remove package file %s", p)
    raw = config.DATASETS_DIR / f"{date}.csv"
    if raw.exists():
        raw.unlink()
        removed_files.append(raw.name)
    counts = db.delete_day(date)
    return {"date": date, "deleted": counts, "removed_files": removed_files}


# ----------------------------------------------------------------- trials

@app.post("/api/trials", tags=["trial"], status_code=201)
def create_trial(body: TrialCreate) -> dict[str, Any]:
    date = body.date.isoformat()
    ds = db.get_dataset(date)
    if ds is None:
        raise ApiError(
            404,
            "DATASET_NOT_FOUND",
            f"数据日 {date} 尚无行程表，请先 PUT/POST 导入 CSV。",
        )
    trips = db.list_trips(date)
    result = compute_trial(trips, body.location_type, body.bucket_minutes)
    trial_id = f"T-{uuid4().hex[:16].upper()}"
    db.create_trial(
        trial_id=trial_id,
        date=date,
        revision=ds["revision"],
        location_type=body.location_type,
        bucket_minutes=body.bucket_minutes,
        result=result,
    )
    logger.info(
        "trial %s created on %s rev=%d %s/%dm total=%d retained=%d removed=%d",
        trial_id, date, ds["revision"], body.location_type, body.bucket_minutes,
        result["total_rows"], result["retained_rows"], result["removed_rows"],
    )
    return trial_public(db.get_trial(trial_id))  # type: ignore[arg-type]


@app.get("/api/trials/{trial_id}", tags=["trial"])
def get_trial(trial_id: str) -> dict[str, Any]:
    trial = db.get_trial(trial_id)
    if trial is None:
        raise ApiError(404, "TRIAL_NOT_FOUND", f"试算不存在: {trial_id}")
    return trial_public(trial)


@app.get("/api/days/{date}/trials", tags=["trial"])
def list_day_trials(date: str) -> dict[str, Any]:
    validate_date_path(date)
    trials = db.list_trials(date)
    return {"date": date, "count": len(trials), "trials": [trial_public(t) for t in trials]}


# ----------------------------------------------------------------- issues

@app.post("/api/trials/{trial_id}/issue", tags=["issue"], status_code=202)
def issue_trial(trial_id: str, background: BackgroundTasks) -> dict[str, Any]:
    """选定一次试算签发 CSV：立即返回包号，后台制包，轮询 GET /api/issues/{id}。"""
    return create_issue_for_trial(trial_id, background)


@app.post("/api/issues", tags=["issue"], status_code=202)
def issue_by_body(body: IssueCreate, background: BackgroundTasks) -> dict[str, Any]:
    """等价于 POST /api/trials/{trial_id}/issue（请求体传 trial_id）。"""
    return create_issue_for_trial(body.trial_id, background)


@app.get("/api/issues/{package_id}", tags=["issue"])
def get_issue_status(package_id: str) -> dict[str, Any]:
    issue = db.get_issue(package_id)
    if issue is None:
        raise ApiError(404, "PACKAGE_NOT_FOUND", f"包号不存在: {package_id}")
    return issue_public_dict(issue)


@app.get("/api/packages/{package_id}", tags=["issue"])
def get_package_meta(package_id: str) -> dict[str, Any]:
    """凭包号查原件元数据（与 /api/issues/{package_id} 同源）。"""
    issue = db.get_issue(package_id)
    if issue is None:
        raise ApiError(404, "PACKAGE_NOT_FOUND", f"包号不存在: {package_id}")
    return issue_public_dict(issue)


@app.get("/api/packages/{package_id}/download", tags=["issue"])
def download_package(package_id: str) -> Response:
    """凭包号重取签发原件（三列 CSV）。

    packaging -> 409 提示未完成；failed/不存在 -> 404（签发失败没有新包可下载）；
    succeeded 但文件丢失 -> 404。
    """
    issue = db.get_issue(package_id)
    if issue is None:
        raise ApiError(404, "PACKAGE_NOT_FOUND", f"包号不存在: {package_id}")
    if issue["status"] == "packaging":
        raise ApiError(
            409,
            "PACKAGE_NOT_READY",
            f"包 {package_id} 仍在制包中，请稍后轮询状态。",
            details={"status_url": f"/api/issues/{package_id}"},
        )
    if issue["status"] == "failed":
        raise ApiError(
            404,
            "ISSUE_FAILED_NO_PACKAGE",
            f"包 {package_id} 签发失败（{issue['failure_code']}），没有可下载的新包。",
            details={
                "failure_code": issue["failure_code"],
                "failure_message": issue["failure_message"],
            },
        )

    file_name = issue["file_name"] or f"{package_id}.csv"
    path = config.PACKAGES_DIR / file_name
    if not path.exists():
        raise ApiError(
            404, "PACKAGE_FILE_MISSING",
            f"包 {package_id} 记录为成功但原件文件缺失。",
        )
    data = path.read_bytes()
    return Response(
        content=data,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{package_id}.csv"',
            "X-Package-Id": package_id,
            "X-Content-Sha256": issue["content_sha256"] or "",
        },
    )


@app.get("/api/days/{date}/issues", tags=["issue"])
def list_day_issues(date: str) -> dict[str, Any]:
    validate_date_path(date)
    issues = db.list_issues(date)
    return {
        "date": date,
        "count": len(issues),
        "issues": [issue_public_dict(i) for i in issues],
    }
