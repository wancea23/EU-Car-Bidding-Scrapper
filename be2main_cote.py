"""2ememain.be -> a Belgian PRIVATE-SELLER price reference.

Complementary to as24_cote.py rather than redundant with it. AutoScout24 is
dealer-heavy and its Belgian median reflects dealer asking prices; 2ememain is
Belgium's general classifieds, where private sellers dominate and the same car
lists lower. Having both brackets the market instead of pretending one number
is "the" price.

Records live in __NEXT_DATA__ and are properly structured -- attributes carry
`constructionYear`, `mileage` (with a unit), `fuel` and `model`, and the price
is `priceInfo.priceCents`. No browser, no captcha.

The site has no make/model path filter that works (/l/autos/f/renault/ 404s),
so query free text and filter locally on the attributes:

    python be2main_cote.py --probe "RENAULT CLIO" --year 2020 --km 150000
    python be2main_cote.py --fill 60        # writes market_cote rows, market='be2'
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
import urllib.parse
import urllib.request
from pathlib import Path

DB = Path(__file__).with_name("data") / "vpauto.db"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36")
DELAY = 1.5
MIN_SAMPLE = 4

# Reuse the sibling's title splitting and mileage buckets so a `be2` row lines
# up with the AS24 rows for the same group instead of describing a slightly
# different car.
sys.path.insert(0, str(Path(__file__).parent))
from as24_cote import km_band, split_title, SCHEMA          # noqa: E402


def fetch(url: str) -> str | None:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept-Encoding": "identity",
        "Accept-Language": "nl-BE,nl;q=0.9,fr;q=0.8,en;q=0.7",
        "Referer": "https://www.google.com/"})
    try:
        return urllib.request.urlopen(req, timeout=30).read(
            1_500_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        print(f"    HTTP {e.code}", flush=True)
    except Exception as e:                                    # noqa: BLE001
        print(f"    {type(e).__name__}: {str(e)[:60]}", flush=True)
    return None


def records(html: str) -> list[dict]:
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
            if "itemId" in node and "priceInfo" in node:
                out.append(node)
            stack.extend((v, d + 1) for v in node.values()
                         if isinstance(v, (dict, list)))
    return out


def attrs(rec: dict) -> dict:
    """Flatten the attribute list; 2ememain splits it across two keys."""
    flat = {}
    for key in ("attributes", "extendedAttributes"):
        for a in rec.get(key) or []:
            if isinstance(a, dict) and a.get("key"):
                flat[a["key"]] = a.get("value")
    return flat


def query(make: str, model: str, year: int, km: int,
          pages: int = 8) -> tuple[float | None, int]:
    # /l/autos/q/... is category-scoped; the bare /q/... search mixes in spare
    # parts (airbag sets, spoilers) that carry no year or mileage -- measured
    # 25 of 30 usable inside the category versus 17 of 33 outside it. One page
    # is also too thin for a 2019+ high-mileage profile: 3 pages gave 1 match
    # for a Clio 2018/160k, 8 pages gave 6. Costs ~12s a group, which is fine
    # for a shortlist and too slow for all 3 000.
    q = urllib.parse.quote_plus(f"{make} {model}")
    recs: list[dict] = []
    for page in range(1, pages + 1):
        suffix = "" if page == 1 else f"p/{page}/"
        html = fetch(f"https://www.2ememain.be/l/autos/q/{q}/{suffix}")
        if not html:
            break
        got = records(html)
        if not got:
            break
        recs.extend(got)
        if page < pages:
            time.sleep(DELAY)
    lo, hi = km_band(km)
    prices = []
    for rec in recs:
        a = attrs(rec)
        try:
            yr = int(a.get("constructionYear", 0))
            mil = int(str(a.get("mileage", -1)).replace(".", ""))
        except (TypeError, ValueError):
            continue
        # A listing with no mileage is a part or a wreck advert, not a car.
        if not (year - 1 <= yr <= year + 1) or not (lo <= mil <= hi):
            continue
        info = rec.get("priceInfo") or {}
        cents = info.get("priceCents") or 0
        # priceType FAST_BID/MIN_BID with 0 cents means "make an offer" --
        # no number, so it must not enter a median.
        if cents <= 0:
            continue
        p = cents / 100.0
        if 300 <= p <= 300_000:
            prices.append(p)
    if len(prices) < MIN_SAMPLE:
        return None, len(prices)
    return statistics.median(prices), len(prices)


def cmd_probe(args) -> None:
    make, model = args.probe.split()[0].lower(), args.probe.split()[1].lower()
    cote, n = query(make, model, args.year, args.km)
    print(f"[be2] {make} {model}  {args.year}  ~{args.km:,} km  ->  "
          f"cote={cote}  (din {n} anunturi potrivite)")


def cmd_fill(args) -> None:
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

    todo = list(groups)[:args.fill] if args.fill else list(groups)
    print(f"{len(groups)} grupuri vii; interoghez {len(todo)} pe 2ememain.be\n")
    hit = 0
    for i, (make, model, year, band) in enumerate(todo, 1):
        if con.execute("SELECT 1 FROM market_cote WHERE make=? AND model=? AND "
                       "year=? AND km_lo=? AND km_hi=? AND market='be2'",
                       (make, model, year, band[0], band[1])).fetchone():
            continue
        cote, n = query(make, model, year, (band[0] + band[1]) // 2)
        con.execute("INSERT OR REPLACE INTO market_cote "
                    "(make,model,year,km_lo,km_hi,market,cote,n_ads) "
                    "VALUES (?,?,?,?,?,'be2',?,?)",
                    (make, model, year, band[0], band[1], cote, n))
        con.commit()
        hit += bool(cote)
        print(f"  [{i}/{len(todo)}] {make} {model} {year} "
              f"{band[0]//1000}-{band[1]//1000}k -> "
              f"{f'{cote:,.0f}' if cote else '-'} ({n})", flush=True)
        time.sleep(DELAY)
    con.close()
    print(f"\ngrupuri cu pret: {hit}/{len(todo)}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--probe", metavar='"MAKE MODEL"')
    ap.add_argument("--year", type=int, default=2021)
    ap.add_argument("--km", type=int, default=130000)
    ap.add_argument("--fill", nargs="?", type=int, const=0, default=None)
    args = ap.parse_args()
    if args.probe:
        cmd_probe(args)
    elif args.fill is not None:
        cmd_fill(args)
    else:
        ap.print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
