"""Like-for-like check before switching a dataset from CSV files to stored procedures.

For each date and dataset, runs the dataset's procedure(s) exactly as the loader would with source: sp, and
compares the result with the CSV file already in the folder for that date: the same columns, the same rows
(by the key columns), and every value within `tolerance`. Nothing is loaded; the procedure results are saved
in sp_output_folder as usual, so you can open both files.

    python -m xva_landing.parity --config landing\\desk_csv.yaml --as-of 2026-11-24 --as-of 2026-11-25
    python -m xva_landing.parity --config landing\\desk_csv.yaml --as-of t-1 --dataset values --dataset history

Exit codes: 0 everything identical, 1 differences found (listed), 2 setup problem.
Switch a dataset to source: sp only once it is identical on every date you checked.
"""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from .load_desk_csv import (
    DayResult,
    Fetcher,
    SetupError,
    _cut,
    _file,
    load_config,
    parse_date,
    read_csv,
    to_number,
)

CHECKED = ("values", "sensitivities", "credit_spreads", "ssa", "history", "pnl_explain")


@dataclass
class Comparison:
    dataset: str
    label: str
    as_of: date
    rows: int = 0
    columns: int = 0
    problems: list[str] = field(default_factory=list)
    skipped: str | None = None

    @property
    def identical(self) -> bool:
        return not self.problems and not self.skipped


def _keys(dataset: str, section: dict[str, Any], entry: dict[str, Any]) -> list[str]:
    if entry.get("merge_on") or section.get("merge_on"):
        return list(entry.get("merge_on") or section.get("merge_on"))
    if dataset == "history":
        return [section["date_column"]]
    if dataset == "ssa":
        return [section.get("id_column", "CPTY_CODE")]
    ids = section.get("id_columns") or {}
    keys = [ids.get("as_of"), ids.get("legal_entity"), ids.get("counterparty_id")]
    if dataset == "pnl_explain" and section.get("driver_column"):
        keys.append(section["driver_column"])
    return [k for k in keys if k]


def _entries(cfg: dict[str, Any], dataset: str) -> list[tuple[str, dict[str, Any], str, str]]:
    """(label, entry, pattern key, procedure key) for every input of a dataset."""
    section = cfg.get(dataset) or {}
    if dataset == "sensitivities":
        out = []
        for f in section.get("files", []):
            out.append((f"sens_{f['component']}", f, "pattern", "procedure"))
            if f.get("control"):
                out.append((f"control_{f['component']}", f, "control", "control_procedure"))
        return out
    if dataset == "pnl_explain":
        return [(f"pnl_{f['component']}", f, "pattern", "procedure") for f in section.get("files", [])]
    return [(dataset, section, "pattern", "procedure")] if section else []


def _has_proc(entry: dict[str, Any], key: str) -> bool:
    return bool(entry.get(key) or (key == "procedure" and entry.get("build")))


def compare_files(csv_path: Path, sp_path: Path, keys: list[str], date_formats: list[str], tolerance: float,
                  only_sp_dates: str | None = None) -> tuple[int, int, list[str]]:
    """(rows, columns, problems). only_sp_dates: compare only the CSV rows whose value in that date column
    the procedure also returned (the desk history file holds every day since 2021; the procedure one)."""
    h1, r1 = read_csv(csv_path)
    h2, r2 = read_csv(sp_path)
    problems: list[str] = []
    only_csv, only_sp = [c for c in h1 if c not in h2], [c for c in h2 if c not in h1]
    if only_csv:
        problems.append(f"columns only in the CSV: {only_csv}")
    if only_sp:
        problems.append(f"columns only in the procedure result: {only_sp}")
    keys = [k for k in keys if k in h1 and k in h2]  # a key in one file only is listed above as a column
    if not keys:  # e.g. a control file of desk totals: compare row by row
        keys = ["#row"]
        for i, r in enumerate(r1, 1):
            r["#row"] = str(i)
        for i, r in enumerate(r2, 1):
            r["#row"] = str(i)

    def norm(col: str, v: str | None) -> Any:
        v = (v or "").strip()
        if col in keys:
            d = parse_date(v, date_formats) if any(ch.isdigit() for ch in v) and ("/" in v or "-" in v) else None
            return d.isoformat() if d else v.upper()
        return v

    def index(rows: list[dict[str, str]], name: str) -> dict[tuple, dict[str, str]]:
        out: dict[tuple, dict[str, str]] = {}
        dupes = []
        for r in rows:
            k = tuple(norm(c, r.get(c)) for c in keys)
            if k in out:
                dupes.append("/".join(map(str, k)))
            out[k] = r
        if dupes:
            problems.append(f"{name}: {len(dupes)} keys appear more than once ({_cut(dupes)})")
        return out

    a, b = index(r1, "CSV"), index(r2, "procedure result")
    if only_sp_dates and only_sp_dates in keys:
        pos = keys.index(only_sp_dates)
        wanted = {k[pos] for k in b}
        a = {k: v for k, v in a.items() if k[pos] in wanted}
    ka, kb = set(a), set(b)
    if ka - kb:
        problems.append(f"{len(ka - kb)} rows only in the CSV: {_cut(sorted('/'.join(map(str, k)) for k in ka - kb))}")
    if kb - ka:
        problems.append(f"{len(kb - ka)} rows only in the procedure result: "
                        f"{_cut(sorted('/'.join(map(str, k)) for k in kb - ka))}")
    diffs: list[tuple[float, str]] = []
    texts: list[str] = []
    for k in ka & kb:
        for c in (c for c in h1 if c in h2 and c not in keys):
            x, y = (a[k].get(c) or "").strip(), (b[k].get(c) or "").strip()
            nx, ny = to_number(x) if x else 0.0, to_number(y) if y else 0.0
            if nx is not None and ny is not None:
                if abs(nx - ny) > tolerance:
                    diffs.append((abs(nx - ny), f"{'/'.join(map(str, k))} {c}: CSV {nx:,.2f} vs procedure {ny:,.2f}"))
                continue
            dx, dy = parse_date(x, date_formats), parse_date(y, date_formats)
            if (dx or x.upper()) != (dy or y.upper()):
                texts.append(f"{'/'.join(map(str, k))} {c}: CSV {x!r} vs procedure {y!r}")
    if diffs:
        diffs.sort(reverse=True)
        problems.append(f"{len(diffs)} values differ by more than {tolerance:g} (largest first): "
                        + "; ".join(t for _, t in diffs[:5]))
    if texts:
        problems.append(f"{len(texts)} text values differ: " + "; ".join(texts[:5]))
    return len(a), len(h1), problems


def check_day(cfg: dict[str, Any], folder: Path, d: date, datasets: list[str], fx: Fetcher) -> list[Comparison]:
    out = []
    tol = float(cfg.get("tolerance", 1.0))
    for dataset in datasets:
        section = cfg.get(dataset) or {}
        for label, entry, pattern_key, proc_key in _entries(cfg, dataset):
            c = Comparison(dataset, label, d)
            out.append(c)
            if not _has_proc(entry, proc_key):
                c.skipped = f"no {proc_key} set in desk_csv.yaml"
                continue
            csv_path = _file(cfg, folder, entry[pattern_key], d) if entry.get(pattern_key) else None
            if csv_path is None:
                c.skipped = f"no CSV file for {d} in {folder}"
                continue
            res = DayResult(as_of=d)
            sp_fx = Fetcher(cfg, folder, {dataset: "sp"}, fx._backend, fx.cpty_codes)
            sp_fx._registry = fx._registry
            sp_path = sp_fx.get(res, dataset, entry, d, label, pattern_key, proc_key)
            if fx._backend is None:
                fx._backend, fx._registry = sp_fx._backend, sp_fx._registry
            if sp_path is None:
                c.problems.append("; ".join(res.sp_errors) or "the procedure returned nothing")
                continue
            if sp_path.resolve() == csv_path.resolve():
                raise SetupError("sp_output_folder is the CSV folder: the procedure result would overwrite the CSV")
            c.rows, c.columns, c.problems = compare_files(
                csv_path, sp_path, _keys(dataset, section, entry), cfg["date_formats"], tol,
                only_sp_dates=section.get("date_column") if dataset == "history" else None)
    return out


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Compare stored procedure results with the CSV files, before switching")
    p.add_argument("--config", required=True, help="landing\\desk_csv.yaml")
    p.add_argument("--folder", help="override the CSV folder in the config")
    p.add_argument("--as-of", action="append", required=True, help="date to check, YYYY-MM-DD or t-1 (repeatable)")
    p.add_argument("--dataset", action="append", choices=CHECKED,
                   help="dataset to check (repeatable); default: every dataset that has a procedure")
    a = p.parse_args(argv)
    try:
        cfg = load_config(a.config)
        folder = Path(os.path.expandvars(a.folder or cfg["folder"]))
        fx = Fetcher(cfg, folder)
        datasets = a.dataset or [ds for ds in CHECKED if any(_has_proc(e, k) for _, e, _, k in _entries(cfg, ds))]
        from .sp_runner import resolve_date

        def when(text: str) -> date:
            backend = None
            if text.strip().lower().startswith("t"):
                try:
                    backend = fx.backend
                except Exception:
                    backend = None
            return resolve_date(text, backend, fx.registry.get("calendar", "TOR") if backend else "TOR")

        dates = [when(x) for x in a.as_of]
        results = [c for d in dates for c in check_day(cfg, folder, d, datasets, fx)]
    except (SetupError, OSError, KeyError, ValueError) as exc:
        print(f"Setup problem: {exc}", file=sys.stderr)
        return 2

    different = 0
    for c in results:
        if c.skipped:
            print(f"{c.as_of} {c.label}: not checked ({c.skipped})")
        elif c.identical:
            print(f"{c.as_of} {c.label}: identical ({c.rows:,} rows, {c.columns} columns)")
        else:
            different += 1
            print(f"{c.as_of} {c.label}: DIFFERENT")
            for x in c.problems:
                print(f"    {x}")
    ready = sorted({c.dataset for c in results if c.identical}
                   - {c.dataset for c in results if not c.identical})
    print(f"Done: {different} differences. Ready to switch to source: sp: {', '.join(ready) or 'none'}")
    return 1 if different else 0


if __name__ == "__main__":
    raise SystemExit(main())
