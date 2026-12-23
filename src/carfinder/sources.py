"""Listing sources: the ListingSource protocol, AutoDevSource, and a disabled
Marketcheck stub. Every outbound Auto.dev call is gated + recorded by
BudgetGuard — there is no other path to the network here.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

import httpx

from .budget import AUTODEV, MARKETCHECK, BudgetGuard
from .query import SELECT_FIELDS

log = logging.getLogger("carfinder.sources")

# Starter tier allows 5 req/s. Stay under it with a small min interval, and
# retry the statuses that mean "slow down" or "transient".
_RETRYABLE = {429, 500, 502, 503, 504}


@dataclass
class ListingRow:
    """Normalized listing, source-agnostic. `raw` keeps the full payload."""

    vin: str
    source: str
    price: float | None = None
    miles: int | None = None
    year: int | None = None
    make: str | None = None
    model: str | None = None
    trim: str | None = None
    color: str | None = None
    created_at: str | None = None
    url: str | None = None
    dealer: str | None = None
    city: str | None = None
    state: str | None = None
    zip: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class Page:
    rows: list[ListingRow]
    total: int | None
    has_next: bool
    raw: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class ListingSource(Protocol):
    name: str

    def search_page(
        self,
        params: dict[str, str],
        page: int = 1,
        sort: str = "createdAt.desc",
        run_id: str | None = None,
    ) -> Page: ...


# --- normalization ---------------------------------------------------------


def _first(raw: dict[str, Any], *paths: str) -> Any:
    """Look up the first present path, accepting either a flat dot-key
    (Auto.dev's `select` output) or a nested dict path."""
    for path in paths:
        if path in raw and raw[path] not in (None, ""):
            return raw[path]
        cur: Any = raw
        ok = True
        for part in path.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                ok = False
                break
        if ok and cur not in (None, ""):
            return cur
    return None


def _as_int(v: Any) -> int | None:
    try:
        return int(str(v).replace(",", "").split(".")[0]) if v is not None else None
    except (ValueError, TypeError):
        return None


def _as_float(v: Any) -> float | None:
    try:
        return float(str(v).replace(",", "").replace("$", "")) if v is not None else None
    except (ValueError, TypeError):
        return None


def _as_str(v: Any) -> str | None:
    s = str(v).strip() if v is not None else ""
    return s or None


def _as_url(v: Any) -> str | None:
    """Absolute http(s) URLs only. Auto.dev sometimes sends junk fragments
    like '#-4976296983083547062' as retailListing.vdp — rendering those as a
    link just re-anchors the current page."""
    if isinstance(v, str) and v.lower().startswith(("http://", "https://")):
        return v
    return None


def normalize(item: dict[str, Any], source: str) -> ListingRow:
    """Map a raw Auto.dev listing (nested or flat) into a ListingRow.

    Candidate key lists are intentionally broad; the exact shape is pinned by
    the recorded fixtures and this stays tolerant of minor drift.
    """
    return ListingRow(
        vin=str(_first(item, "vehicle.vin", "vin") or "").upper(),
        source=source,
        price=_as_float(_first(item, "retailListing.price", "price")),
        miles=_as_int(
            _first(item, "vehicle.mileage", "vehicle.miles", "retailListing.miles", "mileage")
        ),
        year=_as_int(_first(item, "vehicle.year", "year")),
        make=_first(item, "vehicle.make", "make"),
        model=_first(item, "vehicle.model", "model"),
        trim=_first(item, "vehicle.trim", "trim"),
        color=_first(
            item, "vehicle.exteriorColor", "vehicle.exterior_color", "vehicle.color", "color"
        ),
        created_at=_first(item, "createdAt", "created_at"),
        url=_as_url(_first(item, "retailListing.vdp", "retailListing.vdpUrl", "url")),
        dealer=_as_str(_first(item, "retailListing.dealer", "dealer")),
        city=_as_str(_first(item, "retailListing.city", "city")),
        state=_as_str(_first(item, "retailListing.state", "state")),
        zip=_as_str(_first(item, "retailListing.zip", "zip")),
        raw=item,
    )


# --- Auto.dev --------------------------------------------------------------


class AutoDevSource:
    """Auto.dev Listings API client. All calls flow through BudgetGuard."""

    name = "autodev"
    BASE_URL = "https://api.auto.dev"

    def __init__(
        self,
        api_key: str,
        guard: BudgetGuard,
        client: httpx.Client | None = None,
        page_size: int = 20,  # Starter free-tier cap
        min_interval_s: float = 0.25,  # <= 4 req/s, under the 5/s tier limit
        max_retries: int = 4,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._guard = guard
        self._page_size = page_size
        self._min_interval = min_interval_s
        self._max_retries = max_retries
        self._sleep = sleep
        self._last_request_at: float | None = None
        self._client = client or httpx.Client(
            base_url=self.BASE_URL,
            headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
            timeout=30.0,
        )

    def _rate_limit(self) -> None:
        """Space requests out to stay under the tier's per-second limit."""
        if self._last_request_at is not None:
            elapsed = time.monotonic() - self._last_request_at
            if elapsed < self._min_interval:
                self._sleep(self._min_interval - elapsed)
        self._last_request_at = time.monotonic()

    def _get(self, path: str, params: dict, endpoint: str, run_id: str | None) -> dict:
        backoff = 1.0
        last_exc: httpx.HTTPStatusError | None = None
        for attempt in range(1, self._max_retries + 1):
            self._rate_limit()
            # Every attempt is a real outbound call, so it's gated + recorded.
            with self._guard.reserve(AUTODEV, endpoint, run_id=run_id):
                resp = self._client.get(path, params=params)
            if resp.status_code in _RETRYABLE:
                retry_after = resp.headers.get("retry-after")
                wait = float(retry_after) if (retry_after or "").isdigit() else backoff
                log.warning(
                    "auto.dev %s HTTP %d (attempt %d) — waiting %.1fs",
                    endpoint,
                    resp.status_code,
                    attempt,
                    wait,
                )
                try:
                    last_exc = resp.raise_for_status()  # type: ignore[assignment]
                except httpx.HTTPStatusError as exc:
                    last_exc = exc
                self._sleep(wait)
                backoff *= 2
                continue
            resp.raise_for_status()  # non-retryable 4xx -> raise immediately
            return resp.json()
        # Exhausted retries on a retryable status.
        if last_exc is not None:
            raise last_exc
        raise RuntimeError(f"auto.dev {endpoint}: retries exhausted")

    def search_page(
        self,
        params: dict[str, str],
        page: int = 1,
        sort: str = "createdAt.desc",
        run_id: str | None = None,
        select: bool = True,
        include_total: bool = False,
    ) -> Page:
        q: dict[str, str] = {**params, "page": str(page), "limit": str(self._page_size)}
        if sort:
            q["sort"] = sort
        if select:
            q["select"] = ",".join(SELECT_FIELDS)
        if include_total:
            q["includes"] = "total"
        data = self._get("/listings", q, "listings.search", run_id)
        return self._to_page(data)

    def get_listing(self, vin: str, run_id: str | None = None) -> ListingRow | None:
        data = self._get(f"/listings/{vin}", {}, "listings.vin", run_id)
        item = data.get("data", data) if isinstance(data, dict) else data
        if isinstance(item, list):
            item = item[0] if item else None
        return normalize(item, self.name) if item else None

    def count(self, params: dict[str, str], run_id: str | None = None) -> int:
        q: dict[str, str] = {**params, "includes": "total", "limit": "1"}
        data = self._get("/listings", q, "listings.count", run_id)
        return int(data.get("total") or 0)

    def _to_page(self, data: dict) -> Page:
        items = data.get("data", []) if isinstance(data, dict) else []
        rows = [normalize(item, self.name) for item in items]
        links = (data.get("links") or {}) if isinstance(data, dict) else {}
        total = data.get("total") if isinstance(data, dict) else None
        has_next = bool(links.get("next")) if "next" in links else len(rows) == self._page_size
        return Page(rows=rows, total=total, has_next=has_next, raw=data)


# --- Manual (hand-entered listings) ----------------------------------------


class ManualSource:
    """Name-only source for hand-entered listings: gives SyncEngine.upsert a
    `source` identity ('manual') without any feed behind it."""

    name = "manual"

    def search_page(
        self,
        params: dict[str, str],
        page: int = 1,
        sort: str = "createdAt.desc",
        run_id: str | None = None,
    ) -> Page:
        raise NotImplementedError("manual listings have no feed to walk")


# --- Marketcheck -----------------------------------------------------------

# Marketcheck's api key travels as a query param, so an httpx error string can
# embed it in the URL. Scrub before any error text is logged or surfaced.
_KEY_RE = re.compile(r"(api_key=)[^&\s]+", re.IGNORECASE)


def scrub_api_key(text: str) -> str:
    return _KEY_RE.sub(r"\1REDACTED", text)


def normalize_marketcheck(item: dict[str, Any], source: str = "marketcheck") -> ListingRow:
    """Map a raw Marketcheck listing into a ListingRow.

    Marketcheck's shape differs from Auto.dev's: spec fields live under a
    nested ``build`` object, seller/location under ``dealer``, and timestamps
    come as both epoch (``first_seen_at``) and ISO (``first_seen_at_date``).
    `_first` walks either flat or nested paths, so the candidate lists below
    tolerate both and any minor field drift.
    """
    return ListingRow(
        vin=str(_first(item, "vin", "build.vin") or "").upper(),
        source=source,
        price=_as_float(_first(item, "price", "msrp")),
        miles=_as_int(_first(item, "miles")),
        year=_as_int(_first(item, "build.year", "year")),
        make=_first(item, "build.make", "make"),
        model=_first(item, "build.model", "model"),
        trim=_first(item, "build.trim", "trim"),
        color=_first(item, "exterior_color", "base_ext_color", "build.std_seating"),
        # Prefer the ISO date; fall back to the epoch value if that's all there is.
        created_at=_as_str(_first(item, "first_seen_at_date", "first_seen_at")),
        url=_as_url(_first(item, "vdp_url", "vdp_url_cached")),
        dealer=_as_str(_first(item, "dealer.name", "dealer.dealership_group_name")),
        city=_as_str(_first(item, "dealer.city")),
        state=_as_str(_first(item, "dealer.state")),
        zip=_as_str(_first(item, "dealer.zip")),
        raw=item,
    )


# Auto.dev's protocol sort token -> Marketcheck's (sort_by, sort_order) pair.
# dos_active ascending = fewest days-on-site first = newest first, and the
# order is STABLE (a listing's DOS only grows), which makes the incremental
# known-page early stop sound — last_seen reshuffles on every crawl. Bonus:
# a relisted car's DOS resets, so it floats back up and gets re-seen.
# Only the default is mapped; an explicit sort_by in params always wins.
_MC_SORT = {"createdAt.desc": ("dos_active", "asc")}


class MarketcheckSource:
    """Marketcheck Listings API client (free tier). Protocol-conforming.

    Every outbound call flows through BudgetGuard under the ``marketcheck``
    provider — there is no un-gated path to the network here, exactly like
    AutoDevSource. Not yet wired into the sync pipeline; the live probe
    (`carfinder marketcheck-probe`) is currently the only caller, used to
    settle the undocumented free-tier radius behavior before committing to a
    full integration (see PLAN.md M3 + docs).

    Free-tier constraints baked into the defaults: 50 rows/page max, 5 req/s.
    """

    name = "marketcheck"
    enabled = True
    # The free tier refuses to page past this many rows of any one query, so a
    # bigger result set must be split (pipeline._sync_marketcheck_full).
    window_rows = 500
    BASE_URL = "https://api.marketcheck.com/v2"

    def __init__(
        self,
        api_key: str,
        guard: BudgetGuard,
        client: httpx.Client | None = None,
        page_size: int = 50,  # free-tier per-page cap
        min_interval_s: float = 0.25,  # <= 4 req/s, under the 5/s tier limit
        max_retries: int = 4,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._guard = guard
        self._api_key = api_key
        self._page_size = page_size
        self._min_interval = min_interval_s
        self._max_retries = max_retries
        self._sleep = sleep
        self._last_request_at: float | None = None
        self._client = client or httpx.Client(
            base_url=self.BASE_URL,
            headers={"Accept": "application/json"},
            timeout=30.0,
        )

    def _rate_limit(self) -> None:
        if self._last_request_at is not None:
            elapsed = time.monotonic() - self._last_request_at
            if elapsed < self._min_interval:
                self._sleep(self._min_interval - elapsed)
        self._last_request_at = time.monotonic()

    def _get(self, path: str, params: dict, endpoint: str, run_id: str | None) -> dict:
        # api_key travels as a query param (Marketcheck has no header auth).
        # Injected here so every call carries it; the probe scrubs it from any
        # surfaced error string, and we log the logical endpoint, never the URL.
        params = {**params, "api_key": self._api_key}
        backoff = 1.0
        last_exc: httpx.HTTPStatusError | None = None
        for attempt in range(1, self._max_retries + 1):
            self._rate_limit()
            with self._guard.reserve(MARKETCHECK, endpoint, run_id=run_id):
                resp = self._client.get(path, params=params)
            if resp.status_code in _RETRYABLE:
                retry_after = resp.headers.get("retry-after")
                wait = float(retry_after) if (retry_after or "").isdigit() else backoff
                # Log the status + endpoint only — never the URL (holds the key).
                log.warning(
                    "marketcheck %s HTTP %d (attempt %d) — waiting %.1fs",
                    endpoint,
                    resp.status_code,
                    attempt,
                    wait,
                )
                try:
                    last_exc = resp.raise_for_status()  # type: ignore[assignment]
                except httpx.HTTPStatusError as exc:
                    last_exc = exc
                self._sleep(wait)
                backoff *= 2
                continue
            resp.raise_for_status()
            return resp.json()
        if last_exc is not None:
            raise last_exc
        raise RuntimeError(f"marketcheck {endpoint}: retries exhausted")

    def search_page(
        self,
        params: dict[str, str],
        page: int = 1,
        sort: str = "createdAt.desc",
        run_id: str | None = None,
    ) -> Page:
        """Fetch one page of active dealer listings.

        `params` are Marketcheck-native (make/model/year/price_range/zip/radius/
        …); pagination is derived from `page`. The protocol's `sort` token is
        translated to Marketcheck's sort_by/sort_order, but an explicit sort_by
        already in `params` wins.
        """
        start = (page - 1) * self._page_size
        q: dict[str, str] = {**params, "rows": str(self._page_size), "start": str(start)}
        if "sort_by" not in q and sort in _MC_SORT:
            q["sort_by"], q["sort_order"] = _MC_SORT[sort]
        data = self._get("/search/car/active", q, "search.active", run_id)
        return self._to_page(data, start)

    def facets(
        self, params: dict[str, str], fields: list[str], run_id: str | None = None
    ) -> tuple[int | None, dict[str, list[tuple[str, int]]]]:
        """Value distributions over the filtered result set — ONE gated call.

        E.g. facets({"make": "Cadillac"}, ["model"]) returns every Cadillac
        model name in Marketcheck's taxonomy with its active-listing count:
        the ground truth for a profile's `marketcheck_model`. rows=0 keeps the
        payload to facets only. Returns (num_found, {field: [(value, count),
        ...]}); a field the API didn't echo back maps to an empty list.
        """
        q: dict[str, str] = {**params, "rows": "0", "facets": ",".join(fields)}
        data = self._get("/search/car/active", q, "search.facets", run_id)
        raw = data.get("facets") or {}
        out: dict[str, list[tuple[str, int]]] = {}
        for field_name in fields:
            items = raw.get(field_name) or []
            pairs: list[tuple[str, int]] = []
            for it in items:
                if not isinstance(it, dict):
                    continue
                value = it.get("item", it.get("value"))
                count = it.get("count")
                if value is not None and count is not None:
                    pairs.append((str(value), int(count)))
            out[field_name] = pairs
        total = data.get("num_found") if isinstance(data, dict) else None
        return total, out

    def _to_page(self, data: dict, start: int) -> Page:
        items = data.get("listings", []) if isinstance(data, dict) else []
        rows = [normalize_marketcheck(item, self.name) for item in items]
        total = data.get("num_found") if isinstance(data, dict) else None
        # Marketcheck has no next-link; a next page exists iff we haven't walked
        # past num_found (and this page came back full).
        has_next = bool(total is not None and start + len(rows) < total and len(rows) > 0)
        return Page(rows=rows, total=total, has_next=has_next, raw=data)
