"""Incremental + full-pass listing sync.

Incremental (frequent): walk createdAt.desc pages and stop at the first page
with no NEW VINs. Price changes deliberately don't keep the walk going: live
data shows them on 50-85% of every deep page, so waiting for an "unchanged"
page walked the whole market (60-78 calls), burned the monthly quota, and left
none for the full pass that detects sold cars.

Full pass (weekly): walk every page to catch price drops on existing listings
and to detect delistings — a VIN absent across two consecutive full passes, or
absent from one after going unseen for STALE_AFTER_DAYS, is marked
presumed_sold. Absence only counts where the feeds were actually walked to the
end (see SyncEngine.detect_delist).
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx

from .budget import BudgetExceeded
from .sources import ListingRow, ListingSource

log = logging.getLogger("carfinder.sync")

# Page-walk ceiling: a runaway-loop backstop, NOT a result limiter. At 20
# rows/page this allows 3,000 listings — comfortably above the ~1,700 in-band
# C8 market. (The old default of 50 silently capped results at exactly 1,000.)
# BudgetGuard remains the real spend protection.
MAX_PAGES_DEFAULT = 150

# A car missing from ONE complete full pass could be a feed hiccup, so it takes
# two — unless nothing has seen it for this long, in which case the first miss
# is confirmation enough. Matters when full passes run less than weekly.
STALE_AFTER_DAYS = 14


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class SyncStats:
    run_id: str
    mode: str
    pages_fetched: int = 0
    new_vins: int = 0
    updated_vins: int = 0
    price_changes: int = 0
    stopped_early: bool = False
    # True when the walk ended with more pages still available (page ceiling
    # hit, or a mid-walk HTTP failure) — results are incomplete, not the full
    # market. Surfaced in the UI so a silent cap can't masquerade as coverage.
    truncated: bool = False
    # True when the query matches more rows than the source will ever page
    # through (source.window_rows). Only page 1 was fetched; the caller should
    # split the query and walk the pieces.
    window_exceeded: bool = False
    window_prices: list[float] = field(default_factory=list)  # page-1 sample
    # True when BudgetGuard's monthly cap ended the walk (implies truncated).
    budget_exhausted: bool = False
    # Cars the full pass could not rule on, because a feed that lists them
    # wasn't walked to the end. Human-readable, e.g. "marketcheck 2023".
    uncovered: list[str] = field(default_factory=list)
    seen_vins: list[str] = field(default_factory=list)
    # VINs that are new or had a price change this run — the pipeline only needs
    # to (re)fetch stickers and (re)score these, not every seen VIN.
    new_or_changed: list[str] = field(default_factory=list)
    presumed_sold: list[str] = field(default_factory=list)


class SyncEngine:
    def __init__(
        self,
        conn: sqlite3.Connection,
        source: ListingSource,
        now: Callable[[], datetime] | None = None,
    ):
        self._conn = conn
        self._source = source
        self._now = now or (lambda: datetime.now(UTC))

    # -- persistence ---------------------------------------------------------

    def _upsert_row(self, row: ListingRow, model_key: str, ts: str) -> str:
        """Insert or update a listing. Returns 'new' | 'price_change' | 'unchanged'."""
        src = self._source.name
        prior = self._conn.execute(
            "SELECT price FROM listings WHERE source = ? AND vin = ?", (src, row.vin)
        ).fetchone()

        if prior is None:
            self._conn.execute(
                """INSERT INTO listings
                   (source, vin, price, miles, year, make, model, trim, color,
                    created_at, url, raw_json, first_seen, last_seen)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    src,
                    row.vin,
                    row.price,
                    row.miles,
                    row.year,
                    row.make,
                    row.model,
                    row.trim,
                    row.color,
                    row.created_at,
                    row.url,
                    _dumps(row.raw),
                    ts,
                    ts,
                ),
            )
            if row.price is not None:
                self._append_price(row.vin, row.price, ts)
            status = "new"
        else:
            price_changed = row.price is not None and prior["price"] != row.price
            self._conn.execute(
                """UPDATE listings SET price=?, miles=?, year=?, make=?, model=?,
                   trim=?, color=?, created_at=?, url=?, raw_json=?, last_seen=?
                   WHERE source=? AND vin=?""",
                (
                    row.price,
                    row.miles,
                    row.year,
                    row.make,
                    row.model,
                    row.trim,
                    row.color,
                    row.created_at,
                    row.url,
                    _dumps(row.raw),
                    ts,
                    src,
                    row.vin,
                ),
            )
            if price_changed:
                self._append_price(row.vin, row.price, ts)
                status = "price_change"
            else:
                status = "unchanged"

        self._upsert_vehicle(row, model_key, ts)
        return status

    def _append_price(self, vin: str, price: float, ts: str) -> None:
        self._conn.execute(
            "INSERT INTO price_history (vin, source, price, observed_at) VALUES (?,?,?,?)",
            (vin, self._source.name, price, ts),
        )

    def _upsert_vehicle(self, row: ListingRow, model_key: str, ts: str) -> None:
        # Best (lowest) current price across all sources for this VIN.
        best = self._conn.execute(
            "SELECT MIN(price) FROM listings WHERE vin = ? AND price IS NOT NULL", (row.vin,)
        ).fetchone()[0]
        exists = self._conn.execute("SELECT 1 FROM vehicles WHERE vin = ?", (row.vin,)).fetchone()
        if exists:
            # Seeing the VIN again resets delist bookkeeping. COALESCE keeps
            # known seller/location when a source omits them on a later page.
            self._conn.execute(
                """UPDATE vehicles SET model_key=?, year=?, make=?, model=?, trim=?,
                   color=?, miles=?, price=?, dealer=COALESCE(?, dealer),
                   city=COALESCE(?, city), state=COALESCE(?, state), zip=COALESCE(?, zip),
                   status='active', missing_passes=0, last_seen=?
                   WHERE vin=?""",
                (
                    model_key,
                    row.year,
                    row.make,
                    row.model,
                    row.trim,
                    row.color,
                    row.miles,
                    best,
                    row.dealer,
                    row.city,
                    row.state,
                    row.zip,
                    ts,
                    row.vin,
                ),
            )
        else:
            self._conn.execute(
                """INSERT INTO vehicles
                   (vin, model_key, year, make, model, trim, color, miles, price,
                    dealer, city, state, zip, status, missing_passes, first_seen, last_seen)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?, 'active', 0, ?, ?)""",
                (
                    row.vin,
                    model_key,
                    row.year,
                    row.make,
                    row.model,
                    row.trim,
                    row.color,
                    row.miles,
                    best,
                    row.dealer,
                    row.city,
                    row.state,
                    row.zip,
                    ts,
                    ts,
                ),
            )

    def upsert(self, row: ListingRow, model_key: str) -> str:
        """Ingest one listing outside a page walk (single-car refresh).
        Returns 'new' | 'price_change' | 'unchanged'; commits."""
        status = self._upsert_row(row, model_key, _iso(self._now()))
        self._conn.commit()
        return status

    # -- delist detection (full pass only) -----------------------------------

    def detect_delist(
        self,
        model_key: str,
        seen: set[str],
        covered: dict[str, set[int] | None] | None = None,
    ) -> list[str]:
        """Mark actives missing from `seen` as presumed_sold (see module doc).

        Callable standalone so a segmented full pass (one walk per model
        year) can run it once on the UNION of everything seen — running it
        per segment would wrongly count every other year's cars as missing.

        `covered` says where absence is evidence: {source: model years walked
        to the end}, None meaning every year. A car is judged only if EVERY
        configured feed that has ever listed it was fully walked for its year,
        so one incomplete segment protects just the cars it could have hidden
        instead of vetoing the whole model. Omit `covered` for "all complete".

        Cars no feed has ever listed (VINs tracked by hand) are never judged:
        their absence from the feeds says nothing.
        """
        sold = self._detect_delist(model_key, seen, covered)
        self._conn.commit()
        return sold

    def _detect_delist(
        self,
        model_key: str,
        seen: set[str],
        covered: dict[str, set[int] | None] | None = None,
    ) -> list[str]:
        active = self._conn.execute(
            """SELECT v.vin, v.year, v.missing_passes, v.last_seen,
                      (SELECT GROUP_CONCAT(l.source) FROM listings l
                       WHERE l.vin = v.vin AND l.source != 'manual') AS feeds
               FROM vehicles v WHERE v.model_key=? AND v.status='active'""",
            (model_key,),
        ).fetchall()
        stale_before = _iso(self._now() - timedelta(days=STALE_AFTER_DAYS))
        sold: list[str] = []
        for r in active:
            if r["vin"] in seen:
                continue  # already reset in _upsert_vehicle
            feeds = set((r["feeds"] or "").split(",")) - {""}
            if covered is not None:
                feeds &= covered.keys()  # a feed no longer configured can't testify
                if not all(
                    covered[f] is None or r["year"] in covered[f]  # type: ignore[operator]
                    for f in feeds
                ):
                    continue
            if not feeds:
                continue
            passes = r["missing_passes"] + 1
            gone = passes >= 2 or r["last_seen"] < stale_before
            status = "presumed_sold" if gone else "active"
            self._conn.execute(
                "UPDATE vehicles SET missing_passes=?, status=? WHERE vin=?",
                (passes, status, r["vin"]),
            )
            if gone:
                sold.append(r["vin"])
        return sold

    # -- driver --------------------------------------------------------------

    def sync(
        self,
        params: dict[str, str],
        model_key: str,
        mode: str = "incremental",
        run_id: str | None = None,
        max_pages: int = MAX_PAGES_DEFAULT,
        sort: str = "createdAt.desc",
        progress: Callable[[str], None] | None = None,
        delist: bool = True,
    ) -> SyncStats:
        run_id = run_id or uuid4().hex
        started = _iso(self._now())
        self._conn.execute(
            """INSERT INTO sync_runs (run_id, source, model_key, mode, started_at)
               VALUES (?,?,?,?,?)""",
            (run_id, self._source.name, model_key, mode, started),
        )
        stats = SyncStats(run_id=run_id, mode=mode)

        page = 1
        while True:
            if page > max_pages:
                # Ceiling hit with pages still available — flag it loudly.
                stats.truncated = True
                log.warning(
                    "%s sync hit the %d-page ceiling — results truncated", model_key, max_pages
                )
                break
            if progress is not None:
                progress(
                    f"fetching page {page} ({stats.new_vins} new, "
                    f"{stats.price_changes} price changes so far)"
                )
            try:
                result = self._source.search_page(params, page=page, sort=sort, run_id=run_id)
            except BudgetExceeded as exc:
                # Not an error: keep what was ingested and let the caller carry
                # on (score it, judge whatever WAS covered). Raising here used
                # to abandon the run with its new cars never scored.
                stats.truncated = stats.budget_exhausted = True
                log.warning("%s sync stopped at page %d: %s", model_key, page, exc)
                break
            except httpx.HTTPStatusError:
                if page == 1:
                    raise  # a dead first page is a real failure (bad key, etc.)
                # Mid-walk failure (past retries): keep the pages already
                # ingested rather than losing the whole run.
                stats.truncated = True
                log.warning("%s sync aborted at page %d — keeping partial results", model_key, page)
                break
            stats.pages_fetched += 1
            if not result.rows:
                break

            page_has_new = False
            for row in result.rows:
                if not row.vin:
                    continue
                status = self._upsert_row(row, model_key, _iso(self._now()))
                stats.seen_vins.append(row.vin)
                if status == "new":
                    stats.new_vins += 1
                    stats.new_or_changed.append(row.vin)
                    page_has_new = True
                elif status == "price_change":
                    stats.price_changes += 1
                    stats.updated_vins += 1
                    stats.new_or_changed.append(row.vin)

            if mode == "incremental" and not page_has_new:
                stats.stopped_early = True
                break
            window = getattr(self._source, "window_rows", None)
            if mode == "full" and window and result.total is not None and result.total > window:
                # Paging on would be refused at the window's edge. Stop now,
                # before spending those calls, and let the caller split.
                stats.truncated = stats.window_exceeded = True
                stats.window_prices = [r.price for r in result.rows if r.price is not None]
                break
            if not result.has_next:
                break
            page += 1

        if mode == "full" and delist:
            stats.presumed_sold = self._detect_delist(model_key, set(stats.seen_vins))

        self._conn.execute(
            """UPDATE sync_runs SET finished_at=?, pages_fetched=?, new_vins=?,
               updated_vins=?, calls=? WHERE run_id=?""",
            (
                _iso(self._now()),
                stats.pages_fetched,
                stats.new_vins,
                stats.updated_vins,
                stats.pages_fetched,
                run_id,
            ),
        )
        self._conn.commit()
        return stats


def _dumps(raw: dict) -> str:
    import json

    return json.dumps(raw, separators=(",", ":"))
