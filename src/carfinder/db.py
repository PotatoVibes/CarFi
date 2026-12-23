"""SQLite bootstrap, migrations-lite, and the api_calls ledger.

The ledger is the single source of truth for BudgetGuard: every outbound
call is recorded here (with cost for AI providers) so month-to-date usage is
always reconstructable from the DB alone.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

# --- Schema versioning (migrations-lite) -----------------------------------
# Each migration is (version, SQL) and is applied exactly once, in order.
# Bump by appending; never edit an already-shipped migration.

_SCHEMA_VERSION_DDL = """
CREATE TABLE IF NOT EXISTS schema_version (
    version    INTEGER NOT NULL,
    applied_at TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
"""

MIGRATIONS: list[tuple[int, str]] = [
    (
        1,
        """
        CREATE TABLE api_calls (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            provider TEXT    NOT NULL,           -- 'autodev' | 'anthropic' | ...
            endpoint TEXT    NOT NULL,           -- logical endpoint / operation
            ts       TEXT    NOT NULL,           -- ISO8601 UTC, e.g. 2026-07-15T12:00:00Z
            run_id   TEXT,                        -- correlates calls within one sync run
            cost_usd REAL    NOT NULL DEFAULT 0.0 -- 0 for count-metered providers
        );
        CREATE INDEX idx_api_calls_provider_ts ON api_calls (provider, ts);
        """,
    ),
    (
        2,
        """
        -- Window sticker fetch outcomes. One row per VIN, updated on retry,
        -- so a not-found VIN isn't hammered every sync run.
        CREATE TABLE stickers (
            vin        TEXT PRIMARY KEY,
            status     TEXT NOT NULL,            -- 'found' | 'not_found' | 'blocked'
            fetched_at TEXT NOT NULL,            -- ISO8601 UTC of last attempt
            path       TEXT,                     -- cached PDF path when found
            attempts   INTEGER NOT NULL DEFAULT 1
        );
        """,
    ),
    (
        3,
        """
        -- Raw per-source listings. A VIN can appear from multiple sources;
        -- (source, vin) is the natural key. raw_json keeps the full payload
        -- for reprocessing without a refetch.
        CREATE TABLE listings (
            source     TEXT NOT NULL,            -- 'autodev' | 'marketcheck'
            vin        TEXT NOT NULL,
            price      REAL,
            miles      INTEGER,
            year       INTEGER,
            make       TEXT,
            model      TEXT,
            trim       TEXT,
            color      TEXT,
            created_at TEXT,                      -- source's listing-created ts
            url        TEXT,
            raw_json   TEXT NOT NULL,
            first_seen TEXT NOT NULL,             -- when we first ingested it
            last_seen  TEXT NOT NULL,             -- last sync run that saw it
            PRIMARY KEY (source, vin)
        );

        -- Merged canonical record per VIN (deduped across sources) + delist
        -- bookkeeping. Scoring/sticker status live alongside for the UI.
        CREATE TABLE vehicles (
            vin           TEXT PRIMARY KEY,
            model_key     TEXT,                   -- which profile it was matched under
            year          INTEGER,
            make          TEXT,
            model         TEXT,
            trim          TEXT,
            color         TEXT,
            miles         INTEGER,
            price         REAL,                   -- best (lowest) current price
            status        TEXT NOT NULL DEFAULT 'active',  -- 'active' | 'presumed_sold'
            missing_passes INTEGER NOT NULL DEFAULT 0,     -- full passes VIN was absent
            first_seen    TEXT NOT NULL,
            last_seen     TEXT NOT NULL
        );

        -- Append-only price observations for drop detection + sparklines.
        CREATE TABLE price_history (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            vin         TEXT NOT NULL,
            source      TEXT NOT NULL,
            price       REAL NOT NULL,
            observed_at TEXT NOT NULL
        );
        CREATE INDEX idx_price_history_vin ON price_history (vin);

        -- One row per sync run for auditing + weekly-full-pass scheduling.
        CREATE TABLE sync_runs (
            run_id        TEXT PRIMARY KEY,
            source        TEXT NOT NULL,
            model_key     TEXT,
            mode          TEXT NOT NULL,          -- 'incremental' | 'full'
            started_at    TEXT NOT NULL,
            finished_at   TEXT,
            pages_fetched INTEGER NOT NULL DEFAULT 0,
            new_vins      INTEGER NOT NULL DEFAULT 0,
            updated_vins  INTEGER NOT NULL DEFAULT 0,
            calls         INTEGER NOT NULL DEFAULT 0
        );

        -- Latest scorer output per VIN (breakdown kept as JSON for the UI).
        CREATE TABLE match_results (
            vin            TEXT PRIMARY KEY,
            model_key      TEXT NOT NULL,
            verdict        TEXT NOT NULL,         -- 'ranked'|'needs_review'|'excluded'
            soft_score     REAL NOT NULL,
            highlight_bonus REAL NOT NULL,
            total          REAL NOT NULL,
            breakdown_json TEXT NOT NULL,
            scored_at      TEXT NOT NULL
        );
        """,
    ),
    (
        4,
        """
        -- Cross-source disagreements, surfaced in the UI and never silently
        -- resolved. Rewritten per VIN each pipeline run (delete-then-insert).
        CREATE TABLE conflicts (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            vin          TEXT NOT NULL,
            field        TEXT NOT NULL,
            winner       TEXT NOT NULL,           -- winning source
            values_json  TEXT NOT NULL,           -- [[source, value], ...]
            detected_at  TEXT NOT NULL
        );
        CREATE INDEX idx_conflicts_vin ON conflicts (vin);
        """,
    ),
    (
        5,
        """
        -- Cache of AI (Haiku) extraction responses, keyed by a hash of
        -- model + attribute list + input text/PDF. temperature=0 makes the
        -- call deterministic, so a cache hit is a free, exact replay — no
        -- second call ever hits the Anthropic budget for the same input.
        CREATE TABLE ai_cache (
            cache_key     TEXT PRIMARY KEY,
            model         TEXT NOT NULL,
            response_json TEXT NOT NULL,          -- extracted {attr: status}
            cost_usd      REAL NOT NULL,          -- actual cost of the original call
            created_at    TEXT NOT NULL
        );
        """,
    ),
    (
        6,
        """
        -- Parsed-sticker cache: pdfplumber output is deterministic per PDF, so
        -- parse once and reuse. parser_version invalidates on parser changes.
        CREATE TABLE parsed_stickers (
            vin            TEXT    PRIMARY KEY,
            parser_version INTEGER NOT NULL,
            parsed_json    TEXT    NOT NULL,
            parsed_at      TEXT    NOT NULL
        );
        """,
    ),
    (
        7,
        """
        -- Build-sheet cache (gmpartsgiant VIN decoder): raw JSON per VIN,
        -- fetched once ever. status: found | not_found | blocked(transient).
        CREATE TABLE build_sheets (
            vin        TEXT PRIMARY KEY,
            status     TEXT NOT NULL,
            raw_json   TEXT,
            fetched_at TEXT NOT NULL
        );
        """,
    ),
    (
        8,
        """
        -- Manual dismissal ("seen it, not interested"): a user flag, not a
        -- verdict — scoring stays provenance-pure and syncs/rescores never
        -- touch it. NULL = not dismissed.
        ALTER TABLE vehicles ADD COLUMN dismissed_at TEXT;
        """,
    ),
    (
        9,
        """
        -- Favorites ("looked at it and liked it"): same user-flag semantics
        -- as dismissed_at; mutually exclusive with it in the UI layer.
        ALTER TABLE vehicles ADD COLUMN favorited_at TEXT;
        """,
    ),
    (
        10,
        """
        -- Seller + location, denormalized from the newest listing for display.
        -- Dealer is backfilled from raw_json (it was always in the projection);
        -- city/state/zip populate as syncs/refreshes see each listing again.
        ALTER TABLE vehicles ADD COLUMN dealer TEXT;
        ALTER TABLE vehicles ADD COLUMN city TEXT;
        ALTER TABLE vehicles ADD COLUMN state TEXT;
        ALTER TABLE vehicles ADD COLUMN zip TEXT;
        UPDATE vehicles SET dealer = (
            SELECT COALESCE(
                json_extract(l.raw_json, '$."retailListing.dealer"'),
                json_extract(l.raw_json, '$.retailListing.dealer'))
            FROM listings l WHERE l.vin = vehicles.vin
            ORDER BY l.last_seen DESC LIMIT 1
        );
        """,
    ),
    (
        11,
        """
        -- The color the SCORER resolved (family + actual paint name), written
        -- at scoring time so match lists and the detail page always show the
        -- same color — the listing's claimed text can disagree (e.g. a feed
        -- calling Rift Metallic "Silver"). NULL until the next (re)score.
        ALTER TABLE match_results ADD COLUMN color_family TEXT;
        ALTER TABLE match_results ADD COLUMN paint_name TEXT;
        """,
    ),
    (
        12,
        """
        -- UI-read indexes. Every board/detail render filters match_results by
        -- (model_key, verdict) and looks listings up by VIN; without these the
        -- lookups were full scans (listings drags its raw_json payloads — tens
        -- of MB per page view once the DB grew past a few thousand cars).
        CREATE INDEX idx_match_results_model_verdict
            ON match_results (model_key, verdict);
        CREATE INDEX idx_listings_vin ON listings (vin);
        """,
    ),
    (
        13,
        """
        -- Factory special edition (editions.py), denormalized like the color
        -- so the match board renders its badge without parsing breakdowns.
        -- edition = display label (NULL = not a special edition),
        -- edition_provenance = verified | claimed, edition_bonus = the score
        -- bump applied outside the highlight cap. NULL/0 until the next
        -- (re)score.
        ALTER TABLE match_results ADD COLUMN edition TEXT;
        ALTER TABLE match_results ADD COLUMN edition_provenance TEXT;
        ALTER TABLE match_results ADD COLUMN edition_bonus REAL NOT NULL DEFAULT 0;
        """,
    ),
    (
        14,
        """
        -- Is a listing link still alive? (linkcheck.py). Keyed by URL as well
        -- as VIN: a verdict dies with its link, so a relisted car starts fresh.
        CREATE TABLE link_checks (
            vin        TEXT NOT NULL,
            url        TEXT NOT NULL,
            status     TEXT NOT NULL,             -- 'live' | 'gone' | 'unknown'
            reason     TEXT NOT NULL,             -- shown in the UI
            checked_at TEXT NOT NULL,
            PRIMARY KEY (vin, url)
        );

        -- One row per full pass: could it tell which cars had sold? `gaps`
        -- lists the feeds/years it couldn't finish ('' = complete).
        CREATE TABLE sold_checks (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            model_key  TEXT NOT NULL,
            checked_at TEXT NOT NULL,
            gaps       TEXT NOT NULL DEFAULT ''
        );
        """,
    ),
]

LATEST_VERSION = MIGRATIONS[-1][0] if MIGRATIONS else 0


def connect(db_path: str | Path) -> sqlite3.Connection:
    """Open a connection, creating parent dirs for file-backed DBs."""
    if str(db_path) != ":memory:":
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    # Scoring loops batch many rows per transaction; give concurrent UI reads
    # a grace window instead of an instant "database is locked".
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def migrate(conn: sqlite3.Connection) -> int:
    """Apply any pending migrations. Returns the resulting schema version."""
    conn.executescript(_SCHEMA_VERSION_DDL)
    current = conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_version").fetchone()[0]
    for version, sql in MIGRATIONS:
        if version > current:
            conn.executescript(sql)
            conn.execute("INSERT INTO schema_version (version) VALUES (?)", (version,))
            current = version
    conn.commit()
    return current


def bootstrap(db_path: str | Path) -> sqlite3.Connection:
    """Open + migrate in one step. The normal entry point for callers."""
    conn = connect(db_path)
    migrate(conn)
    return conn


# --- api_calls ledger helpers ----------------------------------------------


def _iso(ts: datetime) -> str:
    """Render a datetime as ISO8601 UTC with a trailing Z (lexically sortable)."""
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


def record_call(
    conn: sqlite3.Connection,
    provider: str,
    endpoint: str,
    ts: datetime,
    run_id: str | None = None,
    cost_usd: float = 0.0,
) -> None:
    """Append one row to the ledger. Caller commits (or relies on autocommit)."""
    conn.execute(
        "INSERT INTO api_calls (provider, endpoint, ts, run_id, cost_usd) VALUES (?, ?, ?, ?, ?)",
        (provider, endpoint, _iso(ts), run_id, cost_usd),
    )
    conn.commit()


def count_calls(conn: sqlite3.Connection, provider: str, start: datetime, end: datetime) -> int:
    """Count ledger rows for a provider in [start, end)."""
    row = conn.execute(
        "SELECT COUNT(*) FROM api_calls WHERE provider = ? AND ts >= ? AND ts < ?",
        (provider, _iso(start), _iso(end)),
    ).fetchone()
    return int(row[0])


def sum_cost(conn: sqlite3.Connection, provider: str, start: datetime, end: datetime) -> float:
    """Sum cost_usd for a provider in [start, end)."""
    row = conn.execute(
        "SELECT COALESCE(SUM(cost_usd), 0.0) FROM api_calls "
        "WHERE provider = ? AND ts >= ? AND ts < ?",
        (provider, _iso(start), _iso(end)),
    ).fetchone()
    return float(row[0])


# --- sticker fetch outcomes -------------------------------------------------


def get_sticker_status(conn: sqlite3.Connection, vin: str) -> sqlite3.Row | None:
    """Return the recorded fetch outcome for a VIN, or None if never attempted."""
    return conn.execute("SELECT * FROM stickers WHERE vin = ?", (vin,)).fetchone()


def get_build_sheet(conn: sqlite3.Connection, vin: str) -> sqlite3.Row | None:
    """Cached build-sheet fetch outcome for a VIN, or None if never attempted."""
    return conn.execute("SELECT * FROM build_sheets WHERE vin = ?", (vin,)).fetchone()


def record_build_sheet(
    conn: sqlite3.Connection, vin: str, status: str, raw_json: str | None, ts: datetime
) -> None:
    conn.execute(
        """INSERT INTO build_sheets (vin, status, raw_json, fetched_at)
           VALUES (?,?,?,?)
           ON CONFLICT(vin) DO UPDATE SET status=excluded.status,
             raw_json=excluded.raw_json, fetched_at=excluded.fetched_at""",
        (vin, status, raw_json, _iso(ts)),
    )
    conn.commit()


def get_parsed_sticker(conn: sqlite3.Connection, vin: str, parser_version: int) -> str | None:
    """Cached parse JSON for a VIN, or None if absent or from an older parser."""
    row = conn.execute(
        "SELECT parsed_json FROM parsed_stickers WHERE vin = ? AND parser_version = ?",
        (vin, parser_version),
    ).fetchone()
    return row["parsed_json"] if row else None


def put_parsed_sticker(
    conn: sqlite3.Connection, vin: str, parser_version: int, parsed_json: str, ts: datetime
) -> None:
    conn.execute(
        """INSERT INTO parsed_stickers (vin, parser_version, parsed_json, parsed_at)
           VALUES (?,?,?,?)
           ON CONFLICT(vin) DO UPDATE SET parser_version=excluded.parser_version,
             parsed_json=excluded.parsed_json, parsed_at=excluded.parsed_at""",
        (vin, parser_version, parsed_json, _iso(ts)),
    )
    conn.commit()


def replace_conflicts(
    conn: sqlite3.Connection,
    vin: str,
    rows: list[tuple[str, str, str]],
    ts: datetime,
    commit: bool = True,
) -> None:
    """Replace all conflicts for a VIN (delete-then-insert) so re-runs are
    idempotent. Each row is (field, winner, values_json). commit=False lets a
    bulk scoring loop batch many VINs into one fsync."""
    conn.execute("DELETE FROM conflicts WHERE vin = ?", (vin,))
    conn.executemany(
        "INSERT INTO conflicts (vin, field, winner, values_json, detected_at) "
        "VALUES (?, ?, ?, ?, ?)",
        [(vin, field, winner, values_json, _iso(ts)) for field, winner, values_json in rows],
    )
    if commit:
        conn.commit()


def get_ai_cache(conn: sqlite3.Connection, cache_key: str) -> sqlite3.Row | None:
    """Return a cached AI extraction, or None on a miss."""
    return conn.execute("SELECT * FROM ai_cache WHERE cache_key = ?", (cache_key,)).fetchone()


def put_ai_cache(
    conn: sqlite3.Connection,
    cache_key: str,
    model: str,
    response_json: str,
    cost_usd: float,
    ts: datetime,
) -> None:
    """Store an AI extraction response (idempotent on cache_key)."""
    conn.execute(
        """INSERT INTO ai_cache (cache_key, model, response_json, cost_usd, created_at)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(cache_key) DO NOTHING""",
        (cache_key, model, response_json, cost_usd, _iso(ts)),
    )
    conn.commit()


def record_sticker_outcome(
    conn: sqlite3.Connection,
    vin: str,
    status: str,
    ts: datetime,
    path: str | None = None,
) -> None:
    """Upsert the fetch outcome for a VIN, bumping the attempt counter."""
    conn.execute(
        """
        INSERT INTO stickers (vin, status, fetched_at, path, attempts)
        VALUES (?, ?, ?, ?, 1)
        ON CONFLICT(vin) DO UPDATE SET
            status = excluded.status,
            fetched_at = excluded.fetched_at,
            path = excluded.path,
            attempts = attempts + 1
        """,
        (vin, status, _iso(ts), path),
    )
    conn.commit()
