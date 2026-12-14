"""SQLite database initialisation and low-level data access.

aiosqlite uses a single shared connection for all coroutines. Concurrent access
from capture + multiple worker consumers + the API would interleave cursors
and `commit()` calls on that one connection, producing
``OperationalError: cannot commit transaction - SQL statements in progress``.

To prevent this we serialize every public method behind ``self._lock``. Reads
become sequential too, but at TimeTrace's volume (a few writes/sec, infrequent
queries) the throughput cost is negligible compared to the alternative of
multi-connection plumbing.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any

import aiosqlite
import structlog

from timetrace.common.models import CaptureContext

logger = structlog.get_logger(__name__)

_MAX_ORPHAN_BRIDGE_MS = 5 * 60 * 1000


def _bounded_record_end(
    ts_start: int,
    requested_ts_end: int,
    existing_ts_end: int | None = None,
) -> tuple[int, bool]:
    """Return a conservative, trustworthy record boundary.

    Capture emits a new heartbeat at least every 30 seconds while it is
    observing activity. A negative or >5 minute boundary therefore crosses an
    unobserved gap (sleep, stalled process, or bad/legacy client). Preserve an
    already-plausible boundary when one exists; otherwise collapse to the start
    rather than inventing activity. The bool reports whether the request was
    rejected.
    """
    requested_is_plausible = 0 <= requested_ts_end - ts_start <= _MAX_ORPHAN_BRIDGE_MS
    if requested_is_plausible:
        return requested_ts_end, False
    if existing_ts_end is not None and 0 <= existing_ts_end - ts_start <= _MAX_ORPHAN_BRIDGE_MS:
        return existing_ts_end, True
    return ts_start, True


class DeviceBindingError(ValueError):
    """A device is revoked or already belongs to a different bearer token."""


class DeviceRecordConflict(ValueError):
    """A client record id already belongs to another device."""


_SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
-- Wait up to 5s for a write lock instead of erroring immediately, so a separate
-- one-shot writer (`timetrace-server backfill`) and the live server's rollup
-- loop serialize cleanly rather than hitting "database is locked".
PRAGMA busy_timeout=5000;

CREATE TABLE IF NOT EXISTS devices (
    id                TEXT PRIMARY KEY,
    token_fingerprint TEXT,
    token_label       TEXT,
    name              TEXT NOT NULL DEFAULT '',
    description       TEXT NOT NULL DEFAULT '',
    reported_name     TEXT NOT NULL DEFAULT '',
    reported_description TEXT NOT NULL DEFAULT '',
    client_version    TEXT NOT NULL DEFAULT '',
    capabilities_json TEXT NOT NULL DEFAULT '[]',
    first_seen_at     INTEGER NOT NULL,
    last_seen_at      INTEGER NOT NULL,
    revoked_at        INTEGER
);

CREATE INDEX IF NOT EXISTS idx_devices_last_seen ON devices(last_seen_at DESC);
CREATE INDEX IF NOT EXISTS idx_devices_token_fingerprint
    ON devices(token_fingerprint) WHERE token_fingerprint IS NOT NULL;

CREATE TABLE IF NOT EXISTS records (
    id               TEXT PRIMARY KEY,
    client_record_id TEXT,
    device_id         TEXT,
    ts_start         INTEGER NOT NULL,
    ts_end           INTEGER,
    event_type       TEXT NOT NULL DEFAULT 'heartbeat',
    app_name         TEXT NOT NULL DEFAULT '',
    process_name     TEXT NOT NULL DEFAULT '',
    window_title     TEXT NOT NULL DEFAULT '',
    url              TEXT,
    capture_reason   TEXT,
    status           TEXT NOT NULL DEFAULT 'captured',
    created_at       INTEGER NOT NULL,
    updated_at       INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_records_ts_start  ON records(ts_start);
CREATE INDEX IF NOT EXISTS idx_records_app_ts    ON records(app_name, ts_start);
CREATE INDEX IF NOT EXISTS idx_records_status    ON records(status)
    WHERE status LIKE 'pending_%';
-- Partial unique index: enforces idempotency when client_record_id is supplied
-- but lets pre-P3a rows (NULL) coexist without conflicting with each other.
CREATE UNIQUE INDEX IF NOT EXISTS idx_records_client_record_id
    ON records(client_record_id) WHERE client_record_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS screenshots (
    id          TEXT PRIMARY KEY,
    record_id   TEXT NOT NULL REFERENCES records(id),
    path        TEXT NOT NULL,
    thumb_path  TEXT,
    width       INTEGER,
    height      INTEGER,
    hash_sha256 TEXT,
    phash       BLOB,
    deleted_at  INTEGER,
    privacy_level TEXT NOT NULL DEFAULT 'normal',
    created_at  INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_screenshots_record  ON screenshots(record_id);
-- Partial UNIQUE: at most one row per (record_id, hash_sha256). Lets the ingest
-- route absorb outbox at-least-once replays without inserting a duplicate
-- screenshot row + double-feeding the pHash index. Pre-P3a rows with NULL
-- hash_sha256 are excluded so the migration is non-breaking.
CREATE UNIQUE INDEX IF NOT EXISTS idx_screenshots_record_hash
    ON screenshots(record_id, hash_sha256) WHERE hash_sha256 IS NOT NULL;

CREATE TABLE IF NOT EXISTS analysis_results (
    record_id           TEXT PRIMARY KEY REFERENCES records(id),
    vlm_desc            TEXT,
    vlm_model           TEXT,
    vlm_latency_ms      INTEGER,
    category_suggested  TEXT,
    category_final      TEXT,
    confidence          REAL,
    decision_trace      TEXT,
    error_code           TEXT,
    error_msg           TEXT,
    retry_count         INTEGER NOT NULL DEFAULT 0,
    next_retry_at       INTEGER,
    status              TEXT NOT NULL DEFAULT 'pending_vlm',
    locked_at           INTEGER,
    updated_at          INTEGER NOT NULL,
    -- Text embedding of vlm_desc (packed float32 bytes). NULL until the
    -- worker's embedding stage fills it; backfill script can sweep older
    -- vlm_done rows. Dimensionality set by EmbeddingConfig.dim (768 for
    -- nomic-embed-v1.5); search-side numpy decode assumes float32.
    text_embedding      BLOB,
    text_embedding_model TEXT,
    -- Pipeline stage timestamps (epoch ms, nullable). queued_at = when (re)
    -- enqueued; started_at = latest claim; done_at = terminal success. locked_at
    -- is only a live lease and is cleared when processing ends. NULL on rows
    -- created before these migrations means the moment is honestly unknown.
    queued_at           INTEGER,
    started_at          INTEGER,
    done_at             INTEGER
);

CREATE INDEX IF NOT EXISTS idx_analysis_status ON analysis_results(status);

CREATE TABLE IF NOT EXISTS categories (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    parent_id   TEXT REFERENCES categories(id),
    description TEXT,
    is_builtin  INTEGER NOT NULL DEFAULT 0,
    is_hidden   INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS tags (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    description TEXT,
    created_at  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS record_tags (
    record_id   TEXT NOT NULL REFERENCES records(id),
    tag_id      TEXT NOT NULL REFERENCES tags(id),
    source      TEXT,
    confidence  REAL,
    PRIMARY KEY (record_id, tag_id)
);

CREATE TABLE IF NOT EXISTS feedback (
    id              TEXT PRIMARY KEY,
    record_id       TEXT NOT NULL REFERENCES records(id),
    action          TEXT NOT NULL,
    category_before TEXT,
    category_after  TEXT,
    tags_before     TEXT,
    tags_after      TEXT,
    user_note       TEXT,
    created_at      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key         TEXT PRIMARY KEY,
    value_json  TEXT NOT NULL,
    updated_at  INTEGER NOT NULL
);

-- AI-generated insight dashboards ("看板"). One row per generation; the latest
-- per scope is what the UI shows. content is an HTML fragment authored by the
-- agent from real activity data. We keep history (no UPDATE) so regenerations
-- don't lose prior reports and a future view can diff them.
CREATE TABLE IF NOT EXISTS reports (
    id            TEXT PRIMARY KEY,
    scope         TEXT NOT NULL,
    period_start  INTEGER NOT NULL,
    period_end    INTEGER NOT NULL,
    format        TEXT NOT NULL DEFAULT 'html',
    content       TEXT NOT NULL,
    model         TEXT,
    created_at    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reports_scope_created ON reports(scope, created_at DESC);

-- Full-text search across record metadata + VLM description.
-- trigram tokenizer is CJK-friendly (no whitespace tokenization needed).
-- record_id is UNINDEXED — stored for JOIN but not searchable.
-- We populate this manually from insert_record + save_description, with a
-- migration backfill on cold start. No triggers (debug-friendlier).
CREATE VIRTUAL TABLE IF NOT EXISTS records_fts USING fts5(
    record_id UNINDEXED,
    window_title,
    app_name,
    process_name,
    url,
    vlm_desc,
    tokenize='trigram'
);

-- Login-system: admin user + browser sessions. Bearer tokens for
-- machine-to-machine live separately in ``~/.config/timetrace-server/tokens.json``
-- via ``ServerAuth`` (server/auth.py). Single-user by design — no ``role``
-- column, no ``user_id`` foreign keys elsewhere. See
-- infra/architecture/auth-system.md for the design rationale.
CREATE TABLE IF NOT EXISTS auth_users (
    username             TEXT PRIMARY KEY,
    password_hash        TEXT NOT NULL,
    password_must_change INTEGER NOT NULL DEFAULT 0,
    created_at           INTEGER NOT NULL,
    updated_at           INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS auth_sessions (
    id            TEXT PRIMARY KEY,
    username      TEXT NOT NULL REFERENCES auth_users(username),
    created_at    INTEGER NOT NULL,
    last_seen_at  INTEGER NOT NULL,
    expires_at    INTEGER NOT NULL,
    user_agent    TEXT,
    ip            TEXT
);
CREATE INDEX IF NOT EXISTS idx_sessions_username ON auth_sessions(username);
CREATE INDEX IF NOT EXISTS idx_sessions_expires  ON auth_sessions(expires_at);

-- Memory pyramid: time-window summary cascade (5min → 1h → 6h → day → week).
-- One self-similar table; `grain` distinguishes the level. Each non-empty
-- window is one row; higher grains are summary-of-summaries of the grain below.
-- See infra/storage/pyramid-schema.md + infra/architecture/episode-and-rollup-
-- pipeline.md. `metrics_json` is pure-SQL (no LLM). description/evaluation/
-- body_json/embedding are filled by the narrative stage; compression_ratio +
-- drill_down_hint are the precomputed "information scent" guiding drill-down;
-- source_hash + source_version drive re-emission (later slices). Window bounds
-- are derivable from records.ts_start, so NO foreign key on records is needed.
CREATE TABLE IF NOT EXISTS summaries (
    id                      TEXT PRIMARY KEY,
    grain                   TEXT NOT NULL,      -- '5min'|'1h'|'6h'|'day'|'week'
    scope_key               TEXT NOT NULL,      -- deterministic window key (idempotency)
    window_start            INTEGER NOT NULL,   -- epoch-ms, business clock (ts_start grid)
    window_end              INTEGER NOT NULL,
    day_local               TEXT NOT NULL,      -- 'YYYY-MM-DD' under the 4AM cut
    description             TEXT,               -- LLM narrative (narrative stage)
    evaluation              TEXT,               -- LLM appraisal (narrative stage)
    body_json               TEXT,               -- structured lists (raw_table/key_events/cues/...)
    metrics_json            TEXT,               -- pure-SQL aggregates, ms (summary/metrics.py)
    record_count            INTEGER NOT NULL DEFAULT 0,
    src_tokens              INTEGER,            -- information scent (narrative stage)
    out_tokens              INTEGER,
    compression_ratio       REAL,
    drill_down_hint         TEXT,
    redacted                INTEGER NOT NULL DEFAULT 0,  -- 1 once narrative is desensitized
    summary_embedding       BLOB,
    summary_embedding_model TEXT,
    status                  TEXT NOT NULL DEFAULT 'pending_summary',  -- queue state
    locked_at               INTEGER,            -- claim lease (narrative queue)
    source_version          INTEGER NOT NULL DEFAULT 0,  -- explicit invalidation counter
    source_hash             TEXT,               -- input fingerprint for re-emission
    computed_through_ts     INTEGER,            -- watermark (partial-coverage builds)
    created_at              INTEGER NOT NULL,
    updated_at              INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_summaries_grain_scope ON summaries(grain, scope_key);
CREATE INDEX IF NOT EXISTS idx_summaries_grain_ts ON summaries(grain, window_start);
CREATE INDEX IF NOT EXISTS idx_summaries_day ON summaries(day_local, grain);
CREATE INDEX IF NOT EXISTS idx_summaries_status ON summaries(status) WHERE status LIKE 'pending_%';

-- Keyword search over summary narratives (mirrors records_fts shape). Populated
-- by the narrative stage; empty until then.
CREATE VIRTUAL TABLE IF NOT EXISTS summaries_fts USING fts5(
    summary_id UNINDEXED, grain UNINDEXED, description, evaluation, tokenize='trigram'
);

-- Per-device pyramid (v2, 2026-10 W6): the same window grid and columns as
-- `summaries`, one row per (grain, window, device). `device_scope` is the
-- device UUID or '_unknown_device' for records captured before device identity.
-- Additive and parallel to `summaries` (which stays the global/compat view), so
-- an older image that ignores this table can still roll back safely. Never
-- backfilled by renaming global rows: rebuilt from records.
CREATE TABLE IF NOT EXISTS device_summaries (
    id                      TEXT PRIMARY KEY,
    grain                   TEXT NOT NULL,
    scope_key               TEXT NOT NULL,
    device_scope            TEXT NOT NULL,
    window_start            INTEGER NOT NULL,
    window_end              INTEGER NOT NULL,
    day_local               TEXT NOT NULL,
    description             TEXT,
    evaluation              TEXT,
    body_json               TEXT,
    metrics_json            TEXT,
    record_count            INTEGER NOT NULL DEFAULT 0,
    src_tokens              INTEGER,
    out_tokens              INTEGER,
    compression_ratio       REAL,
    status                  TEXT NOT NULL DEFAULT 'pending_summary',
    source_version          INTEGER NOT NULL DEFAULT 0,
    source_hash             TEXT,
    created_at              INTEGER NOT NULL,
    updated_at              INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_device_summaries_key
    ON device_summaries(grain, scope_key, device_scope);
CREATE INDEX IF NOT EXISTS idx_device_summaries_grain_ts
    ON device_summaries(grain, window_start, device_scope);
CREATE INDEX IF NOT EXISTS idx_device_summaries_status
    ON device_summaries(status) WHERE status LIKE 'pending_%';
CREATE VIRTUAL TABLE IF NOT EXISTS device_summaries_fts USING fts5(
    summary_id UNINDEXED, grain UNINDEXED, device_scope UNINDEXED,
    description, evaluation, tokenize='trigram'
);

-- Unified LLM-request ledger: every LLM call (worker VLM describe / narrate /
-- report / ask_agent) logs one row with timing + REAL token usage (from the
-- response, not estimated) + content sizes. Powers the /llm-log panel.
CREATE TABLE IF NOT EXISTS llm_requests (
    id                  TEXT PRIMARY KEY,
    caller              TEXT NOT NULL,      -- 'worker_vlm'|'narrate'|'report'|'ask_agent'
    model               TEXT,
    ts_start            INTEGER NOT NULL,   -- epoch-ms request sent
    ts_end              INTEGER NOT NULL,   -- epoch-ms response/error returned
    duration_ms         INTEGER NOT NULL,
    status              TEXT NOT NULL,      -- 'ok'|'error'
    prompt_tokens       INTEGER,           -- response.usage (real)
    completion_tokens   INTEGER,
    reasoning_tokens    INTEGER,           -- usage.completion_tokens_details.reasoning_tokens
    total_tokens        INTEGER,
    prompt_chars        INTEGER,           -- input content size (caller-supplied)
    completion_chars    INTEGER,           -- output size (content + reasoning_content)
    error               TEXT,
    created_at          INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_llm_requests_ts ON llm_requests(ts_start);
CREATE INDEX IF NOT EXISTS idx_llm_requests_caller_ts ON llm_requests(caller, ts_start);
"""

# Minimum keyword length where trigram FTS5 can match. Below this, we fall back
# to multi-field LIKE so 2-char queries like "VS" / "鸣潮" still hit.
_FTS_MIN_LEN = 3

# Read-side bucket for records captured before device identity existed (NULL
# ``records.device_id``). Never guessed onto a real device.
UNKNOWN_DEVICE = "_unknown_device"
DEVICE_SCOPE_SQL = f"COALESCE(device_id, '{UNKNOWN_DEVICE}')"


def normalize_device_filter(device_id: str | None) -> str | None:
    """Validate a read-side device scope: ``None`` (all devices), the
    ``UNKNOWN_DEVICE`` sentinel, or a canonical UUID. Raises ``ValueError``."""
    if device_id is None or device_id == "":
        return None
    if device_id == UNKNOWN_DEVICE:
        return device_id
    try:
        parsed = uuid.UUID(device_id)
    except ValueError as exc:
        raise ValueError("device_id must be a UUID or _unknown_device") from exc
    if str(parsed) != device_id:
        raise ValueError("device_id must be a canonical lowercase UUID")
    return device_id


# Flat, intent-based 6-category taxonomy. Kept deliberately small + mutually
# exclusive so the VLM can pick exactly one reliably. The id is the stored
# value (category_final / VLM enum); the name is the Chinese display label.
# NOTE: the same id set is mirrored as the VLM output enum in
# server/vlm/client.py (_CATEGORY_IDS) — keep the two in sync.
_BUILTIN_CATEGORIES = [
    ("work", "工作", None),
    ("study", "学习", None),
    ("social", "沟通", None),
    ("entertainment", "娱乐", None),
    ("system", "系统", None),
    ("uncategorized", "未分类", None),
]


def _now_ms() -> int:
    return int(time.time() * 1000)


def _new_id() -> str:
    return str(uuid.uuid4())


def _fts_query(keyword: str) -> str:
    """Build a safe FTS5 MATCH expression from a user keyword.

    FTS5 treats double-quoted strings as literal phrases, so wrapping the
    whole keyword (after escaping internal ``"`` to ``""``) sidesteps the
    "syntax error near ..." class of bug for inputs containing FTS5
    operators (``AND``/``OR``/``NEAR``/``-``/``:``/``.``/etc.) or punctuation.

    Multi-word input (whitespace-separated) → each token ≥ the trigram minimum
    becomes its own quoted phrase, AND-ed together, so "judge replay history"
    matches a title containing all three words in ANY order/position (not only
    as one contiguous phrase). Tokens shorter than the trigram minimum can't
    match and are dropped. Input with no whitespace (incl. CJK, which has no
    word boundaries) stays a single phrase — contiguous-substring match.
    """
    kw = keyword.strip()
    tokens = kw.split()
    if len(tokens) > 1:
        long_tokens = [t for t in tokens if len(t) >= _FTS_MIN_LEN]
        if long_tokens:
            return " AND ".join('"' + t.replace('"', '""') + '"' for t in long_tokens)
    return '"' + kw.replace('"', '""') + '"'


def _processing_to_pending(status: str) -> str:
    """Map an in-flight worker status back to its pending queue.

    Accepts both the current ``processing_<base>`` form and the legacy
    ``processing_pending_<base>`` form so historic rows from earlier builds
    don't get permanently orphaned.
    """
    if status.startswith("processing_pending_"):
        return "pending_" + status[len("processing_pending_") :]
    if status.startswith("processing_"):
        return "pending_" + status[len("processing_") :]
    return status


class SqliteDatabase:
    """SQLite-backed implementation of the Database surface.

    Today this is the only Database implementation; PostgresDatabase lands at P5.
    Until then `timetrace.server.db.Database` is exported as an alias for this
    class so type annotations and construction can continue to share a name.
    """

    def __init__(self, storage_cfg: Any) -> None:
        self._cfg = storage_cfg
        self._conn: aiosqlite.Connection | None = None
        # Serializes access to the shared aiosqlite connection (single-thread
        # SQLite worker) so concurrent cursors + commits don't trample each other.
        self._lock = asyncio.Lock()

    async def init(self) -> None:
        async with self._lock:
            self._cfg.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = await aiosqlite.connect(self._cfg.db_path)
            self._conn.row_factory = aiosqlite.Row
            await self._conn.executescript(_SCHEMA)
            await self._conn.commit()
            await self._migrate()
            await self._seed_categories()
            await self._seed_schema_version()
            logger.info("database.init", path=str(self._cfg.db_path))

    async def _migrate(self) -> None:
        """Idempotent schema migrations for databases created by older versions.

        Caller must hold ``self._lock``.
        """
        async with self._conn.execute("PRAGMA table_info(screenshots)") as cur:
            cols = {row["name"] for row in await cur.fetchall()}
        if "phash" not in cols:
            await self._conn.execute("ALTER TABLE screenshots ADD COLUMN phash BLOB")
            await self._conn.commit()
            logger.info("database.migrate", added_column="screenshots.phash")

        async with self._conn.execute("PRAGMA table_info(records)") as cur:
            record_cols = {row["name"] for row in await cur.fetchall()}
        if "client_record_id" not in record_cols:
            await self._conn.execute("ALTER TABLE records ADD COLUMN client_record_id TEXT")
            await self._conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_records_client_record_id "
                "ON records(client_record_id) WHERE client_record_id IS NOT NULL"
            )
            await self._conn.commit()
            logger.info("database.migrate", added_column="records.client_record_id")
        if "device_id" not in record_cols:
            await self._conn.execute("ALTER TABLE records ADD COLUMN device_id TEXT")
            await self._conn.commit()
            logger.info("database.migrate", added_column="records.device_id")
        await self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_records_device_ts "
            "ON records(device_id, ts_start DESC) WHERE device_id IS NOT NULL"
        )
        await self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_records_unknown_ts "
            "ON records(ts_start DESC, id DESC) WHERE device_id IS NULL"
        )
        # Index replay order independently of the capture-time indexes, including
        # legacy rows. A plain device_id prefix displaces idx_records_unknown_ts.
        await self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_records_device_received "
            f"ON records({DEVICE_SCOPE_SQL}, created_at DESC)"
        )
        await self._conn.commit()

        # Embedding columns on analysis_results — added in embedding-pipeline
        # Phase 1. Existing rows get NULL until backfill (Phase 2) sweeps.
        async with self._conn.execute("PRAGMA table_info(analysis_results)") as cur:
            ar_cols = {row["name"] for row in await cur.fetchall()}
        if "text_embedding" not in ar_cols:
            await self._conn.execute("ALTER TABLE analysis_results ADD COLUMN text_embedding BLOB")
            await self._conn.commit()
            logger.info("database.migrate", added_column="analysis_results.text_embedding")
        if "text_embedding_model" not in ar_cols:
            await self._conn.execute(
                "ALTER TABLE analysis_results ADD COLUMN text_embedding_model TEXT"
            )
            await self._conn.commit()
            logger.info(
                "database.migrate",
                added_column="analysis_results.text_embedding_model",
            )
        # Pipeline stage timestamps — added for the audit feed (queue-wait /
        # total-latency) + reused by the memory-pyramid rollup. Existing rows
        # stay NULL (the moments already passed); only new records get values.
        if "queued_at" not in ar_cols:
            await self._conn.execute("ALTER TABLE analysis_results ADD COLUMN queued_at INTEGER")
            await self._conn.commit()
            logger.info("database.migrate", added_column="analysis_results.queued_at")
        if "started_at" not in ar_cols:
            await self._conn.execute("ALTER TABLE analysis_results ADD COLUMN started_at INTEGER")
            await self._conn.commit()
            logger.info("database.migrate", added_column="analysis_results.started_at")
        if "done_at" not in ar_cols:
            await self._conn.execute("ALTER TABLE analysis_results ADD COLUMN done_at INTEGER")
            await self._conn.commit()
            logger.info("database.migrate", added_column="analysis_results.done_at")

        # Backfill the (record_id, hash_sha256) UNIQUE for DBs created before
        # the dedup work in P3a-cleanup. Idempotent; the index uses IF NOT EXISTS.
        await self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_screenshots_record_hash "
            "ON screenshots(record_id, hash_sha256) WHERE hash_sha256 IS NOT NULL"
        )
        await self._conn.commit()

        # Backfill records_fts for DBs created before the FTS column landed.
        # The VIRTUAL TABLE itself is created by _SCHEMA (idempotent with
        # IF NOT EXISTS); we only need to populate it if it's empty AND the
        # records table already has data. Subsequent inserts/updates keep it
        # in sync via insert_record + save_description.
        async with self._conn.execute("SELECT COUNT(*) FROM records_fts") as cur:
            fts_count = (await cur.fetchone())[0]
        async with self._conn.execute("SELECT COUNT(*) FROM records") as cur:
            record_count = (await cur.fetchone())[0]
        if fts_count == 0 and record_count > 0:
            await self._conn.execute(
                """INSERT INTO records_fts
                       (record_id, window_title, app_name, process_name, url, vlm_desc)
                   SELECT r.id,
                          COALESCE(r.window_title, ''),
                          COALESCE(r.app_name, ''),
                          COALESCE(r.process_name, ''),
                          COALESCE(r.url, ''),
                          COALESCE(a.vlm_desc, '')
                   FROM records r
                   LEFT JOIN analysis_results a ON a.record_id = r.id"""
            )
            await self._conn.commit()
            logger.info("database.migrate.fts_backfill", rows=record_count)

    async def _seed_categories(self) -> None:
        """Insert built-in categories if they don't exist yet.

        Caller must hold ``self._lock``.
        """
        for cat_id, name, parent_id in _BUILTIN_CATEGORIES:
            await self._conn.execute(
                """INSERT OR IGNORE INTO categories (id, name, parent_id, is_builtin)
                   VALUES (?, ?, ?, 1)""",
                (cat_id, name, parent_id),
            )
        await self._conn.commit()

    @property
    def conn(self) -> aiosqlite.Connection:
        assert self._conn is not None, "Database not initialised"
        return self._conn

    @property
    def lock(self) -> asyncio.Lock:
        """Public connection lock for callers that bypass Database methods.

        External code that touches ``db.conn`` directly (route helpers, the
        pHash loader, tests that prep state) must wrap their access in
        ``async with db.lock:`` so it cannot interleave with concurrent
        commits issued from other coroutines.
        """
        return self._lock

    # ------------------------------------------------------------------ #
    # Records                                                              #
    # ------------------------------------------------------------------ #

    async def insert_record(
        self,
        ctx: CaptureContext,
        reason: str,
        event_type: str = "heartbeat",
        *,
        client_record_id: str | None = None,
        device_id: str | None = None,
        ts_start: int | None = None,
    ) -> str:
        record_id = _new_id()
        now = _now_ms()
        # ts_start is the *business* time (when the activity happened on the
        # client). In single-process capture it equals now; the two-process
        # ingest path passes the client's capture clock so a backed-up outbox
        # drain doesn't restamp records with the (much later) server-receive
        # time — which previously made ts_end < ts_start for every replayed
        # record. created_at/updated_at stay on the server clock (bookkeeping).
        ts_start_value = ts_start if ts_start is not None else now
        async with self._lock:
            healed = await self._close_open_records_before(
                ts_start_value,
                tail_ts=ts_start_value,
                device_id=device_id,
            )
            if healed:
                logger.info("database.heal_open_records_on_insert", count=healed)
                # Commit the heal independently of the INSERT below so that a
                # client_record_id UNIQUE violation doesn't roll back the heal
                # work and leave a long-open transaction holding it pending.
                await self.conn.commit()
            try:
                await self.conn.execute(
                    """INSERT INTO records
                       (id, client_record_id, device_id, ts_start, event_type, app_name,
                        process_name, window_title, url, capture_reason,
                        status, created_at, updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        record_id,
                        client_record_id,
                        device_id,
                        ts_start_value,
                        event_type,
                        ctx.app_name,
                        ctx.process_name,
                        ctx.window_title,
                        ctx.url,
                        reason,
                        "captured",
                        now,
                        now,
                    ),
                )
                # Mirror into records_fts. vlm_desc is filled by save_description
                # later (worker pipeline); start empty.
                await self.conn.execute(
                    """INSERT INTO records_fts
                       (record_id, window_title, app_name, process_name, url, vlm_desc)
                       VALUES (?, ?, ?, ?, ?, '')""",
                    (
                        record_id,
                        ctx.window_title or "",
                        ctx.app_name or "",
                        ctx.process_name or "",
                        ctx.url or "",
                    ),
                )
                await self.conn.commit()
            except aiosqlite.IntegrityError:
                # Drop the failed INSERT's implicit transaction so the next
                # caller starts clean. (Without this the lock acquired by the
                # next method would re-enter an already-open transaction.)
                await self.conn.rollback()
                raise
        return record_id

    async def find_record_by_client_id(self, client_record_id: str) -> dict | None:
        """Return the record carrying the given client-generated id, if any."""
        async with self._lock:
            async with self.conn.execute(
                "SELECT * FROM records WHERE client_record_id = ?",
                (client_record_id,),
            ) as cur:
                row = await cur.fetchone()
        return dict(row) if row else None

    async def ingest_or_get_record(
        self,
        ctx: CaptureContext,
        reason: str,
        event_type: str,
        client_record_id: str,
        ts_start: int | None = None,
        device_id: str | None = None,
    ) -> tuple[str, bool]:
        """Insert a record with the given client_record_id, or return the
        existing one if a row already carries this id.

        Returns ``(record_id, was_new)``. Uses the ``client_record_id``
        UNIQUE INDEX as the atomic check — a parallel ingest losing the race
        catches the IntegrityError and re-reads the winner.

        ``ts_start`` is the client's capture clock (the wire contract says the
        server does not rewrite it); passed through so replayed outbox entries
        keep their real activity time instead of the server-receive time.
        """
        try:
            rid = await self.insert_record(
                ctx,
                reason=reason,
                event_type=event_type,
                client_record_id=client_record_id,
                device_id=device_id,
                ts_start=ts_start,
            )
            return rid, True
        except aiosqlite.IntegrityError:
            existing = await self.find_record_by_client_id(client_record_id)
            if existing is None:
                # Should be impossible: UNIQUE violation but row missing on re-read.
                # Re-raise so the caller doesn't silently corrupt state.
                raise
            existing_device = existing.get("device_id")
            if existing_device != device_id:
                raise DeviceRecordConflict(
                    f"client_record_id {client_record_id!r} has incompatible device ownership"
                )
            return existing["id"], False

    async def ingest_device_or_get_record(
        self,
        ctx: CaptureContext,
        reason: str,
        event_type: str,
        client_record_id: str,
        device_id: str,
        *,
        token_fingerprint: str | None,
        token_label: str | None,
        ts_start: int | None = None,
    ) -> tuple[str, bool]:
        """Atomically bind/register a device and ingest (or claim) its record.

        Pre-device servers persisted client_record_id but ignored the already
        transmitted X-Device-Id. Therefore an exact idempotent replay may claim
        a legacy NULL-owned row once. A non-NULL owner never changes.
        """
        now = _now_ms()
        ts_start_value = ts_start if ts_start is not None else now
        async with self._lock:
            try:
                async with self.conn.execute(
                    "SELECT * FROM records WHERE client_record_id=?",
                    (client_record_id,),
                ) as cur:
                    existing_row = await cur.fetchone()
                existing = dict(existing_row) if existing_row else None
                if existing is not None and existing["device_id"] not in (None, device_id):
                    raise DeviceRecordConflict(
                        f"client_record_id {client_record_id!r} belongs to another device"
                    )

                await self._validate_or_register_device_locked(
                    device_id,
                    token_fingerprint=token_fingerprint,
                    token_label=token_label,
                    register=True,
                )

                if existing is not None:
                    if existing["device_id"] is None:
                        await self.conn.execute(
                            "UPDATE records SET device_id=?, updated_at=? WHERE id=?",
                            (device_id, now, existing["id"]),
                        )
                    await self.conn.commit()
                    return existing["id"], False

                await self._close_open_records_before(
                    ts_start_value,
                    tail_ts=ts_start_value,
                    device_id=device_id,
                )
                record_id = _new_id()
                await self.conn.execute(
                    """INSERT INTO records
                       (id, client_record_id, device_id, ts_start, event_type, app_name,
                        process_name, window_title, url, capture_reason,
                        status, created_at, updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        record_id,
                        client_record_id,
                        device_id,
                        ts_start_value,
                        event_type,
                        ctx.app_name,
                        ctx.process_name,
                        ctx.window_title,
                        ctx.url,
                        reason,
                        "captured",
                        now,
                        now,
                    ),
                )
                await self.conn.execute(
                    """INSERT INTO records_fts
                       (record_id, window_title, app_name, process_name, url, vlm_desc)
                       VALUES (?, ?, ?, ?, ?, '')""",
                    (
                        record_id,
                        ctx.window_title or "",
                        ctx.app_name or "",
                        ctx.process_name or "",
                        ctx.url or "",
                    ),
                )
                await self.conn.commit()
                return record_id, True
            except Exception:
                await self.conn.rollback()
                raise

    # ------------------------------------------------------------------ #
    # Capture devices                                                      #
    # ------------------------------------------------------------------ #

    async def validate_or_register_device(
        self,
        device_id: str,
        *,
        token_fingerprint: str | None,
        token_label: str | None,
        register: bool = True,
    ) -> bool:
        """Register a first-seen device or validate its durable token binding.

        A database first used without auth stores an unbound device. The first
        authenticated request may claim it. Bound devices never migrate merely
        because a different valid token presents the same public UUID.
        """
        async with self._lock:
            try:
                created = await self._validate_or_register_device_locked(
                    device_id,
                    token_fingerprint=token_fingerprint,
                    token_label=token_label,
                    register=register,
                )
                await self.conn.commit()
                return created
            except Exception:
                await self.conn.rollback()
                raise

    async def _validate_or_register_device_locked(
        self,
        device_id: str,
        *,
        token_fingerprint: str | None,
        token_label: str | None,
        register: bool,
    ) -> bool:
        """Lock-held, transaction-neutral core for device binding."""
        async with self.conn.execute("SELECT * FROM devices WHERE id=?", (device_id,)) as cur:
            row = await cur.fetchone()
        if row is None:
            if not register:
                raise DeviceBindingError("device is not registered")
            now = _now_ms()
            await self.conn.execute(
                """INSERT INTO devices
                   (id, token_fingerprint, token_label, first_seen_at, last_seen_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (device_id, token_fingerprint, token_label, now, 0),
            )
            return True

        device = dict(row)
        if device["revoked_at"] is not None:
            raise DeviceBindingError("device is revoked")
        bound = device["token_fingerprint"]
        if bound is not None and token_fingerprint != bound:
            raise DeviceBindingError("device belongs to a different bearer token")
        if bound is None and token_fingerprint is not None:
            await self.conn.execute(
                "UPDATE devices SET token_fingerprint=?, token_label=? WHERE id=?",
                (token_fingerprint, token_label, device_id),
            )
        return False

    async def close_device_record(
        self,
        record_ref: str,
        *,
        device_id: str | None,
        token_fingerprint: str | None,
        token_label: str | None,
        ts_end: int,
    ) -> tuple[str, int] | None:
        """Authorize, close, and return ``(record_id, stored_ts_end)``."""
        now = _now_ms()
        async with self._lock:
            try:
                matched_client_id = False
                async with self.conn.execute(
                    "SELECT * FROM records WHERE id=?", (record_ref,)
                ) as cur:
                    row = await cur.fetchone()
                if row is None:
                    async with self.conn.execute(
                        "SELECT * FROM records WHERE client_record_id=?", (record_ref,)
                    ) as cur:
                        row = await cur.fetchone()
                    matched_client_id = row is not None
                if row is None:
                    return None
                record = dict(row)
                owner = record["device_id"]
                if device_id is None:
                    if owner is not None:
                        return None
                else:
                    if owner not in (None, device_id):
                        return None
                    # Only the exact client-generated idempotency key may claim
                    # a pre-device NULL row. Server ids are readable through the
                    # records API and therefore are not proof of upload origin.
                    if owner is None and not matched_client_id:
                        return None
                    await self._validate_or_register_device_locked(
                        device_id,
                        token_fingerprint=token_fingerprint,
                        token_label=token_label,
                        register=True,
                    )
                    if owner is None:
                        await self.conn.execute(
                            "UPDATE records SET device_id=? WHERE id=?",
                            (device_id, record["id"]),
                        )

                effective_ts_end, rejected = _bounded_record_end(
                    int(record["ts_start"]),
                    ts_end,
                    record.get("ts_end"),
                )
                await self.conn.execute(
                    "UPDATE records SET ts_end=?, updated_at=? WHERE id=?",
                    (effective_ts_end, now, record["id"]),
                )
                if device_id is not None:
                    await self.conn.execute(
                        """UPDATE devices SET last_seen_at=?
                           WHERE id=? AND last_seen_at<=?""",
                        (now, device_id, now - 60_000),
                    )
                await self.conn.commit()
                if rejected:
                    logger.warning(
                        "database.record_end_rejected",
                        record_id=record["id"],
                        requested_ts_end=ts_end,
                        stored_ts_end=effective_ts_end,
                    )
                return record["id"], effective_ts_end
            except Exception:
                await self.conn.rollback()
                raise

    async def touch_device(
        self,
        device_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        client_version: str | None = None,
        capabilities: list[str] | None = None,
    ) -> None:
        """Refresh liveness and the latest client-reported presentation data."""
        now = _now_ms()
        capabilities_json = (
            json.dumps(sorted(set(capabilities)), separators=(",", ":"))
            if capabilities is not None
            else None
        )
        async with self._lock:
            await self.conn.execute(
                """UPDATE devices SET
                   name=CASE WHEN name='' AND COALESCE(?, '')<>'' THEN ? ELSE name END,
                   description=CASE WHEN description='' AND COALESCE(?, '')<>''
                                    THEN ? ELSE description END,
                   reported_name=COALESCE(?, reported_name),
                   reported_description=COALESCE(?, reported_description),
                   client_version=COALESCE(?, client_version),
                   capabilities_json=COALESCE(?, capabilities_json),
                   last_seen_at=CASE WHEN last_seen_at<=? THEN ? ELSE last_seen_at END
                   WHERE id=? AND (
                       last_seen_at<=?
                       OR (? IS NOT NULL AND reported_name<>?)
                       OR (? IS NOT NULL AND reported_description<>?)
                       OR (? IS NOT NULL AND client_version<>?)
                       OR (? IS NOT NULL AND capabilities_json<>?)
                   )""",
                (
                    name,
                    name,
                    description,
                    description,
                    name,
                    description,
                    client_version,
                    capabilities_json,
                    now - 60_000,
                    now,
                    device_id,
                    now - 60_000,
                    name,
                    name,
                    description,
                    description,
                    client_version,
                    client_version,
                    capabilities_json,
                    capabilities_json,
                ),
            )
            await self.conn.commit()

    async def list_devices(self) -> list[dict]:
        async with self._lock:
            async with self.conn.execute(
                "SELECT * FROM devices ORDER BY last_seen_at DESC, id"
            ) as cur:
                rows = await cur.fetchall()
        devices = [dict(row) for row in rows]
        for device in devices:
            device["capabilities"] = json.loads(device.pop("capabilities_json"))
            # The fingerprint is an internal binding primitive, not admin API data.
            device.pop("token_fingerprint", None)
        return devices

    async def count_unknown_device_records(self) -> int:
        async with self._lock:
            async with self.conn.execute(
                "SELECT COUNT(*) FROM records WHERE device_id IS NULL"
            ) as cur:
                row = await cur.fetchone()
        return int(row[0]) if row else 0

    async def device_labels(self) -> dict[str, str]:
        """``{device_id: human label}`` for prompts and read-side grouping.

        Prefers the admin-set ``name``, then the client-reported name, then a
        short id — so an un-named device is still distinguishable. Records with
        a NULL ``device_id`` are labelled by callers via ``UNKNOWN_DEVICE``.
        """
        async with self._lock:
            async with self.conn.execute("SELECT id, name, reported_name FROM devices") as cur:
                rows = await cur.fetchall()
        return {
            row["id"]: (row["name"] or row["reported_name"] or f"设备 {row['id'][:8]}")
            for row in rows
        }

    async def update_device(self, device_id: str, *, name: str, description: str) -> bool:
        async with self._lock:
            cur = await self.conn.execute(
                "UPDATE devices SET name=?, description=? WHERE id=?",
                (name, description, device_id),
            )
            await self.conn.commit()
            return bool(cur.rowcount)

    async def set_device_revoked(self, device_id: str, *, revoked: bool) -> bool:
        """Toggle one source identity; bearer credential revocation is separate.

        A bearer token may authorize multiple devices in this first protocol
        version. Revoking a device blocks that UUID, but administrators must
        revoke the token itself to withdraw upload authority altogether.
        """
        async with self._lock:
            cur = await self.conn.execute(
                "UPDATE devices SET revoked_at=? WHERE id=?",
                (_now_ms() if revoked else None, device_id),
            )
            await self.conn.commit()
            return bool(cur.rowcount)

    async def close_record(self, record_id: str, ts_end: int | None = None) -> bool:
        """Set ts_end on a record (e.g. when window switches away).

        When `ts_end` is None the server clock is used; HttpBackend passes the
        client's clock so the time the user actually stopped using the window
        is honoured rather than the time the server happened to receive the
        close call.

        Returns True iff a row was updated. Routes that need to surface a 404
        for an unknown id check this — silently returning False used to let
        a stale HttpBackend close calls go nowhere with no signal.
        """
        now = _now_ms()
        requested_ts_end = ts_end if ts_end is not None else now
        async with self._lock:
            async with self.conn.execute(
                "SELECT ts_start, ts_end FROM records WHERE id=?",
                (record_id,),
            ) as cur:
                row = await cur.fetchone()
            if row is None:
                return False
            ts_end_value, rejected = _bounded_record_end(
                int(row["ts_start"]),
                requested_ts_end,
                row["ts_end"],
            )
            cur = await self.conn.execute(
                "UPDATE records SET ts_end=?, updated_at=? WHERE id=?",
                (ts_end_value, now, record_id),
            )
            rowcount = cur.rowcount
            await cur.close()
            await self.conn.commit()
        if rejected:
            logger.warning(
                "database.record_end_rejected",
                record_id=record_id,
                requested_ts_end=requested_ts_end,
                stored_ts_end=ts_end_value,
            )
        return rowcount > 0

    async def _close_open_records_before(
        self,
        ts_cutoff: int,
        *,
        tail_ts: int | None,
        device_id: str | None = None,
    ) -> int:
        """Close any orphaned `records.ts_end IS NULL` rows older than `ts_cutoff`.

        For each open row, ts_end is set to the next plausible boundary:
          1. MIN(next.ts_start), if it is within `_MAX_ORPHAN_BRIDGE_MS`.
          2. Otherwise the `tail_ts` fallback, if it is within that same
             threshold.
          3. Otherwise the row's own ts_start, giving zero-duration. Old
             crash-orphans then render as points rather than day-spanning bars.

        Deliberately does NOT use ``records.updated_at`` as a fallback: the
        worker bumps it on transition / save_description, so an old orphan
        whose VLM completes long after the original capture would get an
        incorrectly-late ts_end — exactly the cross-day-bar bug we're fixing.

        Caller must hold ``self._lock`` AND is responsible for committing.
        Returns the number of rows updated.
        """
        now = _now_ms()
        if device_id is None:
            next_scope = " AND n.device_id IS NULL"
            outer_scope = " AND records.device_id IS NULL"
            next_scope_params = ()
            outer_scope_params = ()
        else:
            next_scope = " AND n.device_id = ?"
            outer_scope = " AND records.device_id = ?"
            next_scope_params = (device_id,)
            outer_scope_params = (device_id,)

        if tail_ts is None:
            sql = f"""UPDATE records
                     SET ts_end = COALESCE(
                             (SELECT MIN(n.ts_start) FROM records n
                              WHERE n.ts_start > records.ts_start
                                AND n.ts_start - records.ts_start <= ?{next_scope}),
                             records.ts_start
                         ),
                         updated_at = ?
                     WHERE ts_end IS NULL AND ts_start < ?{outer_scope}"""
            params: tuple = (
                _MAX_ORPHAN_BRIDGE_MS,
                *next_scope_params,
                now,
                ts_cutoff,
                *outer_scope_params,
            )
        else:
            sql = f"""UPDATE records
                     SET ts_end = COALESCE(
                             (SELECT MIN(n.ts_start) FROM records n
                              WHERE n.ts_start > records.ts_start
                                AND n.ts_start - records.ts_start <= ?{next_scope}),
                             CASE
                                 WHEN ? - records.ts_start <= ? THEN ?
                                 ELSE records.ts_start
                             END
                         ),
                         updated_at = ?
                     WHERE ts_end IS NULL AND ts_start < ?{outer_scope}"""
            params = (
                _MAX_ORPHAN_BRIDGE_MS,
                *next_scope_params,
                tail_ts,
                _MAX_ORPHAN_BRIDGE_MS,
                tail_ts,
                now,
                ts_cutoff,
                *outer_scope_params,
            )

        cur = await self.conn.execute(sql, params)
        rowcount = cur.rowcount
        await cur.close()
        return rowcount

    async def _close_open_records_by_device(
        self,
        ts_cutoff: int,
        *,
        tail_ts: int | None,
    ) -> int:
        """Expire open records across independent device timelines.

        Caller holds ``self._lock``. Each distinct device (including the NULL
        legacy/single-process scope) is healed separately so one machine's next
        timestamp can never become another machine's boundary.
        """
        async with self.conn.execute(
            "SELECT DISTINCT device_id FROM records WHERE ts_end IS NULL AND ts_start < ?",
            (ts_cutoff,),
        ) as cur:
            scopes = [row["device_id"] for row in await cur.fetchall()]
        healed = 0
        for scope in scopes:
            healed += await self._close_open_records_before(
                ts_cutoff,
                tail_ts=tail_ts,
                device_id=scope,
            )
        return healed

    async def expire_stale_open_records(self, now_ms: int | None = None) -> int:
        """Expire open activity leases that have had no observation for 5 minutes.

        This is online state-machine maintenance, not a startup repair sweep.
        Normal clients replace records every ~30 seconds; an older open row is
        necessarily orphaned. A plausible next record in the same device scope
        supplies the boundary, otherwise the row becomes a zero-duration point.
        """
        now = now_ms if now_ms is not None else _now_ms()
        cutoff = now - _MAX_ORPHAN_BRIDGE_MS
        async with self._lock:
            expired = await self._close_open_records_by_device(cutoff, tail_ts=None)
            if expired:
                await self.conn.commit()
        if expired:
            logger.info("database.activity_leases_expired", count=expired)
        return expired

    async def inspect_data_quality(self, now_ms: int | None = None) -> dict[str, int]:
        """Return aggregate repair candidates without reading screenshot content."""
        now = now_ms if now_ms is not None else _now_ms()
        queries = {
            "expired_open_records": (
                "SELECT COUNT(*) FROM records WHERE ts_end IS NULL AND ts_start < ?",
                (now - _MAX_ORPHAN_BRIDGE_MS,),
            ),
            "invalid_closed_spans": (
                """SELECT COUNT(*) FROM records
                   WHERE ts_end IS NOT NULL
                     AND (ts_end < ts_start OR ts_end - ts_start > ?)""",
                (_MAX_ORPHAN_BRIDGE_MS,),
            ),
            "successful_rows_with_stale_errors": (
                """SELECT COUNT(*) FROM analysis_results
                   WHERE status='vlm_done'
                     AND (error_code IS NOT NULL OR error_msg IS NOT NULL
                          OR next_retry_at IS NOT NULL OR locked_at IS NOT NULL)""",
                (),
            ),
            "completed_with_image_but_empty_description": (
                """SELECT COUNT(*)
                   FROM analysis_results ar
                   WHERE ar.status='vlm_done'
                     AND TRIM(COALESCE(ar.vlm_desc, ''))=''
                     AND NOT (
                         ar.category_final IS NOT NULL AND ar.vlm_model IS NULL
                     )
                     AND EXISTS (
                         SELECT 1 FROM screenshots s WHERE s.record_id=ar.record_id
                     )""",
                (),
            ),
            "completed_without_image": (
                """SELECT COUNT(*)
                   FROM analysis_results ar
                   WHERE ar.status='vlm_done'
                     AND TRIM(COALESCE(ar.vlm_desc, ''))=''
                     AND NOT EXISTS (
                         SELECT 1 FROM screenshots s WHERE s.record_id=ar.record_id
                     )""",
                (),
            ),
            "empty_narrated_summaries": (
                """SELECT COUNT(*) FROM summaries
                   WHERE status='narrated'
                     AND TRIM(COALESCE(description, ''))=''
                     AND TRIM(COALESCE(evaluation, ''))=''""",
                (),
            ),
            "summary_fts_rows": ("SELECT COUNT(*) FROM summaries_fts", ()),
            "narrated_summary_rows": (
                """SELECT COUNT(*) FROM summaries
                   WHERE COALESCE(description, '') != ''
                      OR COALESCE(evaluation, '') != ''""",
                (),
            ),
        }
        result: dict[str, int] = {}
        async with self._lock:
            for key, (sql, params) in queries.items():
                async with self.conn.execute(sql, params) as cur:
                    result[key] = int((await cur.fetchone())[0])
        return result

    async def repair_data_quality(self, now_ms: int | None = None) -> dict[str, int]:
        """Repair deterministic metadata defects; never reads or deletes images.

        The caller is responsible for taking a SQLite backup first. All changes
        are one transaction: expire abandoned activity leases, repair impossible
        closed spans using a plausible same-device successor when available,
        clear stale retry errors from successful rows, requeue falsely-successful
        image analyses and empty narratives, and rebuild the derived summary FTS
        index. Records that truly have no screenshot remain completed-by-skip.
        """
        now = now_ms if now_ms is not None else _now_ms()
        async with self._lock:
            try:
                await self.conn.execute("BEGIN IMMEDIATE")
                expired = await self._close_open_records_by_device(
                    now - _MAX_ORPHAN_BRIDGE_MS,
                    tail_ts=None,
                )
                cur = await self.conn.execute(
                    """UPDATE records
                       SET ts_end = COALESCE(
                               (SELECT MIN(n.ts_start) FROM records n
                                WHERE n.ts_start > records.ts_start
                                  AND n.ts_start - records.ts_start <= ?
                                  AND n.device_id IS records.device_id),
                               records.ts_start
                           ),
                           updated_at = ?
                       WHERE ts_end IS NOT NULL
                         AND (ts_end < ts_start OR ts_end - ts_start > ?)""",
                    (_MAX_ORPHAN_BRIDGE_MS, now, _MAX_ORPHAN_BRIDGE_MS),
                )
                repaired_spans = cur.rowcount
                await cur.close()
                cur = await self.conn.execute(
                    """UPDATE analysis_results
                       SET error_code=NULL, error_msg=NULL, next_retry_at=NULL,
                           started_at=COALESCE(started_at, locked_at),
                           locked_at=NULL, updated_at=?
                       WHERE status='vlm_done'
                         AND (error_code IS NOT NULL OR error_msg IS NOT NULL
                              OR next_retry_at IS NOT NULL OR locked_at IS NOT NULL)""",
                    (now,),
                )
                cleared_errors = cur.rowcount
                await cur.close()
                cur = await self.conn.execute(
                    """UPDATE analysis_results
                       SET status='pending_vlm', retry_count=0,
                           error_code=NULL, error_msg=NULL, next_retry_at=NULL,
                           locked_at=NULL, queued_at=?, started_at=NULL,
                           done_at=NULL, updated_at=?
                       WHERE status='vlm_done'
                         AND TRIM(COALESCE(vlm_desc, ''))=''
                         AND NOT (
                             category_final IS NOT NULL AND vlm_model IS NULL
                         )
                         AND EXISTS (
                             SELECT 1 FROM screenshots s
                             WHERE s.record_id=analysis_results.record_id
                         )""",
                    (now, now),
                )
                requeued_empty_vlm = cur.rowcount
                await cur.close()
                if requeued_empty_vlm:
                    await self.conn.execute(
                        """UPDATE records
                           SET status='pending_vlm', updated_at=?
                           WHERE id IN (
                               SELECT ar.record_id FROM analysis_results ar
                               WHERE ar.status='pending_vlm'
                                 AND TRIM(COALESCE(ar.vlm_desc, ''))=''
                                 AND NOT (
                                     ar.category_final IS NOT NULL AND ar.vlm_model IS NULL
                                 )
                                 AND EXISTS (
                                     SELECT 1 FROM screenshots s
                                     WHERE s.record_id=ar.record_id
                                 )
                           )""",
                        (now,),
                    )
                cur = await self.conn.execute(
                    """UPDATE summaries
                       SET status='pending_summary', description=NULL,
                           evaluation=NULL, body_json=NULL, src_tokens=NULL,
                           out_tokens=NULL, compression_ratio=NULL,
                           locked_at=NULL, updated_at=?
                       WHERE status='narrated'
                         AND TRIM(COALESCE(description, ''))=''
                         AND TRIM(COALESCE(evaluation, ''))=''""",
                    (now,),
                )
                requeued_empty = cur.rowcount
                await cur.close()
                await self._rebuild_summary_fts_locked()
                async with self.conn.execute("SELECT COUNT(*) FROM summaries_fts") as cur:
                    fts_rows = int((await cur.fetchone())[0])
                await self.conn.commit()
            except Exception:
                await self.conn.rollback()
                raise
        return {
            "expired_open_records": expired,
            "repaired_closed_spans": repaired_spans,
            "cleared_success_errors": cleared_errors,
            "requeued_empty_vlm": requeued_empty_vlm,
            "requeued_empty_summaries": requeued_empty,
            "summary_fts_rows": fts_rows,
        }

    async def mark_pending(self, record_id: str) -> None:
        now = _now_ms()
        async with self._lock:
            await self.conn.execute(
                """INSERT OR IGNORE INTO analysis_results
                   (record_id, status, updated_at, queued_at)
                   VALUES (?, 'pending_vlm', ?, ?)""",
                (record_id, now, now),
            )
            await self.conn.execute(
                "UPDATE records SET status='pending_vlm', updated_at=?"
                " WHERE id=? AND status='captured'",
                (now, record_id),
            )
            await self.conn.commit()

    async def requeue_skipped_for_vlm(self, record_id: str) -> bool:
        """Re-enqueue a record short-circuited to ``vlm_done`` with no image.

        Ingest delivers a record's metadata first and its screenshot seconds
        later as a separate call (HttpBackend's record-then-screenshot pattern
        + the 1.5s capture delay + outbox/network lag → a 2–30s gap). The
        1s-poll worker routinely claims the record before the screenshot lands,
        finds ``screenshot_path`` empty, and parks it in ``vlm_done`` with no
        description (``worker.vlm_skipped_no_image``). When the screenshot
        finally arrives we flip that exact terminal state back to ``pending_vlm``
        so the worker re-describes + classifies it WITH the image.

        Gated on ``vlm_desc IS NULL``: the success path always writes
        ``vlm_desc`` before ``vlm_done``, so only the no-image skip leaves
        ``vlm_done`` with a NULL description — a genuinely-described record is
        never disturbed. Idempotent (no-op once re-enqueued / already described).
        Returns True iff a row was re-enqueued.
        """
        now = _now_ms()
        async with self._lock:
            async with self.conn.execute(
                """UPDATE analysis_results
                   SET status='pending_vlm', locked_at=NULL, next_retry_at=NULL,
                       queued_at=?, started_at=NULL, updated_at=?
                   WHERE record_id=? AND status='vlm_done' AND vlm_desc IS NULL""",
                (now, now, record_id),
            ) as cur:
                changed = cur.rowcount > 0
            if changed:
                await self.conn.execute(
                    "UPDATE records SET status='pending_vlm', updated_at=?"
                    " WHERE id=? AND status='vlm_done'",
                    (now, record_id),
                )
            await self.conn.commit()
        return changed

    async def query_records(
        self,
        start_ms: int,
        end_ms: int,
        limit: int = 200,
        cursor: str | None = None,
        app_name: str | None = None,
        apps: list[str] | None = None,
        categories: list[str] | None = None,
        keyword: str | None = None,
        device_id: str | None = None,
        order: str = "asc",
    ) -> list[dict]:
        """Query records over a time window with optional filters.

        ``order`` controls ts_start direction. Behavior depends on keyword:
        - no keyword / short-keyword LIKE: pure ts_start sort in given direction
        - FTS5 keyword (≥3 chars): primary key is BM25 relevance (most-relevant
          first, non-negotiable — keyword search is about relevance). ``order``
          becomes the secondary sort: same-score rows are broken by ts_start
          in the requested direction. Default 'asc' preserves timeline-view
          semantics that the frontend depends on; callers wanting "most recent
          N" pass 'desc'.
        """
        order_dir = "DESC" if order.lower() == "desc" else "ASC"

        conditions = ["r.ts_start BETWEEN ? AND ?"]
        where_params: list[Any] = [start_ms, end_ms]

        if cursor is not None:
            conditions.append("r.ts_start > (SELECT ts_start FROM records WHERE id=?)")
            where_params.append(cursor)

        if app_name:
            conditions.append("r.app_name = ?")
            where_params.append(app_name)

        if apps:
            placeholders = ",".join("?" * len(apps))
            conditions.append(f"r.app_name IN ({placeholders})")
            where_params.extend(apps)

        if categories:
            placeholders = ",".join("?" * len(categories))
            conditions.append(f"a.category_final IN ({placeholders})")
            where_params.extend(categories)

        if device_id == UNKNOWN_DEVICE:
            conditions.append("r.device_id IS NULL")
        elif device_id is not None:
            conditions.append("r.device_id = ?")
            where_params.append(device_id)

        # Keyword strategy: trigram-FTS5 MATCH for ≥3-char queries (CJK-friendly,
        # BM25-ranked), multi-field LIKE for <3 chars (so "VS" / "鸣潮" still
        # work — trigram requires 3+ chars to match). Both routes search the
        # same 5 fields: window_title, app_name, process_name, url, vlm_desc.
        use_fts = False
        fts_match: str | None = None
        if keyword:
            kw = keyword.strip()
            if len(kw) >= _FTS_MIN_LEN:
                use_fts = True
                # Quote keyword as a phrase so FTS5 doesn't choke on punctuation
                # or treat AND/OR/NEAR as operators.
                fts_match = _fts_query(kw)
            else:
                # Short keyword: multi-field LIKE so 1-2 char queries still hit.
                conditions.append(
                    "(r.window_title LIKE ? ESCAPE '\\' "
                    "OR r.app_name LIKE ? ESCAPE '\\' "
                    "OR r.process_name LIKE ? ESCAPE '\\' "
                    "OR r.url LIKE ? ESCAPE '\\' "
                    "OR a.vlm_desc LIKE ? ESCAPE '\\')"
                )
                escaped = kw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                like = f"%{escaped}%"
                where_params.extend([like, like, like, like, like])

        where = " AND ".join(conditions)

        # BM25 path uses a CTE so bm25() is called in the same query level
        # as the FTS5 MATCH (FTS5 aux functions only work in that context;
        # the old subquery-without-MATCH form silently returned a constant
        # and the supposed "BM25 ranking" was actually insertion order).
        # The CTE is also INNER-JOINed back to records, which doubles as the
        # FTS filter (replaces the old `r.id IN (...)` form).
        if use_fts:
            sql = """
                WITH fts_hits AS (
                    SELECT record_id, bm25(records_fts) AS rank_score
                    FROM records_fts WHERE records_fts MATCH ?
                )
                SELECT r.*, a.vlm_desc, a.category_final, a.confidence,
                       s.thumb_path, s.image_path,
                       (SELECT COUNT(*) FROM screenshots
                        WHERE record_id = r.id AND deleted_at IS NULL
                       ) AS screenshot_count
                FROM records r
                JOIN fts_hits h ON h.record_id = r.id
                LEFT JOIN analysis_results a ON a.record_id = r.id
                LEFT JOIN (
                    SELECT record_id, MIN(thumb_path) AS thumb_path,
                           MIN(path) AS image_path
                    FROM screenshots
                    WHERE deleted_at IS NULL
                    GROUP BY record_id
                ) s ON s.record_id = r.id
                WHERE {where}
                ORDER BY h.rank_score ASC, r.ts_start {direction}
                LIMIT ?
            """.format(where=where, direction=order_dir)
            params: list[Any] = [fts_match, *where_params, limit]
        else:
            sql = """
                SELECT r.*, a.vlm_desc, a.category_final, a.confidence,
                       s.thumb_path, s.image_path,
                       (SELECT COUNT(*) FROM screenshots
                        WHERE record_id = r.id AND deleted_at IS NULL
                       ) AS screenshot_count
                FROM records r
                LEFT JOIN analysis_results a ON a.record_id = r.id
                LEFT JOIN (
                    SELECT record_id, MIN(thumb_path) AS thumb_path,
                           MIN(path) AS image_path
                    FROM screenshots
                    WHERE deleted_at IS NULL
                    GROUP BY record_id
                ) s ON s.record_id = r.id
                WHERE {where}
                ORDER BY r.ts_start {direction}
                LIMIT ?
            """.format(where=where, direction=order_dir)
            params = [*where_params, limit]

        async with self._lock:
            async with self.conn.execute(sql, params) as cur:
                rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def query_audit_records(
        self,
        start_ms: int = 0,
        end_ms: int = 9_999_999_999_999,
        limit: int = 50,
        cursor: str | None = None,
    ) -> list[dict]:
        """Audit-log feed: newest-first records joined with their analysis row.

        Distinct from :meth:`query_records` (timeline view) on purpose:
        - DESC by ``(ts_start, id)`` so the newest capture is first and ties are
          stable (``query_records``' ASC cursor ``r.ts_start > (...)`` is tie-
          unsafe and wrong-direction for an audit feed).
        - Selects the analysis state-machine columns (``a.status``, retries,
          error, vlm_latency, locked_at) plus a screenshot-lag/count subquery so
          the route can derive per-record status + latencies. ``r.status`` is
          NOT the source of truth for pipeline state (``claim_next_task`` does
          not mirror ``processing_vlm`` onto ``records``); ``a.status`` is — so
          both are returned, aliased apart.

        ``cursor`` is the compound keyset ``"{ts_start}_{id}"`` of the last row
        of the previous page (ts_start is an int, id a hyphenated uuid → the
        first ``_`` splits them unambiguously).
        """
        conditions = ["r.ts_start BETWEEN ? AND ?"]
        params: list[Any] = [start_ms, end_ms]

        if cursor:
            cur_ts_raw, _, cur_id = cursor.partition("_")
            try:
                cur_ts = int(cur_ts_raw)
            except ValueError:
                cur_ts = None
            if cur_ts is not None and cur_id:
                # Strict "older than the cursor row" in DESC order.
                conditions.append("(r.ts_start < ? OR (r.ts_start = ? AND r.id < ?))")
                params.extend([cur_ts, cur_ts, cur_id])

        where = " AND ".join(conditions)
        sql = f"""
            SELECT
                r.id, r.client_record_id, r.event_type, r.capture_reason,
                r.app_name, r.process_name, r.window_title, r.url,
                r.ts_start, r.ts_end, r.created_at, r.updated_at,
                r.status                AS record_status,
                a.status                AS analysis_status,
                a.category_final, a.category_suggested, a.confidence,
                a.retry_count, a.next_retry_at, a.error_code, a.error_msg,
                a.vlm_latency_ms, a.vlm_model, a.locked_at,
                a.queued_at, a.started_at, a.done_at, a.decision_trace,
                a.updated_at            AS analysis_updated_at,
                (a.vlm_desc IS NOT NULL) AS has_desc,
                length(a.vlm_desc)       AS desc_chars,
                (SELECT MIN(created_at) FROM screenshots
                   WHERE record_id = r.id AND deleted_at IS NULL) AS first_shot_at,
                (SELECT COUNT(*) FROM screenshots
                   WHERE record_id = r.id AND deleted_at IS NULL) AS screenshot_count
            FROM records r
            LEFT JOIN analysis_results a ON a.record_id = r.id
            WHERE {where}
            ORDER BY r.ts_start DESC, r.id DESC
            LIMIT ?
        """
        params.append(limit)

        async with self._lock:
            async with self.conn.execute(sql, params) as cur:
                rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def list_apps(self) -> list[dict]:
        """Return distinct app names with record counts, most-used first."""
        async with self._lock:
            async with self.conn.execute(
                """SELECT app_name AS name, COUNT(*) AS count
                   FROM records
                   WHERE app_name != ''
                   GROUP BY app_name
                   ORDER BY count DESC, name ASC"""
            ) as cur:
                rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def get_screenshots_with_records(self, screenshot_ids: list[str]) -> list[dict]:
        """Fetch rich metadata for the given screenshot ids (used by image search)."""
        if not screenshot_ids:
            return []
        placeholders = ",".join("?" * len(screenshot_ids))
        async with self._lock:
            async with self.conn.execute(
                f"""SELECT s.id AS screenshot_id, s.record_id, s.thumb_path,
                           r.ts_start, r.ts_end, r.app_name, r.window_title, r.url, r.device_id,
                           a.vlm_desc, a.category_final, a.confidence
                    FROM screenshots s
                    JOIN records r ON r.id = s.record_id
                    LEFT JOIN analysis_results a ON a.record_id = s.record_id
                    WHERE s.id IN ({placeholders}) AND s.deleted_at IS NULL""",
                screenshot_ids,
            ) as cur:
                rows = await cur.fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ #
    # LLM request ledger (powers /llm-log)                                 #
    # ------------------------------------------------------------------ #

    async def insert_llm_request(
        self,
        *,
        caller: str,
        model: str | None,
        ts_start: int,
        ts_end: int,
        duration_ms: int,
        status: str,
        prompt_tokens: int | None = None,
        completion_tokens: int | None = None,
        reasoning_tokens: int | None = None,
        total_tokens: int | None = None,
        prompt_chars: int | None = None,
        completion_chars: int | None = None,
        error: str | None = None,
    ) -> None:
        """Append one row to the unified LLM-request ledger. Fire-and-forget:
        called from the llm_log sink, must not raise into the LLM call path."""
        async with self._lock:
            await self._conn.execute(
                """INSERT INTO llm_requests
                       (id, caller, model, ts_start, ts_end, duration_ms, status,
                        prompt_tokens, completion_tokens, reasoning_tokens, total_tokens,
                        prompt_chars, completion_chars, error, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    _new_id(),
                    caller,
                    model,
                    ts_start,
                    ts_end,
                    duration_ms,
                    status,
                    prompt_tokens,
                    completion_tokens,
                    reasoning_tokens,
                    total_tokens,
                    prompt_chars,
                    completion_chars,
                    error,
                    _now_ms(),
                ),
            )
            await self._conn.commit()

    async def query_llm_requests(
        self,
        *,
        caller: str | None = None,
        status: str | None = None,
        before_ts: int | None = None,
        limit: int = 100,
    ) -> list[dict]:
        """Newest-first page of ledger rows. ``before_ts`` (a row's ts_start)
        is the keyset cursor — pass the last row's ts_start to page back."""
        where = ["1=1"]
        params: list = []
        if caller:
            where.append("caller = ?")
            params.append(caller)
        if status:
            where.append("status = ?")
            params.append(status)
        if before_ts is not None:
            where.append("ts_start < ?")
            params.append(before_ts)
        params.append(max(1, min(limit, 2000)))
        async with self._lock:
            async with self._conn.execute(
                f"SELECT * FROM llm_requests WHERE {' AND '.join(where)} "
                f"ORDER BY ts_start DESC LIMIT ?",
                params,
            ) as cur:
                rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def llm_request_stats(self, *, since_ts: int | None = None) -> dict:
        """Aggregate counts/tokens for the ledger header (optionally since a ts)."""
        clause = "WHERE ts_start >= ?" if since_ts is not None else ""
        params = [since_ts] if since_ts is not None else []
        async with self._lock:
            async with self._conn.execute(
                f"""SELECT COUNT(*) n,
                           SUM(status='error') n_error,
                           SUM(COALESCE(prompt_tokens,0)) prompt_tokens,
                           SUM(COALESCE(completion_tokens,0)) completion_tokens,
                           SUM(COALESCE(reasoning_tokens,0)) reasoning_tokens,
                           AVG(duration_ms) avg_duration_ms
                    FROM llm_requests {clause}""",
                params,
            ) as cur:
                row = await cur.fetchone()
        return dict(row) if row else {}

    # ------------------------------------------------------------------ #
    # Screenshots                                                          #
    # ------------------------------------------------------------------ #

    async def insert_screenshot(
        self,
        record_id: str,
        path: str,
        thumb_path: str | None,
        width: int,
        height: int,
        hash_sha256: str,
        privacy_level: str = "normal",
        phash: bytes | None = None,
    ) -> tuple[str, bool]:
        """Insert a screenshot row; returns ``(screenshot_id, was_new)``.

        Idempotent on ``(record_id, hash_sha256)``: if the same screenshot was
        already inserted for this record (outbox at-least-once replay) we
        return the existing id with ``was_new=False`` so the caller can skip
        side-effects like phash_index.insert.
        """
        screenshot_id = _new_id()
        now = _now_ms()
        async with self._lock:
            try:
                await self.conn.execute(
                    """INSERT INTO screenshots
                       (id, record_id, path, thumb_path, width, height,
                        hash_sha256, phash, privacy_level, created_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (
                        screenshot_id,
                        record_id,
                        path,
                        thumb_path,
                        width,
                        height,
                        hash_sha256,
                        phash,
                        privacy_level,
                        now,
                    ),
                )
                await self.conn.commit()
                return screenshot_id, True
            except aiosqlite.IntegrityError:
                # Duplicate (record_id, hash_sha256) — read back the id we already have.
                await self.conn.rollback()
                async with self.conn.execute(
                    "SELECT id FROM screenshots WHERE record_id=? AND hash_sha256=?",
                    (record_id, hash_sha256),
                ) as cur:
                    row = await cur.fetchone()
                if row is None:
                    # Should be impossible: UNIQUE violation but row missing on re-read.
                    raise
                return row["id"], False

    async def get_record_ts_start(self, record_id: str) -> int | None:
        """Return `records.ts_start` for the given record, or None if missing."""
        async with self._lock:
            async with self.conn.execute(
                "SELECT ts_start FROM records WHERE id=?", (record_id,)
            ) as cur:
                row = await cur.fetchone()
        return row["ts_start"] if row else None

    async def get_screenshots_for_record(self, record_id: str) -> list[dict]:
        async with self._lock:
            return await self._get_screenshots_for_record_unlocked(record_id)

    async def _get_screenshots_for_record_unlocked(self, record_id: str) -> list[dict]:
        # Explicit column list — `phash` BLOB is intentionally excluded so the
        # row dict stays JSON-serializable when surfaced via the API.
        async with self.conn.execute(
            """SELECT id, record_id, path, thumb_path, width, height,
                      hash_sha256, deleted_at, privacy_level, created_at
               FROM screenshots WHERE record_id=? AND deleted_at IS NULL""",
            (record_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ #
    # Analysis worker                                                      #
    # ------------------------------------------------------------------ #

    async def claim_next_task(self, kind: str) -> dict | None:
        """Atomically claim the next task in `kind` state and flip it to processing.

        ``kind`` is the queue name (e.g. ``pending_vlm``); the in-flight status
        is ``processing_<base>`` where ``<base>`` strips the ``pending_`` prefix.
        That way ``reclaim_stale_tasks`` can map ``processing_vlm`` back to
        ``pending_vlm`` cleanly with a simple prefix swap.

        Single UPDATE...WHERE...IN(SELECT)...RETURNING avoids the race that the
        old SELECT-then-UPDATE form had under multiple concurrent workers.
        """
        now = _now_ms()
        base = kind.removeprefix("pending_")
        processing = f"processing_{base}"
        async with self._lock:
            async with self.conn.execute(
                """UPDATE analysis_results
                   SET status = ?, locked_at = ?, started_at = ?, updated_at = ?
                   WHERE record_id = (
                       SELECT record_id FROM analysis_results
                       WHERE status = ? AND (next_retry_at IS NULL OR next_retry_at <= ?)
                       ORDER BY updated_at ASC
                       LIMIT 1
                   ) AND status = ?
                   RETURNING record_id, retry_count""",
                (processing, now, now, now, kind, now, kind),
            ) as cur:
                row = await cur.fetchone()
            await self.conn.commit()
        if row is None:
            return None
        return {"record_id": row["record_id"], "retry_count": row["retry_count"]}

    async def get_record_meta(self, record_id: str) -> dict | None:
        """Return record metadata + first non-deleted screenshot path for VLM.

        Returns:
            {"record_id", "window_title", "app_name", "url", "screenshot_path"}
            or None if missing. app_name/url feed the category rule hook.
        """
        async with self._lock:
            async with self.conn.execute(
                """SELECT r.window_title AS window_title,
                          r.app_name AS app_name,
                          r.url AS url,
                          (SELECT path FROM screenshots
                           WHERE record_id = r.id AND deleted_at IS NULL
                           ORDER BY created_at ASC LIMIT 1) AS screenshot_path
                   FROM records r
                   WHERE r.id = ?""",
                (record_id,),
            ) as cur:
                row = await cur.fetchone()
        if row is None:
            return None
        return {
            "record_id": record_id,
            "window_title": row["window_title"],
            "app_name": row["app_name"],
            "url": row["url"],
            "screenshot_path": row["screenshot_path"],
        }

    async def mark_error_retryable(
        self,
        record_id: str,
        error_msg: str,
        retry_count: int,
        next_retry_at: int,
    ) -> None:
        """Bounce a task back to pending with backoff so it's re-claimed later."""
        now = _now_ms()
        async with self._lock:
            await self.conn.execute(
                """UPDATE analysis_results
                   SET status='pending_vlm',
                       error_msg=?,
                       retry_count=?,
                       next_retry_at=?,
                       locked_at=NULL,
                       queued_at=?,
                       started_at=NULL,
                       updated_at=?
                   WHERE record_id=?""",
                (error_msg, retry_count, next_retry_at, now, now, record_id),
            )
            await self.conn.execute(
                "UPDATE records SET status='pending_vlm', updated_at=? WHERE id=?",
                (now, record_id),
            )
            await self.conn.commit()

    async def save_description(
        self,
        record_id: str,
        desc: str,
        *,
        vlm_model: str | None = None,
        vlm_latency_ms: int | None = None,
    ) -> None:
        now = _now_ms()
        async with self._lock:
            async with self.conn.execute(
                "UPDATE analysis_results "
                "SET vlm_desc=?, vlm_model=?, vlm_latency_ms=?, updated_at=? "
                "WHERE record_id=?",
                (desc, vlm_model, vlm_latency_ms, now, record_id),
            ) as cur:
                rows_updated = cur.rowcount
            # Sync vlm_desc into FTS index so subsequent searches can hit it.
            # UPDATE is a no-op on records inserted before the FTS column landed;
            # the migration backfill handles those.
            await self.conn.execute(
                "UPDATE records_fts SET vlm_desc = ? WHERE record_id = ?",
                (desc, record_id),
            )
            await self.conn.commit()
        if rows_updated == 0:
            logger.warning("database.save_description.not_found", record_id=record_id)

    async def save_text_embedding(self, record_id: str, vec: bytes, model: str) -> None:
        """Write a packed-float32 text embedding to ``analysis_results``.

        Worker calls this after a successful ``save_description`` + transition
        to ``vlm_done``. Idempotent — re-running just overwrites. Failures
        here must never propagate up to the worker loop (caller catches).
        """
        now = _now_ms()
        async with self._lock:
            async with self.conn.execute(
                "UPDATE analysis_results "
                "SET text_embedding=?, text_embedding_model=?, updated_at=? "
                "WHERE record_id=?",
                (vec, model, now, record_id),
            ) as cur:
                rows_updated = cur.rowcount
            await self.conn.commit()
        if rows_updated == 0:
            logger.warning("database.save_text_embedding.not_found", record_id=record_id)

    async def fetch_rows_needing_text_embedding(
        self, limit: int, exclude_ids: set[str] | None = None
    ) -> list[dict]:
        """Backfill candidates: have a non-empty vlm_desc but no text_embedding.

        ``exclude_ids`` lets the worker's backfill sweep skip poison rows that
        already failed this run so they don't re-block the queue head. The set
        is expected to stay tiny (real failures are rare), so the NOT IN clause
        is cheap.
        """
        clause = "vlm_desc IS NOT NULL AND vlm_desc != '' AND text_embedding IS NULL"
        params: list[Any] = []
        if exclude_ids:
            placeholders = ",".join("?" * len(exclude_ids))
            clause += f" AND record_id NOT IN ({placeholders})"
            params.extend(exclude_ids)
        params.append(limit)
        async with self._lock:
            async with self.conn.execute(
                f"SELECT record_id, vlm_desc FROM analysis_results WHERE {clause} LIMIT ?",
                params,
            ) as cur:
                rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def vector_search(
        self,
        query_vec: bytes,
        limit: int,
        start_ms: int = 0,
        end_ms: int = 9_999_999_999_999,
        *,
        device_id: str | None = None,
        apps: list[str] | None = None,
        categories: list[str] | None = None,
    ) -> list[tuple[str, float]]:
        """Cosine-rank records by text_embedding similarity to ``query_vec``.

        Returns ``[(record_id, score), ...]`` sorted by score desc (most
        similar first), capped at ``limit``. Only rows with a non-NULL
        text_embedding within the time window participate.

        Pure numpy over the BLOB column — no embedding client needed here; the
        caller embeds the query text and passes the packed float32 bytes. At
        our scale (hundreds–thousands of rows × 768 dims) the full scan is
        sub-10ms, so no ANN index yet.
        """
        import numpy as np  # noqa: PLC0415 — localized; keeps DB module import-light

        # Filters apply to the candidate set (before ranking), so a scoped
        # search returns the best N *within* the scope rather than a global
        # top-N that post-filtering then thins out.
        conditions = ["a.text_embedding IS NOT NULL", "r.ts_start BETWEEN ? AND ?"]
        params: list[Any] = [start_ms, end_ms]
        if device_id == UNKNOWN_DEVICE:
            conditions.append("r.device_id IS NULL")
        elif device_id is not None:
            conditions.append("r.device_id = ?")
            params.append(device_id)
        if apps:
            conditions.append(f"r.app_name IN ({','.join('?' * len(apps))})")
            params.extend(apps)
        if categories:
            conditions.append(f"a.category_final IN ({','.join('?' * len(categories))})")
            params.extend(categories)
        async with self._lock:
            async with self.conn.execute(
                "SELECT a.record_id, a.text_embedding "
                "FROM analysis_results a "
                "JOIN records r ON r.id = a.record_id "
                f"WHERE {' AND '.join(conditions)}",
                params,
            ) as cur:
                rows = await cur.fetchall()
        if not rows:
            return []

        q = np.frombuffer(query_vec, dtype=np.float32)
        qn = float(np.linalg.norm(q))
        if qn == 0.0:
            return []
        scored: list[tuple[str, float]] = []
        for r in rows:
            v = np.frombuffer(r["text_embedding"], dtype=np.float32)
            if v.shape != q.shape:
                # dim mismatch (model changed mid-DB) — skip rather than crash
                continue
            vn = float(np.linalg.norm(v))
            if vn == 0.0:
                continue
            scored.append((r["record_id"], float(np.dot(q, v) / (qn * vn))))
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored[:limit]

    async def transition(self, record_id: str, new_status: str) -> None:
        now = _now_ms()
        async with self._lock:
            if new_status == "vlm_done":
                # Stamp completion time on the terminal-success state (real
                # describe OR no-image skip). A re-enqueue→vlm_done overwrites it
                # with the latest completion — what total-latency wants.
                await self.conn.execute(
                    """UPDATE analysis_results
                       SET status=?, error_code=NULL, error_msg=NULL,
                           next_retry_at=NULL, locked_at=NULL,
                           updated_at=?, done_at=?
                       WHERE record_id=?""",
                    (new_status, now, now, record_id),
                )
            else:
                await self.conn.execute(
                    "UPDATE analysis_results SET status=?, updated_at=? WHERE record_id=?",
                    (new_status, now, record_id),
                )
            await self.conn.execute(
                "UPDATE records SET status=?, updated_at=? WHERE id=?",
                (new_status, now, record_id),
            )
            await self.conn.commit()

    async def mark_error_final(self, record_id: str, error_msg: str) -> None:
        """Park a task in `error_final` and mirror the status onto the record.

        Mirroring keeps `records.status` (driving the timeline / API view) in
        sync with `analysis_results.status` (driving the worker state machine);
        otherwise a row that exhausts retries can show `pending_vlm` or
        `processing_vlm` in the UI forever.
        """
        now = _now_ms()
        async with self._lock:
            await self.conn.execute(
                """UPDATE analysis_results
                   SET status='error_final', error_msg=?, locked_at=NULL, updated_at=?
                   WHERE record_id=?""",
                (error_msg, now, record_id),
            )
            await self.conn.execute(
                "UPDATE records SET status='error_final', updated_at=? WHERE id=?",
                (now, record_id),
            )
            await self.conn.commit()

    # ------------------------------------------------------------------ #
    # Feedback                                                             #
    # ------------------------------------------------------------------ #

    async def insert_feedback(
        self,
        record_id: str,
        action: str,
        category_before: str | None,
        category_after: str | None,
        tags_before: str | None = None,
        tags_after: str | None = None,
        user_note: str | None = None,
    ) -> str:
        feedback_id = _new_id()
        now = _now_ms()
        async with self._lock:
            await self.conn.execute(
                """INSERT INTO feedback
                   (id, record_id, action, category_before, category_after,
                    tags_before, tags_after, user_note, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    feedback_id,
                    record_id,
                    action,
                    category_before,
                    category_after,
                    tags_before,
                    tags_after,
                    user_note,
                    now,
                ),
            )
            # Update category_final in analysis_results when user edits
            if action == "edit" and category_after:
                await self.conn.execute(
                    """UPDATE analysis_results SET category_final=?, updated_at=?
                       WHERE record_id=?""",
                    (category_after, now, record_id),
                )
            await self.conn.commit()
        return feedback_id

    # ------------------------------------------------------------------ #
    # Categories                                                           #
    # ------------------------------------------------------------------ #

    async def get_categories(self, include_hidden: bool = False) -> list[dict]:
        query = "SELECT * FROM categories"
        if not include_hidden:
            query += " WHERE is_hidden=0"
        query += " ORDER BY name"
        async with self._lock:
            async with self.conn.execute(query) as cur:
                rows = await cur.fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ #
    # Settings                                                             #
    # ------------------------------------------------------------------ #

    async def get_setting(self, key: str, default: str | None = None) -> str | None:
        async with self._lock:
            async with self.conn.execute(
                "SELECT value_json FROM settings WHERE key=?", (key,)
            ) as cur:
                row = await cur.fetchone()
        return row["value_json"] if row else default

    async def set_setting(self, key: str, value_json: str) -> None:
        now = _now_ms()
        async with self._lock:
            await self.conn.execute(
                """INSERT OR REPLACE INTO settings (key, value_json, updated_at)
                   VALUES (?, ?, ?)""",
                (key, value_json, now),
            )
            await self.conn.commit()

    # ------------------------------------------------------------------ #
    # Reports (AI-generated insight dashboards)                            #
    # ------------------------------------------------------------------ #

    async def insert_report(
        self,
        scope: str,
        period_start: int,
        period_end: int,
        fmt: str,
        content: str,
        model: str | None = None,
    ) -> str:
        """Store one generated report. History is kept (append-only)."""
        report_id = _new_id()
        now = _now_ms()
        async with self._lock:
            await self.conn.execute(
                """INSERT INTO reports
                   (id, scope, period_start, period_end, format, content, model, created_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (report_id, scope, period_start, period_end, fmt, content, model, now),
            )
            await self.conn.commit()
        return report_id

    async def get_latest_report(self, scope: str) -> dict | None:
        """Return the most recently generated report for ``scope``, or None.

        Ties on created_at (same-ms inserts in tests) break by rowid so "latest"
        is always the last-inserted row.
        """
        async with self._lock:
            async with self.conn.execute(
                """SELECT id, scope, period_start, period_end, format, content, model, created_at
                   FROM reports WHERE scope=?
                   ORDER BY created_at DESC, rowid DESC LIMIT 1""",
                (scope,),
            ) as cur:
                row = await cur.fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------------ #
    # Housekeeping                                                         #
    # ------------------------------------------------------------------ #

    async def reclaim_stale_tasks(self, timeout_ms: int = 300_000) -> int:
        """Reset tasks stuck in processing_* back to pending_*.

        Called periodically to recover from worker crashes.
        Returns the number of tasks reclaimed.

        Handles both the current ``processing_<base>`` shape and the legacy
        ``processing_pending_<base>`` shape that older builds wrote — both map
        back to ``pending_<base>`` so an orphaned row is never lost.
        """
        now = _now_ms()
        cutoff = now - timeout_ms
        async with self._lock:
            async with self.conn.execute(
                """SELECT record_id, status FROM analysis_results
                   WHERE status LIKE 'processing_%' AND locked_at <= ?""",
                (cutoff,),
            ) as cur:
                rows = await cur.fetchall()

            count = 0
            for row in rows:
                pending_status = _processing_to_pending(row["status"])
                # Refresh queued_at so queue_wait_ms measures the post-reclaim
                # wait, not the crash window — matches the other re-enqueue paths
                # (mark_error_retryable / requeue_skipped_for_vlm) and the
                # "(re)enqueued to pending_vlm" contract on the column.
                await self.conn.execute(
                    "UPDATE analysis_results"
                    " SET status=?, locked_at=NULL, queued_at=?, started_at=NULL,"
                    " updated_at=? WHERE record_id=?",
                    (pending_status, now, now, row["record_id"]),
                )
                count += 1

            if count:
                await self.conn.commit()
                logger.info("database.reclaim_stale_tasks", count=count)
        return count

    # ------------------------------------------------------------------ #
    # Memory pyramid: summary cascade (5min → 1h → 6h → day → week)        #
    # ------------------------------------------------------------------ #

    async def _seed_schema_version(self) -> None:
        """Stamp the schema version — a marker, NOT a migration framework.

        Future ALTERs can gate on this integer instead of re-introspecting
        ``PRAGMA table_info`` every boot. ``INSERT OR IGNORE`` so an existing
        stamp wins; we never downgrade or rewrite past migrations onto it.
        Caller holds ``self._lock``.
        """
        await self.conn.execute(
            "INSERT OR IGNORE INTO settings(key, value_json, updated_at) "
            "VALUES ('schema_version', '1', ?)",
            (_now_ms(),),
        )
        await self.conn.commit()

    async def upsert_summary(
        self,
        *,
        grain: str,
        scope_key: str,
        window_start: int,
        window_end: int,
        day_local: str,
        metrics_json: str,
        record_count: int = 0,
        status: str = "pending_summary",
        source_hash: str | None = None,
    ) -> str:
        """Insert/replace a cascade row keyed by ``(grain, scope_key)``.

        Idempotent: re-running the rollup over the same window overwrites the
        same row (the UNIQUE index makes ``window ⇒ key`` collapse on conflict),
        so schedule overlap / crash replay never double-counts. ``id`` and
        ``created_at`` survive updates; ``updated_at`` is bookkeeping only.

        Re-emission trigger: ``source_hash`` is the input fingerprint. On a
        conflicting rebuild we compare the stored hash to the incoming one —
        ONLY when it changed (an underlying frame was added / reclassified /
        re-stamped, or a child's hash flipped) do we bump ``source_version`` and
        reset ``status`` (re-queueing the narrative stage). A pure idempotent
        rebuild with identical inputs keeps the existing status, so narrative
        progress isn't lost. This is what makes the cascade self-correct as
        late classification / edits land.

        Only the metric/identity columns are written here — the narrative
        columns (description / evaluation / body_json / *_tokens /
        compression_ratio / drill_down_hint / summary_embedding) are owned by
        the LLM narrative stage and left untouched on a metrics rebuild.
        Returns the row id (new on insert, existing on update).
        """
        now = _now_ms()
        new_id = _new_id()
        async with self._lock:
            async with self.conn.execute(
                """INSERT INTO summaries
                       (id, grain, scope_key, window_start, window_end, day_local,
                        metrics_json, record_count, status, source_hash,
                        created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(grain, scope_key) DO UPDATE SET
                       window_start = excluded.window_start,
                       window_end   = excluded.window_end,
                       day_local    = excluded.day_local,
                       metrics_json = excluded.metrics_json,
                       record_count = excluded.record_count,
                       source_hash  = excluded.source_hash,
                       -- Bump version + re-queue narrative ONLY when the input
                       -- fingerprint changed; a same-inputs rebuild is a no-op
                       -- for status so an already-narrativized row keeps progress.
                       source_version = summaries.source_version
                           + (CASE WHEN summaries.source_hash IS NOT excluded.source_hash
                                   THEN 1 ELSE 0 END),
                       status = CASE
                           WHEN summaries.source_hash IS NOT excluded.source_hash
                               THEN excluded.status
                           ELSE summaries.status
                       END,
                       updated_at   = excluded.updated_at
                   RETURNING id""",
                (
                    new_id,
                    grain,
                    scope_key,
                    window_start,
                    window_end,
                    day_local,
                    metrics_json,
                    record_count,
                    status,
                    source_hash,
                    now,
                    now,
                ),
            ) as cur:
                row = await cur.fetchone()
            await self.conn.commit()
        return row["id"] if row else new_id

    # ------------------------------------------------------------------ #
    # Per-device pyramid (device_summaries, W6)                            #
    # ------------------------------------------------------------------ #

    async def upsert_device_summary(
        self,
        *,
        device_scope: str,
        grain: str,
        scope_key: str,
        window_start: int,
        window_end: int,
        day_local: str,
        metrics_json: str,
        record_count: int = 0,
        status: str = "pending_summary",
        source_hash: str | None = None,
    ) -> str:
        """Per-device twin of :meth:`upsert_summary` (same re-emission rule:
        status resets only when ``source_hash`` changed)."""
        now = _now_ms()
        new_id = _new_id()
        async with self._lock:
            async with self.conn.execute(
                """INSERT INTO device_summaries
                       (id, grain, scope_key, device_scope, window_start, window_end,
                        day_local, metrics_json, record_count, status, source_hash,
                        created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(grain, scope_key, device_scope) DO UPDATE SET
                       window_start = excluded.window_start,
                       window_end   = excluded.window_end,
                       day_local    = excluded.day_local,
                       metrics_json = excluded.metrics_json,
                       record_count = excluded.record_count,
                       source_hash  = excluded.source_hash,
                       source_version = device_summaries.source_version
                           + (CASE WHEN device_summaries.source_hash IS NOT excluded.source_hash
                                   THEN 1 ELSE 0 END),
                       status = CASE
                           WHEN device_summaries.source_hash IS NOT excluded.source_hash
                               THEN excluded.status
                           ELSE device_summaries.status
                       END,
                       updated_at   = excluded.updated_at
                   RETURNING id""",
                (
                    new_id,
                    grain,
                    scope_key,
                    device_scope,
                    window_start,
                    window_end,
                    day_local,
                    metrics_json,
                    record_count,
                    status,
                    source_hash,
                    now,
                    now,
                ),
            ) as cur:
                row = await cur.fetchone()
            await self.conn.commit()
        return row["id"] if row else new_id

    async def get_device_summaries(
        self,
        grain: str,
        start_ms: int,
        end_ms: int,
        *,
        device_scope: str | None = None,
        overlap: bool = False,
        scope_key: str | None = None,
    ) -> list[dict]:
        """Device rows of ``grain``. Default selects ``window_start`` ∈
        ``[start_ms, end_ms)`` (children of a parent); ``overlap=True`` selects
        windows overlapping the range (day views). ``device_scope`` None = all
        devices; ``scope_key`` pins one window. Ordered by start, then device."""
        if overlap:
            conditions = ["grain = ?", "window_start < ?", "window_end > ?"]
            params: list[Any] = [grain, end_ms, start_ms]
        else:
            conditions = ["grain = ?", "window_start >= ?", "window_start < ?"]
            params = [grain, start_ms, end_ms]
        if device_scope is not None:
            conditions.append("device_scope = ?")
            params.append(device_scope)
        if scope_key is not None:
            conditions.append("scope_key = ?")
            params.append(scope_key)
        async with self._lock:
            async with self.conn.execute(
                f"SELECT * FROM device_summaries WHERE {' AND '.join(conditions)} "
                "ORDER BY window_start, device_scope",
                params,
            ) as cur:
                rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def get_pending_device_summaries(
        self, grain: str, start_ms: int, end_ms: int, before_ms: int, limit: int = 500
    ) -> list[dict]:
        """Finalized, still-pending device rows (all devices), oldest first."""
        async with self._lock:
            async with self.conn.execute(
                "SELECT * FROM device_summaries "
                "WHERE grain = ? AND status = 'pending_summary' "
                "AND window_start >= ? AND window_start < ? AND window_end <= ? "
                "ORDER BY window_start, device_scope LIMIT ?",
                (grain, start_ms, end_ms, before_ms, limit),
            ) as cur:
                rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def save_device_summary_narrative(
        self,
        summary_id: str,
        *,
        description: str,
        evaluation: str,
        body_json: str,
        src_tokens: int | None = None,
        out_tokens: int | None = None,
        compression_ratio: float | None = None,
        status: str = "narrated",
    ) -> None:
        now = _now_ms()
        async with self._lock:
            await self.conn.execute(
                "UPDATE device_summaries SET description=?, evaluation=?, body_json=?, "
                "src_tokens=?, out_tokens=?, compression_ratio=?, status=?, updated_at=? "
                "WHERE id=?",
                (
                    description,
                    evaluation,
                    body_json,
                    src_tokens,
                    out_tokens,
                    compression_ratio,
                    status,
                    now,
                    summary_id,
                ),
            )
            await self.conn.execute(
                "DELETE FROM device_summaries_fts WHERE summary_id=?", (summary_id,)
            )
            await self.conn.execute(
                """INSERT INTO device_summaries_fts
                       (summary_id, grain, device_scope, description, evaluation)
                   SELECT id, grain, device_scope, COALESCE(description, ''),
                          COALESCE(evaluation, '')
                   FROM device_summaries WHERE id=?""",
                (summary_id,),
            )
            await self.conn.commit()

    async def search_device_summaries_text(
        self,
        query: str,
        start_ms: int,
        end_ms: int,
        *,
        device_scope: str | None = None,
        grains: list[str] | None = None,
        limit: int = 50,
        contained: bool = False,
    ) -> list[dict]:
        """Per-device twin of :meth:`search_summaries_text`."""
        q = (query or "").strip()
        if not q:
            return []
        conditions = ["s.window_start < ?", "s.window_end > ?"]
        params: list[Any] = [end_ms, start_ms]
        if contained:
            conditions.extend(["s.window_start >= ?", "s.window_end <= ?"])
            params.extend([start_ms, end_ms])
        if grains:
            conditions.append(f"s.grain IN ({','.join('?' * len(grains))})")
            params.extend(grains)
        if device_scope is not None:
            conditions.append("s.device_scope = ?")
            params.append(device_scope)
        where = " AND ".join(conditions)
        if len(q) >= _FTS_MIN_LEN:
            sql = f"""
                WITH hits AS (
                    SELECT summary_id, bm25(device_summaries_fts) AS match_rank
                    FROM device_summaries_fts WHERE device_summaries_fts MATCH ?
                )
                SELECT s.*, h.match_rank FROM device_summaries s
                JOIN hits h ON h.summary_id = s.id
                WHERE {where}
                ORDER BY h.match_rank, s.window_start DESC
                LIMIT ?"""
            args = [_fts_query(q), *params, limit]
        else:
            like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            sql = f"""
                SELECT s.*, NULL AS match_rank FROM device_summaries s
                WHERE {where}
                  AND (s.description LIKE ? ESCAPE '\\' OR s.evaluation LIKE ? ESCAPE '\\'
                       OR s.body_json LIKE ? ESCAPE '\\')
                ORDER BY s.window_start DESC
                LIMIT ?"""
            args = [*params, like, like, like, limit]
        async with self._lock:
            async with self.conn.execute(sql, args) as cur:
                rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def get_summary(self, grain: str, scope_key: str) -> dict | None:
        """Fetch a single cascade row, or None."""
        async with self._lock:
            async with self.conn.execute(
                "SELECT * FROM summaries WHERE grain = ? AND scope_key = ?",
                (grain, scope_key),
            ) as cur:
                row = await cur.fetchone()
        return dict(row) if row else None

    async def search_summaries_text(
        self,
        query: str,
        start_ms: int,
        end_ms: int,
        *,
        grains: list[str] | None = None,
        limit: int = 50,
        contained: bool = False,
    ) -> list[dict]:
        """Narrated summary windows overlapping ``[start_ms, end_ms)`` whose
        narrative matches ``query``, best match first.

        ≥3-char queries use ``summaries_fts`` (trigram, BM25); shorter ones fall
        back to LIKE over description / evaluation / key points, ordered by
        recency. Each row carries ``match_rank`` (lower = better, BM25 path).
        """
        q = (query or "").strip()
        if not q:
            return []
        conditions = ["s.window_start < ?", "s.window_end > ?"]
        params: list[Any] = [end_ms, start_ms]
        if contained:
            conditions.extend(["s.window_start >= ?", "s.window_end <= ?"])
            params.extend([start_ms, end_ms])
        if grains:
            conditions.append(f"s.grain IN ({','.join('?' * len(grains))})")
            params.extend(grains)
        where = " AND ".join(conditions)
        if len(q) >= _FTS_MIN_LEN:
            sql = f"""
                WITH hits AS (
                    SELECT summary_id, bm25(summaries_fts) AS match_rank
                    FROM summaries_fts WHERE summaries_fts MATCH ?
                )
                SELECT s.*, h.match_rank FROM summaries s
                JOIN hits h ON h.summary_id = s.id
                WHERE {where}
                ORDER BY h.match_rank, s.window_start DESC
                LIMIT ?"""
            args = [_fts_query(q), *params, limit]
        else:
            like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            sql = f"""
                SELECT s.*, NULL AS match_rank FROM summaries s
                WHERE {where}
                  AND (s.description LIKE ? ESCAPE '\\' OR s.evaluation LIKE ? ESCAPE '\\'
                       OR s.body_json LIKE ? ESCAPE '\\')
                ORDER BY s.window_start DESC
                LIMIT ?"""
            args = [*params, like, like, like, limit]
        async with self._lock:
            async with self.conn.execute(sql, args) as cur:
                rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def get_summaries_overlapping(self, grain: str, start_ms: int, end_ms: int) -> list[dict]:
        """Cascade rows of ``grain`` whose window OVERLAPS ``[start_ms, end_ms)``.

        Unlike :meth:`get_summaries_in_range` (window_start in range), this catches
        coarse windows that *contain* the range — e.g. the ``week`` row whose start
        is days before a given day. Used by the /summaries day view (pyramid panel).
        """
        async with self._lock:
            async with self.conn.execute(
                "SELECT * FROM summaries "
                "WHERE grain = ? AND window_start < ? AND window_end > ? "
                "ORDER BY window_start",
                (grain, end_ms, start_ms),
            ) as cur:
                rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def get_summaries_in_range(self, grain: str, start_ms: int, end_ms: int) -> list[dict]:
        """Cascade rows of ``grain`` whose ``window_start`` ∈ ``[start_ms, end_ms)``.

        Half-open + ordered by ``window_start`` so the rollup builder can group a
        grain's children into their parent windows deterministically.
        """
        async with self._lock:
            async with self.conn.execute(
                "SELECT * FROM summaries "
                "WHERE grain = ? AND window_start >= ? AND window_start < ? "
                "ORDER BY window_start",
                (grain, start_ms, end_ms),
            ) as cur:
                rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def get_pending_summaries(
        self, grain: str, start_ms: int, end_ms: int, before_ms: int, limit: int = 500
    ) -> list[dict]:
        """Finalized rows of ``grain`` still awaiting a narrative: status
        'pending_summary', ``window_start`` ∈ [start_ms, end_ms), and
        ``window_end <= before_ms`` (= 'now', so an open window is never
        narrated). Oldest-first so a bottom-up pass narrates children first.
        """
        async with self._lock:
            async with self.conn.execute(
                "SELECT * FROM summaries "
                "WHERE grain = ? AND status = 'pending_summary' "
                "AND window_start >= ? AND window_start < ? AND window_end <= ? "
                "ORDER BY window_start LIMIT ?",
                (grain, start_ms, end_ms, before_ms, limit),
            ) as cur:
                rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def save_summary_narrative(
        self,
        summary_id: str,
        *,
        description: str,
        evaluation: str,
        body_json: str,
        src_tokens: int | None = None,
        out_tokens: int | None = None,
        compression_ratio: float | None = None,
        status: str = "narrated",
    ) -> None:
        """Persist the narrative stage's output onto a summary row (metrics +
        identity columns untouched)."""
        now = _now_ms()
        async with self._lock:
            await self.conn.execute(
                "UPDATE summaries SET description=?, evaluation=?, body_json=?, "
                "src_tokens=?, out_tokens=?, compression_ratio=?, status=?, updated_at=? "
                "WHERE id=?",
                (
                    description,
                    evaluation,
                    body_json,
                    src_tokens,
                    out_tokens,
                    compression_ratio,
                    status,
                    now,
                    summary_id,
                ),
            )
            # FTS5 has no UPSERT constraint. Delete+insert keeps exactly one
            # current row per summary across retries and forced re-narration.
            await self.conn.execute(
                "DELETE FROM summaries_fts WHERE summary_id=?",
                (summary_id,),
            )
            await self.conn.execute(
                """INSERT INTO summaries_fts
                       (summary_id, grain, description, evaluation)
                   SELECT id, grain, COALESCE(description, ''), COALESCE(evaluation, '')
                   FROM summaries WHERE id=?""",
                (summary_id,),
            )
            await self.conn.commit()

    async def rebuild_summary_fts(self) -> int:
        """Rebuild the derived summary text index without touching narratives."""
        async with self._lock:
            await self._rebuild_summary_fts_locked()
            async with self.conn.execute("SELECT COUNT(*) FROM summaries_fts") as cur:
                count = int((await cur.fetchone())[0])
            await self.conn.commit()
        return count

    async def _rebuild_summary_fts_locked(self) -> None:
        """Lock-held core used by explicit repair and the public rebuild call."""
        await self.conn.execute("DELETE FROM summaries_fts")
        await self.conn.execute(
            """INSERT INTO summaries_fts
                   (summary_id, grain, description, evaluation)
               SELECT id, grain, COALESCE(description, ''), COALESCE(evaluation, '')
               FROM summaries
               WHERE COALESCE(description, '') != ''
                  OR COALESCE(evaluation, '') != ''"""
        )

    async def get_category_final(self, record_id: str) -> str | None:
        """Return analysis_results.category_final for a record, or None."""
        async with self._lock:
            async with self.conn.execute(
                "SELECT category_final FROM analysis_results WHERE record_id=?",
                (record_id,),
            ) as cur:
                row = await cur.fetchone()
        return row["category_final"] if row else None

    async def set_category_final(
        self,
        record_id: str,
        category: str,
        *,
        category_suggested: str | None = None,
        confidence: float | None = None,
        decision_trace: str | None = None,
    ) -> None:
        """Authoritatively set ``category_final``, creating the analysis row if
        the worker hasn't processed this record yet.

        Used by the agent's ``apply_label`` tool: a user / AI can label a record
        that has no VLM analysis row. We seed the row as ``vlm_done`` on first
        touch so the worker queue (which claims ``pending_vlm``) won't re-process
        and clobber the manual label; rows that already exist keep their status.

        The worker passes ``category_suggested`` (the VLM's raw pick before any
        rule override), ``confidence`` and ``decision_trace`` (the vote breakdown
        from ``decide_category``). Manual labels pass none of these → the
        ``COALESCE`` keeps any existing VLM trace instead of nulling it, so a
        user relabel still shows "VLM said X, you set Y".
        """
        now = _now_ms()
        async with self._lock:
            await self.conn.execute(
                """INSERT INTO analysis_results
                       (record_id, category_final, category_suggested, confidence,
                        decision_trace, status, updated_at)
                   VALUES (?, ?, ?, ?, ?, 'vlm_done', ?)
                   ON CONFLICT(record_id) DO UPDATE SET
                       category_final = excluded.category_final,
                       category_suggested =
                           COALESCE(excluded.category_suggested, category_suggested),
                       confidence = COALESCE(excluded.confidence, confidence),
                       decision_trace =
                           COALESCE(excluded.decision_trace, decision_trace),
                       updated_at = excluded.updated_at""",
                (record_id, category, category_suggested, confidence, decision_trace, now),
            )
            await self.conn.commit()

    async def get_record_by_id(self, record_id: str) -> dict | None:
        """Return a single record with analysis results and screenshots list."""
        async with self._lock:
            async with self.conn.execute(
                """SELECT r.*, a.vlm_desc, a.category_final, a.confidence,
                          a.status AS analysis_status
                   FROM records r
                   LEFT JOIN analysis_results a ON a.record_id = r.id
                   WHERE r.id = ?""",
                (record_id,),
            ) as cur:
                row = await cur.fetchone()
            if row is None:
                return None
            result = dict(row)
            result["screenshots"] = await self._get_screenshots_for_record_unlocked(record_id)
        return result

    # ------------------------------------------------------------------ #
    # Login-system: users + sessions                                       #
    # ------------------------------------------------------------------ #
    #
    # These are intentionally typed as low-level CRUD methods, NOT a UserStore
    # facade — same shape as ``insert_record`` etc.. The auth logic
    # (bcrypt verify, rate limiting, session minting) lives in
    # ``server/users.py`` so each layer is independently testable.

    async def get_user(self, username: str) -> dict | None:
        async with self._lock:
            async with self.conn.execute(
                "SELECT username, password_hash, password_must_change, "
                "created_at, updated_at FROM auth_users WHERE username=?",
                (username,),
            ) as cur:
                row = await cur.fetchone()
        return dict(row) if row else None

    async def count_users(self) -> int:
        async with self._lock:
            async with self.conn.execute("SELECT COUNT(*) FROM auth_users") as cur:
                return (await cur.fetchone())[0]

    async def insert_user(
        self,
        username: str,
        password_hash: str,
        *,
        must_change: bool,
    ) -> None:
        now = _now_ms()
        async with self._lock:
            await self.conn.execute(
                "INSERT INTO auth_users (username, password_hash, "
                "password_must_change, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (username, password_hash, 1 if must_change else 0, now, now),
            )
            await self.conn.commit()

    async def update_user_password(
        self,
        username: str,
        password_hash: str,
        *,
        must_change: bool,
    ) -> None:
        now = _now_ms()
        async with self._lock:
            await self.conn.execute(
                "UPDATE auth_users SET password_hash=?, password_must_change=?, "
                "updated_at=? WHERE username=?",
                (password_hash, 1 if must_change else 0, now, username),
            )
            await self.conn.commit()

    async def insert_session(
        self,
        session_id: str,
        username: str,
        *,
        expires_at: int,
        user_agent: str | None,
        ip: str | None,
    ) -> None:
        now = _now_ms()
        async with self._lock:
            await self.conn.execute(
                "INSERT INTO auth_sessions (id, username, created_at, last_seen_at, "
                "expires_at, user_agent, ip) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (session_id, username, now, now, expires_at, user_agent, ip),
            )
            await self.conn.commit()

    async def get_session(self, session_id: str) -> dict | None:
        async with self._lock:
            async with self.conn.execute(
                "SELECT id, username, created_at, last_seen_at, expires_at, "
                "user_agent, ip FROM auth_sessions WHERE id=?",
                (session_id,),
            ) as cur:
                row = await cur.fetchone()
        return dict(row) if row else None

    async def touch_session(self, session_id: str) -> None:
        """Bump ``last_seen_at`` on each authenticated request (cheap audit trail)."""
        async with self._lock:
            await self.conn.execute(
                "UPDATE auth_sessions SET last_seen_at=? WHERE id=?",
                (_now_ms(), session_id),
            )
            await self.conn.commit()

    async def delete_session(self, session_id: str) -> None:
        async with self._lock:
            await self.conn.execute("DELETE FROM auth_sessions WHERE id=?", (session_id,))
            await self.conn.commit()

    async def delete_sessions_except(self, username: str, keep_session_id: str) -> int:
        """Revoke every session for ``username`` except the given one. Returns # deleted.

        Called after a password change so other devices get kicked while the
        device that just changed the password stays logged in.
        """
        async with self._lock:
            cur = await self.conn.execute(
                "DELETE FROM auth_sessions WHERE username=? AND id<>?",
                (username, keep_session_id),
            )
            await self.conn.commit()
            return cur.rowcount or 0

    async def purge_expired_sessions(self) -> int:
        """Drop sessions whose ``expires_at`` has passed. Returns # purged.

        Called periodically from the reclaim loop. Lazy-check in ``get_session``
        still rejects expired ones in the request path so this is cleanup, not
        a security gate.
        """
        async with self._lock:
            cur = await self.conn.execute(
                "DELETE FROM auth_sessions WHERE expires_at < ?", (_now_ms(),)
            )
            await self.conn.commit()
            return cur.rowcount or 0

    async def prune_sessions_over_cap(self, username: str, keep_newest: int) -> int:
        """Keep only the ``keep_newest`` most-recent sessions for ``username``.

        Called after each login so a single user's 30-day sessions can't grow
        unbounded (and a stale captured session ages out faster). Ranks by
        ``created_at`` desc and deletes everything past the cap. Returns # deleted.
        """
        if keep_newest <= 0:
            return 0
        async with self._lock:
            cur = await self.conn.execute(
                """DELETE FROM auth_sessions
                   WHERE username = ?
                     AND id NOT IN (
                       SELECT id FROM auth_sessions
                       WHERE username = ?
                       ORDER BY created_at DESC
                       LIMIT ?
                     )""",
                (username, username, keep_newest),
            )
            await self.conn.commit()
            return cur.rowcount or 0

    async def close(self) -> None:
        async with self._lock:
            if self._conn:
                await self._conn.close()
                self._conn = None
