from __future__ import annotations

import argparse
import asyncio
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import partial
from typing import Any

from .db import pool
from .schemas import BulkTestStartRequest, BulkTestTargetsRequest
from .tools.bulk_test_rate_limited_accounts import (
    _create_backup,
    _error_bucket,
    _filters_sql,
    _get_admin_key,
    _load_targets,
    _remaining_counts,
    _target_date_counts,
    test_one,
)

_job_lock = asyncio.Lock()
_current_job: dict[str, Any] | None = None
_current_task: asyncio.Task | None = None
_last_targets: dict[str, Any] = {
    "target_count": 0,
    "date_counts": [],
    "items": [],
    "params": {},
    "loaded_at": None,
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def _request_to_args(req: BulkTestTargetsRequest | BulkTestStartRequest) -> argparse.Namespace:
    return argparse.Namespace(
        until_date=req.until_date,
        timezone=req.timezone,
        model=getattr(req, "model", "gpt-5.5"),
        mode=getattr(req, "mode", "default"),
        prompt=getattr(req, "prompt", ""),
        concurrency=getattr(req, "concurrency", 10),
        timeout=getattr(req, "timeout", 240),
        limit=req.limit,
        dry_run=False,
        no_backup=getattr(req, "no_backup", True),
        platform=req.platform,
        account_type=req.account_type,
        include_deleted=req.include_deleted,
        database_url="",
        sub2api_base_url=getattr(req, "sub2api_base_url", None) or os.getenv("SUB2API_ADMIN_BASE_URL", os.getenv("SUB2API_BASE_URL", "http://sub2api:8080")),
        admin_api_key=getattr(req, "admin_api_key", None) or os.getenv("SUB2API_ADMIN_API_KEY", ""),
    )


def _target_to_dict(target: Any) -> dict[str, Any]:
    return {
        "id": target.id,
        "name": target.name,
        "platform": target.platform,
        "account_type": target.account_type,
        "status": target.status,
        "schedulable": target.schedulable,
        "limited_at_local": target.limited_at_local,
        "reset_at_local": target.reset_at_local,
    }


def _public_job(job: dict[str, Any] | None = None) -> dict[str, Any]:
    if job is None:
        job = _current_job
    if not job:
        return {
            "id": None,
            "state": "idle",
            "message": "暂无任务",
            "started_at": None,
            "finished_at": None,
            "elapsed_seconds": 0,
            "params": {},
            "backup_table": None,
            "target_count": 0,
            "date_counts": [],
            "completed": 0,
            "success_count": 0,
            "failure_count": 0,
            "remaining_rate_limited_count": None,
            "remaining_date_counts": [],
            "failure_buckets": {},
            "failed_accounts": [],
            "recent_results": [],
        }
    started = job.get("started_at")
    finished = job.get("finished_at")
    elapsed_to = finished or _now()
    elapsed = (elapsed_to - started).total_seconds() if started else 0
    return {
        "id": job.get("id"),
        "state": job.get("state", "idle"),
        "message": job.get("message", ""),
        "started_at": _iso(started),
        "finished_at": _iso(finished),
        "elapsed_seconds": round(elapsed, 3),
        "params": job.get("params", {}),
        "backup_table": job.get("backup_table"),
        "target_count": job.get("target_count", 0),
        "date_counts": job.get("date_counts", []),
        "completed": job.get("completed", 0),
        "success_count": job.get("success_count", 0),
        "failure_count": job.get("failure_count", 0),
        "remaining_rate_limited_count": job.get("remaining_rate_limited_count"),
        "remaining_date_counts": job.get("remaining_date_counts", []),
        "failure_buckets": job.get("failure_buckets", {}),
        "failed_accounts": job.get("failed_accounts", []),
        "recent_results": job.get("recent_results", []),
    }


def get_status() -> dict[str, Any]:
    return _public_job()


def get_last_targets() -> dict[str, Any]:
    return _last_targets


async def list_targets(req: BulkTestTargetsRequest) -> dict[str, Any]:
    global _last_targets
    args = _request_to_args(req)
    async with pool().acquire() as conn:
        where_sql, params = _filters_sql(args)
        targets = await _load_targets(conn, args, where_sql, params)
    data = {
        "target_count": len(targets),
        "date_counts": _target_date_counts(targets),
        "items": [_target_to_dict(t) for t in targets],
        "params": {
            "until_date": req.until_date.isoformat(),
            "timezone": req.timezone,
            "limit": req.limit,
            "platform": req.platform,
            "account_type": req.account_type,
            "include_deleted": req.include_deleted,
        },
        "loaded_at": _iso(_now()),
    }
    _last_targets = data
    return data


async def start(req: BulkTestStartRequest) -> dict[str, Any]:
    global _current_job, _current_task
    async with _job_lock:
        if _current_task is not None and not _current_task.done():
            raise RuntimeError("已有批量测试任务正在运行，请等待完成")
        args = _request_to_args(req)
        job_id = uuid.uuid4().hex[:12]
        _current_job = {
            "id": job_id,
            "state": "starting",
            "message": "任务已创建",
            "started_at": _now(),
            "finished_at": None,
            "params": {
                "until_date": req.until_date.isoformat(),
                "timezone": req.timezone,
                "model": req.model,
                "mode": req.mode,
                "concurrency": req.concurrency,
                "timeout": req.timeout,
                "limit": req.limit,
                "no_backup": req.no_backup,
                "platform": req.platform,
                "account_type": req.account_type,
                "include_deleted": req.include_deleted,
                "sub2api_base_url": args.sub2api_base_url,
            },
            "backup_table": None,
            "target_count": 0,
            "date_counts": [],
            "completed": 0,
            "success_count": 0,
            "failure_count": 0,
            "remaining_rate_limited_count": None,
            "remaining_date_counts": [],
            "failure_buckets": {},
            "failed_accounts": [],
            "recent_results": [],
        }
        _current_task = asyncio.create_task(_run_job(_current_job, args))
        return _public_job(_current_job)


async def _run_job(job: dict[str, Any], args: argparse.Namespace) -> None:
    target_ids: list[int] = []
    try:
        job["state"] = "preparing"
        job["message"] = "正在筛选目标账号"
        async with pool().acquire() as conn:
            admin_key = await _get_admin_key(conn, args.admin_api_key)
            where_sql, params = _filters_sql(args)
            backup_table = await _create_backup(conn, args, where_sql, params)
            targets = await _load_targets(conn, args, where_sql, params)
        target_ids = [target.id for target in targets]
        date_counts = _target_date_counts(targets)
        job.update({"backup_table": backup_table, "target_count": len(targets), "date_counts": date_counts, "message": f"已找到 {len(targets)} 个目标账号"})
        if not targets:
            job["state"] = "completed"
            job["finished_at"] = _now()
            return

        job["state"] = "running"
        job["message"] = "正在调用 Sub2API 测试连接接口"
        loop = asyncio.get_running_loop()
        started = time.time()
        with ThreadPoolExecutor(max_workers=args.concurrency) as executor:
            tasks = [
                loop.run_in_executor(
                    executor,
                    partial(
                        test_one,
                        target,
                        base_url=args.sub2api_base_url,
                        admin_key=admin_key,
                        model=args.model,
                        mode=args.mode,
                        prompt=args.prompt,
                        timeout=args.timeout,
                        output_dir=None,
                    ),
                )
                for target in targets
            ]
            for task in asyncio.as_completed(tasks):
                result = await task
                row = result.to_dict()
                job["completed"] += 1
                if row.get("ok"):
                    job["success_count"] += 1
                else:
                    job["failure_count"] += 1
                    bucket = _error_bucket(str(row.get("error") or ""))
                    buckets = job["failure_buckets"]
                    buckets[bucket] = buckets.get(bucket, 0) + 1
                    job["failed_accounts"].append(row)
                job["recent_results"].append(row)
                job["recent_results"] = job["recent_results"][-200:]
                job["message"] = f"进度 {job['completed']}/{job['target_count']}，成功 {job['success_count']}，失败 {job['failure_count']}"
        async with pool().acquire() as conn:
            remaining_total, remaining_counts = await _remaining_counts(conn, job.get("backup_table"), target_ids, args.timezone)
        job["remaining_rate_limited_count"] = remaining_total
        job["remaining_date_counts"] = remaining_counts
        job["state"] = "completed"
        job["message"] = f"完成：总数 {job['target_count']}，成功 {job['success_count']}，失败 {job['failure_count']}，仍限流 {remaining_total}，耗时 {round(time.time() - started, 1)}s"
    except Exception as exc:  # noqa: BLE001 - keep UI-visible failure state
        job["state"] = "failed"
        job["message"] = f"任务失败：{type(exc).__name__}: {exc}"
    finally:
        job["finished_at"] = job.get("finished_at") or _now()
