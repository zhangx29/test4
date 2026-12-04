"""XVA_ALL01 from the CR01 and credit procedures, step for step as C:\\blp\\data\\Daily CR01.py does it.

One row per counterparty with:
- BMO_CASH_<tenor>  = FVA01 FVA_BANK01[_M<n>]                                   (funding: BMO cash curve)
- BMO_CDS_<tenor>   = FVA01 FVA_RBTBANKCDS01[_M<n>] + Bank01 non-close-out CVA_Bank01_<T>
                      + Bank01 close-out DVA_Bank01_<T>                         (BMO's own CDS)
- CPTY_CDS_<tenor>  = FVA01 FVA_CDS01[_M<n>] + Cpty01 non-close-out CVA_CPTY01_<T>
                      + Cpty01 close-out DVA_CPTY01_<T>                          (counterparty CDS)
  summed over legal entities; tenors Parallel, 6m ... 600m
- RATING, CREDIT_CURVE, CUSTOMER_TYPE from the used credit curve (RATING "DEFAULT" -> 53)
- MTH6 ... MTH600: the curve's spread levels (first row per credit curve)
- CPTY_TYPE: HIGH_IG below 25, LOW_IG 25-35, else S_P_D; "Gov" for the codes in Government.csv
- CPTY_CR01_1pct = sum over tenors of CPTY_CDS_<t>m x MTH<t> x 0.01

The pandas operations are the script's own, so blanks behave the same: a sum is blank (then 0) for an
entity/counterparty row that one of its procedures doesn't return, and counterparties without an FVA01 row
are not in the file.

build_options in desk_csv.yaml:
  government_file   path of Government.csv (default: Government.csv in the CSV folder)
  procedures        names in stored_procs.yaml, if different from fva01_cpty, bank01, cpty01, used_curve,
                    cpty_spreads
"""

from __future__ import annotations

from typing import Any

KEYS = ["COB_DATE", "INTERNAL_ENTITY", "CPTY_CODE"]
TENOR_MONTHS = [6, 12, 24, 36, 48, 60, 84, 120, 180, 240, 360, 600]
TENORS = ["Parallel"] + [f"{m}m" for m in TENOR_MONTHS]


def _suffix(tenor: str, style: str) -> str:
    """Column suffix per naming style: FVA01 uses _M6 ... (none for Parallel); CR01 uses _PARALLEL, _6M ..."""
    if style == "fva":
        return "" if tenor == "Parallel" else f"_M{tenor[:-1]}"
    return "_PARALLEL" if tenor == "Parallel" else f"_{tenor[:-1]}M"


BMO_CASH_COLS = {t: f"FVA_BANK01{_suffix(t, 'fva')}" for t in TENORS}
BMO_CDS_COLS = {t: (f"FVA_RBTBANKCDS01{_suffix(t, 'fva')}", f"CVA_Bank01{_suffix(t, 'cr01')}",
                    f"DVA_Bank01{_suffix(t, 'cr01')}") for t in TENORS}
CPTY_CDS_COLS = {t: (f"FVA_CDS01{_suffix(t, 'fva')}", f"CVA_CPTY01{_suffix(t, 'cr01')}",
                     f"DVA_CPTY01{_suffix(t, 'cr01')}") for t in TENORS}
SPREAD_COLS = ["CREDIT_CURVE"] + [f"MTH{m}" for m in TENOR_MONTHS]


def build(ctx: Any) -> Any:
    import numpy as np
    import pandas as pd

    names = {"fva01": "fva01_cpty", "bank01": "bank01", "cpty01": "cpty01", "used_curve": "used_curve",
             "spreads": "cpty_spreads", **(ctx.options.get("procedures") or {})}

    # CR01 template consolidated
    fva01 = ctx.run(names["fva01"])
    bank01_clo = ctx.run(names["bank01"], {"p_IsCloseout": "Y"})
    bank01_nonclo = ctx.run(names["bank01"], {"p_IsCloseout": "N"})
    cpty01_clo = ctx.run(names["cpty01"], {"p_IsCloseout": "Y"})
    cpty01_nonclo = ctx.run(names["cpty01"], {"p_IsCloseout": "N"})
    for label, frame in (("fva01", fva01), ("bank01", bank01_clo), ("cpty01", cpty01_clo)):
        missing = [k for k in KEYS if k not in frame.columns]
        if missing and len(frame):
            raise ctx.error(f"{names[label]} returned no columns {missing}; it has {list(frame.columns)}")

    def fva_col(frame: Any, col: str) -> Any:
        if col not in frame.columns:  # the script would fail here too (int has no .add)
            raise ctx.error(f"{names['fva01']} returned no column {col}")
        return frame[col]

    # BMO_CASH
    fva01 = fva01.set_index(KEYS)
    bmo_cash = fva01.reset_index()[KEYS].copy().set_index(KEYS)
    for tenor, col in BMO_CASH_COLS.items():
        bmo_cash[f"BMO_CASH_{tenor}"] = fva01.get(col, 0)
    bmo_cash = bmo_cash.reset_index()

    # BMO_CDS
    bank01_nonclo = bank01_nonclo.set_index(KEYS)
    bank01_clo = bank01_clo.set_index(KEYS)
    bmo_cds = fva01.reset_index()[KEYS].copy().set_index(KEYS)
    for tenor, (fva_c, cva_c, dva_c) in BMO_CDS_COLS.items():
        bmo_cds[f"BMO_CDS_{tenor}"] = (fva_col(fva01, fva_c)
                                       .add(bank01_nonclo.get(cva_c, 0))
                                       .add(bank01_clo.get(dva_c, 0)))
    bmo_cds = bmo_cds.reset_index()

    # CPTY_CDS
    cpty01_nonclo = cpty01_nonclo.set_index(KEYS)
    cpty01_clo = cpty01_clo.set_index(KEYS)
    cpty_cds = fva01.reset_index()[KEYS].copy().set_index(KEYS)
    for tenor, (fva_c, cva_c, dva_c) in CPTY_CDS_COLS.items():
        cpty_cds[f"CPTY_CDS_{tenor}"] = (fva_col(fva01, fva_c)
                                         .add(cpty01_nonclo.get(cva_c, 0))
                                         .add(cpty01_clo.get(dva_c, 0)))
    cpty_cds = cpty_cds.reset_index()

    all01 = bmo_cash.merge(bmo_cds, on=KEYS, how="left").merge(cpty_cds, on=KEYS, how="left")
    # drop internal entity and aggregate by counterparty code
    all01 = all01.drop(columns=["INTERNAL_ENTITY", "COB_DATE"])
    all01 = all01.groupby("CPTY_CODE", as_index=False).sum(numeric_only=True)

    # curve and spreads
    spreads = ctx.run(names["spreads"])
    spreads = spreads[SPREAD_COLS].drop_duplicates(subset=["CREDIT_CURVE"])
    used = ctx.run(names["used_curve"])
    used = used[["CPTY_CODE", "RRATING", "CVA_CURVE", "CUSTOMER_TYPE"]]
    used = used.rename(columns={"RRATING": "RATING", "CVA_CURVE": "CREDIT_CURVE"})
    used["RATING"] = pd.to_numeric(used["RATING"].replace("DEFAULT", 53), errors="coerce")
    all01 = all01.merge(used, on="CPTY_CODE", how="left").merge(spreads, on="CREDIT_CURVE", how="left")

    # counterparty type
    gov = pd.read_csv(ctx.path(ctx.options.get("government_file") or ctx.folder / "Government.csv"))
    all01["CPTY_TYPE"] = np.select(
        [all01["RATING"] < 25, all01["RATING"].between(25, 35, inclusive="both")],
        ["HIGH_IG", "LOW_IG"],
        default="S_P_D")
    all01.loc[all01["CPTY_CODE"].isin(gov["CPTY_CODE"]), "CPTY_TYPE"] = "Gov"

    all01["CPTY_CR01_1pct"] = sum(all01[f"CPTY_CDS_{t}m"] * all01[f"MTH{t}"] * 0.01 for t in TENOR_MONTHS)
    all01 = all01.fillna(0)
    exclude = ["CPTY_CODE", "CREDIT_CURVE", "CPTY_TYPE", "CUSTOMER_TYPE"]
    cols = all01.columns.difference(exclude)
    all01[cols] = all01[cols].apply(pd.to_numeric, errors="coerce")
    return all01
