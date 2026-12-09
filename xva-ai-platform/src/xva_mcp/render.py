"""Plain-text rendering of tool results, for the command line and the demo script.

ASCII only, so it prints in any Windows console and in Copilot's terminal. Numbers are shown in full
with thousands separators; the unit and sign convention come from each result's provenance.
"""

from __future__ import annotations

from typing import Any, Sequence

from pydantic import BaseModel

from .models import (
    CounterpartySearch,
    CounterpartyTimeseries,
    CreditSpreadCurve,
    DataStatus,
    DefinitionResult,
    PnlAttribution,
    PnlDriverRanking,
    Provenance,
    SensitivityMovers,
    SensitivityReport,
    VariantComparison,
    XvaHistory,
    XvaMovers,
    XvaPoint,
    XvaSummary,
)


def money(x: float | None) -> str:
    if x is None:
        return ""
    whole = round(x)
    return f"{(whole or 0):,}"  # 'or 0' turns -0 into 0


def num(x: float | None) -> str:
    """Sensitivities: whole numbers when large, more decimals when small (FX gamma, vols)."""
    if x is None:
        return ""
    a = abs(x)
    if a >= 1000:
        return money(x)
    return f"{x:,.2f}" if a >= 1 else f"{x:,.4f}"


def table(headers: Sequence[str], rows: Sequence[Sequence[Any]], numeric_from: int = 99) -> str:
    """Fixed-width table; columns at index >= numeric_from are right-aligned."""
    cells = [[str(h) for h in headers]] + [["" if c is None else str(c) for c in r] for r in rows]
    widths = [max(len(row[i]) for row in cells) for i in range(len(headers))]

    def line(row: Sequence[str]) -> str:
        parts = [c.rjust(w) if i >= numeric_from else c.ljust(w) for i, (c, w) in enumerate(zip(row, widths))]
        return "  ".join(parts).rstrip()

    out = [line(cells[0]), "  ".join("-" * w for w in widths)]
    out += [line(r) for r in cells[1:]]
    return "\n".join(out)


def provenance(p: Provenance) -> str:
    runs = ", ".join(p.run_ids) or "n/a"
    return f"Source: {p.source} | as of {p.as_of} | runs: {runs} | unit: {p.unit} | {p.sign_convention}"


def _status(r: DataStatus) -> str:
    head = f"Data status for {r.as_of}: " + ("all sources passed" if r.all_passed else "WARNING - not all sources passed")
    rows = [(s.source, s.run_id, "passed" if s.checks_passed else "FAILED", s.notes or "") for s in r.sources]
    rows += [(m, "", "MISSING", "") for m in r.missing_sources]
    tail = (
        f"Previous business date: {r.previous_business_date} | month-to-date base: {r.month_start_reference}"
        f" | latest fully clean date: {r.latest_clean_date}"
    )
    return "\n".join([head, table(["Source", "Run", "Checks", "Notes"], rows), tail])


def _names(components: dict[str, float]) -> list[str]:
    return list(components)


def _summary(r: XvaSummary) -> str:
    names = _names(r.totals.components)
    rows = [(x.label, *(money(x.components.get(n)) for n in names), money(x.total)) for x in r.rows]
    t = r.totals
    rows.append(("Total (all groups)", *(money(t.components.get(n)) for n in names), money(t.total)))
    note = " (top rows only)" if r.truncated else ""
    return "\n".join(
        [f"XVA by {r.level} on {r.as_of}{note}", table([r.level.title(), *names, "Total XVA"], rows, 1)]
    )


def _movers(r: XvaMovers) -> str:
    names = _names(r.rows[0].component_changes) if r.rows else []
    rows = [
        (m.label, money(m.total_start), money(m.total_end), money(m.change),
         *(money(m.component_changes.get(n)) for n in names))
        for m in r.rows
    ]
    note = " (largest first, top rows only)" if r.truncated else " (largest first)"
    return "\n".join(
        [
            f"XVA change by {r.level}, {r.start} to {r.end}{note}",
            table([r.level.title(), str(r.start), str(r.end), "Change", *(f"{n} chg" for n in names)], rows, 1),
            f"Total change (all groups): {money(r.total_change)}",
        ]
    )


def _point_rows(points: list[XvaPoint]) -> tuple[list[str], list[tuple]]:
    names = _names(points[0].components) if points else []
    return names, [(p.as_of, *(money(p.components.get(n)) for n in names), money(p.total)) for p in points]


def _timeseries(r: CounterpartyTimeseries) -> str:
    names, rows = _point_rows(r.points)
    return "\n".join(
        [f"Daily XVA for {r.name} ({r.counterparty_id})", table(["Date", *names, "Total XVA"], rows, 1)]
    )


def _history(r: XvaHistory) -> str:
    names, rows = _point_rows(r.points)
    lines = [f"Desk XVA {r.start} to {r.end} ({r.basis})", table(["Date", *names, "Total XVA"], rows, 1)]
    if r.first and r.last:
        lines.append(f"Change in total XVA from {r.first.as_of} to {r.last.as_of}: {money(r.change)}")
    return "\n".join(lines)


def _sens(r: SensitivityReport) -> str:
    rows = [(x.label, num(x.value)) for x in r.rows]
    scope = (f" {r.risk_factor}" if r.risk_factor else "") + (f" for {r.counterparty_id}" if r.counterparty_id else "")
    note = " (top rows only)" if r.truncated else ""
    return "\n".join(
        [
            f"{r.component} {r.asset_class} {r.measure} by {r.group_by}{scope} on {r.as_of}{note}",
            table([r.group_by.replace("_", " ").title(), "Value"], rows, 1),
            f"Total: {num(r.total)}",
        ]
    )


def _pnl(r: PnlAttribution) -> str:
    scope = f"{r.level} {r.key}" if r.key else "whole desk"
    scope = f"{r.component} " + scope if r.component else scope
    lines = [f"XVA P&L explain, {scope}, after {r.start} up to {r.end}"]
    if r.groups:
        rows = [(g.driver, money(g.value)) for g in r.groups]
        rows.append(("Sum of drivers", money(sum(d.value for d in r.drivers))))
        lines += ["By driver group", table(["Group", "Value"], rows, 1), "By driver"]
        lines.append(table(["Driver", "Group", "Value"], [(d.driver, d.group or "", money(d.value)) for d in r.drivers], 2))
    else:
        rows = [(d.driver, money(d.value)) for d in r.drivers]
        rows.append(("Sum of drivers", money(sum(d.value for d in r.drivers))))
        lines.append(table(["Driver", "Value"], rows, 1))
    if r.actual_pl is not None:
        lines.append(f"Actual P&L (P&L system): {money(r.actual_pl)}")
    if r.expected_pl is not None:
        lines.append(f"Total expected P&L (P&L system): {money(r.expected_pl)}")
    what = "actual P&L" if r.reconciliation_basis == "actual_pl" else "change"
    lines += [
        f"Change in {r.component or 'XVA'} from official values: {money(r.xva_change)}",
        f"Reconciliation gap ({what} minus drivers): {money(r.reconciliation_gap)}",
    ]
    if r.unexplained_flag:
        lines.append(f"WARNING - unexplained {money(r.unexplained)} breaches the desk threshold")
    return "\n".join(lines)


def _search(r: CounterpartySearch) -> str:
    if not r.matches:
        return f"No counterparty matches '{r.query}'."
    rows = [(m.counterparty_id, m.name, m.rating or "", m.credit_curve or "", m.customer_type or "",
             m.cpty_type or "", m.segment or "", m.sector or "", m.book or "") for m in r.matches]
    return table(["ID", "Name", "Rating", "Credit curve", "Customer type", "Cpty type", "Segment", "Sector", "Book"],
                 rows)


def _definition(r: DefinitionResult) -> str:
    if not r.found:
        return f"No definition for '{r.term}'. Known terms: {', '.join(r.available_terms)}"
    entry = r.entry or {}
    value = entry.get("value")
    if isinstance(value, dict):
        body = "\n".join(f"  {k}: {v}" for k, v in value.items())
    else:
        body = f"  {value}"
    return f"{r.term} ({entry.get('section')}):\n{body}"


def _variants(r: VariantComparison) -> str:
    cps = r.counterparties
    lines = [f"{r.base_id} and its test variants on {r.as_of}", r.note, "Variants"]
    for v in r.values[1:]:
        lines.append(f"  {v.counterparty_id}: {v.method or '(method not described in variants.yaml)'}"
                     + (f" - owner {v.owner}" if v.owner else ""))
    comps = list(r.values[0].components)
    rows = [(v.counterparty_id + (" (official)" if v.role == "official" else ""),
             *(money(v.components.get(c)) if v.loaded else "-" for c in comps),
             money(v.total) if v.loaded else "-",
             money(v.total_vs_official) if v.total_vs_official is not None else "")
            for v in r.values]
    lines += ["Balances", table(["Counterparty", *comps, "Total", "vs official"], rows, 1)]
    if r.sensitivities:
        lines.append(f"{r.component} sensitivities by asset class")
        lines.append(table(["Asset class", "Measure", "Unit", *cps],
                           [(s.asset_class, s.measure, s.unit or "", *(num(s.values[c]) if c in s.values else "-" for c in cps))
                            for s in r.sensitivities], 3))
    if r.risk_factor_differences:
        lines.append("Risk factors that differ most")
        lines.append(table(["Risk factor", "Measure", *cps, "Largest diff"],
                           [(f"{s.asset_class} {s.risk_factor}", s.measure, *(num(s.values[c]) if c in s.values else "-" for c in cps),
                             num(s.largest_difference)) for s in r.risk_factor_differences], 2))
    if r.pnl_groups:
        lines.append(f"{r.component} P&L by driver group, after {r.pnl_start} up to {r.as_of}")
        rows = [(g.group, *(money(g.values.get(c)) for c in cps)) for g in r.pnl_groups]
        if r.actual_pl:
            rows.append(("Actual P&L", *(money(r.actual_pl[c]) if c in r.actual_pl else "-" for c in cps)))
        lines.append(table(["Group", *cps], rows, 1))
    if r.missing:
        lines.append("Not loaded: " + "; ".join(r.missing))
    if r.variant_run_ids:
        lines.append("Variant run: " + ", ".join(r.variant_run_ids))
    return "\n".join(lines)


def _sens_movers(r: SensitivityMovers) -> str:
    rows = [(x.label, num(x.value_start), num(x.value_end), num(x.change)) for x in r.rows]
    scope = (f" {r.risk_factor}" if r.risk_factor else "") + (f" for {r.counterparty_id}" if r.counterparty_id else "")
    note = " (largest first, top rows only)" if r.truncated else " (largest first)"
    return "\n".join(
        [
            f"Change in {r.component} {r.asset_class}{scope} {r.measure} by {r.group_by}, {r.start} to {r.end}{note}",
            table([r.group_by.replace("_", " ").title(), str(r.start), str(r.end), "Change"], rows, 1),
            f"Total (all groups): {num(r.total_start)} -> {num(r.total_end)}, change {num(r.total_change)}",
        ]
    )


def _driver_rank(r: PnlDriverRanking) -> str:
    what = r.driver or f"driver group {r.driver_group}"
    note = " (largest first, top rows only)" if r.truncated else " (largest first)"
    lines = [f"{r.component or 'XVA'} P&L from {what} by {r.level}, after {r.start} to {r.end}{note}"]
    if r.driver_group:
        lines.append(f"Drivers included: {', '.join(r.drivers_included)}")
    lines += [table([r.level.title(), "P&L"], [(x.label, money(x.value)) for x in r.rows], 1),
              f"Total (all groups): {money(r.total)}"]
    return "\n".join(lines)


def _spreads(r: CreditSpreadCurve) -> str:
    curve = r.credit_curve_end or "n/a"
    if r.credit_curve_start and r.credit_curve_start != r.credit_curve_end:
        curve = f"{r.credit_curve_start} on {r.start}, {r.credit_curve_end} on {r.end}"
    shared = (f" (shared by {r.counterparties_on_curve} counterparties)" if r.counterparties_on_curve > 1 else "")
    rows = [(f"{t.tenor_months}m", num(t.spread_start), num(t.spread_end), num(t.change)) for t in r.tenors]
    return "\n".join(
        [
            f"Credit spread curve for {r.name} ({r.counterparty_id}), rating {r.rating or 'n/a'}",
            f"Credit curve: {curve}{shared}",
            table(["Tenor", str(r.start), str(r.end), "Change"], rows, 1),
        ]
    )


_RENDERERS = {
    DataStatus: _status,
    XvaSummary: _summary,
    XvaMovers: _movers,
    CounterpartyTimeseries: _timeseries,
    XvaHistory: _history,
    SensitivityReport: _sens,
    SensitivityMovers: _sens_movers,
    PnlDriverRanking: _driver_rank,
    CreditSpreadCurve: _spreads,
    PnlAttribution: _pnl,
    CounterpartySearch: _search,
    DefinitionResult: _definition,
    VariantComparison: _variants,
}


def render(result: BaseModel) -> str:
    """Readable text for any tool result, ending with its provenance line when it has one."""
    fn = _RENDERERS.get(type(result))
    text = fn(result) if fn else result.model_dump_json(indent=2)
    prov = getattr(result, "provenance", None)
    if isinstance(prov, Provenance):
        text += "\n" + provenance(prov)
    return text
