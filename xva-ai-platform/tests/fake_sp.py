"""A stand-in for MFL in tests: answers the desk's procedures with made-up tables, like DbUtils().Query would."""

from __future__ import annotations

import csv
from datetime import date, datetime
from pathlib import Path

from sample_data.make_desk_files import pnl_table

CALLS: list[tuple[str, str, dict]] = []
VALUES_FOLDER: Path | None = None   # tests point this at the fictional desk CSV folder
FAIL: set[str] = set()              # P_XVAType values that should raise, to test failures
LAYOUT = "wide"                     # "long" answers one row per driver instead, to test that layout
# test variants the fake database holds: code -> (official counterparty, scale applied to its numbers)
VARIANTS = {"XVATEST-100IN": ("100IN", 1.25), "XVATEST-100IN2": ("100IN", 0.8), "XVATEST-102BK": ("102BK", 1.1)}
ID_COLUMNS = {"COB_DATE", "INTERNAL_ENTITY", "CPTY_CODE"}
RATE = 1.0  # tests set this to mimic a different p_ReportingCCY for the balance procedures
# rows only one balance procedure returns, e.g. {"FVA": [("BMO", "DAVDF", -7847.0)]} (component -> entity, code, value)
ONLY_IN: dict = {}


def _select(rows: list[dict], params: dict) -> list[dict]:
    """Like the real procedures: P_ExcludedCpty drops codes containing any of its entries, P_CPTY_CODE keeps
    only the listed codes (comma-separated; None = all)."""
    excluded = [x.upper() for x in params.get("P_ExcludedCpty") or []]
    rows = [r for r in rows if not any(x in str(r["CPTY_CODE"]).upper() for x in excluded)]
    codes = params.get("P_CPTY_CODE")
    if codes:
        wanted = {c.strip().upper() for c in str(codes).split(",")}
        rows = [r for r in rows if str(r["CPTY_CODE"]).upper() in wanted]
    return rows


def _with_variants(rows: list[dict]) -> list[dict]:
    """Add each variant as a copy of its official counterparty's rows with the numbers scaled."""
    out = list(rows)
    for code, (base, scale) in VARIANTS.items():
        for r in rows:
            if r["CPTY_CODE"] == base:
                copy = {k: (v if k in ID_COLUMNS else _scaled(v, scale)) for k, v in r.items()}
                copy["CPTY_CODE"] = code
                out.append(copy)
    return out


def _scaled(v, scale):
    try:
        return round(float(v) * scale, 6)
    except (TypeError, ValueError):  # blanks and text attributes such as CREDIT_CURVE stay as they are
        return v


def _same_day(text: str, d: date) -> bool:
    m, day, y = text.split(" ")[0].split("/")
    return date(int(y), int(m), int(day)) == d


def _typed(r: dict, d: date) -> dict:
    """As MFL would return it: dates as datetimes, numbers as floats."""
    out = {}
    for k, v in r.items():
        if k == "COB_DATE":
            out[k] = datetime(d.year, d.month, d.day)
        elif k in ID_COLUMNS or v in (None, ""):
            out[k] = v if v != "" else None
        else:
            try:
                out[k] = float(v)
            except ValueError:
                out[k] = v
    return out


TENORS = ["Parallel", "6m", "12m", "24m", "36m", "48m", "60m", "84m", "120m", "180m", "240m", "360m", "600m"]


def _sfx(t: str, style: str) -> str:
    if style == "fva":
        return "" if t == "Parallel" else f"_M{t[:-1]}"
    return "_PARALLEL" if t == "Parallel" else f"_{t[:-1]}M"


def _cr01(sp: str, d: date, params: dict):
    """Daily CR01.py procedures, made from the sample XVA_ALL01 so that combining them gives that file back:
    BMO_CDS = 0.5 FVA01 + 0.3 Bank01 non-close-out CVA + 0.2 Bank01 close-out DVA; CPTY_CDS 0.6 / 0.3 / 0.1."""
    kind = sp.split(".")[-1]
    if kind not in ("SP_GET_LITES_FVA01_TimeSeries", "SP_GET_BankCR01CVADVA_TS", "SP_GET_CptyCR01CVADVA_TS",
                    "SP_GET_UsedCreditCurve", "SP_GET_Cpty_Spread_History"):
        return None
    if kind == "SP_GET_LITES_FVA01_TimeSeries" and params.get("P_ShowTotalOnly") is True:
        return {"COB_DATE": [params["p_PERIODSTART"]], "FVA01": [float("nan")]}  # the desk-total version
    when = params.get("p_COB_Date") or params["p_PERIODSTART"]
    all01 = _with_variants(_file_rows(f"XVA_ALL01_{when:%Y%m%d}.csv"))
    entity = {r["CPTY_CODE"]: r["INTERNAL_ENTITY"]
              for r in _with_variants(_file_rows(f"XVA_CVA_CVACO_DVACO_FVA_by_Cpty_{when:%Y%m%d}.csv"))}
    cob = datetime(when.year, when.month, when.day)
    out = []
    for r in all01:
        cp = r["CPTY_CODE"]
        key = {"COB_DATE": cob, "INTERNAL_ENTITY": entity.get(cp, "BMO"), "CPTY_CODE": cp}
        if kind == "SP_GET_LITES_FVA01_TimeSeries":
            row = dict(key)
            for t in TENORS:
                row[f"FVA_BANK01{_sfx(t, 'fva')}"] = float(r[f"BMO_CASH_{t}"])
                row[f"FVA_RBTBANKCDS01{_sfx(t, 'fva')}"] = 0.5 * float(r[f"BMO_CDS_{t}"])
                row[f"FVA_CDS01{_sfx(t, 'fva')}"] = 0.6 * float(r[f"CPTY_CDS_{t}"])
        elif kind in ("SP_GET_BankCR01CVADVA_TS", "SP_GET_CptyCR01CVADVA_TS"):
            bank = kind == "SP_GET_BankCR01CVADVA_TS"
            name, src = ("Bank01", "BMO_CDS") if bank else ("CPTY01", "CPTY_CDS")
            closeout = params["p_IsCloseout"] == "Y"
            share = (0.2 if bank else 0.1) if closeout else 0.3
            prefix = "DVA" if closeout else "CVA"
            row = dict(key, **{f"{prefix}_{name}{_sfx(t, 'cr01')}": share * float(r[f"{src}_{t}"]) for t in TENORS})
        elif kind == "SP_GET_UsedCreditCurve":
            row = {"CPTY_CODE": cp, "RRATING": int(float(r["RATING"])), "CVA_CURVE": r["CREDIT_CURVE"],
                   "CUSTOMER_TYPE": r["CUSTOMER_TYPE"], "OTHER": "x"}
        else:
            row = {"COB_DATE": cob, "CREDIT_CURVE": r["CREDIT_CURVE"],
                   **{f"MTH{t[:-1]}": float(r[f"MTH{t[:-1]}"]) for t in TENORS[1:]}}
        out.append(row)
    if kind in ("SP_GET_UsedCreditCurve", "SP_GET_Cpty_Spread_History"):
        return out if kind == "SP_GET_Cpty_Spread_History" else _select_codes(out, params)
    out = _select(out, params)
    return _total(out) if params.get("P_ShowTotalOnly") is True else out


def _total(rows: list[dict]) -> list[dict]:
    """The P_ShowTotalOnly version: one row with every numeric column summed."""
    if not rows:
        return []
    out = {"COB_DATE": rows[0].get("COB_DATE")}
    for k in rows[0]:
        if k in ID_COLUMNS:
            continue
        vals = [r.get(k) for r in rows]
        if all(isinstance(v, (int, float)) or v is None for v in vals):
            out[k] = sum(v for v in vals if v is not None)
    return [out]


def _select_codes(rows: list[dict], params: dict) -> list[dict]:
    codes = params.get("P_CPTY_CODE")
    if not codes:
        return [r for r in rows if "XVATEST" not in r["CPTY_CODE"]]
    wanted = {c.strip().upper() for c in str(codes).split(",")}
    return [r for r in rows if r["CPTY_CODE"].upper() in wanted]


def _file_rows(name: str) -> list[dict]:
    with open(VALUES_FOLDER / name, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def _counterparties(d: date) -> list[tuple[str, str]]:
    path = VALUES_FOLDER / f"XVA_CVA_CVACO_DVACO_FVA_by_Cpty_{d:%Y%m%d}.csv"
    with open(path, newline="", encoding="utf-8") as fh:
        return [(r["INTERNAL_ENTITY"], r["CPTY_CODE"]) for r in csv.DictReader(fh)]


def pnl_rows(d: date, xva_type: str) -> list[dict]:
    """The procedure's wide layout (one column per driver), dates as datetimes and blanks as None like MFL."""
    cps = _counterparties(d)
    cps += [(ent, code) for code, (base, _) in VARIANTS.items() for ent, cp in list(cps) if cp == base]
    header, rows = pnl_table(d, xva_type, cps, cob_date=datetime(d.year, d.month, d.day))
    out = [{h: (None if v == "" else v) for h, v in zip(header, row)} for row in rows]
    if LAYOUT == "long":
        out = [{"COB_DATE": r["COB_DATE"], "INTERNAL_ENTITY": r["INTERNAL_ENTITY"], "CPTY_CODE": r["CPTY_CODE"],
                "PNL_DRIVER": k, "PNL": v} for r in out for k, v in r.items()
               if k not in header[:4] and k != "Total Expected P/L" and v is not None]
    return out


def run_sp(db: str, sp: str, params: dict):
    CALLS.append((db, sp, params))
    if sp.endswith("SP_GET_CptyFVAPnl_TimeSeries"):
        if params["P_XVAType"] in FAIL:
            raise RuntimeError(f"ORA-20001: {params['P_XVAType']} P&L not ready")
        assert params["p_PERIODSTART"] == params["p_PERIODEND"] and isinstance(params["p_PERIODSTART"], date)
        rows = _select(pnl_rows(params["p_PERIODSTART"], params["P_XVAType"]), params)
        return _total(rows) if params.get("P_ShowTotalOnly") is True else rows
    d = params.get("p_PERIODSTART")
    balance = {"APP_CVA_FVA2_REPORT.SP_GET_CptyCVA_FVA2_TS": ["CVA", "CVACO", "DVACO"],
               "APP_FVA2_REPORT.SP_GET_CptyFVA2_TS": ["FVA"],
               "APP_XVA_FVA2_REPORT.SP_GET_CptyXVA_FVA2_TimeSeries": ["XVA"]}.get(sp)
    if balance:  # Daily Balances.py procedures: one row per entity and counterparty, or the desk total
        cob = datetime(d.year, d.month, d.day)
        if params["P_ShowTotalOnly"] == "True":  # one desk-total row per date from start to end
            end = params["p_PERIODEND"]
            files = sorted(p.name for p in VALUES_FOLDER.glob("XVA_CVA_CVACO_DVACO_FVA_2*_2*.csv"))
            name = next((f for f in files if f.endswith(f"_{end:%Y%m%d}.csv")), files[-1])  # latest file has it all
            out = []
            for r in _file_rows(name):
                m, day, y = r["COB_DATE"].split(" ")[0].split("/")
                when = date(int(y), int(m), int(day))
                if d <= when <= end:
                    out.append({"COB_DATE": datetime(when.year, when.month, when.day),
                                **{c: float(r[c]) * RATE for c in balance}, "ROW_TYPE": "TOTAL"})
            return out
        rows = _select(_with_variants(_file_rows(f"XVA_CVA_CVACO_DVACO_FVA_by_Cpty_{d:%Y%m%d}.csv")), params)
        out = [{"COB_DATE": cob, "INTERNAL_ENTITY": r["INTERNAL_ENTITY"], "CPTY_CODE": r["CPTY_CODE"],
                "CPTY_NAME": f"Name of {r['CPTY_CODE']}", **{c: float(r[c]) * RATE for c in balance}} for r in rows]
        for ent, code, v in ONLY_IN.get(balance[0], []):
            out.append({"COB_DATE": cob, "INTERNAL_ENTITY": ent, "CPTY_CODE": code, "CPTY_NAME": f"Name of {code}",
                        balance[0]: v})
        return out
    if sp == "APP_SENS_FVA2_REPORT.SP_GET_CptyGreekTimeSeries":  # XVA Risks.py: sensitivities or their totals
        name = f"{params['P_XVAType']}_Sens{'_Cons' if params['P_ShowTotalOnly'] == 'True' else ''}_{d:%Y%m%d}.csv"
        rows = _file_rows(name)
        if params["P_ShowTotalOnly"] != "True":
            rows = _select(_with_variants(rows), params)
        return [_typed(r, d) for r in rows]
    cr01 = _cr01(sp, d, params)
    if cr01 is not None:
        return cr01
    if sp == "APP_TEST.SP_GET_XVA_BY_CPTY":  # values, as in the by_Cpty file
        return _select(_with_variants(_file_rows(f"XVA_CVA_CVACO_DVACO_FVA_by_Cpty_{d:%Y%m%d}.csv")), params)
    if sp == "APP_TEST.SP_GET_XVA_ALL01":    # credit spread sensitivities, attributes and curve
        return _select(_with_variants(_file_rows(f"XVA_ALL01_{d:%Y%m%d}.csv")), params)
    if sp == "APP_TEST.SP_GET_XVA_SENS":     # sensitivities, as in the CVA/FVA/XVA_Sens files
        return _select(_with_variants(_file_rows(f"{params['P_XVAType']}_Sens_{d:%Y%m%d}.csv")), params)
    raise RuntimeError(f"unknown procedure {sp}")


class FakeBackend:
    def run(self, db: str, sp: str, params: dict, translate: dict | None = None):
        return run_sp(db, sp, params)

    def add_business_days(self, d: date, n: int, calendar: str) -> date:
        from xva_landing.sp_runner import weekday_shift

        return weekday_shift(d, n)
