"""Keep loaded days in step with revisions, re-pulling as little as possible.

Values (balances, sensitivities, P&L, CR01) can be revised after the daily load. Pulling every procedure again
for every recent day would take as long as the load itself, so this runs a cheap check first: for each day in
the revision window it runs the total-only version of the procedures (P_ShowTotalOnly) and compares the totals
with the ones it saw last time. Only the datasets behind a check whose totals moved are pulled again in full;
everything else for that day is reloaded from the results already saved in sp_output_folder. The day is then
landed as a new run (the old run stays for audit), with a note saying what was revised, and every counterparty
figure that differs from the old run is listed (printed, saved in table xva_revision and as
sp_output_folder\\<date>\\revisions_<run>.csv; python -m xva_landing.revisions shows them later).

The window, newest first: the latest business day (t-1), the latest month-end, then the few business days
before t-1 (refresh: days in desk_csv.yaml). A day that has no totals saved yet gets them saved as its baseline
and is not reloaded; run this right after the daily load so the baseline matches what was loaded.

    python -m xva_landing.refresh --config landing\\desk_csv.yaml --store <store>
    ... --as-of 2026-11-30            check that date only (repeatable), e.g. after a revision email
    ... --as-of 2026-11-30 --force pnl   reload that check's datasets without comparing (all = every check)
    ... --check-only                  report what changed; reload and save nothing
    ... --days 5 --no-month-end       a different window for this run

Only datasets loaded from stored procedures can be refreshed; a check whose datasets come from CSV files is
skipped. A revision to a variant only (XVATEST) isn't visible in the official totals: use --force for it.
"""

from __future__ import annotations

import argparse
import math
import os
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from xva_mcp import db

from .load_desk_csv import (DATASETS, Fetcher, SetupError, load_config, loaded_dates, read_day, write_day)
from .schema import ensure_schema

ROWS = "#rows"


# ---------------------------------------------------------------- the window


def window(shift: Any, latest: date, days: int = 3, month_end: bool = True) -> list[date]:
    """Dates to check, most likely to be revised first: latest, the latest month-end, then `days` business days
    before latest. shift(d, n) moves d by n business days."""
    out = [latest]
    if month_end:
        nxt = shift(latest, 1)
        out.append(latest if nxt.month != latest.month else shift(date(latest.year, latest.month, 1), -1))
    d = latest
    for _ in range(days):
        d = shift(d, -1)
        out.append(d)
    return list(dict.fromkeys(out))


# ---------------------------------------------------------------- totals


def item_key(item: str | dict[str, Any]) -> str:
    """A stable name for one procedure call in a check: its label, or its name and the parameters it sets."""
    if isinstance(item, str):
        return item
    if item.get("label"):
        return str(item["label"])
    extra = {k: v for k, v in (item.get("params") or {}).items() if k != "P_ShowTotalOnly"}
    return str(item["name"]) + (f"[{','.join(f'{k}={v}' for k, v in sorted(extra.items()))}]" if extra else "")


def column_totals(header: list[str], rows: list[list[str]]) -> dict[str, float]:
    """Sum of every numeric column (blank and NaN cells skipped; a column with any text is left out), and the
    row count."""
    out = {ROWS: float(len(rows))}
    for i, name in enumerate(header):
        total, numeric = 0.0, False
        for r in rows:
            v = r[i] if i < len(r) else ""
            if v is None or str(v).strip() == "":
                continue
            try:
                x = float(v)
            except ValueError:
                numeric = False
                break
            if not math.isnan(x):
                total, numeric = total + x, True
        if numeric:
            out[name] = round(total, 6)
    return out


def take_totals(fx: Fetcher, check: dict[str, Any], d: date, name: str) -> dict[str, float]:
    out: dict[str, float] = {}
    for item in check["procedures"]:
        header, rows = fx._run(item, d, f"refresh {name}")
        key = item_key(item)
        out.update({f"{key}|{col}": v for col, v in column_totals(header, rows).items()})
    return out


def differences(old: dict[str, float], new: dict[str, float], tolerance: float) -> list[tuple[str, Any, Any]]:
    out = []
    for k in sorted(set(old) | set(new)):
        a, b = old.get(k), new.get(k)
        if a is None or b is None or abs(a - b) > tolerance:
            out.append((k, a, b))
    out.sort(key=lambda x: -abs((x[2] or 0) - (x[1] or 0)) if x[1] is not None and x[2] is not None else 0)
    return out


def describe(diffs: list[tuple[str, Any, Any]], n: int = 3) -> str:
    parts = []
    for k, a, b in diffs[:n]:
        if a is None or b is None:
            parts.append(f"{k} {'new' if a is None else 'gone'}")
        else:
            parts.append(f"{k} {a:,.2f} -> {b:,.2f} ({b - a:+,.2f})")
    more = f" and {len(diffs) - n} more" if len(diffs) > n else ""
    return "; ".join(parts) + more


# ---------------------------------------------------------------- store


def saved_totals(store: Path, d: date) -> dict[str, dict[str, float]]:
    with db.connect(store, read_only=True) as con:
        if not db.table_exists(con, "refresh_fingerprint"):
            return {}
        out: dict[str, dict[str, float]] = {}
        for check, item, value in con.execute(
                "SELECT check_name, item, value FROM refresh_fingerprint WHERE as_of = ?", [d]).fetchall():
            out.setdefault(check, {})[item] = value
        return out


def save_totals(store: Path, d: date, check: str, totals: dict[str, float]) -> None:
    now = datetime.now(timezone.utc)
    with db.connect(store) as con:
        ensure_schema(con)
        with con.transaction():
            con.execute("DELETE FROM refresh_fingerprint WHERE as_of = ? AND check_name = ?", [d, check])
            con.bulk_insert("refresh_fingerprint", ["as_of", "check_name", "item", "value", "taken_at"],
                            [(d, check, k, v, now) for k, v in totals.items()])


# ---------------------------------------------------------------- config


def refresh_config(cfg: dict[str, Any], fx: Fetcher) -> tuple[dict[str, Any], dict[str, dict[str, Any]], list[str]]:
    """The refresh section, the checks that can run, and notes on the ones that can't."""
    spec = cfg.get("refresh") or {}
    checks, notes = {}, []
    for name, check in (spec.get("checks") or {}).items():
        reload = list(check.get("reload") or [])
        if not check.get("procedures") or not reload:
            raise SetupError(f"refresh check {name}: needs procedures (total-only calls) and reload (datasets)")
        unknown = [x for x in reload if x not in DATASETS or x == "variants"]
        if unknown:
            raise SetupError(f"refresh check {name}: reload can list {', '.join(DATASETS[:-1])}; not {unknown}")
        live = [x for x in reload if cfg.get(x) and fx.source(x) in ("sp", "saved")]
        if not live:
            notes.append(f"check {name} skipped: {', '.join(reload)} not loaded from stored procedures")
            continue
        checks[name] = dict(check, reload=live)
    if not checks and not notes:
        raise SetupError("desk_csv.yaml has no refresh section with checks (see the example in the kit)")
    return spec, checks, notes


# ---------------------------------------------------------------- reload


def reload_day(cfg: dict[str, Any], folder: Path, store: Path, fx: Fetcher, d: date, datasets: set[str],
               note: str, old_run: str | None = None, tolerance: float = 0.01) -> tuple[bool, list[str]]:
    """Land day d again: `datasets` pulled from the procedures, the other procedure datasets from saved files.
    The new run is compared with old_run counterparty by counterparty (see revisions.py)."""
    overrides = {ds: ("sp" if ds in datasets else "saved") for ds in DATASETS
                 if ds != "variants" and cfg.get(ds) and fx.source(ds) in ("sp", "saved")}
    rfx = Fetcher(cfg, folder, overrides, fx.backend)
    rfx._registry = fx.registry
    res = read_day(cfg, folder, d, False, rfx)
    res.notes.insert(0, note)
    write_day(cfg, store, res)
    lines = [f"    note: {n}" for n in res.notes[1:]] if res.loaded else [f"    {f}" for f in res.failures]
    if res.loaded and old_run:
        lines += changed_lines(cfg, store, fx, d, old_run, res.run_id, tolerance)
    spec = cfg.get("variants") or {}
    if res.loaded and spec and fx.source("variants") != "off" and set(spec.get("datasets") or []) & datasets:
        from .variants import load_mapping, read_variants, summary_line, write_variants

        mapping = load_mapping(cfg)
        vres = read_variants(cfg, folder, d, rfx, [m["code"] for m in mapping])
        write_variants(store, vres, mapping)
        lines.append(f"    variants: {summary_line(vres)}")
    return res.loaded, lines


def changed_lines(cfg: dict[str, Any], store: Path, fx: Fetcher, d: date, old_run: str, new_run: str,
                  tolerance: float) -> list[str]:
    """Record what changed by counterparty between the runs and return the console lines."""
    from .revisions import lines, record

    diffs, path = record(store, d, old_run, new_run, cfg.get("source", "xva_system"), tolerance, fx.sp_folder(d))
    if old_run == new_run:
        return ["    changed: nothing (the inputs are identical to the previous run)"]
    if not diffs:
        return [f"    changed: no counterparty figure differs from run {old_run}"]
    cps = len({r["counterparty_id"] for r in diffs})
    out = [f"    changed vs run {old_run}: {len(diffs):,} figures for {cps:,} counterparties"
           + (f", all in {path}" if path else "")]
    return out + [f"      {x}" for x in lines(diffs)]


# ---------------------------------------------------------------- command line


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Reload recent days whose totals were revised, pulling only what moved")
    p.add_argument("--config", required=True, help="landing\\desk_csv.yaml")
    p.add_argument("--store", required=True)
    p.add_argument("--latest", default="t-1", help="latest business day of the window (default t-1)")
    p.add_argument("--days", type=int, help="business days before the latest to check (default: refresh: days)")
    p.add_argument("--no-month-end", action="store_true", help="don't check the latest month-end")
    p.add_argument("--as-of", action="append", metavar="DATE",
                   help="check this date instead of the window (repeatable), e.g. from a revision email")
    p.add_argument("--force", action="append", metavar="CHECK",
                   help="reload this check's datasets without comparing totals (repeatable; all = every check)")
    p.add_argument("--check-only", action="store_true", help="report what changed; reload and save nothing")
    a = p.parse_args(argv)

    try:
        cfg = load_config(a.config)
        folder = Path(os.path.expandvars(cfg["folder"]))
        fx = Fetcher(cfg, folder)
        spec, checks, skipped = refresh_config(cfg, fx)
        forced = set(a.force or [])
        if "all" in forced:
            forced = set(checks)
        bad = forced - set(checks)
        if bad:
            raise SetupError(f"--force: no check {sorted(bad)}; the checks are {', '.join(checks) or 'none'}")
        store = Path(a.store)
        if not store.exists():
            raise SetupError(f"store not found: {store}")
        from .sp_runner import ProcedureError, resolve_date, weekday_shift

        cal = fx.registry.get("calendar", "TOR")

        def shift(d: date, n: int) -> date:
            try:
                return fx.backend.add_business_days(d, n, cal)
            except (ProcedureError, SetupError):
                return weekday_shift(d, n)

        if a.as_of:
            dates = [resolve_date(x, fx.backend, cal) for x in a.as_of]
        else:
            latest = resolve_date(a.latest, fx.backend, cal)
            days = a.days if a.days is not None else int(spec.get("days", 3))
            dates = window(shift, latest, days, not a.no_month_end and bool(spec.get("month_end", True)))
        tolerance = float(spec.get("tolerance", 0.01))
    except (SetupError, OSError, KeyError, ValueError, yaml.YAMLError) as exc:
        print(f"Setup problem: {exc}", file=sys.stderr)
        return 2

    for n in skipped:
        print(f"note: {n}")
    done = loaded_dates(store, cfg.get("source", "xva_system"))
    print(f"Revision check{' (check only)' if a.check_only else ''}: {', '.join(map(str, dates))}; "
          f"checks {', '.join(checks)}")
    restated = baselines = rejected = errors = 0
    for d in dates:
        if not (d in done and done[d][1]):
            print(f"{d}: not loaded yet, skipped (the daily load does it)")
            continue
        old = saved_totals(store, d)
        new: dict[str, dict[str, float]] = {}
        changed: dict[str, str] = {}
        for name, check in checks.items():
            try:
                new[name] = take_totals(fx, check, d, name)
            except (ProcedureError, SetupError) as exc:
                errors += 1
                print(f"{d} {name}: totals failed: {exc}")
                continue
            if name in forced:
                changed[name] = "reload asked"
            elif name not in old:
                print(f"{d} {name}: no earlier totals; saved as the baseline")
                baselines += 1
                if not a.check_only:
                    save_totals(store, d, name, new[name])
            else:
                diffs = differences(old[name], new[name], tolerance)
                if diffs:
                    changed[name] = describe(diffs)
                else:
                    print(f"{d} {name}: unchanged")
        for name, why in changed.items():
            print(f"{d} {name}: {'REVISED: ' if why != 'reload asked' else ''}{why}")
        if not changed or a.check_only:
            continue
        datasets = {ds for name in changed for ds in checks[name]["reload"]}
        note = (f"Revision refresh {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC, pulled again: "
                f"{', '.join(sorted(datasets))} ({'; '.join(f'{k}: {v}' for k, v in changed.items())})")
        try:
            ok, lines = reload_day(cfg, folder, store, fx, d, datasets, note, done[d][0], tolerance)
        except SetupError as exc:
            print(f"Setup problem: {exc}", file=sys.stderr)
            return 2
        if ok:
            restated += 1
            for name in changed:
                save_totals(store, d, name, new[name])
            print(f"{d}: restated ({', '.join(sorted(datasets))} pulled again, the rest from saved results)")
        else:
            rejected += 1
            print(f"{d}: restatement REJECTED; the previous run stays official and the check repeats next time")
        for line in lines:
            print(line)
    print(f"Done: {len(dates)} days checked, {restated} restated, {baselines} baselines saved, "
          f"{rejected} rejected, {errors} errors.")
    return 0 if not (rejected or errors) else 1


if __name__ == "__main__":
    raise SystemExit(main())
