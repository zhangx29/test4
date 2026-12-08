"""Fill the desk history (xva_desk_total) from the stored procedures in pieces, resumably.

One call for years of desk totals can run for hours and be lost when the computer restarts. This fetches one
period at a time (a month by default, newest first), saves each period as soon as it arrives, and records it in
the history_backfill table, so running the same command again carries on with the periods still missing.
Only the desk history is touched: no day's balances, sensitivities or P&L are reloaded.

    python -m xva_landing.history_backfill --config landing\\desk_csv.yaml --store <store> --from 2021-01-01 --to t-1
    ... --months 3          bigger pieces, if one month is quick
    ... --max-minutes 50    stop starting new pieces after 50 minutes (e.g. before a scheduled restart)
    ... --redo              fetch periods again even if already done (e.g. after changing p_ReportingCCY)
    ... --status            show what is done and what is left; fetch nothing

Uses the history section of desk_csv.yaml (the balance procedures with P_ShowTotalOnly 'True'), whatever its
source setting. Each period's result is kept in sp_output_folder\\<period end>\\history_backfill_<start>_<end>.csv.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from xva_mcp import db

from .load_desk_csv import DayResult, Fetcher, SetupError, load_config, read_history
from .schema import ensure_schema


def periods(start: date, end: date, months: int = 1) -> list[tuple[date, date]]:
    """Calendar periods of `months` months covering start..end, newest first."""
    out = []
    first = date(start.year, start.month, 1)
    while first <= end:
        m = first.month - 1 + months
        nxt = date(first.year + m // 12, m % 12 + 1, 1)
        out.append((max(first, start), min(nxt - timedelta(days=1), end)))
        first = nxt
    return out[::-1]


def done_periods(store: Path) -> set[tuple[date, date]]:
    if not store.exists():
        return set()
    with db.connect(store, read_only=True) as con:
        if not db.table_exists(con, "history_backfill"):
            return set()
        return {(r[0], r[1]) for r in con.execute("SELECT period_start, period_end FROM history_backfill").fetchall()}


def fetch_period(cfg: dict[str, Any], fx: Fetcher, start: date, end: date) -> DayResult:
    """The desk totals for start..end from the history procedures, read and checked like the history file."""
    entry = dict(cfg["history"], save_as=f"history_backfill_{start:%Y%m%d}_{{yyyymmdd}}.csv")
    res = DayResult(as_of=end)
    fx.history_from = start
    path = fx.get(res, "history", entry, end, "history")
    if path is None:
        res.failures.append("; ".join(res.sp_errors) or "the procedures returned nothing")
        return res
    res.files.append(("history", path, ""))
    read_history(res, cfg, path)
    outside = [d for d, _, _ in res.history if d < start]
    if outside:
        res.failures.append(f"the procedures returned dates before {start}: {sorted(set(outside))[:3]}")
    return res


def save_period(store: Path, res: DayResult, start: date, end: date, seconds: float) -> int:
    now = datetime.now(timezone.utc)
    days = len({d for d, _, _ in res.history})
    with db.connect(store) as con:
        ensure_schema(con)
        with con.transaction():
            con.execute("DELETE FROM xva_desk_total WHERE as_of BETWEEN ? AND ?", [start, end])
            con.bulk_insert("xva_desk_total", ["as_of", "measure", "value", "run_id", "source_file", "loaded_at"],
                            [(d, m, v, f"HISTORY_BACKFILL-{start:%Y%m%d}-{end:%Y%m%d}", res.history_file, now)
                             for d, m, v in res.history])
            con.execute("DELETE FROM history_backfill WHERE period_start = ? AND period_end = ?", [start, end])
            con.execute("INSERT INTO history_backfill VALUES (?, ?, ?, ?, ?, ?)",
                        [start, end, days, round(seconds, 1), res.history_file, now])
    return days


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Fill the desk history from the stored procedures, a period at a time")
    p.add_argument("--config", required=True)
    p.add_argument("--store", required=True)
    p.add_argument("--from", dest="start", required=True, help="first date, YYYY-MM-DD")
    p.add_argument("--to", dest="end", default="t-1", help="last date, YYYY-MM-DD or t-1 (default)")
    p.add_argument("--months", type=int, default=1, help="months per procedure call (default 1)")
    p.add_argument("--max-minutes", type=float, help="don't start a new period after this many minutes")
    p.add_argument("--redo", action="store_true", help="fetch periods that are already done as well")
    p.add_argument("--status", action="store_true", help="show done and missing periods; fetch nothing")
    a = p.parse_args(argv)
    try:
        cfg = load_config(a.config)
        if not cfg.get("history"):
            raise SetupError("desk_csv.yaml has no history section")
        folder = Path(os.path.expandvars(cfg["folder"]))
        fx = Fetcher(cfg, folder, {"history": "sp"})
        from .sp_runner import resolve_date

        start = date.fromisoformat(a.start)
        end = (resolve_date(a.end, fx.backend, fx.registry.get("calendar", "TOR"))
               if a.end.lower().startswith("t") else date.fromisoformat(a.end))
        if a.months < 1 or end < start:
            raise SetupError("--months must be 1 or more, and --to on or after --from")
    except (SetupError, OSError, ValueError) as exc:
        print(f"Setup problem: {exc}", file=sys.stderr)
        return 2

    store = Path(a.store)
    every = periods(start, end, a.months)
    done = done_periods(store)
    todo = every if a.redo else [x for x in every if x not in done]
    print(f"History {start} to {end}: {len(every)} periods of {a.months} month(s), "
          f"{len(every) - len([x for x in every if x not in done])} done, {len(todo)} to fetch (newest first)")
    if a.status:
        for s, e in todo[:12]:
            print(f"  to fetch: {s} to {e}")
        return 0

    began, loaded, failed = time.monotonic(), 0, 0
    for s, e in todo:
        if a.max_minutes is not None and (time.monotonic() - began) / 60 >= a.max_minutes:
            print(f"Stopped after {a.max_minutes:g} minutes as asked.")
            break
        t0 = time.monotonic()
        res = fetch_period(cfg, fx, s, e)
        secs = time.monotonic() - t0
        if res.failures:
            failed += 1
            print(f"{s} to {e}: FAILED after {secs:,.0f}s: {'; '.join(res.failures)}")
            continue
        days = save_period(store, res, s, e, secs)
        loaded += 1
        print(f"{s} to {e}: {days} days in {secs:,.0f}s" + (f" ({'; '.join(res.notes)})" if res.notes else ""))
        sys.stdout.flush()
    left = len([x for x in every if x not in done_periods(store)])
    print(f"Done: {loaded} periods saved, {failed} failed, {left} left."
          + (" Run the same command again to continue." if left else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
