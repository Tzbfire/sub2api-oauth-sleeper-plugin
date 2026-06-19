from __future__ import annotations

from datetime import date, datetime
from pydantic import BaseModel, Field


class PageMeta(BaseModel):
    total: int
    page: int
    page_size: int
    total_pages: int


class SleeperEvent(BaseModel):
    id: int | None = None
    account_id: int
    account_name: str | None = None
    platform: str
    window_name: str
    utilization_percent: float
    threshold_percent: float
    reset_at: datetime
    previous_rate_limit_reset_at: datetime | None = None
    created_at: datetime | None = None


class SleeperEventPage(BaseModel):
    items: list[SleeperEvent]
    meta: PageMeta


class SettingsOut(BaseModel):
    enabled: bool
    threshold_percent: float
    scan_interval_seconds: int
    max_sleep_per_scan: int = 3
    include_openai: bool
    include_anthropic: bool
    last_scan_at: datetime | None = None
    last_scan_scanned: int = 0
    last_scan_triggered: int = 0


class SettingsUpdate(BaseModel):
    enabled: bool
    threshold_percent: float = Field(gt=0, le=100)
    scan_interval_seconds: int = Field(ge=15, le=3600)
    max_sleep_per_scan: int = Field(ge=0, le=100)
    include_openai: bool = True
    include_anthropic: bool = True


class ScanResult(BaseModel):
    scanned: int
    triggered: int
    events: list[SleeperEvent]




class BulkTestTargetsRequest(BaseModel):
    until_date: date
    timezone: str = Field(default="Asia/Shanghai", min_length=1, max_length=64)
    limit: int = Field(default=200, ge=0, le=100000)
    platform: str = Field(default="openai", min_length=1, max_length=100)
    account_type: str = Field(default="oauth", min_length=1, max_length=50)
    include_deleted: bool = False


class BulkTestStartRequest(BulkTestTargetsRequest):
    model: str = Field(default="gpt-5.5", min_length=1, max_length=100)
    mode: str = Field(default="default", pattern="^(default|compact)$")
    prompt: str = Field(default="", max_length=4000)
    concurrency: int = Field(default=10, ge=1, le=50)
    timeout: int = Field(default=240, ge=10, le=900)
    no_backup: bool = False
    sub2api_base_url: str | None = Field(default=None, max_length=500)
    admin_api_key: str | None = Field(default=None, max_length=500)


class StatusOut(BaseModel):
    enabled: bool
    threshold_percent: float
    scan_interval_seconds: int
    max_sleep_per_scan: int = 3
    include_openai: bool
    include_anthropic: bool
    last_scan_at: datetime | None = None
    last_scan_scanned: int = 0
    last_scan_triggered: int = 0
    sleeping_count: int = 0
    sleeping_accounts: list[SleeperEvent]
