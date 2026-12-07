#!/usr/bin/env python3
"""Remove Alcopa room-sale lots, which can never yield a hammer price.

Why this exists
---------------
A "vente en salle" lot page shows the best PRE-SALE bid. It freezes the moment
the auctioneer starts and the number is stripped at the hammer — measured on
2026-09-03 across 455 lots and 15 minutes of live room auction: zero price
changes. So a room lot costs a long crawl and yields nothing the project wants.

Worse, it yields something actively harmful: 451 of the 645 "hammer prices"
stored at the time were room lots, i.e. pre-sale bids, which biased the import
margin model low by an unknown amount.

⚠️ Alcopa-specific. Other houses publish a real "Adjugé" on their room sales —
VPauto does — so rows from any other source are left completely alone.

Rows whose `fees` is NULL are NOT touched: unknown is not the same as room, and
a `refresh` pass can still classify them from the lot page.

Usage:
    python purge_room_lots.py            # report only, changes nothing
    python purge_room_lots.py --apply    # delete, after taking a backup
"""
from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

DB = Path(__file__).resolve().parent / "data" / "vpauto.db"
# Child tables keyed by lot_id. Deleting a lot without these leaves orphans
# that quietly inflate every per-lot count taken from them afterwards.
CHILD_TABLES = ("price_log", "damage", "lot_svg")
WHERE = "source = 'alcopa' AND fees = 'en_sus'"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true",
                    help="actually delete (default is a dry run)")
    ap.add_argument("--db", default=str(DB))
    args = ap.parse_args()

    db = Path(args.db)
    if not db.exists():
        print(f"no database at {db}", file=sys.stderr)
        return 2

    con = sqlite3.connect(str(db))
    have = {r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}

    n_lots = con.execute(f"SELECT COUNT(*) FROM lots WHERE {WHERE}").fetchone()[0]
    n_priced = con.execute(
        f"SELECT COUNT(*) FROM lots WHERE {WHERE} AND sale_price IS NOT NULL"
    ).fetchone()[0]

    print(f"database         {db}")
    print(f"room lots to go  {n_lots:,}")
    print(f"  of which carry a stored 'hammer' price (really a pre-sale bid): {n_priced:,}")

    child_counts: dict[str, int] = {}
    for t in CHILD_TABLES:
        if t not in have:
            continue
        child_counts[t] = con.execute(
            f"SELECT COUNT(*) FROM {t} WHERE lot_id IN "
            f"(SELECT lot_id FROM lots WHERE {WHERE})").fetchone()[0]
        print(f"  {t:10} rows to go: {child_counts[t]:,}")

    # State the survivors too, so the report can be checked rather than trusted.
    #
    # 🔴 NOT (a AND b) is the wrong complement here. `source` and `fees` are
    # both nullable, and in SQL's three-valued logic NULL='alcopa' is NULL, so
    # NOT(...) is NULL and the row falls out of the WHERE entirely. That quietly
    # hid 2,521 rows that this purge does NOT touch — on a delete report, an
    # under-count is the dangerous direction. COALESCE first, then compare.
    keep = ("NOT (COALESCE(source,'') = 'alcopa' "
            "AND COALESCE(fees,'') = 'en_sus')")
    total = con.execute("SELECT COUNT(*) FROM lots").fetchone()[0]
    print(f"\nkept ({total - n_lots:,} of {total:,} lots):")
    for src, fees, n in con.execute(
            "SELECT COALESCE(source,'(null)'), COALESCE(fees,'(null)'), COUNT(*) "
            f"FROM lots WHERE {keep} GROUP BY 1,2 ORDER BY 1,2"):
        print(f"  source={src:10} fees={fees:9} {n:,}")
    print("  (alcopa rows with fees NULL are kept on purpose: unknown is not "
          "the same as room, and a refresh pass can still classify them)")

    if not args.apply:
        print("\nDRY RUN — nothing changed. Re-run with --apply to delete.")
        con.close()
        return 0

    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    backup = db.parent / "backups" / f"{db.stem}_{stamp}.pre-purge.db"
    backup.parent.mkdir(parents=True, exist_ok=True)
    con.close()                      # close before copying, so the file is quiet
    shutil.copy2(db, backup)
    print(f"\nbackup written   {backup}  ({backup.stat().st_size/1048576:.1f} MB)")

    con = sqlite3.connect(str(db))
    try:
        # One transaction: either the lots and all their children go, or nothing
        # does. A half-applied purge is the state that produces orphan rows.
        con.execute("BEGIN")
        for t in child_counts:
            con.execute(f"DELETE FROM {t} WHERE lot_id IN "
                        f"(SELECT lot_id FROM lots WHERE {WHERE})")
        deleted = con.execute(f"DELETE FROM lots WHERE {WHERE}").rowcount
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    print(f"deleted          {deleted:,} lots")

    left = con.execute(f"SELECT COUNT(*) FROM lots WHERE {WHERE}").fetchone()[0]
    print(f"remaining room lots (must be 0): {left}")
    con.close()
    return 0 if left == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
