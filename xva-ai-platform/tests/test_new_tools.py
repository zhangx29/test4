"""Risk-factor filter on sensitivities, sensitivity movers, P&L driver ranking and counterparty credit spreads,
on a store loaded from the sample desk files (two business days)."""

from datetime import date
from pathlib import Path

import pytest
import yaml

from sample_data.make_desk_files import build
from xva_landing import load_desk_csv as ldc
from xva_mcp import cli, db, store, tools

ROOT = Path(__file__).resolve().parents[1]
D1, D2 = date(2026, 11, 23), date(2026, 11, 24)


@pytest.fixture
def desk_store(tmp_path, monkeypatch):
    folder = build(tmp_path / "csv", [D1, D2])
    cfg = yaml.safe_load((ROOT / "landing" / "desk_csv.yaml").read_text(encoding="utf-8"))
    cfg.update(folder=str(folder), dictionary=str(ROOT / "landing" / "desk_dictionary.yaml"))
    for name in ("values", "sensitivities", "credit_spreads", "ssa", "history", "pnl_explain"):
        if name in cfg:
            cfg[name]["source"] = "csv"
    cfg["variants"]["source"] = "off"
    conf = tmp_path / "desk_csv.yaml"
    conf.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    st = tmp_path / ("s.duckdb" if db.duckdb_available() else "s.sqlite")
    monkeypatch.setenv("XVA_DICTIONARY_PATH", str(ROOT / "landing" / "desk_dictionary.yaml"))
    store.dictionary.cache_clear()
    assert ldc.main(["--config", str(conf), "--store", str(st), "--from", "2026-11-23", "--to", "2026-11-24"]) == 0
    monkeypatch.setenv("XVA_STORE_PATH", str(st))
    yield st
    store.dictionary.cache_clear()


def _sql(st, sql, params):
    with db.connect(st, read_only=True) as con:
        return con.execute(sql, params).fetchall()


def _official(st, table, alias):
    return (f"{table} {alias} JOIN data_status ds ON ds.as_of = {alias}.as_of AND ds.run_id = {alias}.run_id "
            "AND ds.source = 'xva_system'")


def test_sensitivities_for_one_risk_factor(desk_store):
    r = tools.call("get_xva_sensitivities", {"asset_class": "CO", "measure": "delta_parallel", "risk_factor": "oil",
                                             "group_by": "counterparty", "as_of": D2, "top_n": 200})
    assert r.risk_factor == "OIL" and r.rows
    expected = _sql(desk_store, f"SELECT SUM(s.value) FROM {_official(desk_store, 'xva_sensitivity', 's')} "
                    "WHERE s.as_of = ? AND s.asset_class = 'CO' AND s.measure = 'delta_parallel' "
                    "AND s.risk_factor = 'OIL' AND COALESCE(s.component, 'XVA') = 'XVA'", [D2])[0][0]
    assert r.total == pytest.approx(expected)
    allco = tools.call("get_xva_sensitivities", {"asset_class": "CO", "measure": "delta_parallel",
                                                 "group_by": "risk_factor", "as_of": D2, "top_n": 200})
    assert {x.key for x in allco.rows} > {"OIL"}  # without the filter: every commodity
    with pytest.raises(tools.DataMissing, match="Stored: .*OIL"):
        tools.call("get_xva_sensitivities", {"asset_class": "CO", "measure": "delta_parallel", "risk_factor": "GOLD",
                                             "as_of": D2})


def test_sensitivity_movers_tie_to_both_dates(desk_store):
    args = {"asset_class": "CO", "measure": "delta_parallel", "risk_factor": "OIL", "group_by": "counterparty"}
    m = tools.call("get_sensitivity_movers", {**args, "start": D1, "end": D2, "top_n": 200})
    a = tools.call("get_xva_sensitivities", {**args, "as_of": D1, "top_n": 200})
    b = tools.call("get_xva_sensitivities", {**args, "as_of": D2, "top_n": 200})
    assert m.total_start == pytest.approx(a.total) and m.total_end == pytest.approx(b.total)
    assert m.total_change == pytest.approx(b.total - a.total)
    before, after = {x.key: x.value for x in a.rows}, {x.key: x.value for x in b.rows}
    for row in m.rows:
        assert row.change == pytest.approx(after.get(row.key, 0) - before.get(row.key, 0))
    assert [abs(x.change) for x in m.rows] == sorted((abs(x.change) for x in m.rows), reverse=True)
    small = tools.call("get_sensitivity_movers", {**args, "start": D1, "end": D2, "top_n": 2})
    assert small.truncated == (len(m.rows) > 2) and small.total_change == pytest.approx(m.total_change)
    with pytest.raises(tools.DataMissing, match="earlier"):
        tools.call("get_sensitivity_movers", {**args, "start": D2, "end": D1})


def test_pnl_driver_ranking(desk_store):
    # the sample P&L has no commodity P&L (zero drivers aren't stored), so rates stand in for oil here
    r = tools.call("get_pnl_driver_ranking", {"start": D1, "end": D2, "driver": "usd_rates", "top_n": 200})
    assert r.driver == "USD_RATES" and r.component == "XVA" and r.rows
    desk = tools.call("get_pnl_attribution", {"start": D1, "end": D2})
    usd = next(x.value for x in desk.drivers if x.driver == "USD_RATES")
    assert r.total == pytest.approx(usd)
    assert [abs(x.value) for x in r.rows] == sorted((abs(x.value) for x in r.rows), reverse=True)
    g = tools.call("get_pnl_driver_ranking", {"start": D1, "end": D2, "driver_group": "interest rates",
                                              "level": "entity"})
    group_total = next(x.value for x in desk.groups if x.driver == "Interest rates")
    assert g.driver_group == "Interest rates" and g.total == pytest.approx(group_total)
    assert {"USD_RATES", "CAD_RATES"} <= set(g.drivers_included)
    cva = tools.call("get_pnl_driver_ranking", {"start": D1, "end": D2, "driver": "USD_RATES", "component": "CVA"})
    assert cva.component == "CVA"
    with pytest.raises(tools.DataMissing, match="Did you mean: .*USD_RATES"):
        tools.call("get_pnl_driver_ranking", {"start": D1, "end": D2, "driver": "USD"})
    with pytest.raises(tools.DataMissing, match="either driver"):
        tools.call("get_pnl_driver_ranking", {"start": D1, "end": D2})
    with pytest.raises(tools.DataMissing, match="Groups: "):
        tools.call("get_pnl_driver_ranking", {"start": D1, "end": D2, "driver_group": "Commodities"})


def test_counterparty_credit_spreads(desk_store):
    cp, curve = _sql(desk_store, f"SELECT c.counterparty_id, c.credit_curve FROM "
                     f"{_official(desk_store, 'xva_cpty_curve', 'c')} WHERE c.as_of = ? LIMIT 1", [D2])[0]
    r = tools.call("get_counterparty_credit_spreads", {"counterparty_id": cp, "start": D1, "end": D2})
    stored = dict(_sql(desk_store, f"SELECT c.tenor_months, c.spread FROM {_official(desk_store, 'xva_cpty_curve', 'c')} "
                       "WHERE c.as_of = ? AND c.counterparty_id = ?", [D2, cp]))
    assert {t.tenor_months: t.spread_end for t in r.tenors} == pytest.approx(stored)
    assert [t.tenor_months for t in r.tenors] == sorted(stored)
    for t in r.tenors:
        assert t.change == pytest.approx(t.spread_end - t.spread_start)
    assert r.credit_curve_end == curve and r.counterparties_on_curve >= 1
    one_day = tools.call("get_counterparty_credit_spreads", {"counterparty_id": cp, "start": D2, "end": D2})
    assert all(t.change == 0 for t in one_day.tenors)
    with pytest.raises(tools.DataMissing, match="No credit spread curve"):
        tools.call("get_counterparty_credit_spreads", {"counterparty_id": cp, "start": date(2026, 11, 20), "end": D2})
    with pytest.raises(tools.DataMissing, match="Unknown counterparty"):
        tools.call("get_counterparty_credit_spreads", {"counterparty_id": "NOPE", "start": D1, "end": D2})


def test_executives_see_aggregates_only(desk_store, monkeypatch):
    monkeypatch.setenv("XVA_DEV_ROLE", "xva-exec")
    args = {"start": D1, "end": D2, "asset_class": "CO", "measure": "delta_parallel"}
    with pytest.raises(tools.ToolDenied):
        tools.call("get_sensitivity_movers", args)  # by counterparty
    assert tools.call("get_sensitivity_movers", {**args, "group_by": "risk_factor"}).rows
    with pytest.raises(tools.ToolDenied):
        tools.call("get_pnl_driver_ranking", {"start": D1, "end": D2, "driver": "USD_RATES"})
    assert tools.call("get_pnl_driver_ranking", {"start": D1, "end": D2, "driver": "USD_RATES",
                                                 "level": "entity"}).rows
    with pytest.raises(tools.ToolDenied):
        tools.call("get_counterparty_credit_spreads", {"counterparty_id": "100IN", "start": D1, "end": D2})


def test_command_line(desk_store, capsys):
    cp = _sql(desk_store, f"SELECT c.counterparty_id FROM {_official(desk_store, 'xva_cpty_curve', 'c')} "
              "WHERE c.as_of = ? LIMIT 1", [D2])[0][0]
    assert cli.main(["spreads", "--counterparty-id", cp, "--start", "2026-11-23", "--end", "2026-11-24"]) == 0
    out = capsys.readouterr().out
    assert "Credit spread curve for" in out and "Tenor" in out and "Source:" in out
    assert cli.main(["sens-movers", "--start", "2026-11-23", "--end", "2026-11-24", "--asset-class", "CO",
                     "--measure", "delta_parallel", "--risk-factor", "OIL"]) == 0
    assert "Change in XVA CO OIL delta_parallel by counterparty" in capsys.readouterr().out
    assert cli.main(["driver-rank", "--start", "2026-11-23", "--end", "2026-11-24", "--driver-group",
                     "Interest rates"]) == 0
    assert "Drivers included:" in capsys.readouterr().out
