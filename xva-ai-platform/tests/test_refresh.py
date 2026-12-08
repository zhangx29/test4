"""The revision refresh: cheap total-only checks, and a reload of only the datasets whose totals moved."""

from datetime import date
from pathlib import Path

import pytest
import yaml

import fake_sp
from sample_data.make_desk_files import build
from xva_landing import load_desk_csv as ldc
from xva_landing import refresh
from xva_landing.sp_runner import weekday_shift
from xva_mcp import db, store, tools

ROOT = Path(__file__).resolve().parents[1]
D1, D2 = date(2026, 11, 23), date(2026, 11, 24)


def test_window_is_latest_then_month_end_then_previous_days():
    assert refresh.window(weekday_shift, date(2026, 12, 3), 2) == [
        date(2026, 12, 3), date(2026, 11, 30), date(2026, 12, 2), date(2026, 12, 1)]
    # the latest day is itself the month-end: listed once
    assert refresh.window(weekday_shift, date(2026, 11, 30), 2) == [
        date(2026, 11, 30), date(2026, 11, 27), date(2026, 11, 26)]
    assert refresh.window(weekday_shift, date(2026, 12, 3), 1, month_end=False) == [
        date(2026, 12, 3), date(2026, 12, 2)]


def test_totals_and_differences():
    totals = refresh.column_totals(["COB_DATE", "CPTY", "CVA", "FVA"],
                                   [["2026-11-24", "A", "1.5", ""], ["2026-11-24", "B", "2", "nan"]])
    assert totals == {"#rows": 2.0, "CVA": 3.5}
    diffs = refresh.differences({"a|CVA": 1.0, "a|FVA": 2.0}, {"a|CVA": 1.005, "a|XVA": 3.0}, 0.01)
    assert [k for k, _, _ in diffs] == ["a|FVA", "a|XVA"]
    assert refresh.item_key({"name": "bank01", "params": {"P_ShowTotalOnly": True, "p_IsCloseout": "Y"}}) == \
        "bank01[p_IsCloseout=Y]"


@pytest.fixture
def setup(tmp_path, monkeypatch):
    pytest.importorskip("pandas")  # the XVA_ALL01 builder uses pandas
    folder = build(tmp_path / "csv", [D1, D2])
    fake_sp.VALUES_FOLDER = folder
    reg = yaml.safe_load((ROOT / "landing" / "stored_procs.yaml").read_text(encoding="utf-8"))
    reg["backend"], reg["callable"] = "python", "fake_sp:run_sp"
    (tmp_path / "procs.yaml").write_text(yaml.safe_dump(reg), encoding="utf-8")
    cfg = yaml.safe_load((ROOT / "landing" / "desk_csv.yaml").read_text(encoding="utf-8"))
    cfg.update(folder=str(folder), stored_procs=str(tmp_path / "procs.yaml"),
               dictionary=str(ROOT / "landing" / "desk_dictionary.yaml"), sp_output_folder=str(tmp_path / "spo"))
    cfg["variants"]["mapping"] = str(ROOT / "landing" / "variants.yaml")
    for name in ("values", "sensitivities", "credit_spreads", "ssa", "history", "pnl_explain"):
        cfg[name]["source"] = "sp"
    for item in cfg["ssa"]["procedure"]:
        item["params"]["P_CPTY_CODE"] = "1SEBK,145RICHM"
    conf = tmp_path / "desk_csv.yaml"
    conf.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    monkeypatch.setenv("XVA_DICTIONARY_PATH", str(ROOT / "landing" / "desk_dictionary.yaml"))
    st = tmp_path / ("s.duckdb" if db.duckdb_available() else "s.sqlite")
    monkeypatch.setenv("XVA_STORE_PATH", str(st))
    store.dictionary.cache_clear()
    assert ldc.main(["--config", str(conf), "--store", str(st), "--from", "2026-11-23", "--to", "2026-11-24"]) == 0
    yield conf, st
    store.dictionary.cache_clear()
    fake_sp.RATE = 1.0


def _full_calls(sp_suffix: str) -> list:
    """Calls of a procedure in full (not its total-only version) since CALLS was last cleared."""
    return [c for c in fake_sp.CALLS if c[1].endswith(sp_suffix) and c[2].get("P_ShowTotalOnly") in (False, "False")]


def _notes(st: Path, d: date) -> str:
    with db.connect(st, read_only=True) as con:
        return con.execute("SELECT notes FROM data_status WHERE as_of = ? AND source = 'xva_system'",
                           [d]).fetchone()[0] or ""


def test_only_revised_datasets_are_pulled_again(setup, capsys):
    conf, st = setup
    base = ["--config", str(conf), "--store", str(st)]
    window = [*base, "--latest", "2026-11-24", "--days", "1", "--no-month-end"]
    capsys.readouterr()

    # first run: every check saves its baseline, nothing is reloaded
    fake_sp.CALLS.clear()
    assert refresh.main(window) == 0
    out = capsys.readouterr().out
    assert "Revision check: 2026-11-24, 2026-11-23" in out
    assert "8 baselines saved" in out and "0 restated" in out
    assert not [c for c in fake_sp.CALLS if c[2].get("P_ShowTotalOnly") in (False, "False")]

    # nothing moved: unchanged everywhere
    assert refresh.main(window) == 0
    out = capsys.readouterr().out
    assert out.count("unchanged") == 8 and "0 restated" in out

    # the balances are revised: only values, SSA and history are pulled again; the rest comes from saved files
    before = tools.call("get_xva_summary", {"as_of": D2}).totals.total
    fake_sp.RATE = 1.5
    fake_sp.CALLS.clear()
    assert refresh.main([*base, "--as-of", "2026-11-24"]) == 0
    out = capsys.readouterr().out
    assert "2026-11-24 balances: REVISED: " in out and "2026-11-24 sensitivities: unchanged" in out
    assert "2026-11-24: restated (history, ssa, values pulled again" in out
    assert "reused the saved CVA_Sens_20261124.csv" in out
    assert _full_calls("SP_GET_CptyCVA_FVA2_TS")
    assert not _full_calls("SP_GET_CptyGreekTimeSeries") and not _full_calls("SP_GET_CptyFVAPnl_TimeSeries")
    assert not _full_calls("SP_GET_BankCR01CVADVA_TS")
    assert tools.call("get_xva_summary", {"as_of": D2}).totals.total == pytest.approx(before * 1.5)
    assert "Revision refresh" in _notes(st, D2) and "balances:" in _notes(st, D2)
    # which counterparties changed: printed, in xva_revision, in a CSV and in the status notes
    with db.connect(st, read_only=True) as con:
        rows = con.execute("SELECT dataset, counterparty_id, item, old_value, new_value, change, status "
                           "FROM xva_revision WHERE as_of = ?", [D2]).fetchall()
        # counterparties with a balance that isn't zero (zero times 1.5 doesn't change)
        n_cps = con.execute("SELECT COUNT(DISTINCT counterparty_id) FROM xva_value WHERE as_of = ? "
                            "AND ABS(value) > 0.01", [D2]).fetchone()[0]
    assert rows and {r[0] for r in rows} == {"values"}  # sensitivities, P&L and CR01 were reread unchanged
    assert len({r[1] for r in rows}) == n_cps and all(r[6] == "changed" for r in rows)
    assert all(r[4] == pytest.approx(r[3] * 1.5) and r[5] == pytest.approx(r[4] - r[3]) for r in rows)
    assert "changed vs run " in out and f"figures for {n_cps} counterparties" in out
    biggest = max(rows, key=lambda r: abs(r[5]))
    assert f"{biggest[1]} " in out and f"values {biggest[2]}: " in out
    assert list((st.parent / "spo" / "20261124").glob("revisions_*.csv"))
    assert "Revised vs run" in _notes(st, D2) and f"for {n_cps} counterparties (values)" in _notes(st, D2)
    from xva_landing import revisions
    assert revisions.main(["--store", str(st), "--as-of", "2026-11-24", "--counterparty", biggest[1],
                           "--csv", str(st.parent / "one.csv")]) == 0
    shown = capsys.readouterr().out
    assert "2026-11-24: run " in shown and biggest[1] in shown and (st.parent / "one.csv").exists()
    assert revisions.main(["--store", str(st), "--as-of", "2026-11-24", "--runs"]) == 0
    assert capsys.readouterr().out.count("(official)") == 1
    with db.connect(st, read_only=True) as con:  # the old run stays for audit
        assert con.execute("SELECT COUNT(DISTINCT run_id) FROM xva_value WHERE as_of = ?", [D2]).fetchone()[0] == 2

    # the new totals are the baseline now
    assert refresh.main([*base, "--as-of", "2026-11-24"]) == 0
    assert "0 restated" in capsys.readouterr().out

    # check only: D1 is reported as revised, nothing changes
    d1 = tools.call("get_xva_summary", {"as_of": D1}).totals.total
    assert refresh.main([*base, "--as-of", "2026-11-23", "--check-only"]) == 0
    out = capsys.readouterr().out
    assert "2026-11-23 balances: REVISED" in out and "0 restated" in out
    assert tools.call("get_xva_summary", {"as_of": D1}).totals.total == pytest.approx(d1)


def test_force_reloads_a_check_and_its_variants(setup, capsys):
    conf, st = setup
    base = ["--config", str(conf), "--store", str(st)]
    capsys.readouterr()
    fake_sp.CALLS.clear()
    assert refresh.main([*base, "--as-of", "2026-11-23", "--force", "pnl"]) == 0
    out = capsys.readouterr().out
    assert "2026-11-23 pnl: reload asked" in out and "2026-11-23: restated (pnl_explain pulled again" in out
    assert "variants:" in out
    assert _full_calls("SP_GET_CptyFVAPnl_TimeSeries")
    assert not _full_calls("SP_GET_CptyCVA_FVA2_TS")
    assert refresh.main([*base, "--as-of", "2026-11-23", "--force", "nope"]) == 2


def test_saved_source_reloads_without_the_procedures(setup, capsys):
    conf, st = setup
    capsys.readouterr()
    fake_sp.CALLS.clear()
    assert ldc.main(["--config", str(conf), "--store", str(st), "--as-of", "2026-11-24", "--source", "all=saved",
                     "--source", "variants=off"]) == 0
    assert "reused the saved" in capsys.readouterr().out
    assert not fake_sp.CALLS


def test_days_not_loaded_are_skipped(setup, capsys):
    conf, st = setup
    capsys.readouterr()
    assert refresh.main(["--config", str(conf), "--store", str(st), "--latest", "2026-11-25", "--days", "0",
                         "--no-month-end"]) == 0
    assert "2026-11-25: not loaded yet, skipped" in capsys.readouterr().out


def test_a_reload_lists_the_changed_counterparties(setup, capsys):
    conf, st = setup
    capsys.readouterr()
    fake_sp.RATE = 2.0
    assert ldc.main(["--config", str(conf), "--store", str(st), "--as-of", "2026-11-23", "--source", "values=sp",
                     "--source", "variants=off"]) == 0
    out = capsys.readouterr().out
    assert "changed vs run " in out and "counterparties" in out and "values CVA: " in out
    # reloading the same inputs again: same run, nothing to compare
    assert ldc.main(["--config", str(conf), "--store", str(st), "--as-of", "2026-11-23",
                     "--source", "variants=off"]) == 0
    assert "changed vs run" not in capsys.readouterr().out
