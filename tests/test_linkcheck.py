"""Dead-link detection. Fully offline; page shapes are taken from real dealer
sites probed on 2026-12-23."""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from carfinder import db, store
from carfinder.budget import LISTING_PAGE, BudgetGuard, ProviderBudget
from carfinder.linkcheck import (
    GONE,
    LIVE,
    UNKNOWN,
    LinkChecker,
    _require_public,
    classify,
)

VIN = "1G1YC3D49P5501998"
URL = "https://www.dealer.example/used/2023-Chevrolet-Corvette-8659.htm"
NOW = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)


def _judge(body="", code=200, final=None, url=URL):
    return classify(url, VIN, code, final or url, body).status


# --- classify ------------------------------------------------------------------


@pytest.mark.parametrize("code", [404, 410])
def test_removed_page_is_gone_even_if_it_echoes_the_vin(code):
    assert _judge(f"Page Not Found {VIN}", code) == GONE


@pytest.mark.parametrize("code", [402, 403, 429, 500, 503])
def test_blocked_or_broken_site_is_unknown(code):
    assert _judge(f"Access denied {VIN}", code) == UNKNOWN


def test_page_showing_the_vin_is_live():
    assert _judge(f"<title>2023 Corvette</title>VIN: {VIN.lower()}") == LIVE


def test_vin_echoed_from_the_address_proves_nothing():
    url = f"https://www.dealer.example/used/{VIN}/"
    assert _judge(f'<link rel="canonical" href="{url}"><p>Loading…</p>', url=url) == UNKNOWN


@pytest.mark.parametrize(
    "dest",
    [
        "/",
        "/used-vehicles/",
        "/newandusedcars",
        "/searchused.aspx",
        "/inventory/used?vehicleStatus=unavailable",
        "/inventory/all-vehicles/missing-vehicle/",
        "/cars/?condition=used&make=Chevrolet",
    ],
)
def test_bounce_to_inventory_is_gone(dest):
    assert _judge("Used cars for sale", final="https://www.dealer.example" + dest) == GONE


def test_redirect_that_keeps_the_stock_number_is_the_same_listing():
    # Seen live: a dealer renamed the city in its slugs.
    final = "https://www.dealer.example/used/2023-Chevrolet-Corvette-Meridian-8659"
    assert _judge("2023 Corvette", final=final) == UNKNOWN


def test_redirect_to_another_site_is_not_proof():
    assert _judge("Are you human?", final="https://captcha.example/search") == UNKNOWN


@pytest.mark.parametrize(
    "body",
    [
        "<title>Sold: 2023 Chevrolet Corvette</title>",
        "<title>SOLD – 2023 Corvette</title>",
        "<p>This vehicle has been sold. Browse available inventory</p>",
        "<p>The vehicle requested may have moved or is no longer available.</p>",
        f'VIN {VIN} <script>{{"availability":"https://schema.org/SoldOut"}}</script>',
        f'VIN {VIN} <link itemprop="availability" href="http://schema.org/OutOfStock" />',
    ],
)
def test_sold_markers(body):
    assert _judge(body) == GONE


@pytest.mark.parametrize(
    "fine_print",
    [
        "The vehicle is sold as-is, without warranty.",
        "Price good until this vehicle is sold.",
        "Recently sold vehicles",
        "Just Sold! See what your trade is worth",
    ],
)
def test_everyday_fine_print_is_not_a_sold_marker(fine_print):
    assert _judge(f"VIN {VIN} <p>{fine_print}</p>") == LIVE


def test_contradictory_page_is_unknown():
    body = '"availability":"https://schema.org/InStock" <p>This vehicle is no longer available</p>'
    assert _judge(f"{VIN} {body}") == UNKNOWN


@pytest.mark.parametrize(
    "url", ["http://127.0.0.1/", "http://10.10.100.1/", "http://pihole/", "http://nas.local/"]
)
def test_home_network_hosts_are_refused(url):
    with pytest.raises(httpx.UnsupportedProtocol):
        _require_public(httpx.Request("GET", url))


# --- LinkChecker -----------------------------------------------------------------


def _add(conn, vin, url, verdict="ranked", status="active", source="autodev", seen=NOW, fav=False):
    ts = seen.strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute(
        """INSERT OR IGNORE INTO vehicles
           (vin, model_key, status, first_seen, last_seen, favorited_at)
           VALUES (?, 'm', ?, ?, ?, ?)""",
        (vin, status, ts, ts, ts if fav else None),
    )
    conn.execute(
        """INSERT OR IGNORE INTO match_results (vin, model_key, verdict, soft_score,
           highlight_bonus, total, breakdown_json, scored_at) VALUES (?,'m',?,1,0,1,'{}',?)""",
        (vin, verdict, ts),
    )
    conn.execute(
        """INSERT INTO listings (source, vin, url, raw_json, first_seen, last_seen)
           VALUES (?,?,?,'{}',?,?)""",
        (source, vin, url, ts, ts),
    )
    conn.commit()


def _checker(handler, cap=1000, **kw):
    conn = db.bootstrap(":memory:")
    guard = BudgetGuard(conn, {LISTING_PAGE: ProviderBudget(LISTING_PAGE, "count", cap)})
    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    clock = {"now": NOW}
    kw.setdefault("host_interval_s", 0.0)
    checker = LinkChecker(conn, guard, client=client, now=lambda: clock["now"], **kw)
    return checker, conn, clock


def _by_path(request):
    vin = request.url.path.strip("/")
    return (
        httpx.Response(404) if vin.startswith("DEAD") else httpx.Response(200, text=f"VIN {vin}!")
    )


def test_due_covers_only_the_board_and_respects_expiry():
    checker, conn, clock = _checker(lambda r: httpx.Response(200, text="VIN LIVE1"))
    _add(conn, "LIVE1", "https://a.example/x")
    _add(conn, "EXCL1", "https://a.example/e", verdict="excluded")
    _add(conn, "SOLD1", "https://a.example/s", status="presumed_sold")
    _add(conn, "SRCH1", "https://www.autolist.com/bmw-m2#vin=SRCH1")  # a search page
    assert checker.due("m") == [("LIVE1", "https://a.example/x")]
    assert checker.check(checker.due("m")) == {LIVE: 1, GONE: 0, UNKNOWN: 0}
    assert checker.due("m") == []
    clock["now"] = NOW + timedelta(days=4)
    assert len(checker.due("m")) == 1


def test_every_get_is_gated_and_the_cap_stops_quietly():
    calls = []
    checker, conn, _ = _checker(lambda r: calls.append(1) or httpx.Response(404), cap=3)
    for i in range(8):
        _add(conn, f"DEAD{i}", f"https://h{i}.example/x")
    counts = checker.check(checker.due("m"))
    assert counts[GONE] == 3 == len(calls)
    assert conn.execute("SELECT COUNT(*) FROM api_calls").fetchone()[0] == 3
    assert len(checker.due("m")) == 5  # the rest stay due


def test_site_that_refuses_twice_is_left_alone():
    calls = []
    checker, conn, _ = _checker(lambda r: calls.append(1) or httpx.Response(403))
    for i in range(6):
        _add(conn, f"VIN{i}", f"https://www.carmax.example/{i}")
    assert checker.check(checker.due("m"))[UNKNOWN] == 6
    assert len(calls) == 2


def test_one_request_at_a_time_per_site_but_sites_in_parallel():
    lock, active, peak, overlap = threading.Lock(), {}, [0], []

    def handler(request):
        with lock:
            active[request.url.host] = active.get(request.url.host, 0) + 1
            overlap.append(active[request.url.host])
            peak[0] = max(peak[0], sum(active.values()))
        time.sleep(0.05)
        with lock:
            active[request.url.host] -= 1
        return httpx.Response(404)

    checker, conn, _ = _checker(handler)
    for i in range(12):
        _add(conn, f"DEAD{i}", f"https://h{i % 4}.example/{i}")
    checker.check(checker.due("m"))
    assert max(overlap) == 1 and peak[0] > 1


def test_cancelling_keeps_finished_verdicts():
    checker, conn, _ = _checker(_by_path, workers=1)
    for i in range(5):
        _add(conn, f"DEAD{i}", f"https://h{i}.example/DEAD{i}")

    class Stop(Exception):
        pass

    def progress(msg):
        raise Stop

    with pytest.raises(Stop):
        checker.check(checker.due("m"), progress=progress)
    assert conn.execute("SELECT COUNT(*) FROM link_checks").fetchone()[0] == 1


# --- what the board does with it --------------------------------------------------


def test_dead_link_takes_the_car_off_the_board_until_it_is_relisted():
    checker, conn, _ = _checker(_by_path)
    _add(conn, "DEAD1", "https://a.example/DEAD1")
    _add(conn, "LIVE1", "https://b.example/LIVE1")
    checker.check(checker.due("m"))

    def board(**kw):
        return {m.vin: m for m in store.ranked_matches(conn, "m", **kw)}

    assert set(board(include_off_market=False)) == {"LIVE1"}
    assert board()["DEAD1"].link_gone is True
    counts = store.match_counts(conn, "m")
    assert (counts["ranked"], counts["off_market"]) == (1, 1)

    # A feed that merely re-lists the same dead URL doesn't bring it back...
    conn.execute("UPDATE vehicles SET status='active', last_seen='2026-12-24T00:00:00Z'")
    assert set(board(include_off_market=False)) == {"LIVE1"}
    # ...a new URL does.
    conn.execute("UPDATE listings SET url='https://c.example/new' WHERE vin='DEAD1'")
    assert set(board(include_off_market=False)) == {"DEAD1", "LIVE1"}


def test_car_with_one_surviving_link_stays_and_the_button_uses_it():
    checker, conn, _ = _checker(_by_path)
    old = NOW - timedelta(days=3)
    _add(conn, "V1", "https://b.example/V1", source="marketcheck", seen=old)
    _add(conn, "V1", "https://a.example/DEAD", source="autodev")  # newer, but dead
    checker.check(checker.due("m"))
    (row,) = store.ranked_matches(conn, "m", include_off_market=False)
    assert row.link_gone is False
    assert row.listing_url == "https://b.example/V1"


def test_real_listing_is_preferred_over_a_search_page():
    _, conn, _ = _checker(_by_path)
    _add(conn, "V1", "https://b.example/V1", source="marketcheck", seen=NOW - timedelta(days=3))
    _add(conn, "V1", "https://www.autolist.com/bmw-m2#vin=V1", source="autodev")
    (row,) = store.ranked_matches(conn, "m")
    assert row.listing_url == "https://b.example/V1"


def test_listing_button_status_and_reason():
    def handler(request):
        if request.url.path == "/BLOCKED":
            return httpx.Response(403)
        return _by_path(request)

    checker, conn, _ = _checker(handler)
    for vin in ("LIVE1", "DEAD1", "BLOCKED"):
        _add(conn, vin, f"https://{vin.lower()}.example/{vin}")
    _add(conn, "SEARCH", "https://www.autolist.com/bmw-m2#vin=SEARCH")
    _add(conn, "DEAD2", "https://dead2.example/DEAD2")
    _add(conn, "DEAD2", "https://www.autolist.com/bmw-m2#vin=DEAD2", source="marketcheck")
    checker.check(checker.due("m"))
    _add(conn, "LATER", "https://later.example/LATER")  # arrived since
    rows = {m.vin: m for m in store.ranked_matches(conn, "m")}
    assert {v: m.link_status for v, m in rows.items()} == {
        "LIVE1": "live",
        "DEAD1": "gone",
        "DEAD2": "gone",  # only a search page left: still dead, not unknown
        "BLOCKED": "unknown",
        "SEARCH": "unknown",
        "LATER": "unknown",
    }
    # Blue has several causes, so the hover text says which.
    assert rows["BLOCKED"].link_note.startswith("site blocks automated checks")
    assert "search page" in rows["SEARCH"].link_note
    assert rows["LATER"].link_note == "not checked yet"


def test_sold_favorite_stays_visible():
    _, conn, _ = _checker(_by_path)
    _add(conn, "FAV", "https://a.example/f", status="presumed_sold", fav=True)
    _add(conn, "GONE", "https://a.example/g", status="presumed_sold")
    assert [m.vin for m in store.ranked_matches(conn, "m", include_off_market=False)] == ["FAV"]


def test_sold_check_status_reports_gaps_and_age():
    conn = db.bootstrap(":memory:")
    assert store.sold_check_status(conn, "m") == {"days": None, "gaps": "", "overdue": True}
    fresh = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute("INSERT INTO sold_checks (model_key, checked_at) VALUES ('m', ?)", (fresh,))
    assert store.sold_check_status(conn, "m")["overdue"] is False
    conn.execute("DELETE FROM sold_checks")
    conn.execute(
        "INSERT INTO sold_checks (model_key, checked_at, gaps) VALUES ('m', ?, 'autodev')", (fresh,)
    )
    status = store.sold_check_status(conn, "m")
    assert status["overdue"] is True and status["gaps"] == "autodev"
