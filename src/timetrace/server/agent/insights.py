"""Bounded, metadata-only session and pipeline queries shared by REST and MCP."""

from __future__ import annotations

import math
import time
from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from timetrace.server.agent.activity_context import (
    PRESENCE_NOTE,
    device_clause,
    device_label,
    iso,
    select_windows,
    source_coverage,
)
from timetrace.server.db.sqlite import DEVICE_SCOPE_SQL, UNKNOWN_DEVICE
from timetrace.server.summary.windows import GRAINS
from timetrace.server.tz import view_tz_name

if TYPE_CHECKING:
    from timetrace.server.db import Database


@dataclass
class _Session:
    start: int
    end: int
    active_ms: int = 0
    records: int = 0
    devices: set[str] = field(default_factory=set)

    def add(self, start: int, end: int, device: str) -> None:
        # Sorted starts make the furthest end sufficient even for nested intervals.
        self.active_ms += max(0, end - max(start, self.end))
        self.end = max(self.end, end)
        self.records += 1
        self.devices.add(device)


async def app_sessions(
    db: Database,
    *,
    app: str,
    start: int,
    end: int,
    device_id: str | None,
    gap_minutes: int,
    limit: int,
    offset: int,
    max_record_ms: int,
) -> dict:
    clause, params = device_clause(device_id)
    # Look back one valid record so a session crossing the left edge counts.
    async with db.lock:
        async with db.conn.execute(
            """SELECT r.ts_start, r.ts_end, r.device_id
               FROM records r
               WHERE r.ts_start >= ? AND r.ts_start < ? AND r.ts_end > ?
                 AND r.ts_end - r.ts_start BETWEEN 1 AND ?
                 AND (r.app_name = ? COLLATE NOCASE OR r.process_name = ? COLLATE NOCASE)"""
            + clause
            + " ORDER BY r.ts_start",
            (start - max_record_ms, end, start, max_record_ms, app, app, *params),
        ) as cur:
            rows = await cur.fetchall()

    sessions: list[_Session] = []
    devices = set()
    for captured, closed, did in rows:
        left, right = max(start, captured), min(end, closed)
        if not sessions or left - sessions[-1].end > gap_minutes * 60_000:
            sessions.append(_Session(left, left))
        sessions[-1].add(left, right, did or UNKNOWN_DEVICE)
        devices.add(did or UNKNOWN_DEVICE)

    labels = await db.device_labels()
    page = sessions[offset : offset + limit]
    more = offset + len(page) < len(sessions)
    return {
        "app": app,
        "device_id": device_id,
        "devices": {did: device_label(did, labels) for did in sorted(devices)},
        "window_start_iso": iso(start),
        "window_end_iso": iso(end),
        "timezone": view_tz_name(),
        "gap_minutes": gap_minutes,
        "record_count": len(rows),
        "total_seconds": sum(s.active_ms for s in sessions) / 1000,
        "session_count": len(sessions),
        "sessions": [
            {
                "start_iso": iso(s.start),
                "end_iso": iso(s.end),
                "active_seconds": s.active_ms / 1000,
                "span_seconds": (s.end - s.start) / 1000,
                "record_count": s.records,
                "device_ids": sorted(s.devices),
            }
            for s in page
        ],
        "has_more": more,
        "next_offset": offset + len(page) if more else None,
        "note": "应用名或进程名精确匹配。前台时长按查询范围裁剪、跨设备去重，"
        "间隙只用于分段。排除未闭合及异常记录。总量覆盖全部页，翻页时复用返回的起止时间。",
    }


def _range(start: int, end: int) -> dict:
    return {"start_iso": iso(start), "end_iso": iso(end), "seconds": (end - start) / 1000}


def _upload_stats(rows: list, late_receipts: int) -> dict:
    # Use the capture cohort, including delayed arrivals, regardless of receipt order.
    delays = sorted(r["created_at"] - r["ts_start"] for r in rows)
    valid = delays[bisect_left(delays, 0) :]
    delayed = [r["ts_start"] for r in rows if r["created_at"] - r["ts_start"] > 300_000]
    return {
        "p50_seconds": valid[math.ceil(len(valid) * 0.5) - 1] / 1000 if valid else None,
        "p95_seconds": valid[math.ceil(len(valid) * 0.95) - 1] / 1000 if valid else None,
        "max_seconds": valid[-1] / 1000 if valid else None,
        "negative_delay_records": len(delays) - len(valid),
        "over_5min_records": len(delayed),
        "first_delayed_capture_at": iso(delayed[0]) if delayed else None,
        "last_delayed_capture_at": iso(delayed[-1]) if delayed else None,
        "pre_window_records_received": late_receipts,
        "client_outbox_pending": None,
    }


def _analysis_stats(rows: list, now: int) -> dict:
    states = Counter(r["analysis_status"] or "missing" for r in rows)
    queued = [r for r in rows if r["analysis_status"] in ("pending_vlm", "error_retry")]
    oldest = min((r["queued_at"] for r in queued if r["queued_at"] is not None), default=None)
    return {
        "by_status": dict(states),
        "pending": len(queued),
        "oldest_pending_seconds": max(0, now - oldest) / 1000 if oldest is not None else None,
        "processing": sum(n for state, n in states.items() if state.startswith("processing_")),
        "failed": states["error_final"],
        "vlm_done": states["vlm_done"],
        "described": sum(r["described"] for r in rows),
        "classified": sum(r["classified"] for r in rows),
        "embedded": sum(r["embedded"] for r in rows),
    }


def _summary_stats(times: list[int], windows: list[dict], start: int, end: int) -> dict:
    # Only credit closed, disjoint windows whose record counts still agree.
    available = select_windows(windows, start, end)
    verified = 0
    mismatches = []
    for window in available:
        coverage = source_coverage(window, times)
        if coverage["record_count_matches"]:
            verified += coverage["captured_records"]
        else:
            mismatches.append(window)
    return {
        "verified_records": verified,
        "coverage_ratio": verified / len(times) if times else None,
        "source_mismatch_windows": len(mismatches),
        "mismatch_samples": [_range(w["window_start"], w["window_end"]) for w in mismatches[:5]],
    }


def _capture_gaps(rows: list, gap_minutes: int, max_record_ms: int) -> dict:
    gaps = []
    last = None
    for row in rows:
        start, end = row["ts_start"], row["ts_end"]
        if last is not None and start - last > gap_minutes * 60_000:
            gaps.append((last, start))
        if end is None or not 0 < end - start <= max_record_ms:
            end = start
        last = max(last, end) if last is not None else end
    gaps.sort(key=lambda pair: pair[1] - pair[0], reverse=True)
    return {"count": len(gaps), "longest": [_range(a, b) for a, b in gaps[:10]]}


async def system_health(
    db: Database,
    *,
    start: int,
    end: int,
    device_id: str | None,
    gap_minutes: int,
    max_record_ms: int,
) -> dict:
    now = int(time.time() * 1000)
    devices = {d["id"]: d for d in await db.list_devices()}
    labels = await db.device_labels()
    clause, params = device_clause(device_id)
    summary_filter = " AND device_scope=?" if device_id else ""
    grains = tuple(reversed(GRAINS))
    # Hold the ingest/rollup lock across reads. Do not fetch screenshots,
    # embedding vectors, titles or summary bodies into the response builder.
    async with db.lock:
        async with db.conn.execute(
            """SELECT r.device_id, r.ts_start, r.ts_end, r.created_at,
                      a.status AS analysis_status, a.queued_at,
                      COALESCE(TRIM(a.vlm_desc), '') != '' AS described,
                      COALESCE(a.category_final, '') != '' AS classified,
                      a.text_embedding IS NOT NULL AS embedded
               FROM records r LEFT JOIN analysis_results a ON r.id=a.record_id
               WHERE r.ts_start>=? AND r.ts_start<?"""
            + clause
            + " ORDER BY r.ts_start",
            (start, end, *params),
        ) as cur:
            captured = await cur.fetchall()
        async with db.conn.execute(
            f"""SELECT device_scope, grain, window_start, window_end, record_count
               FROM device_summaries WHERE grain IN ({",".join("?" for _ in grains)})
                 AND window_start>=? AND window_start<? AND window_end<=?
                 AND status='narrated' AND TRIM(description) != ''"""
            + summary_filter
            + " ORDER BY window_start",
            (*grains, start, end, min(now, end), *([device_id] if device_id else [])),
        ) as cur:
            summaries = await cur.fetchall()
        if device_id:
            scopes = {device_id}
        else:
            scopes = set(devices)
            async with db.conn.execute(f"SELECT DISTINCT {DEVICE_SCOPE_SQL} FROM records") as cur:
                scopes.update(row[0] for row in await cur.fetchall())
        latest = {}
        for did in scopes:
            # Count earlier captures arriving in this window separately. Their
            # replay can be the newest receipt even with zero new captures.
            where, args = device_clause(did)
            async with db.conn.execute(
                f"""SELECT (SELECT MAX(ts_start) FROM records r WHERE 1=1{where}),
                           (SELECT MAX(created_at) FROM records WHERE {DEVICE_SCOPE_SQL}=?),
                           (SELECT COUNT(*) FROM records WHERE {DEVICE_SCOPE_SQL}=?
                            AND created_at>=? AND created_at<? AND ts_start<?)""",
                (*args, did, did, start, end, start),
            ) as cur:
                latest[did] = await cur.fetchone()

    by_device = defaultdict(list)
    for row in captured:
        by_device[row["device_id"] or UNKNOWN_DEVICE].append(row)
    windows = defaultdict(list)
    for row in summaries:
        windows[row["device_scope"]].append(dict(row))

    items = []
    for did in sorted(scopes):
        device = devices.get(did, {})
        rows = by_device[did]
        times = [r["ts_start"] for r in rows]
        windows[did].sort(key=lambda w: grains.index(w["grain"]))
        last_capture, last_received, late_receipts = latest[did]
        items.append(
            {
                "device_id": did,
                "device": device_label(did, labels),
                "revoked": device.get("revoked_at") is not None,
                "last_capture_at": iso(last_capture),
                "last_contact_at": iso(device.get("last_seen_at") or None),
                "last_received_at": iso(last_received),
                "record_count": len(rows),
                "upload": _upload_stats(rows, late_receipts),
                "analysis": _analysis_stats(rows, now),
                "summary": _summary_stats(times, windows[did], start, min(now, end)),
                "capture_gaps": _capture_gaps(rows, gap_minutes, max_record_ms),
            }
        )
    return {
        "as_of": iso(now),
        "timezone": view_tz_name(),
        "window_start_iso": iso(start),
        "window_end_iso": iso(end),
        "gap_minutes": gap_minutes,
        "record_count": len(captured),
        "devices": items,
        "note": "最后采集、联系和入库为全历史最新值。统计按采集时间选取，"
        "上传延迟只统计已入库记录，负延迟另列。另计窗口内收到的更早采集记录。"
        "客户端待发送队列需查本机 /api/status。"
        "摘要覆盖率按已闭合且条数吻合的设备摘要计算。仅列窗口内相邻记录之间的缺口。"
        + PRESENCE_NOTE,
    }
