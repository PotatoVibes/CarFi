"""Is a listing link still a live listing? One polite GET per link.

The feeds keep advertising cars for days or weeks after they sell, so "the feed
still has it" isn't proof. The dealer's own page is. This opens each board car's
listing page and sorts it into:

* live    — the page loads and is about this VIN
* gone    — 404/410, bounced to a generic inventory page, or marked sold
* unknown — can't tell (the site blocks bots, is down, or never names the VIN)

`gone` hides a car, so it demands positive evidence; anything ambiguous is
`unknown`. Rules were tuned on 246 real board links (2026-12-23): 49 were
404/410, ~17 bounced to inventory, and 111 were blocked (403) — we take that
as a no and don't try to get around it.

A verdict belongs to the URL, not the car: when a feed supplies a new link the
car is judged afresh.
"""

from __future__ import annotations

import html
import ipaddress
import logging
import re
import sqlite3
import time
from collections import defaultdict, deque
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import unquote, urlsplit

import httpx

from .budget import LISTING_PAGE, BudgetExceeded, BudgetGuard
from .manual_listing import _UA, strip_html

log = logging.getLogger("carfinder.linkcheck")

LIVE, GONE, UNKNOWN = "live", "gone", "unknown"

# How long a verdict stands before the link is looked at again. Sites that
# refuse us are left alone for a month.
RECHECK_DAYS = {LIVE: 3, GONE: 7, UNKNOWN: 30}

_MAX_BYTES = 3_000_000
_BLOCKED = {401, 402, 403, 407, 429, 451}
_BLOCKS_BEFORE_SKIPPING_HOST = 2


@dataclass(frozen=True)
class Verdict:
    status: str  # live | gone | unknown
    reason: str


# --- classification (pure) ---------------------------------------------------

# Where a dead listing gets bounced to.
_INVENTORY = re.compile(
    r"(^/?$|inventor|search|missing-vehicle|vehiclestatus=unavailable"
    r"|(?:^|[/-])(?:used|new|all|certified|preowned|pre-owned|newandused)-?(?:vehicles|cars)\b"
    r"|/cars/?(?:\?|$)|/sale/|/vehicles/?(?:\?|$))",
    re.I,
)
# "This vehicle has been sold." but not "the vehicle is sold as-is" or "price
# good until the vehicle is sold" — both are everyday fine print.
_NOT_CONDITIONAL = r"(?<!if )(?<!once )(?<!until )(?<!when )(?<!after )(?<!before )(?<!unless )"
_SOLD_TEXT = re.compile(
    _NOT_CONDITIONAL + r"\bthis (?:vehicle|car|listing|item)"
    r" (?:has (?:already |just )?(?:been )?|is (?:now |already )?|was )sold\s*[.!]"
    r"|" + _NOT_CONDITIONAL + r"\b(?:this|the) (?:vehicle|car|listing|item)"
    r"(?: requested| you requested| you(?: a|')re looking for)?"
    r" (?:may have moved or )?is no longer (?:available|for sale|in stock)",
    re.I,
)
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
# schema.org offer state, in JSON-LD or microdata.
_AVAILABILITY = re.compile(
    r"availability[^<>{}]{0,60}?\b(SoldOut|OutOfStock|Discontinued|InStock|LimitedAvailability"
    r"|InStoreOnly|OnlineOnly|PreOrder)\b",
    re.I,
)
_AVAILABLE = {"instock", "limitedavailability", "instoreonly", "onlineonly", "preorder"}


def is_search_link(url: str) -> bool:
    """True for links that open a search page rather than one car's listing —
    e.g. autolist.com/chevrolet-corvette#vin=…, where the VIN is only in the
    fragment (never sent to the server), so the page can't vouch for the car."""
    parts = urlsplit(url)
    return "vin=" in parts.fragment.lower()


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").removeprefix("www.")


def _ids(url: str) -> set[str]:
    """Stock numbers / VINs in a URL: tokens with 4+ chars and a digit that
    aren't model years. Dealers rewrite slugs but keep these."""
    parts = urlsplit(url)
    tokens = re.split(r"[^a-z0-9]+", unquote(f"{parts.path}?{parts.query}").lower())
    return {
        t
        for t in tokens
        if len(t) >= 4 and any(c.isdigit() for c in t) and not re.fullmatch(r"(?:19|20)\d\d", t)
    }


def classify(url: str, vin: str, status_code: int, final_url: str, body: str) -> Verdict:
    """Judge one fetched listing page."""
    if status_code in (404, 410):
        return Verdict(GONE, f"page removed (HTTP {status_code})")
    if status_code in _BLOCKED:
        return Verdict(UNKNOWN, f"site blocks automated checks (HTTP {status_code})")
    if status_code != 200:
        return Verdict(UNKNOWN, f"site error (HTTP {status_code})")

    # Pages echo their own address (canonical links, share buttons), and many
    # addresses contain the VIN. Only a VIN outside the address counts.
    text = body
    for u in {url, final_url}:
        path = urlsplit(u).path
        if len(path) > 1:
            text = text.replace(path, " ").replace(html.escape(path), " ")
    has_vin = vin.lower() in text.lower()

    # Bounced off the listing? Same site only: a hop elsewhere may be a bot
    # check or a consent page.
    moved = urlsplit(final_url).path.rstrip("/") != urlsplit(url).path.rstrip("/")
    if moved and not has_vin and _host(final_url) == _host(url):
        dest = urlsplit(final_url)
        if not (_ids(url) & _ids(final_url)) and _INVENTORY.search(
            dest.path + (f"?{dest.query}" if dest.query else "")
        ):
            return Verdict(GONE, "listing now redirects to the dealer's inventory page")

    title = _TITLE.search(body)
    if title and re.match(r"\W*sold\b", html.unescape(title.group(1)), re.I):
        return Verdict(GONE, "listing is marked sold")
    offers = {m.lower() for m in _AVAILABILITY.findall(body)}
    if offers and not offers & _AVAILABLE and has_vin:
        return Verdict(GONE, "listing is marked sold or out of stock")
    if _SOLD_TEXT.search(strip_html(body)):
        if offers & _AVAILABLE:
            return Verdict(UNKNOWN, "page says both sold and in stock")
        return Verdict(GONE, "listing says the car is sold")
    if has_vin:
        return Verdict(LIVE, "listing page is up and shows this VIN")
    return Verdict(UNKNOWN, "page loads but never shows this VIN")


# --- fetching ------------------------------------------------------------------


def _require_public(request: httpx.Request) -> None:
    """Listing URLs come from third-party feeds; never let one (or a redirect)
    point this at something on the home network."""
    host = request.url.host
    try:
        public = ipaddress.ip_address(host).is_global
    except ValueError:
        public = "." in host and not host.endswith((".local", ".localhost", ".internal", ".lan"))
    if request.url.scheme not in ("http", "https") or not public:
        raise httpx.UnsupportedProtocol(f"refusing non-public host {host!r}")


def _default_client() -> httpx.Client:
    return httpx.Client(
        follow_redirects=True,
        timeout=12.0,
        headers={"User-Agent": _UA, "Accept-Language": "en-US"},
        event_hooks={"request": [_require_public]},
    )


def probe(client: httpx.Client, url: str, vin: str) -> tuple[Verdict, bool]:
    """GET one listing page and judge it. Returns (verdict, was_blocked);
    never raises for a bad site."""
    try:
        with client.stream("GET", url) as resp:
            chunks, size = [], 0
            for chunk in resp.iter_bytes():
                chunks.append(chunk)
                size += len(chunk)
                if size >= _MAX_BYTES:
                    break
            body = b"".join(chunks).decode(resp.charset_encoding or "utf-8", errors="replace")
            verdict = classify(url, vin, resp.status_code, str(resp.url), body)
            return verdict, resp.status_code in _BLOCKED
    except (httpx.HTTPError, httpx.InvalidURL, LookupError) as exc:
        log.info("link check failed for %s: %s", url, exc)
        return Verdict(UNKNOWN, f"site unreachable ({type(exc).__name__})"), False


class LinkChecker:
    """Checks the board's listing links, budget-gated, results in link_checks.

    Different sites are checked in parallel; one site never sees more than one
    request at a time, spaced `host_interval_s` apart, and a site that refuses
    twice in a row is left alone for the rest of the run.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        guard: BudgetGuard,
        client: httpx.Client | None = None,
        now: Callable[[], datetime] | None = None,
        max_per_run: int = 300,
        workers: int = 12,
        host_interval_s: float = 1.0,
    ):
        self._conn = conn
        self._guard = guard
        self._client = client
        self._now = now or (lambda: datetime.now(UTC))
        self._max_per_run = max_per_run
        self._workers = workers
        self._host_interval = host_interval_s

    def due(self, model_key: str) -> list[tuple[str, str]]:
        """(vin, url) pairs to check: links of cars on the board (active, not
        dismissed or excluded) with no verdict or an expired one. Never-checked
        first, then best-scoring, up to the per-run cap."""
        rows = self._conn.execute(
            """SELECT DISTINCT l.vin, l.url, k.status, k.checked_at, m.total
               FROM listings l
               JOIN vehicles v ON v.vin = l.vin
               JOIN match_results m ON m.vin = l.vin
               LEFT JOIN link_checks k ON k.vin = l.vin AND k.url = l.url
               WHERE m.model_key = ? AND m.verdict != 'excluded'
                 AND v.status = 'active' AND v.dismissed_at IS NULL
                 AND l.url LIKE 'http%'
               ORDER BY k.checked_at IS NOT NULL, m.total DESC, l.vin""",
            (model_key,),
        ).fetchall()
        now = self._now()
        out = []
        for r in rows:
            if is_search_link(r["url"]):
                continue
            if r["status"] is not None:
                expires = datetime.fromisoformat(r["checked_at"]) + timedelta(
                    days=RECHECK_DAYS.get(r["status"], 0)
                )
                if expires > now:
                    continue
            out.append((r["vin"], r["url"]))
        return out[: self._max_per_run]

    def links_for(self, vin: str) -> list[tuple[str, str]]:
        rows = self._conn.execute(
            "SELECT DISTINCT url FROM listings WHERE vin = ? AND url LIKE 'http%'", (vin,)
        ).fetchall()
        return [(vin, r["url"]) for r in rows if not is_search_link(r["url"])]

    def check(
        self,
        links: list[tuple[str, str]],
        run_id: str | None = None,
        progress: Callable[[str], None] | None = None,
    ) -> dict[str, int]:
        """Check links and store the verdicts; returns counts by status.

        All DB and ledger work stays on this thread (the connection isn't
        shareable); workers only do HTTP. Running out of the monthly allowance
        ends the run quietly — unchecked links just stay due.
        """
        queues: dict[str, deque[tuple[str, str]]] = defaultdict(deque)
        for vin, url in links:
            queues[_host(url)].append((vin, url))
        counts = {LIVE: 0, GONE: 0, UNKNOWN: 0}
        blocks: dict[str, int] = defaultdict(int)
        done = 0
        client = self._client or _default_client()

        def job(vin: str, url: str, delay: float) -> tuple[Verdict, bool]:
            if delay:
                time.sleep(delay)
            return probe(client, url, vin)

        pool = ThreadPoolExecutor(self._workers, thread_name_prefix="linkcheck")
        running: dict[Future, tuple[str, str, str]] = {}

        def submit(host: str, delay: float) -> None:
            vin, url = queues[host].popleft()
            with self._guard.reserve(LISTING_PAGE, "listing.get", run_id=run_id):
                running[pool.submit(job, vin, url, delay)] = (host, vin, url)

        try:
            waiting = deque(queues)
            while waiting or running:
                # Only as many in flight as there are workers, so a stopped
                # job leaves nothing queued behind it.
                while waiting and len(running) < self._workers:
                    submit(waiting.popleft(), 0.0)
                finished, _ = wait(running, return_when=FIRST_COMPLETED)
                for fut in finished:
                    host, vin, url = running.pop(fut)
                    verdict, blocked = fut.result()
                    self._record(vin, url, verdict)
                    counts[verdict.status] += 1
                    done += 1
                    blocks[host] = blocks[host] + 1 if blocked else 0
                    if blocks[host] >= _BLOCKS_BEFORE_SKIPPING_HOST:
                        while queues[host]:
                            v2, u2 = queues[host].popleft()
                            self._record(v2, u2, verdict)
                            counts[verdict.status] += 1
                            done += 1
                    if queues[host]:
                        submit(host, self._host_interval)
                self._conn.commit()
                if progress is not None:
                    progress(f"checking listing links {done}/{len(links)} ({counts[GONE]} dead)")
        except BudgetExceeded as exc:
            log.warning("link check stopped: %s", exc)
            # Keep the answers already on their way back.
            for fut in list(running):
                _, vin, url = running[fut]
                verdict, _ = fut.result()
                self._record(vin, url, verdict)
                counts[verdict.status] += 1
        finally:
            self._conn.commit()
            pool.shutdown(wait=True, cancel_futures=True)
            if self._client is None:
                client.close()
        return counts

    def _record(self, vin: str, url: str, verdict: Verdict) -> None:
        self._conn.execute(
            """INSERT INTO link_checks (vin, url, status, reason, checked_at)
               VALUES (?,?,?,?,?)
               ON CONFLICT(vin, url) DO UPDATE SET status=excluded.status,
                 reason=excluded.reason, checked_at=excluded.checked_at""",
            (
                vin,
                url,
                verdict.status,
                verdict.reason,
                self._now().strftime("%Y-%m-%dT%H:%M:%SZ"),
            ),
        )
