"""What changed, counterparty by counterparty, when a day is loaded again.

A reload (the revision refresh, or load_desk_csv --reload) lands the day as a new official run and keeps the old
run. This compares the two runs in every fact table and records each counterparty figure that differs in table
xva_revision (kept even after --purge-old-runs deletes the old run), in a CSV next to the procedure results, and
as a short summary in the day's status notes, which the tools show.

    python -m xva_landing.revisions --store <store>                          revisions recorded, newest first
    python -m xva_landing.revisions --store <store> --as-of 2026-11-30 --counterparty CHT
    python -m xva_landing.revisions --store <store> --from 2026-11-01 --to 2026-11-30 --csv revisions.csv
    python -m xva_landing.revisions --store <store> --as-of 2026-11-30 --runs     runs kept for that date
    python -m xva_landing.revisions --store <store> --as-of 2026-11-30 --compare <old run> <new run>
"""

from __future__ import annotations

import argparse
import csv
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from xva_mcp import db

from .schema import ensure_schema

# dataset, table, legal entity column, the item that identifies a figure within a counterparty, value column
_PARTS: list[tuple[str, str, str, str, str]] = [
    ("values", "xva_value", "legal_entity", "measure", "value"),
    ("sensitivities", "xva_sensitivity", "legal_entity",
     "component || ' ' || asset_class || ' ' || risk_factor || COALESCE(' ' || bucket, '') || ' ' || measure", "value"),
    ("pnl_explain", "xva_pnl_explain", "legal_entity", "measure || ' ' || driver", "value"),
    ("pnl_explain", "xva_pnl_actual", "legal_entity", "measure || ' actual P&L'", "actual_pl"),
    ("pnl_explain", "xva_pnl_actual", "legal_entity", "measure || ' expected P&L'", "expected_pl"),
    ("credit_spreads", "xva_cpty_curve", "NULL", "'spread ' || credit_curve || ' ' || CAST(tenor_months AS VARCHAR) || 'm'",
     "spread"),
]
COLUMNS = ["as_of", "old_run", "new_run", "dataset", "counterparty_id", "legal_entity", "item", "old_value",
           "new_value", "change", "status", "found_at"]


def compare_runs(con: db.Connection, d: date, old: str, new: str, tolerance: float = 0.01) -> list[dict[str, Any]]:
    """Every counterparty figure that differs between two runs of day d, biggest change first. A figure in one
    run only is 'new' or 'gone' (sensitivities equal to zero aren't stored, so they show as new/gone too)."""
    out: list[dict[str, Any]] = []
    for dataset, table, entity, item, col in _PARTS:
        if not db.table_exists(con, table):
            continue
        if table == "xva_sensitivity":  # XVA_ALL01's credit sensitivities sit in the same table
            label = "CASE WHEN asset_class = 'CR' THEN 'credit_spreads' ELSE 'sensitivities' END"
        else:
            label = f"'{dataset}'"
        rows = con.execute(
            f"SELECT {label}, counterparty_id, {entity}, {item}, "
            f"SUM(CASE WHEN run_id = ? THEN {col} END), SUM(CASE WHEN run_id = ? THEN {col} END), "
            f"SUM(CASE WHEN run_id = ? THEN 1 ELSE 0 END), SUM(CASE WHEN run_id = ? THEN 1 ELSE 0 END) "
            f"FROM {table} WHERE as_of = ? AND run_id IN (?, ?) GROUP BY 1, 2, 3, 4",
            [old, new, old, new, d, old, new]).fetchall()
        for ds, cp, ent, what, a, b, n_old, n_new in rows:
            if n_old and n_new:
                if abs((a or 0.0) - (b or 0.0)) <= tolerance:
                    continue
                status = "changed"
            else:
                status = "new" if n_new else "gone"
            out.append({"as_of": d, "old_run": old, "new_run": new, "dataset": ds, "counterparty_id": cp,
                        "legal_entity": ent, "item": what, "old_value": a if n_old else None,
                        "new_value": b if n_new else None, "change": (b or 0.0) - (a or 0.0), "status": status})
    out.sort(key=lambda r: (-abs(r["change"]), r["dataset"], r["counterparty_id"] or "", r["item"]))
    return out


def summary(diffs: list[dict[str, Any]], n: int = 5) -> str:
    """One line for the status notes: how many figures and counterparties, the biggest counterparties."""
    if not diffs:
        return "Reload compared with the previous run: no counterparty figure changed"
    by_cp: dict[str, float] = {}
    for r in diffs:
        by_cp[r["counterparty_id"]] = by_cp.get(r["counterparty_id"], 0.0) + abs(r["change"])
    top = sorted(by_cp, key=lambda c: -by_cp[c])
    sets = sorted({r["dataset"] for r in diffs})
    more = f" and {len(top) - n} more" if len(top) > n else ""
    return (f"Revised vs run {diffs[0]['old_run']}: {len(diffs):,} figures for {len(top):,} counterparties "
            f"({', '.join(sets)}): {', '.join(top[:n])}{more}; see xva_revision")


def lines(diffs: list[dict[str, Any]], n: int = 10) -> list[str]:
    """The biggest changes, for the console."""
    out = []
    for r in diffs[:n]:
        ent = f" ({r['legal_entity']})" if r["legal_entity"] else ""
        old = "-" if r["old_value"] is None else f"{r['old_value']:,.2f}"
        new = "-" if r["new_value"] is None else f"{r['new_value']:,.2f}"
        out.append(f"{r['counterparty_id']}{ent} {r['dataset']} {r['item']}: {old} -> {new} ({r['change']:+,.2f})"
                   + ("" if r["status"] == "changed" else f" [{r['status']}]"))
    if len(diffs) > n:
        out.append(f"... and {len(diffs) - n:,} more")
    return out


def write_csv(diffs: list[dict[str, Any]], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(COLUMNS[:-1])
        for r in diffs:
            w.writerow([r[c] for c in COLUMNS[:-1]])
    return path


def record(store: Path, d: date, old: str, new: str, source: str, tolerance: float = 0.01,
           csv_folder: Path | None = None) -> tuple[list[dict[str, Any]], Path | None]:
    """Compare the old and new official runs of day d, save the differences in xva_revision (replacing an earlier
    comparison of the same runs), add the summary to the day's status notes, and write a CSV if a folder is given."""
    if old == new:
        return [], None
    now = datetime.now(timezone.utc)
    with db.connect(store) as con:
        ensure_schema(con)
        diffs = compare_runs(con, d, old, new, tolerance)
        with con.transaction():
            con.execute("DELETE FROM xva_revision WHERE as_of = ? AND old_run = ? AND new_run = ?", [d, old, new])
            con.bulk_insert("xva_revision", COLUMNS, [[*(r[c] for c in COLUMNS[:-1]), now] for r in diffs])
            row = con.execute("SELECT notes FROM data_status WHERE as_of = ? AND source = ? AND run_id = ?",
                              [d, source, new]).fetchone()
            if row is not None:
                notes = "; ".join(x for x in (row[0], summary(diffs)) if x)
                con.execute("UPDATE data_status SET notes = ? WHERE as_of = ? AND source = ? AND run_id = ?",
                            [notes, d, source, new])
    path = write_csv(diffs, csv_folder / f"revisions_{new}.csv") if csv_folder is not None and diffs else None
    return diffs, path


# ---------------------------------------------------------------- command line


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Show counterparty figures that changed when days were reloaded")
    p.add_argument("--store", required=True)
    p.add_argument("--as-of", help="one date")
    p.add_argument("--from", dest="start", help="first date")
    p.add_argument("--to", dest="end", help="last date")
    p.add_argument("--counterparty", help="one counterparty code")
    p.add_argument("--dataset", help="values, sensitivities, credit_spreads or pnl_explain")
    p.add_argument("--top", type=int, default=50, help="rows to print (default 50); --csv gets them all")
    p.add_argument("--csv", help="write the rows to this CSV file")
    p.add_argument("--runs", action="store_true", help="with --as-of: list the runs kept for that date")
    p.add_argument("--compare", nargs=2, metavar=("OLD_RUN", "NEW_RUN"),
                   help="with --as-of: compare two runs still in the store (prints; saves nothing)")
    p.add_argument("--tolerance", type=float, default=0.01)
    a = p.parse_args(argv)
    store = Path(a.store)
    if not store.exists():
        print(f"Setup problem: store not found: {store}", file=sys.stderr)
        return 2
    if (a.runs or a.compare) and not a.as_of:
        print("Setup problem: --runs and --compare need --as-of", file=sys.stderr)
        return 2
    with db.connect(store, read_only=True) as con:
        if a.runs:
            d = date.fromisoformat(a.as_of)
            official = {r[0] for r in con.execute("SELECT run_id FROM data_status WHERE as_of = ?", [d]).fetchall()}
            for run, n in con.execute("SELECT run_id, COUNT(*) FROM xva_value WHERE as_of = ? GROUP BY run_id "
                                      "ORDER BY run_id", [d]).fetchall():
                print(f"{run}  {n:,} values{'  (official)' if run in official else ''}")
            return 0
        if a.compare:
            diffs = compare_runs(con, date.fromisoformat(a.as_of), a.compare[0], a.compare[1], a.tolerance)
        else:
            if not db.table_exists(con, "xva_revision"):
                print("No revisions recorded yet.")
                return 0
            where, params = [], []
            if a.as_of:
                where.append("as_of = ?")
                params.append(date.fromisoformat(a.as_of))
            if a.start:
                where.append("as_of >= ?")
                params.append(date.fromisoformat(a.start))
            if a.end:
                where.append("as_of <= ?")
                params.append(date.fromisoformat(a.end))
            sql = f"SELECT {', '.join(COLUMNS[:-1])} FROM xva_revision"
            if where:
                sql += " WHERE " + " AND ".join(where)
            diffs = [dict(zip(COLUMNS[:-1], r)) for r in con.execute(sql, params).fetchall()]
            diffs.sort(key=lambda r: -abs(r["change"]))
            diffs.sort(key=lambda r: str(r["as_of"]), reverse=True)  # newest date first, biggest change first
    if a.counterparty:
        diffs = [r for r in diffs if str(r["counterparty_id"]).upper() == a.counterparty.upper()]
    if a.dataset:
        diffs = [r for r in diffs if r["dataset"] == a.dataset]
    if not diffs:
        print("No changed figures found.")
        return 0
    days = sorted({str(r["as_of"]) for r in diffs}, reverse=True)
    print(f"{len(diffs):,} changed figures for {len({r['counterparty_id'] for r in diffs}):,} counterparties "
          f"on {len(days)} date(s)")
    shown = 0
    for day in days:
        rows = [r for r in diffs if str(r["as_of"]) == day]
        if shown >= a.top:
            break
        print(f"{day}: run {rows[0]['old_run']} -> {rows[0]['new_run']}")
        for line in lines(rows, a.top - shown):
            print(f"  {line}")
        shown += len(rows)
    if a.csv:
        print(f"Saved {write_csv(diffs, Path(a.csv))}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
