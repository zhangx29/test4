"""The XVA tools, independent of how they are called.

The same functions sit behind every front door, so entitlements, audit and results are identical:
  - server.py  MCP (VS Code / GitHub Copilot, Microsoft 365 Copilot MCP plugins)
  - rest.py    REST API with an OpenAPI description (M365 API plugins, Copilot Studio, the bank's AI platform)
  - cli.py     command line (people, scripts, or Copilot agent mode running it in the terminal)

Failures raise ToolDenied (entitlements) or DataMissing (no data for the request); each front door
turns them into its own error form. Messages are written for the agent and the user to read.
"""

from __future__ import annotations

from datetime import date
from functools import lru_cache
from typing import Annotated, Any, Callable, Literal, TypeVar, get_type_hints

from pydantic import BaseModel, ConfigDict, Field, create_model

from . import audit, entitlements, store
from .models import (
    AssetClass,
    CounterpartySearch,
    CounterpartyTimeseries,
    CreditSpreadCurve,
    DataStatus,
    DefinitionResult,
    Level,
    PnlAttribution,
    PnlDriverRanking,
    SensitivityMovers,
    SensitivityReport,
    VariantComparison,
    XvaHistory,
    XvaMovers,
    XvaSummary,
)


API_PREFIX = "/api/v1"  # REST paths: /api/v1/<tool name>


class ToolFailed(Exception):
    """A tool could not answer. The message is safe to show to the user and the agent."""


class ToolDenied(ToolFailed, PermissionError):
    """The caller's role does not allow this request."""


class DataMissing(ToolFailed, LookupError):
    """The store holds no data for this request."""


T = TypeVar("T")

INSTRUCTIONS = (
    "Official XVA figures for the XVA desk. Every result includes provenance (source, as-of date, run IDs, "
    "unit, sign convention): cite it. Call get_data_status before reporting figures for a date. "
    "Do not compute XVA yourself; use get_xva_movers, get_xva_history, get_pnl_attribution, "
    "get_sensitivity_movers, get_pnl_driver_ranking and get_counterparty_credit_spreads for changes. "
    "XVA components and which of them add into total XVA are in the data dictionary (get_definition)."
)
TopN = Annotated[int, Field(ge=1, le=200, description="Maximum rows to return (1-200)")]

# Argument descriptions. They reach every front door: MCP tool schemas, the OpenAPI description
# (Microsoft recommends one for each parameter of an API plugin) and the command-line help.
AsOf = Annotated[
    date | None,
    Field(description="Business date, YYYY-MM-DD. Omit for the latest date on which every source passed its checks."),
]
Start = Annotated[date, Field(description="Earlier business date, YYYY-MM-DD")]
End = Annotated[date, Field(description="Later business date, YYYY-MM-DD")]
LevelArg = Annotated[
    Level, Field(description="Grouping: desk, entity (legal entity, e.g. BMO, BCMC), book or counterparty")
]
CounterpartyId = Annotated[
    str, Field(min_length=2, max_length=40, description="Counterparty ID, e.g. CP001; find it with search_counterparties")
]
OptionalCounterpartyId = Annotated[
    str | None, Field(max_length=40, description="Limit to one counterparty ID (optional)")
]
AssetClassArg = Annotated[
    AssetClass, Field(description="Asset class: IR, FX, EQ, CO (commodities), CR (credit spreads) or CARRY")
]
SensMeasureArg = Annotated[
    str | None,
    Field(
        max_length=30,
        description="Sensitivity measure as named in the data dictionary, e.g. pv01 or pv01_parallel (IR), "
        "cs01 or cs01_parallel (CR). Omit for the asset class's first measure.",
    ),
]
SensComponent = Annotated[
    str | None,
    Field(max_length=10, description="Which XVA component the sensitivity is of, e.g. XVA (default), CVA or FVA"),
]
SensGroup = Annotated[
    Literal["counterparty", "entity", "risk_factor", "bucket"],
    Field(description="Group by counterparty, entity (legal entity), risk_factor, or bucket (risk factor + tenor)"),
]
PnlComponent = Annotated[
    str | None,
    Field(max_length=10, description="XVA (total, default), CVA or FVA - which P&L explain to return"),
]
Frequency = Annotated[
    Literal["auto", "daily", "month_end"],
    Field(description="daily, month_end, or auto (daily up to about three months, month-end beyond)"),
]
ScopeKey = Annotated[
    str | None,
    Field(
        max_length=80,
        description="Desk name, legal entity, book name or counterparty ID matching level; omit for the whole desk",
    ),
]
RiskFactor = Annotated[
    str | None,
    Field(
        max_length=40,
        description="Limit to one risk factor within the asset class, as stored, e.g. OIL or NG (CO), USDCAD (FX), "
        "USD (IR), BMO_CDS or CPTY_CDS (CR). Omit for all risk factors.",
    ),
]
DriverName = Annotated[
    str | None,
    Field(max_length=60, description="One P&L driver as named in the data dictionary, e.g. OIL_COMMODITIES"),
]
DriverGroup = Annotated[
    str | None,
    Field(max_length=60, description="Or one driver group from the data dictionary, e.g. Commodities"),
]
Query = Annotated[str, Field(min_length=2, max_length=80, description="Counterparty ID or part of its name")]
Limit = Annotated[int, Field(ge=1, le=50, description="Maximum matches to return (1-50)")]
Term = Annotated[
    str, Field(min_length=2, max_length=60, description="Term to define, e.g. CVA, IR, market_CR, sign_convention")
]


def _default_date(as_of: date | None) -> date:
    if as_of is not None:
        return as_of
    clean = store.latest_clean_date()
    if clean is not None:
        return clean
    dates = store.business_dates()
    if not dates:
        raise DataMissing("The curated store holds no data yet.")
    return dates[-1]


def _row_count(result: Any) -> int | None:
    for attr in ("rows", "points", "matches", "drivers", "sources", "tenors"):
        if hasattr(result, attr):
            return len(getattr(result, attr))
    return None


def _guarded(
    tool: str,
    args: dict[str, Any],
    fn: Callable[[], T],
    *,
    level: str | None = None,
    counterparty_id: str | None = None,
) -> T:
    """Resolve the caller, check entitlements, run the query, and audit the outcome."""
    try:
        user = entitlements.current_user()
    except entitlements.AccessDenied as exc:
        audit.write(
            {
                "user": "unknown",
                "role": None,
                "client": None,
                "via": audit.channel.get(),
                "tool": tool,
                "args": args,
                "outcome": f"denied: {exc}",
            }
        )
        raise ToolDenied(str(exc)) from exc
    try:
        with audit.tool_call(user.user_id, user.role, tool, args, client=user.client_id) as extra:
            entitlements.require_tool(user, tool)
            if level is not None or counterparty_id is not None:
                entitlements.require_level(user, level or "desk", counterparty_id)
            result = fn()
            extra["rows"] = _row_count(result)
            return result
    except entitlements.AccessDenied as exc:
        raise ToolDenied(str(exc)) from exc
    except store.DataNotAvailable as exc:
        raise DataMissing(str(exc)) from exc


# ------------------------------------------------------------------------- tools


def get_data_status(as_of: AsOf = None) -> DataStatus:
    """Load status of every source (XVA system, MFL spreadsheet, stored procedures) for a business date,
    plus the previous business date, the month-to-date base date and the latest fully clean date.
    Call this first. Defaults to the latest fully clean date."""
    d = _default_date(as_of)
    return _guarded("get_data_status", {"as_of": d}, lambda: store.data_status(d))


def get_xva_summary(as_of: AsOf = None, level: LevelArg = "desk", top_n: TopN = 20) -> XvaSummary:
    """Top-of-house CVA, DVA, FVA and total for one business date, grouped by desk, book or counterparty,
    sorted by absolute total. 'totals' covers all groups even when rows are truncated."""
    d = _default_date(as_of)
    return _guarded(
        "get_xva_summary",
        {"as_of": d, "level": level, "top_n": top_n},
        lambda: store.xva_summary(d, level, top_n),
        level=level,
    )


def get_xva_movers(start: Start, end: End, level: LevelArg = "counterparty", top_n: TopN = 10) -> XvaMovers:
    """Change in CVA, DVA, FVA and total between two business dates by desk, book or counterparty,
    sorted by absolute change. Use this instead of subtracting numbers yourself."""
    return _guarded(
        "get_xva_movers",
        {"start": start, "end": end, "level": level, "top_n": top_n},
        lambda: store.xva_movers(start, end, level, top_n),
        level=level,
    )


def get_counterparty_xva_timeseries(
    counterparty_id: CounterpartyId, start: Start, end: End
) -> CounterpartyTimeseries:
    """Daily CVA, DVA, FVA and total for one counterparty between two dates (inclusive).
    Resolve names to IDs with search_counterparties first."""
    return _guarded(
        "get_counterparty_xva_timeseries",
        {"counterparty_id": counterparty_id, "start": start, "end": end},
        lambda: store.counterparty_timeseries(counterparty_id, start, end),
        counterparty_id=counterparty_id,
    )


def get_xva_sensitivities(
    asset_class: AssetClassArg,
    measure: SensMeasureArg = None,
    group_by: SensGroup = "risk_factor",
    as_of: AsOf = None,
    counterparty_id: OptionalCounterpartyId = None,
    top_n: TopN = 20,
    component: SensComponent = None,
    risk_factor: RiskFactor = None,
) -> SensitivityReport:
    """XVA sensitivities for one asset class (IR, FX, EQ, CO, CR, CARRY), of one XVA component (XVA by default, or
    CVA or FVA where stored). Measures and units are in the data dictionary, e.g. pv01 by tenor or
    pv01_parallel for IR, cs01 for credit spreads. Group by counterparty, legal entity, risk factor or
    risk factor + tenor bucket. risk_factor limits the rows to one risk factor, e.g. OIL with group_by
    counterparty for oil delta by counterparty. The unit is in provenance.unit. Never add parallel and tenor
    measures together. For changes between two dates use get_sensitivity_movers."""
    d = _default_date(as_of)
    level = "counterparty" if group_by == "counterparty" else "desk"
    return _guarded(
        "get_xva_sensitivities",
        {
            "as_of": d,
            "asset_class": asset_class,
            "measure": measure,
            "group_by": group_by,
            "counterparty_id": counterparty_id,
            "top_n": top_n,
            "component": component,
            "risk_factor": risk_factor,
        },
        lambda: store.sensitivities(d, asset_class, measure, group_by, counterparty_id, top_n, component, risk_factor),
        level=level,
        counterparty_id=counterparty_id,
    )


def get_sensitivity_movers(
    start: Start,
    end: End,
    asset_class: AssetClassArg,
    measure: SensMeasureArg = None,
    risk_factor: RiskFactor = None,
    group_by: SensGroup = "counterparty",
    counterparty_id: OptionalCounterpartyId = None,
    component: SensComponent = None,
    top_n: TopN = 10,
) -> SensitivityMovers:
    """Change in an XVA sensitivity between two business dates, by counterparty (default), legal entity, risk
    factor or risk factor + tenor bucket, sorted by absolute change. Use it for questions like 'which
    counterparties drove the change in oil delta between 12-04 and 12-07' (asset_class CO, risk_factor OIL).
    The tool works out the changes and totals: do not subtract sensitivities yourself. Unit in provenance.unit."""
    level = "counterparty" if group_by == "counterparty" else "desk"
    return _guarded(
        "get_sensitivity_movers",
        {"start": start, "end": end, "asset_class": asset_class, "measure": measure, "risk_factor": risk_factor,
         "group_by": group_by, "counterparty_id": counterparty_id, "component": component, "top_n": top_n},
        lambda: store.sensitivity_movers(start, end, asset_class, measure, risk_factor, group_by, counterparty_id,
                                         component, top_n),
        level=level,
        counterparty_id=counterparty_id,
    )


def get_xva_history(start: Start, end: End, frequency: Frequency = "auto") -> XvaHistory:
    """Desk-level XVA totals over time (all components and total XVA), for trends such as year-to-date or
    since a given date. Long ranges come back as month-end points unless frequency=daily. Includes the change
    in total XVA from the first to the last point. Desk level only; use get_counterparty_xva_timeseries for
    one counterparty."""
    return _guarded(
        "get_xva_history",
        {"start": start, "end": end, "frequency": frequency},
        lambda: store.xva_history(start, end, frequency),
        level="desk",
    )


def get_pnl_attribution(
    start: Start,
    end: End,
    level: LevelArg = "desk",
    key: ScopeKey = None,
    component: PnlComponent = None,
) -> PnlAttribution:
    """XVA P&L explain between two business dates (start exclusive, end inclusive) by driver and driver group,
    as the desk's P&L system attributes it (driver names and groups are in the data dictionary; use
    get_definition for a driver). component: XVA total (default), CVA or FVA. level + key filter the scope
    (desk, legal entity, book or counterparty_id); omit key for the whole desk. actual_pl is the P&L system's
    actual P&L when loaded; xva_change is the change in official values (the two can differ in sign
    convention). unexplained_flag and reconciliation_gap tell you whether the explain ties out."""
    return _guarded(
        "get_pnl_attribution",
        {"start": start, "end": end, "level": level, "key": key, "component": component},
        lambda: store.pnl_attribution(start, end, level, key, component),
        level=level if key else "desk",
        counterparty_id=key if level == "counterparty" else None,
    )


def get_pnl_driver_ranking(
    start: Start,
    end: End,
    driver: DriverName = None,
    driver_group: DriverGroup = None,
    component: PnlComponent = None,
    level: LevelArg = "counterparty",
    top_n: TopN = 10,
) -> PnlDriverRanking:
    """Which counterparties (or legal entities, books) contributed most to one P&L driver or driver group between
    two business dates (start exclusive, end inclusive), sorted by absolute P&L. Give driver (e.g.
    OIL_COMMODITIES) or driver_group (e.g. Commodities), not both. component: XVA total (default), CVA or FVA.
    Use get_pnl_attribution for all drivers of one scope; use this to rank across counterparties."""
    return _guarded(
        "get_pnl_driver_ranking",
        {"start": start, "end": end, "driver": driver, "driver_group": driver_group, "component": component,
         "level": level, "top_n": top_n},
        lambda: store.pnl_driver_ranking(start, end, driver, driver_group, component, level, top_n),
        level=level,
    )


def get_counterparty_credit_spreads(counterparty_id: CounterpartyId, start: Start, end: End) -> CreditSpreadCurve:
    """A counterparty's credit spread curve (spread level by tenor in months, as used in XVA) on two business
    dates, with the change per tenor worked out by the tool. Use the same date twice for one day's curve.
    credit_curve_* names the curve used; when counterparties_on_curve is above 1 the curve is shared (e.g. a
    rating curve), so say that its moves are not specific to this counterparty. Unit in provenance.unit."""
    return _guarded(
        "get_counterparty_credit_spreads",
        {"counterparty_id": counterparty_id, "start": start, "end": end},
        lambda: store.credit_spread_curve(counterparty_id, start, end),
        counterparty_id=counterparty_id,
    )


def search_counterparties(
    query: Query,
    limit: Limit = 10,
) -> CounterpartySearch:
    """Find counterparties by ID or part of the name. Returns IDs, rating, sector, region and book.
    If several match, ask the user which one they mean."""
    return _guarded(
        "search_counterparties",
        {"query": query, "limit": limit},
        lambda: store.search_counterparties(query, limit),
        level="counterparty",
    )


VariantComponent = Annotated[
    str | None,
    Field(max_length=10, description="XVA component for the sensitivities and P&L: XVA (default), CVA or FVA"),
]
PnlStart = Annotated[
    date | None,
    Field(description="P&L period start (exclusive), YYYY-MM-DD; omit for the day's P&L (previous business date)"),
]
TopFactors = Annotated[int, Field(ge=1, le=50, description="Risk factors with the largest differences to list (1-50)")]


def compare_counterparty_variants(
    counterparty_id: CounterpartyId,
    as_of: AsOf = None,
    component: VariantComponent = None,
    pnl_start: PnlStart = None,
    top_n: TopFactors = 10,
) -> VariantComparison:
    """An official counterparty side by side with its test variants (codes containing XVATEST, e.g. CHT with
    XVATEST-CHT and XVATEST-CHT2): CVA, DVA, FVA and total XVA balances with each variant's difference from
    the official counterparty, sensitivities by asset class and the risk factors that differ most, and P&L
    by driver group with actual P&L. Give the official ID or a variant ID. Each variant's method says what it
    calculates differently; quote it. Variants are never part of any official total: never add them to
    desk, entity or book figures. 'missing' lists what is not loaded."""
    d = _default_date(as_of)
    return _guarded(
        "compare_counterparty_variants",
        {"counterparty_id": counterparty_id, "as_of": d, "component": component, "pnl_start": pnl_start,
         "top_n": top_n},
        lambda: store.compare_variants(counterparty_id, d, component, pnl_start, top_n),
        counterparty_id=counterparty_id,
    )


def get_definition(term: Term) -> DefinitionResult:
    """Desk definition, unit and convention for a measure (CVA, DVA, FVA), sensitivity asset class,
    P&L driver, 'sign_convention', 'reporting_currency' or 'thresholds'."""
    return _guarded("get_definition", {"term": term}, lambda: store.definition(term))


TOOLS: list[Callable[..., Any]] = [
    get_data_status,
    get_xva_summary,
    get_xva_movers,
    get_counterparty_xva_timeseries,
    get_xva_sensitivities,
    get_sensitivity_movers,
    get_xva_history,
    get_pnl_attribution,
    get_pnl_driver_ranking,
    get_counterparty_credit_spreads,
    search_counterparties,
    compare_counterparty_variants,
    get_definition,
]


TOOL_BY_NAME: dict[str, Callable[..., Any]] = {fn.__name__: fn for fn in TOOLS}


def description(fn: Callable[..., Any]) -> str:
    return " ".join((fn.__doc__ or "").split())


@lru_cache(maxsize=None)
def request_model(name: str) -> type[BaseModel]:
    """Pydantic model of a tool's arguments, built from its signature (types, defaults, limits).
    The REST API and the CLI validate with it; FastMCP builds the same from the signature itself."""
    import inspect

    fn = TOOL_BY_NAME[name]
    hints = get_type_hints(fn, include_extras=True)
    fields: dict[str, Any] = {}
    for param in inspect.signature(fn).parameters.values():
        default = ... if param.default is inspect.Parameter.empty else param.default
        fields[param.name] = (hints[param.name], default)
    return create_model(
        f"{name}_args", __config__=ConfigDict(extra="forbid"), **fields  # type: ignore[call-overload]
    )


@lru_cache(maxsize=None)
def result_model(name: str) -> type[BaseModel]:
    return get_type_hints(TOOL_BY_NAME[name])["return"]


def validate_args(name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Check and convert raw arguments (e.g. strings from a URL or command line). Raises
    pydantic.ValidationError on bad input and KeyError for an unknown tool."""
    model = request_model(name)
    return dict(model.model_validate(args))


def call(name: str, args: dict[str, Any]) -> BaseModel:
    """Validate the arguments and run the tool as the current caller."""
    return TOOL_BY_NAME[name](**validate_args(name, args))
