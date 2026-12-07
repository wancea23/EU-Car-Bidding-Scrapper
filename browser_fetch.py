"""Render a client-side page and return the HTML the browser actually built.

Measured 2026-09-03: most European car sites no longer serve their listings.
`autotrack.be`, `gebrauchtwagen.de` and `autoplenum.de` return an identical byte
count for EVERY path -- an SPA catch-all. `automobile.it`, `vavato`,
`troostwijk`, `agorastore`, `auction.fr`, `carnext` and `auto1` all ship a shell
and fetch their data afterwards. AutoScout24 is the exception because it
server-renders for SEO.

So the missing capability is one renderer, not nine scrapers. Playwright is
already a dependency here (alcopa_scrape.py mints its WAF token with it).

Two outputs, because the useful data is often NOT in the DOM:
  * the rendered HTML, and
  * every JSON response the page fetched -- which is the site's own API, already
    authenticated by its own cookies, and far cleaner than parsing markup.

    python browser_fetch.py https://www.automobile.it/annunci?ricerca=toyota
    python browser_fetch.py <url> --json-only --out data/probe
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")


def render(url: str, wait_ms: int = 6000, scroll: bool = True):
    """Return (html, [(url, json_body), ...]) after the page settles."""
    from playwright.sync_api import sync_playwright

    captured: list[tuple[str, object]] = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        ctx = browser.new_context(user_agent=UA, locale="it-IT",
                                  viewport={"width": 1400, "height": 1000})
        page = ctx.new_page()

        def on_response(resp):
            # Only JSON, and only sizeable bodies -- tracking pixels and config
            # blobs are noise. Reading the body can throw if the request was
            # aborted, which is normal on a busy page.
            ctype = (resp.headers or {}).get("content-type", "")
            if "json" not in ctype.lower():
                return
            try:
                body = resp.json()
            except Exception:                                  # noqa: BLE001
                return
            if isinstance(body, (dict, list)):
                captured.append((resp.url, body))

        page.on("response", on_response)
        page.goto(url, timeout=60000, wait_until="domcontentloaded")
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:                                      # noqa: BLE001
            pass                      # a page with polling never goes idle

        # A consent wall stops the listings from loading at all -- measured on
        # automobile.it, where even the RENDERED page still showed only the
        # price filter's dropdown options because the results never fetched.
        # Try the common CMPs by id first, then by button text.
        for sel in ("#onetrust-accept-btn-handler",
                    "#didomi-notice-agree-button",
                    ".iubenda-cs-accept-btn",
                    "button[id*='accept' i]",
                    "button[class*='accept' i]",
                    "[data-testid*='accept' i]"):
            try:
                el = page.query_selector(sel)
                if el and el.is_visible():
                    el.click(timeout=3000)
                    page.wait_for_timeout(1500)
                    break
            except Exception:                                  # noqa: BLE001
                continue
        else:
            for txt in ("Accetta", "Accetta tutto", "Accept all", "Accepter",
                        "Alle akzeptieren", "Alles accepteren", "Aceptar"):
                try:
                    b = page.get_by_role("button", name=re.compile(txt, re.I))
                    if b.count():
                        b.first.click(timeout=3000)
                        page.wait_for_timeout(1500)
                        break
                except Exception:                              # noqa: BLE001
                    continue
        try:
            page.wait_for_load_state("networkidle", timeout=12000)
        except Exception:                                      # noqa: BLE001
            pass
        if scroll:
            # Listings are usually lazy-loaded; one screenful is not the page.
            for _ in range(4):
                page.mouse.wheel(0, 4000)
                page.wait_for_timeout(700)
        page.wait_for_timeout(wait_ms)
        html = page.content()

        # Cards, read from the DOM rather than by slicing the HTML. Splitting
        # on a class name gave 1 usable record out of 20 on automobile.it: the
        # class appears on nested elements too, so the slices did not line up
        # with the cards. innerText of the real element cannot mis-align, and
        # it also drops the markup that made price and mileage look far apart.
        cards: list[str] = []
        for sel in ("[class*='CardAd']", "[data-testid*='listing' i]",
                    "article", "[class*='result-item' i]", "[class*='card' i]"):
            try:
                nodes = page.query_selector_all(sel)
            except Exception:                                  # noqa: BLE001
                continue
            texts = []
            for n in nodes[:120]:
                try:
                    t = (n.inner_text() or "").strip()
                except Exception:                              # noqa: BLE001
                    continue
                if 20 < len(t) < 1200:
                    texts.append(re.sub(r"\n+", " | ", t))
            if len(texts) >= 5:
                cards = texts
                break
        browser.close()
    return html, captured, cards


def summarise(html: str, captured, cards) -> None:
    near = re.findall(
        r"(\d{1,3}(?:[.\s]\d{3})+)\s*(?:€|EUR).{0,250}?(\d{1,3}(?:[.\s]\d{3})+)\s*km",
        html, re.S | re.I)
    near += re.findall(
        r"(\d{1,3}(?:[.\s]\d{3})+)\s*km.{0,250}?(\d{1,3}(?:[.\s]\d{3})+)\s*(?:€|EUR)",
        html, re.S | re.I)
    print(f"  HTML randat      : {len(html):,} bytes")
    print(f"  perechi (pret,km): {len(near)}   {near[:3]}")
    print(f"  raspunsuri JSON  : {len(captured)}")
    print(f"  carduri din DOM  : {len(cards)}")
    ok = 0
    for c in cards[:14]:
        # Italian and German sites write "€ 9.900", not "9.900 €". Requiring
        # the number first found nothing on a page whose cards were perfect.
        pr = re.search(r"(?:€|EUR)\s*([0-9]{1,3}(?:[.\s][0-9]{3})+|[0-9]{4,6})"
                       r"|([0-9]{1,3}(?:[.\s][0-9]{3})+|[0-9]{4,6})\s*(?:€|EUR)", c)
        km = re.search(r"([0-9]{1,3}(?:[.\s][0-9]{3})+|[0-9]{4,6})\s*km", c, re.I)
        yr = re.search(r"(19[89][0-9]|20[0-2][0-9])", c)
        if pr and km:
            ok += 1
            price = pr.group(1) or pr.group(2)
            print(f"    {price:>9} EUR  {km.group(1):>9} km  "
                  f"{yr.group(1) if yr else '----'}  {c[:46]}")
    if cards:
        print(f"  cu pret SI km    : {ok}/{min(len(cards), 14)} din primele afisate")
    for u, body in captured:
        n = len(body) if isinstance(body, list) else len(body.keys())
        blob = json.dumps(body)[:120000]
        hits = len(re.findall(r'"(?:price|prezzo|prijs|preis|mileage|km|'
                              r'kilometer|chilometraggio)"', blob, re.I))
        if hits:
            print(f"    ★ {hits:>4} campuri pret/km  {n:>5} chei  {u[:88]}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("url")
    ap.add_argument("--out", help="director in care salvez html + json")
    ap.add_argument("--wait", type=int, default=6000)
    ap.add_argument("--no-scroll", action="store_true")
    args = ap.parse_args()

    html, captured, cards = render(args.url, args.wait, not args.no_scroll)
    print(f"=== {args.url}")
    summarise(html, captured, cards)

    if args.out:
        d = Path(args.out)
        d.mkdir(parents=True, exist_ok=True)
        (d / "page.html").write_text(html, encoding="utf-8")
        for i, (u, body) in enumerate(captured):
            (d / f"resp_{i:03d}.json").write_text(
                json.dumps({"url": u, "body": body}, ensure_ascii=False)[:4_000_000],
                encoding="utf-8")
        print(f"  salvat in {d} ({len(captured) + 1} fisiere)")


if __name__ == "__main__":
    main()
