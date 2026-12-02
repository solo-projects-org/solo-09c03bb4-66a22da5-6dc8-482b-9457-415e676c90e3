"""运行配置：所有路径与制包延迟均可通过环境变量覆盖。"""

from __future__ import annotations

import os
from pathlib import Path


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


# 数据根目录：容器内由 Dockerfile/Compose 设为 /data；本地默认为仓库下 ./data
DATA_DIR: Path = Path(os.environ.get("DATA_DIR", str(Path.cwd() / "data")))
DATASETS_DIR: Path = DATA_DIR / "datasets"
PACKAGES_DIR: Path = DATA_DIR / "packages"
DB_PATH: Path = DATA_DIR / "app.db"

# 制包（后台打包）耗时窗口，秒。设为 0 时立即完成；演示/Compose 默认留出口子，
# 让“制包期间换表”可以稳定复现。
PACKAGING_DELAY_SECONDS: float = _env_float("PACKAGING_DELAY_SECONDS", 0.5)

# 单个上传 CSV 的最大字节数（默认 100MB）
MAX_CSV_BYTES: int = _env_int("MAX_CSV_BYTES", 100 * 1024 * 1024)

API_TITLE = "共享单车骑行耗时 · 供数与签发 API"
API_VERSION = "1.0.0"


def ensure_dirs() -> None:
    """启动时确保数据目录存在。"""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    DATASETS_DIR.mkdir(parents=True, exist_ok=True)
    PACKAGES_DIR.mkdir(parents=True, exist_ok=True)
