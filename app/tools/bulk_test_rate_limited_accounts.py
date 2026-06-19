from __future__ import annotations

import argparse
import asyncio
import concurrent.futures as futures
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import asyncpg
from dotenv import load_dotenv


@dataclass(frozen=True)
class TargetAccount:
    id: int
    name: str
    platform: str
    account_type: str
    status: str
    schedulable: bool
    limited_at_local: str
    reset_at_local: str


@dataclass
class TestResult:
    account_id: int
    name: str
    platform: str
    account_type: str
    status: str
    schedulable: bool
    limited_at_local: str
    reset_at_local: str
    model: str
    ok: bool
    http_status: int | None
    event_types: list[str]
    content_preview: str
    error: str
    elapsed_seconds: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "account_id": self.account_id,
            "name": self.name,
            "platform": self.platform,
            "account_type": self.account_type,
            "status": self.status,
            "schedulable": self.schedulable,
            "limited_at_local": self.limited_at_local,
            "reset_at_local": self.reset_at_local,
            "model": self.model,
            "ok": self.ok,
            "http_status": self.http_status,
            "event_types": self.event_types,
            "content_preview": self.content_preview,
            "error": self.error,
            "elapsed_seconds": round(self.elapsed_seconds, 3),
        }


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _safe_ident(value: str) -> str:
    value = re.sub(r"[^a-zA-Z0-9_]+", "_", value).strip("_").lower()
    if not value:
        value = "bulk_test_backup"
    if value[0].isdigit():
        value = "t_" + value
    return value[:63]


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")


def _parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("日期必须是 YYYY-MM-DD，例如 2026-06-17") from exc


def _platforms_arg(value: str) -> list[str]:
    value = value.strip()
    if not value or value.lower() in {"all", "*"}:
        return []
    return [part.strip().lower() for part in value.split(",") if part.strip()]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "批量调用 Sub2API 管理端账号测试接口，测试指定日期及以前仍在限流中的账号；"
            "测试成功后由 Sub2API 后端自动清除该账号 rate_limited_at/rate_limit_reset_at。"
        )
    )
    parser.add_argument("--until-date", type=_parse_date, required=True, help="包含该日期及以前的限流账号，格式 YYYY-MM-DD")
    parser.add_argument("--timezone", default=_env("BULK_TEST_TIMEZONE", "Asia/Shanghai"), help="统计 rate_limited_at 日期使用的时区")
    parser.add_argument("--model", default=_env("BULK_TEST_MODEL", _env("VERIFY_MODEL", "gpt-5.5")), help="测试模型，默认 gpt-5.5")
    parser.add_argument("--mode", default=_env("BULK_TEST_MODE", "default"), choices=["default", "compact"], help="OpenAI 测试模式")
    parser.add_argument("--prompt", default=_env("BULK_TEST_PROMPT", ""), help="图片模型等需要时使用的测试 prompt")
    parser.add_argument("--concurrency", type=int, default=int(_env("BULK_TEST_CONCURRENCY", "10") or "10"), help="并发数，默认 10")
    parser.add_argument("--timeout", type=int, default=int(_env("BULK_TEST_TIMEOUT_SECONDS", "240") or "240"), help="单账号请求超时秒数")
    parser.add_argument("--limit", type=int, default=0, help="最多测试多少个账号；0 表示不限")
    parser.add_argument("--dry-run", action="store_true", help="只列出目标并写 targets/run 文件，不创建备份表、不实际调用测试接口")
    parser.add_argument("--no-backup", action="store_true", help="不创建备份表；不建议在真实库使用")
    parser.add_argument("--platform", default=_env("BULK_TEST_PLATFORM", "openai"), help="平台过滤，逗号分隔；all 表示不过滤，默认 openai")
    parser.add_argument("--account-type", default=_env("BULK_TEST_ACCOUNT_TYPE", "oauth"), help="账号类型过滤；all 表示不过滤，默认 oauth")
    parser.add_argument("--include-deleted", action="store_true", help="包含 deleted_at 非空账号；默认不包含")
    parser.add_argument("--database-url", default=_env("DATABASE_URL"), help="PostgreSQL DATABASE_URL；默认读取 .env/DATABASE_URL")
    parser.add_argument(
        "--sub2api-base-url",
        default=_env("SUB2API_ADMIN_BASE_URL", _env("SUB2API_BASE_URL", "http://sub2api:8080")),
        help="Sub2API 管理接口 base URL；容器内默认 http://sub2api:8080，宿主机可用 http://127.0.0.1:8080",
    )
    parser.add_argument("--admin-api-key", default=_env("SUB2API_ADMIN_API_KEY"), help="Sub2API admin API key；为空则从 settings.admin_api_key 读取")
    parser.add_argument(
        "--output-dir",
        default=_env("BULK_TEST_OUTPUT_DIR", "bulk-test-results"),
        help="结果输出目录，默认 bulk-test-results/<运行时间>",
    )
    parser.add_argument("--progress-every", type=int, default=25, help="每多少个账号输出一次进度")
    return parser


async def _get_admin_key(conn: asyncpg.Connection, explicit_key: str) -> str:
    if explicit_key:
        return explicit_key
    value = await conn.fetchval("SELECT value FROM settings WHERE key='admin_api_key' LIMIT 1")
    if not value:
        raise RuntimeError("未提供 --admin-api-key，且数据库 settings.admin_api_key 为空")
    return str(value).strip()


def _filters_sql(args: argparse.Namespace) -> tuple[str, list[Any]]:
    params: list[Any] = [args.timezone, args.until_date]
    clauses = [
        "rate_limited_at IS NOT NULL",
        "rate_limit_reset_at > NOW()",
        "(rate_limited_at AT TIME ZONE $1)::date <= $2::date",
    ]
    if not args.include_deleted:
        clauses.append("deleted_at IS NULL")

    platforms = _platforms_arg(args.platform)
    if platforms:
        params.append(platforms)
        clauses.append(f"platform = ANY(${len(params)}::text[])")

    account_type = args.account_type.strip().lower()
    if account_type and account_type not in {"all", "*"}:
        params.append(account_type)
        clauses.append(f"type = ${len(params)}")

    return " AND ".join(clauses), params


async def _create_backup(conn: asyncpg.Connection, args: argparse.Namespace, where_sql: str, params: list[Any]) -> str | None:
    if args.no_backup:
        return None
    table = _safe_ident(f"plugin_bulk_test_rl_le_{args.until_date.isoformat()}_{_utc_stamp()}")
    backup_params = list(params)
    limit_sql = ""
    if args.limit and args.limit > 0:
        backup_params.append(args.limit)
        limit_sql = f"LIMIT ${len(backup_params)}"
    sql = f"""
        CREATE TABLE {table} AS
        SELECT id, name, platform, type, status, schedulable,
               rate_limited_at, rate_limit_reset_at, overload_until,
               temp_unschedulable_until, extra, updated_at,
               NOW() AS backup_created_at
        FROM accounts
        WHERE {where_sql}
        ORDER BY rate_limited_at, id
        {limit_sql}
    """
    await conn.execute(sql, *backup_params)
    return table


async def _load_targets(conn: asyncpg.Connection, args: argparse.Namespace, where_sql: str, params: list[Any]) -> list[TargetAccount]:
    limit_sql = ""
    if args.limit and args.limit > 0:
        params = [*params, args.limit]
        limit_sql = f"LIMIT ${len(params)}"
    rows = await conn.fetch(
        f"""
        SELECT id, name, platform, type, status, schedulable,
               (rate_limited_at AT TIME ZONE $1)::text AS limited_at_local,
               (rate_limit_reset_at AT TIME ZONE $1)::text AS reset_at_local
        FROM accounts
        WHERE {where_sql}
        ORDER BY rate_limited_at, id
        {limit_sql}
        """,
        *params,
    )
    return [
        TargetAccount(
            id=int(r["id"]),
            name=str(r["name"] or ""),
            platform=str(r["platform"] or ""),
            account_type=str(r["type"] or ""),
            status=str(r["status"] or ""),
            schedulable=bool(r["schedulable"]),
            limited_at_local=str(r["limited_at_local"] or ""),
            reset_at_local=str(r["reset_at_local"] or ""),
        )
        for r in rows
    ]


async def _date_counts(conn: asyncpg.Connection, args: argparse.Namespace, where_sql: str, params: list[Any]) -> list[dict[str, Any]]:
    rows = await conn.fetch(
        f"""
        SELECT (rate_limited_at AT TIME ZONE $1)::date AS limit_date, COUNT(*) AS cnt
        FROM accounts
        WHERE {where_sql}
        GROUP BY 1
        ORDER BY 1
        """,
        *params,
    )
    return [{"limit_date": str(r["limit_date"]), "count": int(r["cnt"])} for r in rows]


def _target_date_counts(targets: list[TargetAccount]) -> list[dict[str, Any]]:
    counts: dict[str, int] = {}
    for target in targets:
        key = target.limited_at_local[:10] if target.limited_at_local else "unknown"
        counts[key] = counts.get(key, 0) + 1
    return [{"limit_date": key, "count": counts[key]} for key in sorted(counts)]


async def _remaining_counts(conn: asyncpg.Connection, backup_table: str | None, target_ids: list[int], tz: str) -> tuple[int, list[dict[str, Any]]]:
    if not target_ids:
        return 0, []
    if backup_table:
        rows = await conn.fetch(
            f"""
            SELECT (b.rate_limited_at AT TIME ZONE $1)::date AS original_limit_date, COUNT(*) AS cnt
            FROM accounts a
            JOIN {backup_table} b USING(id)
            WHERE a.deleted_at IS NULL
              AND a.rate_limited_at IS NOT NULL
              AND a.rate_limit_reset_at > NOW()
            GROUP BY 1
            ORDER BY 1
            """,
            tz,
        )
        total = sum(int(r["cnt"]) for r in rows)
    else:
        rows = await conn.fetch(
            """
            SELECT (rate_limited_at AT TIME ZONE $1)::date AS original_limit_date, COUNT(*) AS cnt
            FROM accounts
            WHERE id = ANY($2::bigint[])
              AND deleted_at IS NULL
              AND rate_limited_at IS NOT NULL
              AND rate_limit_reset_at > NOW()
            GROUP BY 1
            ORDER BY 1
            """,
            tz,
            target_ids,
        )
        total = sum(int(r["cnt"]) for r in rows)
    return total, [{"original_limit_date": str(r["original_limit_date"]), "count": int(r["cnt"])} for r in rows]


def _parse_sse_line(line: str) -> dict[str, Any] | None:
    if not line.startswith("data: "):
        return None
    payload = line[6:].strip()
    if not payload:
        return None
    try:
        value = json.loads(payload)
        return value if isinstance(value, dict) else None
    except json.JSONDecodeError:
        return None


def test_one(account: TargetAccount, *, base_url: str, admin_key: str, model: str, mode: str, prompt: str, timeout: int, output_dir: Path | None) -> TestResult:
    started = time.time()
    url = f"{base_url.rstrip('/')}/api/v1/admin/accounts/{account.id}/test"
    payload = json.dumps({"model_id": model, "prompt": prompt, "mode": mode}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={
            "x-api-key": admin_key,
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        },
    )
    raw_lines: list[str] = []
    event_types: list[str] = []
    content: list[str] = []
    ok = False
    error = ""
    http_status: int | None = None
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            http_status = resp.status
            for bline in resp:
                line = bline.decode("utf-8", errors="replace").rstrip("\r\n")
                if line:
                    raw_lines.append(line)
                event = _parse_sse_line(line)
                if not event:
                    continue
                event_type = str(event.get("type") or "")
                if event_type:
                    event_types.append(event_type)
                if event_type == "content":
                    content.append(str(event.get("text") or ""))
                elif event_type == "test_complete":
                    ok = bool(event.get("success"))
                    if not ok and not error:
                        error = json.dumps(event, ensure_ascii=False)
                elif event_type in {"error", "test_error"}:
                    error = str(event.get("error") or event.get("message") or json.dumps(event, ensure_ascii=False))
            if not ok and not error:
                error = "stream ended without test_complete success=true"
    except urllib.error.HTTPError as exc:
        http_status = exc.code
        body = exc.read().decode("utf-8", errors="replace")[:4000]
        error = f"HTTPError {exc.code}: {body}"
        raw_lines.append(error)
    except Exception as exc:  # noqa: BLE001 - command-line tool should record all account-level failures
        error = f"{type(exc).__name__}: {exc}"
        raw_lines.append(error)

    result = TestResult(
        account_id=account.id,
        name=account.name,
        platform=account.platform,
        account_type=account.account_type,
        status=account.status,
        schedulable=account.schedulable,
        limited_at_local=account.limited_at_local,
        reset_at_local=account.reset_at_local,
        model=model,
        ok=ok,
        http_status=http_status,
        event_types=event_types,
        content_preview="".join(content)[:300],
        error=error[:2000],
        elapsed_seconds=time.time() - started,
    )
    if output_dir is not None:
        (output_dir / "per-account").mkdir(parents=True, exist_ok=True)
        (output_dir / "per-account" / f"{account.id}.json").write_text(json.dumps(result.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        (output_dir / "per-account" / f"{account.id}.sse.txt").write_text("\n".join(raw_lines[:300]), encoding="utf-8")
    return result


def _print_date_counts(counts: list[dict[str, Any]]) -> None:
    if not counts:
        print("目标日期分布：无")
        return
    print("目标日期分布：")
    for item in counts:
        print(f"  {item['limit_date']}: {item['count']}")


def _error_bucket(error: str) -> str:
    lower = error.lower()
    if "token_invalidated" in lower or "token has been invalidated" in lower:
        return "401 token_invalidated"
    if "token_expired" in lower or "authentication token is expired" in lower:
        return "401 token_expired"
    if "tls: unrecognized name" in lower:
        return "tls: unrecognized name"
    if "httperror 401" in lower or "api returned 401" in lower:
        return "401 other"
    return error[:160] or "unknown"


async def main_async(argv: list[str] | None = None) -> int:
    load_dotenv()
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.database_url:
        parser.error("缺少 DATABASE_URL，请配置 .env 或传入 --database-url")
    if args.concurrency <= 0:
        parser.error("--concurrency 必须大于 0")

    run_stamp = _utc_stamp()
    output_root = Path(args.output_dir)
    if output_root.name == "bulk-test-results":
        output_dir = output_root / run_stamp
    else:
        output_dir = output_root
    output_dir.mkdir(parents=True, exist_ok=True)

    conn = await asyncpg.connect(args.database_url)
    try:
        admin_key = await _get_admin_key(conn, args.admin_api_key)
        where_sql, params = _filters_sql(args)
        backup_table = None if args.dry_run else await _create_backup(conn, args, where_sql, params)
        targets = await _load_targets(conn, args, where_sql, params)
        counts = _target_date_counts(targets)
    finally:
        await conn.close()

    (output_dir / "targets.json").write_text(json.dumps([target.__dict__ for target in targets], ensure_ascii=False, indent=2), encoding="utf-8")
    meta = {
        "started_at_utc": datetime.now(timezone.utc).isoformat(),
        "until_date": args.until_date.isoformat(),
        "timezone": args.timezone,
        "model": args.model,
        "mode": args.mode,
        "concurrency": args.concurrency,
        "timeout": args.timeout,
        "platform": args.platform,
        "account_type": args.account_type,
        "sub2api_base_url": args.sub2api_base_url,
        "backup_table": backup_table,
        "target_count": len(targets),
        "date_counts": counts,
        "dry_run": args.dry_run,
    }
    (output_dir / "run.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"目标账号: {len(targets)}")
    print(f"输出目录: {output_dir}")
    print(f"备份表: {backup_table or ('(dry-run 未创建)' if args.dry_run else '(未创建)')}")
    _print_date_counts(counts)
    if args.dry_run or not targets:
        print("dry-run 或无目标账号，未执行测试。")
        return 0

    summary_path = output_dir / "summary.jsonl"
    ok_count = 0
    fail_count = 0
    started_all = time.time()
    print(f"开始测试: model={args.model} concurrency={args.concurrency} base={args.sub2api_base_url}")
    with summary_path.open("w", encoding="utf-8") as summary_file:
        with futures.ThreadPoolExecutor(max_workers=args.concurrency) as executor:
            future_map = {
                executor.submit(
                    test_one,
                    target,
                    base_url=args.sub2api_base_url,
                    admin_key=admin_key,
                    model=args.model,
                    mode=args.mode,
                    prompt=args.prompt,
                    timeout=args.timeout,
                    output_dir=output_dir,
                ): target
                for target in targets
            }
            completed = 0
            for future in futures.as_completed(future_map):
                result = future.result()
                completed += 1
                if result.ok:
                    ok_count += 1
                else:
                    fail_count += 1
                summary_file.write(json.dumps(result.to_dict(), ensure_ascii=False) + "\n")
                summary_file.flush()
                should_print = completed <= 20 or completed % max(1, args.progress_every) == 0 or not result.ok or completed == len(targets)
                if should_print:
                    state = "OK" if result.ok else "FAIL"
                    detail = result.content_preview if result.ok else result.error
                    print(f"progress {completed}/{len(targets)} ok={ok_count} fail={fail_count} last={result.account_id} {state} {detail[:180]}")

    conn = await asyncpg.connect(args.database_url)
    try:
        remaining_total, remaining_counts = await _remaining_counts(conn, backup_table, [target.id for target in targets], args.timezone)
    finally:
        await conn.close()

    failures: list[dict[str, Any]] = []
    buckets: dict[str, int] = {}
    for line in summary_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if row.get("ok"):
            continue
        failures.append(row)
        bucket = _error_bucket(str(row.get("error") or ""))
        buckets[bucket] = buckets.get(bucket, 0) + 1

    final_summary = {
        **meta,
        "finished_at_utc": datetime.now(timezone.utc).isoformat(),
        "elapsed_seconds": round(time.time() - started_all, 3),
        "success_count": ok_count,
        "failure_count": fail_count,
        "remaining_rate_limited_count": remaining_total,
        "remaining_date_counts": remaining_counts,
        "failure_buckets": buckets,
        "failed_accounts": failures,
    }
    (output_dir / "final-summary.json").write_text(json.dumps(final_summary, ensure_ascii=False, indent=2), encoding="utf-8")

    print("完成。")
    print(f"  总数: {len(targets)}")
    print(f"  成功: {ok_count}")
    print(f"  失败: {fail_count}")
    print(f"  仍限流: {remaining_total}")
    if buckets:
        print("失败原因：")
        for key, count in sorted(buckets.items(), key=lambda item: (-item[1], item[0])):
            print(f"  {count}: {key}")
    if remaining_counts:
        print("仍限流日期分布：")
        for item in remaining_counts:
            print(f"  {item['original_limit_date']}: {item['count']}")
    print(f"详细结果: {output_dir}")
    return 0 if fail_count == 0 else 2


def main() -> None:
    raise SystemExit(asyncio.run(main_async()))


if __name__ == "__main__":
    main()
