"""请求/响应模型。"""

from __future__ import annotations

from datetime import date as date_type
from typing import Literal

from pydantic import BaseModel, Field


class TrialCreate(BaseModel):
    date: date_type = Field(
        ..., description="UTC 数据日，YYYY-MM-DD"
    )
    location_type: Literal["station", "district"] = Field(
        ..., description="地点口径：station=出发站，district=所属片区"
    )
    bucket_minutes: Literal[15, 60] = Field(
        ..., description="时段粒度：15 分钟或整小时"
    )


class IssueCreate(BaseModel):
    trial_id: str = Field(..., description="要签发的试算编号")
