"""autoscout24.it -> a retail price reference (`cote`) for lots that have none.

Every one of the 5 700 Alcopa lots in the database has cote = NULL, so nothing
says whether a 5 000 EUR hammer is cheap or dear; `discount_pct` cannot be
computed for any of them. VPauto ships its own cote, Alcopa does not. This
fills the gap from the Italian retail market, which is also where the fleet
hybrids the excise model favours actually get resold.

Why AS24 and not the others (measured 2026-09-03):
  * autoscout24.it   server-renders its results and carries the full records
                     (price, mileage, firstRegistration, fuelType) inside the
                     page's __NEXT_DATA__ blob. Plain HTTP, no browser.
  * automobile.it    loads listings by XHR after hydration -- nothing usable in
                     the HTML or in __NEXT_DATA__.
  * subito.it        403 (Akamai).
  * quattroruote.it  a catalogue (listino), not classifieds.

One request per (make, model, year, km-band) GROUP, not per lot: 4 864 lots
collapse to a few hundred groups, and a cote is a market median anyway, so
per-lot requests would be both slower and no more accurate.

    python as24_cote.py --probe "CITROEN BERLINGO" 2021 130000
    python as24_cote.py --backfill 50      # 50 groups, writes lots.cote
    python as24_cote.py --backfill         # everything still missing
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import statistics
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

DB = Path(__file__).with_name("data") / "vpauto.db"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36")
DELAY = 1.5          # polite; AS24 serves these pages without complaint
MIN_SAMPLE = 4       # a median off 1-3 ads is noise, not a market price

# AutoScout24 runs one platform per country and the __NEXT_DATA__ shape is
# identical in all of them (verified 2026-09-03 on .it/.fr/.de/.be/.nl/.es/.at),
# so seven markets cost a parameter rather than seven scrapers. Belgium is the
# only one that needs a language prefix; without it the path 404s.
#   host, cy filter, path prefix
MARKETS = {
    "it": ("www.autoscout24.it", "I", ""),
    "fr": ("www.autoscout24.fr", "F", ""),
    "de": ("www.autoscout24.de", "D", ""),
    "be": ("www.autoscout24.be", "B", "/fr"),
    "nl": ("www.autoscout24.nl", "NL", ""),
    "es": ("www.autoscout24.es", "E", ""),
    "at": ("www.autoscout24.at", "A", ""),
    "lu": ("www.autoscout24.lu", "L", ""),
    "com": ("www.autoscout24.com", "D", ""),
}
# Tried and empty: .pl .cz .hu .ro .bg .hr .se answer 200 but return no
# listings for the same query -- AS24 no longer runs a search there. .pt does
# not resolve. Left out rather than left in to fail quietly at 1.5s a call.

# Per-market rows in their own table rather than more columns on `lots`:
# markets get added, and a lot legitimately has a different price in Milan and
# in Munich. lots.cote stays as the single headline number.
SCHEMA = """
CREATE TABLE IF NOT EXISTS market_cote (
    make    TEXT NOT NULL,
    model   TEXT NOT NULL,
    year    INTEGER NOT NULL,
    km_lo   INTEGER NOT NULL,
    km_hi   INTEGER NOT NULL,
    market  TEXT NOT NULL,
    cote    REAL,
    n_ads   INTEGER,
    ts      TEXT DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (make, model, year, km_lo, km_hi, market)
)"""

# Alcopa writes "MAKE MODELFAMILY <variant...>", e.g.
#   "CITROEN BERLINGO VAN BERLINGO VAN M 650 BLUEHDI 100 S&S BVM6 DRIVER"
#   "BMW X6 E71/E72 X6 XDRIVE40D 306CH EXCLUSIVE A"
# so the first two tokens are make and model family. Anything after that is
# trim, and trim is exactly what should NOT go into a comparables query.
_MAKE_FIX = {"VW": "volkswagen", "MERCEDES": "mercedes-benz",
             "MERCEDES-BENZ": "mercedes-benz", "LAND": "land-rover",
             "ALFA": "alfa-romeo", "DS": "ds-automobiles"}


def split_title(title: str) -> tuple[str, str] | None:
    toks = [t for t in re.split(r"[\s/]+", (title or "").strip()) if t]
    if len(toks) < 2:
        return None
    make = _MAKE_FIX.get(toks[0].upper(), toks[0].lower())
    model = toks[1].lower()
    if not re.match(r"^[a-z0-9][a-z0-9.-]*$", model):
        return None
    return make, model


# FIXED buckets, not a window around each lot's own mileage. The first version
# derived the band from the exact km, so 4 864 lots produced 4 317 distinct
# groups -- one request per lot in all but name, and ~108 minutes of crawling.
# Shared edges collapse them into a few hundred. Wide enough to return a
# sample, tight enough to mean something: mileage is the biggest price driver
# in this population, so a band that ignores it prices the wrong car.
_EDGES = (0, 20_000, 40_000, 60_000, 80_000, 100_000, 130_000,
          160_000, 200_000, 250_000, 350_000)


def km_band(km: int) -> tuple[int, int]:
    for lo, hi in zip(_EDGES, _EDGES[1:]):
        if lo <= km < hi:
            return lo, hi
    return _EDGES[-1], _EDGES[-1] + 150_000


def fetch(url: str, timeout: int = 30) -> str | None:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "it-IT,it;q=0.9,en;q=0.7",
        "Accept-Encoding": "identity",
        "Referer": "https://www.google.com/"})
    try:
        return urllib.request.urlopen(req, timeout=timeout).read(
            1_200_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        print(f"    HTTP {e.code}", flush=True)
    except Exception as e:                                    # noqa: BLE001
        print(f"    {type(e).__name__}: {str(e)[:60]}", flush=True)
    return None


def listings(html: str) -> list[dict]:
    """Records live in __NEXT_DATA__; markup classes are hashed and churn."""
    m = re.search(r'id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
    if not m:
        return []
    try:
        data = json.loads(m.group(1))
    except json.JSONDecodeError:
        return []
    out: list[dict] = []
    stack = [(data, 0)]
    while stack:
        node, d = stack.pop()
        if d > 16:
            continue
        if isinstance(node, list):
            stack.extend((v, d + 1) for v in node)
        elif isinstance(node, dict):
            keys = {k.lower() for k in node}
            if "price" in keys and "mileage" in keys:
                out.append(node)
            stack.extend((v, d + 1) for v in node.values()
                         if isinstance(v, (dict, list)))
    return out


def query(make: str, model: str, year: int, km: int,
          market: str = "it") -> tuple[float | None, int]:
    host, cy, prefix = MARKETS[market]
    lo, hi = km_band(km)
    url = (f"https://{host}{prefix}/lst/{make}/{model}"
           f"?atype=C&cy={cy}&fregfrom={year - 1}&fregto={year + 1}"
           f"&kmfrom={lo}&kmto={hi}&sort=price&desc=0")
    html = fetch(url)
    if not html:
        return None, 0
    prices = []
    for rec in listings(html):
        for k, v in rec.items():
            if k.lower() == "price":
                try:
                    p = float(str(v).replace(".", "").replace(",", "."))
                except (TypeError, ValueError):
                    continue
                if 300 <= p <= 300_000:
                    prices.append(p)
    if len(prices) < MIN_SAMPLE:
        return None, len(prices)
    return statistics.median(prices), len(prices)


def cmd_probe(args) -> None:
    make, model = (args.probe.split()[0].lower(), args.probe.split()[1].lower())
    cote, n = query(make, model, args.year, args.km, args.market)
    print(f"[{args.market}] {make} {model}  {args.year}  ~{args.km:,} km  ->  "
          f"cote={cote}  (din {n} anunturi)")


def cmd_backfill(args) -> None:
    con = sqlite3.connect(DB)
    rows = con.execute(
        "SELECT lot_id, title, first_reg, km FROM lots "
        "WHERE source='alcopa' AND cote IS NULL "
        "  AND title IS NOT NULL AND km IS NOT NULL AND first_reg IS NOT NULL"
    ).fetchall()

    # Group first, request second. Lots share make/model/year heavily, and a
    # cote is a market median -- one request per group is both faster and no
    # less accurate than one per lot.
    groups: dict[tuple, list[str]] = {}
    skipped = 0
    for lot_id, title, first_reg, km in rows:
        parts = split_title(title)
        yr = re.search(r"(\d{4})", first_reg or "")
        if not parts or not yr or not km:
            skipped += 1
            continue
        key = (*parts, int(yr.group(1)), km_band(int(km)))
        groups.setdefault(key, []).append(lot_id)

    todo = sorted(groups.items(), key=lambda kv: -len(kv[1]))
    if args.backfill:
        todo = todo[:args.backfill]
    print(f"{len(rows)} loturi fara cote -> {len(groups)} grupuri "
          f"({skipped} netparsabile). Interoghez {len(todo)}.\n")

    filled = hit = miss = 0
    for i, ((make, model, year, band), lot_ids) in enumerate(todo, 1):
        km_mid = (band[0] + band[1]) // 2
        cote, n = query(make, model, year, km_mid)
        if cote:
            con.executemany("UPDATE lots SET cote=? WHERE lot_id=?",
                            [(cote, l) for l in lot_ids])
            con.commit()
            filled += len(lot_ids)
            hit += 1
            print(f"  [{i}/{len(todo)}] {make} {model} {year} "
                  f"{band[0]//1000}-{band[1]//1000}k km -> {cote:,.0f} EUR "
                  f"({n} anunturi, {len(lot_ids)} loturi)", flush=True)
        else:
            miss += 1
            print(f"  [{i}/{len(todo)}] {make} {model} {year} -> "
                  f"prea putine anunturi ({n})", flush=True)
        time.sleep(DELAY)

    con.close()
    print(f"\ngrupuri cu cote: {hit}, fara: {miss}; loturi completate: {filled}")


def cmd_markets(args) -> None:
    """Price the same groups across several countries at once.

    A lot is only cheap relative to somewhere. The Alcopa cars are French, the
    deepest used market is German, and the fleet hybrids resell in Italy -- so
    one median from one country is a weak reference and seven are a spread.
    """
    markets = ([m.strip() for m in args.markets.split(",")]
               if args.markets != "all" else list(MARKETS))
    bad = [m for m in markets if m not in MARKETS]
    if bad:
        print(f"piete necunoscute: {bad}; disponibile: {list(MARKETS)}")
        return

    con = sqlite3.connect(DB)
    con.execute(SCHEMA)
    con.commit()
    rows = con.execute("""
        SELECT title, first_reg, km FROM lots
        WHERE source='alcopa' AND title IS NOT NULL AND km IS NOT NULL
          AND first_reg IS NOT NULL AND ends_ts > strftime('%s','now')
    """).fetchall()

    groups = {}
    for title, first_reg, km in rows:
        parts = split_title(title)
        yr = re.search(r"(\d{4})", first_reg or "")
        if parts and yr:
            groups[(*parts, int(yr.group(1)), km_band(int(km)))] = True

    todo = list(groups)[:args.limit] if args.limit else list(groups)
    print(f"{len(groups)} grupuri vii x {len(markets)} piete = "
          f"{len(todo) * len(markets)} interogari\n")

    done = 0
    for i, (make, model, year, band) in enumerate(todo, 1):
        km_mid = (band[0] + band[1]) // 2
        line = []
        for mk in markets:
            have = con.execute(
                "SELECT cote FROM market_cote WHERE make=? AND model=? AND "
                "year=? AND km_lo=? AND km_hi=? AND market=?",
                (make, model, year, band[0], band[1], mk)).fetchone()
            if have:
                line.append(f"{mk}:{have[0]:,.0f}" if have[0] else f"{mk}:-")
                continue
            cote, n = query(make, model, year, km_mid, mk)
            con.execute(
                "INSERT OR REPLACE INTO market_cote "
                "(make,model,year,km_lo,km_hi,market,cote,n_ads) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (make, model, year, band[0], band[1], mk, cote, n))
            con.commit()
            line.append(f"{mk}:{cote:,.0f}" if cote else f"{mk}:-")
            done += 1
            time.sleep(DELAY)
        print(f"  [{i}/{len(todo)}] {make} {model} {year} "
              f"{band[0]//1000}-{band[1]//1000}k  " + "  ".join(line),
              flush=True)

    con.close()
    print(f"\ninterogari noi: {done}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--probe", metavar='"MAKE MODEL"')
    ap.add_argument("--year", type=int, default=2021)
    ap.add_argument("--km", type=int, default=130000)
    ap.add_argument("--market", default="it", choices=list(MARKETS))
    ap.add_argument("--backfill", nargs="?", type=int, const=0, default=None)
    ap.add_argument("--markets", help='"all" sau "fr,de,it"')
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    if args.probe:
        cmd_probe(args)
    elif args.markets:
        cmd_markets(args)
    elif args.backfill is not None:
        cmd_backfill(args)
    else:
        ap.print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
