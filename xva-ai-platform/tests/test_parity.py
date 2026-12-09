"""Switching CSV inputs to the stored procedures of Daily Balances.py, like for like."""

import shutil
from datetime import date
from pathlib import Path

import pytest
import yaml

import fake_sp
from sample_data.make_desk_files import build
from xva_landing import load_desk_csv as ldc
from xva_landing import parity
from xva_landing.sp_runner import ProcedureError, merge_tables
from xva_mcp import db, store, tools

ROOT = Path(__file__).resolve().parents[1]
D1, D2 = date(2026, 11, 23), date(2026, 11, 24)
SAMPLE_SSA = "1SEBK,145RICHM"  # the fictional SSA counterparties in the sample files


@pytest.fixture
def setup(tmp_path, monkeypatch):
    folder = build(tmp_path / "csv", [D1, D2])
    fake_sp.VALUES_FOLDER = folder
    reg = yaml.safe_load((ROOT / "landing" / "stored_procs.yaml").read_text(encoding="utf-8"))
    reg["backend"], reg["callable"] = "python", "fake_sp:run_sp"
    (tmp_path / "procs.yaml").write_text(yaml.safe_dump(reg), encoding="utf-8")
    cfg = yaml.safe_load((ROOT / "landing" / "desk_csv.yaml").read_text(encoding="utf-8"))
    cfg.update(folder=str(folder), stored_procs=str(tmp_path / "procs.yaml"),
               dictionary=str(ROOT / "landing" / "desk_dictionary.yaml"), sp_output_folder=str(tmp_path / "spo"))
    cfg["variants"]["mapping"] = str(ROOT / "landing" / "variants.yaml")
    for item in cfg["ssa"]["procedure"]:
        item["params"]["P_CPTY_CODE"] = SAMPLE_SSA
    conf = tmp_path / "desk_csv.yaml"
    conf.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    monkeypatch.setenv("XVA_DICTIONARY_PATH", str(ROOT / "landing" / "desk_dictionary.yaml"))
    store.dictionary.cache_clear()
    yield conf, folder, tmp_path, ".duckdb" if db.duckdb_available() else ".sqlite"
    store.dictionary.cache_clear()
    fake_sp.RATE = 1.0


def test_the_script_procedures_match_the_csv_files(setup, capsys):
    conf, folder, tmp, _ = setup
    assert parity.main(["--config", str(conf), "--as-of", "2026-11-23", "--as-of", "2026-11-24",
                        "--dataset", "values", "--dataset", "ssa", "--dataset", "history"]) == 0
    out = capsys.readouterr().out
    assert "2026-11-24 values: identical (12 rows, 8 columns)" in out
    assert "2026-11-24 history: identical (1 rows, 6 columns)" in out and "2026-11-24 ssa: identical" in out
    assert "Ready to switch to source: sp: history, ssa, values" in out
    # the merged procedure results are kept, with the CSV's own file names
    saved = (tmp / "spo" / "20261124" / "XVA_CVA_CVACO_DVACO_FVA_by_Cpty_20261124.csv").read_text().splitlines()
    assert saved[0] == "COB_DATE,INTERNAL_ENTITY,CPTY_CODE,CVA,CVACO,DVACO,FVA,XVA"  # CPTY_NAME not kept


def test_differences_are_listed(setup, capsys):
    conf, folder, tmp, _ = setup
    fake_sp.VALUES_FOLDER = Path(shutil.copytree(folder, tmp / "database"))  # the procedures keep the true data
    path = folder / "XVA_CVA_CVACO_DVACO_FVA_by_Cpty_20261124.csv"
    lines = path.read_text(encoding="utf-8").splitlines()
    first = lines[1].split(",")
    first[3] = str(float(first[3]) + 250)  # CVA of the first counterparty
    path.write_text("\n".join([lines[0], ",".join(first), *lines[3:]]) + "\n", encoding="utf-8")  # drop one row
    assert parity.main(["--config", str(conf), "--as-of", "2026-11-24", "--dataset", "values"]) == 1
    out = capsys.readouterr().out
    assert "values: DIFFERENT" in out and "1 rows only in the procedure result" in out
    assert "1 values differ by more than 1" in out and f"{first[2]} CVA" in out and "none" in out


def test_loading_from_procedures_gives_the_same_answers(setup, monkeypatch):
    conf, folder, tmp, suffix = setup
    from_csv, from_sp = tmp / f"csv{suffix}", tmp / f"sp{suffix}"
    args = ["--config", str(conf), "--from", "2026-11-23", "--to", "2026-11-24", "--source", "pnl_explain=off",
            "--source", "variants=off"]
    assert ldc.main(["--store", str(from_csv), *args]) == 0
    assert ldc.main(["--store", str(from_sp), *args, "--source", "values=sp", "--source", "ssa=sp",
                     "--source", "history=sp"]) == 0

    def answers():
        return [tools.call("get_xva_summary", {"as_of": D2, "level": lvl, "top_n": 200}).model_dump(exclude={"provenance"})
                for lvl in ("desk", "entity", "counterparty")] + [
            tools.call("get_xva_movers", {"start": D1, "end": D2}).model_dump(exclude={"provenance"}),
            tools.call("get_xva_history", {"start": D1, "end": D2}).model_dump(exclude={"provenance"}),
            tools.call("search_counterparties", {"query": "1SEBK"}).model_dump()]

    monkeypatch.setenv("XVA_STORE_PATH", str(from_csv))
    expected = answers()
    monkeypatch.setenv("XVA_STORE_PATH", str(from_sp))
    got = answers()
    for i, (x, y) in enumerate(zip(got, expected)):
        assert _diff(x, y) is None, (i, _diff(x, y))


def _diff(x, y, path=""):
    """First difference between two answers; amounts equal to 1e-6 (sums may add in another order)."""
    if isinstance(x, dict) and isinstance(y, dict):
        if set(x) != set(y):
            return path, sorted(set(x) ^ set(y))
        return next((d for k in x if (d := _diff(x[k], y[k], f"{path}.{k}"))), None)
    if isinstance(x, list) and isinstance(y, list):
        if len(x) != len(y):
            return path, len(x), len(y)
        return next((d for i, (u, v) in enumerate(zip(x, y)) if (d := _diff(u, v, f"{path}[{i}]"))), None)
    if isinstance(x, float) and isinstance(y, float):
        return None if abs(x - y) <= 1e-6 else (path, x, y)
    return None if x == y else (path, x, y)


def test_variants_get_values_through_the_same_procedures(setup, monkeypatch):
    conf, folder, tmp, suffix = setup
    cfg = yaml.safe_load(conf.read_text(encoding="utf-8"))
    (tmp / "variants.yaml").write_text(yaml.safe_dump(
        {"variants": [{"code": "XVATEST-100IN", "base": "100IN", "method": "test"}]}), encoding="utf-8")
    cfg["variants"].update(mapping=str(tmp / "variants.yaml"), datasets=["values"])
    conf.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    store_path = tmp / f"s{suffix}"
    assert ldc.main(["--config", str(conf), "--store", str(store_path), "--as-of", "2026-11-24",
                     "--source", "pnl_explain=off"]) == 0
    monkeypatch.setenv("XVA_STORE_PATH", str(store_path))
    r = tools.call("compare_counterparty_variants", {"counterparty_id": "100IN", "as_of": D2})
    assert r.values[1].total == pytest.approx(r.values[0].total * 1.25)


def test_merge_tables_is_a_left_join():
    cva = (["K", "CVA"], [["A", "1"], ["B", ""]])
    fva = (["K", "FVA", "X"], [["a", "5", "x"], ["C", "9", "y"]])
    assert merge_tables([cva, fva], ["K"], "0") == (["K", "CVA", "FVA", "X"], [["A", "1", "5", "x"], ["B", "0", "0", "0"]])
    assert merge_tables([cva, fva], ["K"]) == (["K", "CVA", "FVA", "X"], [["A", "1", "5", "x"], ["B", "", "", ""]])
    with pytest.raises(ProcedureError, match="more than one procedure"):
        merge_tables([cva, (["K", "CVA"], [])], ["K"])
    with pytest.raises(ProcedureError, match="appears twice"):
        merge_tables([cva, (["K", "F"], [["C", "1"], ["c", "2"]])], ["K"])
    with pytest.raises(ProcedureError, match="no key columns"):
        merge_tables([cva, (["J", "F"], [])], ["K"])


def test_merge_tables_outer_keeps_rows_of_every_table():
    cva = (["K", "CVA"], [["A", "1"], ["B", ""]])
    fva = (["K", "FVA"], [["a", "5"], ["C", "9"]])
    xva = (["K", "XVA"], [["A", "6"], ["D", "2"]])
    assert merge_tables([cva, fva, xva], ["K"], "0", "outer") == (
        ["K", "CVA", "FVA", "XVA"],
        [["A", "1", "5", "6"], ["B", "0", "0", "0"], ["C", "0", "9", "0"], ["D", "0", "0", "2"]])
    with pytest.raises(ProcedureError, match="left or outer"):
        merge_tables([cva, fva], ["K"], None, "inner")


def test_balances_keep_counterparties_only_the_fva_procedure_returns(setup, monkeypatch, capsys):
    """DAVDF has FVA but no CVA row: the left join of Daily Balances.py drops it; merge_how outer keeps it."""
    conf, folder, tmp, _ = setup
    cfg = yaml.safe_load(conf.read_text(encoding="utf-8"))
    cfg["values"]["source"] = "sp"
    conf.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    monkeypatch.setattr(fake_sp, "ONLY_IN", {"FVA": [("BMO", "DAVDF", -7847.0)], "XVA": [("BMO", "DAVDF", -7847.0)]})
    store_path = tmp / "outer.duckdb" if db.duckdb_available() else tmp / "outer.sqlite"

    def fva(code):
        with db.connect(store_path, read_only=True) as con:
            return con.execute("SELECT SUM(v.value) FROM xva_value v JOIN data_status s ON s.as_of = v.as_of "
                               "AND s.run_id = v.run_id WHERE v.as_of = ? AND v.measure = 'FVA' "
                               "AND v.counterparty_id = ?", [D2, code]).fetchone()[0]

    assert ldc.main(["--config", str(conf), "--store", str(store_path), "--as-of", "2026-11-24",
                     "--source", "variants=off"]) == 0
    assert fva("DAVDF") == pytest.approx(-7847.0)
    cfg["values"]["merge_how"] = "left"  # as the script: the FVA-only counterparty is dropped
    conf.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    assert ldc.main(["--config", str(conf), "--store", str(store_path), "--as-of", "2026-11-24", "--reload",
                     "--source", "variants=off"]) == 0
    assert fva("DAVDF") is None


def test_a_column_the_procedure_does_not_return_is_reported(setup, capsys):
    conf, folder, tmp, _ = setup
    cfg = yaml.safe_load(conf.read_text(encoding="utf-8"))
    cfg["values"]["procedure"][1]["columns"].append("FVA_USD")
    conf.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    assert parity.main(["--config", str(conf), "--as-of", "2026-11-24", "--dataset", "values"]) == 1
    assert "returned no columns ['FVA_USD']" in capsys.readouterr().out


def test_switching_currency_reloads_and_purges_the_old_runs(setup, monkeypatch, capsys):
    """USD CSVs loaded first; then the procedures in CAD (fake rate 1.4), every day reloaded, the whole desk
    history fetched again in one call, and the replaced USD rows deleted."""
    from xva_landing.schema import purge_old_runs

    conf, folder, tmp, suffix = setup
    st = tmp / f"s{suffix}"
    base = ["--config", str(conf), "--store", str(st), "--source", "pnl_explain=off", "--source", "variants=off"]
    assert ldc.main([*base, "--from", "2026-11-23", "--to", "2026-11-24"]) == 0
    monkeypatch.setenv("XVA_STORE_PATH", str(st))
    usd = tools.call("get_xva_summary", {"as_of": D2}).totals.total
    usd_oct = tools.call("get_xva_history", {"start": "2026-10-01", "end": D2}).points[0].total

    fake_sp.RATE = 1.4
    sp = ["--source", "values=sp", "--source", "ssa=sp", "--source", "history=sp"]
    assert ldc.main([*base, *sp, "--from", "2026-11-23", "--to", "2026-11-24", "--reload"]) == 0
    assert ldc.main([*base, *sp, "--as-of", "2026-11-24", "--history-from", "2026-10-01"]) == 0
    capsys.readouterr()

    before = purge_old_runs(st)
    assert before["xva_value"] > 0 and before["xva_sensitivity"] > 0   # the replaced runs, kept for audit
    assert tools.call("get_xva_summary", {"as_of": D2}).totals.total == pytest.approx(usd * 1.4)
    assert purge_old_runs(st, confirm=True) == before
    assert set(purge_old_runs(st).values()) == {0}
    assert tools.call("get_xva_summary", {"as_of": D2}).totals.total == pytest.approx(usd * 1.4)
    history = tools.call("get_xva_history", {"start": "2026-10-01", "end": D2})
    assert history.points[0].total == pytest.approx(usd_oct * 1.4)  # the whole history is in CAD now
    assert tools.call("get_xva_sensitivities", {"asset_class": "IR", "as_of": D2}).rows  # still there

    # --history-from needs one date and history from procedures
    assert ldc.main([*base, "--as-of", "2026-11-24", "--history-from", "2026-10-01"]) == 2


# ---------------------------------------------------------------- sensitivities and XVA_ALL01 (XVA Risks.py, Daily CR01.py)


def test_sensitivities_and_all01_match_the_csv_files(setup, capsys):
    pytest.importorskip("pandas")  # the XVA_ALL01 builder uses pandas, as the script does
    conf, folder, tmp, _ = setup
    assert parity.main(["--config", str(conf), "--as-of", "2026-11-23", "--as-of", "2026-11-24",
                        "--dataset", "sensitivities", "--dataset", "credit_spreads"]) == 0
    out = capsys.readouterr().out
    for label in ("sens_CVA", "sens_FVA", "sens_XVA", "control_CVA", "control_FVA", "control_XVA", "credit_spreads"):
        assert f"2026-11-24 {label}: identical" in out, out
    assert "Ready to switch to source: sp: credit_spreads, sensitivities" in out
    saved = tmp / "spo" / "20261124"
    assert (saved / "CVA_Sens_Cons_20261124.csv").exists() and (saved / "XVA_ALL01_20261124.csv").exists()


def test_everything_from_procedures_gives_the_same_answers(setup, monkeypatch):
    pytest.importorskip("pandas")  # the XVA_ALL01 builder uses pandas, as the script does
    conf, folder, tmp, suffix = setup
    from_csv, from_sp = tmp / f"csv{suffix}", tmp / f"sp{suffix}"
    args = ["--config", str(conf), "--from", "2026-11-23", "--to", "2026-11-24", "--source", "pnl_explain=off",
            "--source", "variants=off"]
    assert ldc.main(["--store", str(from_csv), *args]) == 0
    assert ldc.main(["--store", str(from_sp), *args, "--source", "all=sp", "--source", "pnl_explain=off",
                     "--source", "variants=off"]) == 0

    def answers():
        out = [tools.call("get_xva_sensitivities", {"as_of": D2, "asset_class": ac, "group_by": "counterparty",
                                                    "top_n": 200, "component": comp}).model_dump(exclude={"provenance"})
               for ac in ("IR", "FX", "CO", "CR") for comp in ("CVA", "XVA")]
        cp = tools.call("search_counterparties", {"query": "145RICHM"}).matches[0]
        return out + [(cp.rating, cp.credit_curve, cp.cpty_type, cp.customer_type)]

    monkeypatch.setenv("XVA_STORE_PATH", str(from_csv))
    expected = answers()
    monkeypatch.setenv("XVA_STORE_PATH", str(from_sp))
    got = answers()
    assert got[-1] == expected[-1] and got[-1][2] == "Gov"
    for x, y in zip(got, expected):
        assert _diff(x, y) is None, _diff(x, y)


def test_daily_cr01_builder_follows_the_script():
    """A small case worked by hand: two entities summed, a missing Bank01 row (the script's sum goes blank,
    then 0), a DEFAULT rating, a curve without spreads, a government counterparty."""
    pytest.importorskip("pandas")  # the XVA_ALL01 builder uses pandas, as the script does
    import pandas as pd

    from xva_landing.builders import daily_cr01

    cob = pd.Timestamp("2026-11-24")
    keys = lambda e, c: {"COB_DATE": cob, "INTERNAL_ENTITY": e, "CPTY_CODE": c}  # noqa: E731
    sfx = daily_cr01._suffix

    def fva(e, c, v):
        row = keys(e, c)
        for t in daily_cr01.TENORS:
            row[f"FVA_BANK01{sfx(t, 'fva')}"] = v
            row[f"FVA_RBTBANKCDS01{sfx(t, 'fva')}"] = 2 * v
            row[f"FVA_CDS01{sfx(t, 'fva')}"] = 3 * v
        return row

    def cr01(prefix, name, e, c, v):
        return dict(keys(e, c), **{f"{prefix}_{name}{sfx(t, 'cr01')}": v for t in daily_cr01.TENORS})

    tables = {
        "fva01_cpty": pd.DataFrame([fva("BMO", "AAA", 1.0), fva("BCML", "AAA", 1.0), fva("BMO", "BBB", 10.0)]),
        ("bank01", "N"): pd.DataFrame([cr01("CVA", "Bank01", "BMO", "AAA", 5.0), cr01("CVA", "Bank01", "BCML", "AAA", 5.0)]),
        ("bank01", "Y"): pd.DataFrame([cr01("DVA", "Bank01", e, c, 1.0) for e, c in (("BMO", "AAA"), ("BCML", "AAA"),
                                                                                    ("BMO", "BBB"))]),
        ("cpty01", "N"): pd.DataFrame([cr01("CVA", "CPTY01", e, c, 7.0) for e, c in (("BMO", "AAA"), ("BCML", "AAA"),
                                                                                    ("BMO", "BBB"), ("BMO", "ZZZ"))]),
        ("cpty01", "Y"): pd.DataFrame([cr01("DVA", "CPTY01", e, c, 0.5) for e, c in (("BMO", "AAA"), ("BCML", "AAA"),
                                                                                    ("BMO", "BBB"))]),
        "used_curve": pd.DataFrame([{"CPTY_CODE": "AAA", "RRATING": "DEFAULT", "CVA_CURVE": "C1", "CUSTOMER_TYPE": "FS"},
                                    {"CPTY_CODE": "BBB", "RRATING": "30", "CVA_CURVE": "C9", "CUSTOMER_TYPE": "BK"}]),
        "cpty_spreads": pd.DataFrame([{"CREDIT_CURVE": "C1", **{f"MTH{m}": 100.0 for m in daily_cr01.TENOR_MONTHS}},
                                      {"CREDIT_CURVE": "C1", **{f"MTH{m}": 999.0 for m in daily_cr01.TENOR_MONTHS}}]),
    }

    class Ctx:
        options = {"government_file": None}
        folder = Path(".")

        def __init__(self, gov):
            self.gov = gov

        def run(self, name, params=None):
            return tables[(name, params["p_IsCloseout"]) if params else name].copy()

        def path(self, p):
            return self.gov

        error = staticmethod(lambda m: RuntimeError(m))

    import tempfile

    gov = Path(tempfile.mkdtemp()) / "Government.csv"
    gov.write_text("CPTY_CODE\nBBB\n", encoding="utf-8")
    out = daily_cr01.build(Ctx(gov)).set_index("CPTY_CODE")
    assert list(out.index) == ["AAA", "BBB"]  # ZZZ has no FVA01 row, so it is not in the file
    assert out.loc["AAA", "BMO_CASH_Parallel"] == 2.0                 # 1 + 1 over the two entities
    assert out.loc["AAA", "BMO_CDS_6m"] == (2 + 5 + 1) * 2            # both entities
    assert out.loc["BBB", "BMO_CDS_6m"] == 0                          # no Bank01 non-close-out row: blank -> 0
    assert out.loc["AAA", "CPTY_CDS_600m"] == (3 + 7 + 0.5) * 2
    assert out.loc["AAA", "RATING"] == 53 and out.loc["AAA", "CPTY_TYPE"] == "S_P_D"   # DEFAULT -> 53
    assert out.loc["BBB", "CPTY_TYPE"] == "Gov" and out.loc["BBB", "RATING"] == 30
    assert out.loc["AAA", "MTH60"] == 100.0                           # first row per credit curve
    assert out.loc["BBB", "MTH60"] == 0 and out.loc["BBB", "CPTY_CR01_1pct"] == 0   # curve C9 has no spreads
    assert out.loc["AAA", "CPTY_CR01_1pct"] == pytest.approx(sum((3 + 7 + 0.5) * 2 * 100 * 0.01 for _ in range(12)))
    assert list(out.columns)[-2:] == ["CPTY_TYPE", "CPTY_CR01_1pct"]


def test_history_backfill_goes_month_by_month_and_resumes(setup, monkeypatch, capsys):
    from xva_landing import history_backfill as hb

    conf, folder, tmp, suffix = setup
    st = tmp / f"s{suffix}"
    base = ["--config", str(conf), "--store", str(st)]
    assert ldc.main([*base, "--as-of", "2026-11-24", "--source", "pnl_explain=off", "--source", "variants=off"]) == 0
    monkeypatch.setenv("XVA_STORE_PATH", str(st))
    expected = tools.call("get_xva_history", {"start": "2026-10-01", "end": D2})
    capsys.readouterr()

    assert hb.periods(date(2026, 10, 15), D2) == [(date(2026, 11, 1), D2), (date(2026, 10, 15), date(2026, 10, 31))]
    fake_sp.RATE = 1.4  # e.g. after switching the balances to CAD
    # a time limit of 0 stops before the first period; nothing is saved
    assert hb.main([*base, "--from", "2026-10-01", "--to", "2026-11-24", "--max-minutes", "0"]) == 0
    assert "Stopped after 0 minutes" in capsys.readouterr().out
    assert hb.main([*base, "--from", "2026-10-01", "--to", "2026-11-24"]) == 0
    out = capsys.readouterr().out
    assert "2 periods of 1 month(s), 0 done, 2 to fetch" in out and "2026-11-01 to 2026-11-24: 17 days" in out
    assert "Done: 2 periods saved, 0 failed, 0 left." in out
    got = tools.call("get_xva_history", {"start": "2026-10-01", "end": D2})
    assert got.points[0].total == pytest.approx(expected.points[0].total * 1.4)
    assert got.points[-1].total == pytest.approx(expected.points[-1].total * 1.4)
    assert (tmp / "spo" / "20261031" / "history_backfill_20261001_20261031.csv").exists()

    # running again fetches nothing; --redo fetches again; --status only reports
    assert hb.main([*base, "--from", "2026-10-01", "--to", "2026-11-24"]) == 0
    assert "2 done, 0 to fetch" in capsys.readouterr().out
    assert hb.main([*base, "--from", "2026-09-01", "--to", "2026-11-24", "--status"]) == 0
    assert "to fetch: 2026-09-01 to 2026-09-30" in capsys.readouterr().out
    # the day's other data is untouched
    assert tools.call("get_xva_summary", {"as_of": D2}).totals.total == pytest.approx(
        expected.points[-1].total, rel=1e-9)
