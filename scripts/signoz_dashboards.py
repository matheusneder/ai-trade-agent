"""Generates the SigNoz dashboards in ``deploy/signoz/dashboards`` and applies them through the API.

Dashboards as code, in the v2 (Perses) schema of SigNoz 0.144. Edit here and run:

    uv run python -m scripts.signoz_dashboards            # regenerates the versioned JSON
    uv run python -m scripts.signoz_dashboards --apply    # creates or updates each one in SigNoz
    uv run python -m scripts.signoz_dashboards --check    # runs every query (last 24 h)

``--apply`` and ``--check`` use the key of a service account with the Editor role
(``TA_SIGNOZ_API_KEY`` in the ``.env``) and ``TA_SIGNOZ_URL`` (default ``http://127.0.0.1:8080``).
The dashboards are identified by ``name`` (``trade-agent-...``): applying again updates them.
A test makes sure the versioned JSON files are in sync with this generator, that the layout
and the query types follow SigNoz's rules and that the metrics used exist in the agent.

Smoke tests (tests/signoz-dashboard-smoke-tests, see its README.md) open every dashboard in
Chromium on an ephemeral SigNoz filled with a synthetic day of the agent:

    uv run pytest tests/signoz-dashboard-smoke-tests

Every change to an existing dashboard requires running them and adjusting them to the change.
Every new chart, metric, indicator or feature comes with more test coverage (data in the seed,
expected values in test_signoz_dashboards.py). The tests evolve together with the dashboards.
"""

import argparse
import json
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from trade_agent.strategy.profiles import load_strategy_config

OUTPUT = Path(__file__).resolve().parents[1] / "deploy" / "signoz" / "dashboards"
CONFIG = Path(__file__).resolve().parents[1] / "config" / "profiles.yaml"
SCHEMA_VERSION = "v6"
GRID_COLUMNS = 12
TAGS = [{"key": "projeto", "value": "trade-agent"}]
RED, YELLOW = "#F24769", "#FFCD56"
# Series colors that stay apart from each other, also with the common color vision deficiencies
# and on the dark and light themes (Okabe-Ito palette: sky blue, orange, reddish purple).
SKY_BLUE, ORANGE, PURPLE = "#56B4E9", "#E69F00", "#CC79A7"

AGENT_LOGS = "service.name = 'agent'"
JOBS = "service.name = 'trade-agent.runtime' AND name LIKE 'job %'"
EXCHANGE = "service.name = 'trade-agent.exchange'"
DATABASE = "service.name = 'trade-agent.db'"
LLM = "service.name = 'trade-agent.llm'"
PROBLEMS = "severity_text IN ('warn', 'warning', 'error', 'critical', 'fatal')"
ERRORS = "severity_text IN ('error', 'critical', 'fatal')"
CONTAINERS = "service.namespace = 'trade-agent'"
# the compose service of each container, as docker_stats records the label (container-metrics)
COMPOSE_SERVICE = "container.label.com.docker.compose.service"

# The result of each scope since the start of the current UTC day (the agent's day: the day's
# open, pnl.daily and the Risk Guard), whatever the dashboard's time range: per scope and per
# minute, trade_agent.pnl.total minus the day's first reading (series of every agent instance
# averaged, as in the builder's panels). ``now()`` appears once, so a test can evaluate the
# query at another instant.
DAILY_SCOPE_PNL = """
WITH now() AS instant,
    toUnixTimestamp(toStartOfDay(instant, 'UTC')) * 1000 AS day_start,
    toUnixTimestamp(instant) * 1000 AS day_end
SELECT scope, toDateTime(minute * 60, 'UTC') AS ts,
    value - first_value(value) OVER (PARTITION BY scope ORDER BY minute) AS value
FROM (
    SELECT JSONExtractString(series.labels, 'scope') AS scope,
        intDiv(samples.unix_milli, 60000) AS minute, avg(samples.value) AS value
    FROM signoz_metrics.distributed_samples_v4 AS samples
    INNER JOIN (
        SELECT DISTINCT fingerprint, labels FROM signoz_metrics.distributed_time_series_v4
        WHERE metric_name = 'trade_agent.pnl.total'
            AND unix_milli >= day_start - 3600000 AND unix_milli <= day_end
    ) AS series ON samples.fingerprint = series.fingerprint
    WHERE samples.metric_name = 'trade_agent.pnl.total'
        AND samples.unix_milli >= day_start AND samples.unix_milli <= day_end
    GROUP BY scope, minute
)
ORDER BY scope, ts
"""

# The newest reading of a gauge in the dashboard's range, whatever agent instance sent it. The
# builder's ``latest`` averages the series of the last step: after a restart the previous
# container's series keeps its last reading there until the step rolls over (15 min on a
# 3-day range, longer on wider ones), so 13 stale positions and 5 real ones showed as 9. The
# agent stamps every series of a gauge (one per scope, profile or timeframe) with the instant of
# the export: ``combine`` joins the series of each export first, as the builder's space
# aggregation did across the series of a step.
NEWEST_READING = """
SELECT argMax(export, unix_milli) AS value
FROM (
    SELECT unix_milli, {combine}(value) AS export
    FROM signoz_metrics.distributed_samples_v4
    WHERE metric_name = '{metric}'
        AND unix_milli >= $start_timestamp_ms AND unix_milli <= $end_timestamp_ms
    GROUP BY unix_milli
)
HAVING count() > 0
"""

# One row per position, that is, per set of orders of one operation (the entry, its take-profit
# and stop, the market sell): the same table as Grafana's "Últimas ordens", from the newest log of
# each position, which carries the whole order (``PositionService``). The logs before that have no
# ``created_at``. The trigger only counts once closed: a sell that failed leaves its
# ``exit_reason`` on a position that went back to protected. The quantity stays text: SigNoz would
# cut its decimals. The two ``mapContains`` let ClickHouse skip the other logs by their indexes.
LATEST_ORDERS = """
SELECT replaceOne(substring(log['created_at'], 1, 19), 'T', ' ') AS criada_em,
    replaceOne(substring(log['closed_at'], 1, 19), 'T', ' ') AS vendida_em,
    if(log['state'] = 'closed', log['exit_reason'], '') AS gatilho, log['symbol'] AS par,
    round(toFloat64OrNull(log['entry_quote']), 2) AS valor_compra,
    round(toFloat64OrNull(log['exit_quote']), 2) AS valor_venda,
    log['entry_qty'] AS quantidade,
    round(toFloat64OrNull(log['pnl']), 2) AS pnl, log['profile'] AS perfil,
    toFloat64OrNull(log['entry_price']) AS preco_compra,
    toFloat64OrNull(log['exit_price']) AS preco_venda
FROM (
    SELECT id, log, row_number() OVER (ORDER BY log['created_at'] DESC, id DESC) AS recency
    FROM (
        SELECT attributes_number['position_id'] AS id, argMax(attributes_string, timestamp) AS log
        FROM signoz_logs.distributed_logs_v2
        WHERE resources_string['service.name'] = 'agent'
            AND mapContains(attributes_number, 'position_id')
            AND mapContains(attributes_string, 'created_at')
        GROUP BY id
    )
    WHERE log['state'] != 'rejected'
)
WHERE recency <= 20 OR log['state'] != 'closed'
ORDER BY recency
"""
LATEST_ORDERS_HELP = (
    "As 20 ordens mais recentes e todas as que continuam abertas, uma linha por operação (a "
    "compra, o take profit e o stop loss juntos). Não depende do intervalo selecionado. Ordem "
    "aberta fica sem venda, gatilho e PnL. Entradas que a Binance recusou ou que expiraram sem "
    "comprar não aparecem. Horários em UTC; valores totais e preços médios em USDT; o PnL já "
    "desconta as taxas. Vem dos logs do agente: uma ordem some quando o último log dela passa da "
    "retenção do SigNoz."
)

type Json = dict[str, Any]
type Cell = tuple[str, Json, int, int]  # panel key, panel, width, height


# ================================================================== queries
def key(name: str, context: str | None = None) -> Json:
    """Grouping or ordering field (``context``: resource, attribute, span, log...)."""
    return {"name": name, **({"fieldContext": context} if context else {})}


def _builder(signal: str, query: str, where: str, by: Sequence[Json], legend: str) -> Json:
    return {
        "name": query,
        "signal": signal,
        "source": "",
        "disabled": False,
        "filter": {"expression": where},
        "groupBy": list(by),
        "order": [],
        "having": {"expression": ""},
        "functions": [],
        "legend": legend,
    }


def metric(
    name: str,
    *,
    time_agg: str = "latest",
    space: str = "avg",
    by: Sequence[Json] = (),
    legend: str = "",
    where: str = "",
    reduce: str | None = None,
    query: str = "A",
) -> Json:
    """Metric: ``latest``/``avg`` for gauges; ``increase``/``rate`` for counters."""
    aggregation: Json = {
        "metricName": name,
        "temporality": "",
        "timeAggregation": time_agg,
        "spaceAggregation": space,
    }
    if reduce is not None:  # single-value panels reduce the series to a number
        aggregation["reduceTo"] = reduce
    return {**_builder("metrics", query, where, by, legend), "aggregations": [aggregation]}


def events(
    signal: str,
    expression: str,
    *,
    where: str,
    by: Sequence[Json] = (),
    legend: str = "",
    query: str = "A",
    limit: int | None = None,
) -> Json:
    """Aggregated logs or traces (``count()``, ``p95(duration_nano)``...)."""
    spec = {
        **_builder(signal, query, where, by, legend),
        "aggregations": [{"expression": expression}],
    }
    if limit is not None:  # highest series first
        spec["order"] = [{"key": {"name": expression}, "direction": "desc"}]
        spec["limit"] = limit
    return spec


def sql(query: str, *, legend: str = "", name: str = "A") -> Json:
    """ClickHouse SQL: the dashboard's range reaches it only through ``$start_timestamp_ms``
    and ``$end_timestamp_ms``, which the querier fills in."""
    return {"name": name, "query": " ".join(query.split()), "disabled": False, "legend": legend}


def newest(name: str, *, combine: str = "avg") -> Json:
    """The newest reading of the gauge ``name`` in the range, for single-value panels;
    ``combine``: how the series of one export add up (``max`` scope, ``sum`` of profiles)."""
    return sql(NEWEST_READING.format(metric=name, combine=combine))


def rows(signal: str, *, where: str, limit: int = 50) -> Json:
    """Most recent raw records (logs or spans), for the list panels."""
    return {
        **_builder(signal, "A", where, (), ""),
        "order": [{"key": key("timestamp"), "direction": "desc"}],
        "limit": limit,
    }


# ================================================================== panels
def _panel(
    title: str,
    kind: str,
    spec: Json,
    queries: Sequence[Json],
    *,
    request: str,
    description: str,
) -> Json:
    if len(queries) == 1:
        kind_of_query = "signoz/ClickHouseSQL" if "query" in queries[0] else "signoz/BuilderQuery"
        plugin: Json = {"kind": kind_of_query, "spec": queries[0]}
    else:
        composite = [{"type": "builder_query", "spec": q} for q in queries]
        plugin = {"kind": "signoz/CompositeQuery", "spec": {"queries": composite}}
    return {
        "kind": "Panel",
        "spec": {
            "display": {"name": title, "description": description},
            "plugin": {"kind": kind, "spec": spec},
            "queries": [{"kind": request, "spec": {"plugin": plugin}}],
            "links": [],
        },
    }


def _formatting(unit: str, decimals: int) -> Json:
    return {"unit": unit, "decimalPrecision": str(decimals)}


def series(
    title: str,
    *queries: Json,
    unit: str = "none",
    decimals: int = 2,
    steps: bool = False,
    description: str = "",
    colors: Sequence[str] = (),
    window: str = "global_time",
) -> Json:
    """``colors``: one per query, in order, for the line and its legend (by the legend text);
    ``window``: the panel's own time range (``last_1_day``...) instead of the dashboard's."""
    legend: Json = {"position": "bottom"}
    if colors:
        legends = [q["legend"] for q in queries]
        if len(colors) != len(legends) or not all(legends):
            raise ValueError(f"{title}: one color per named series")
        legend["customColors"] = dict(zip(legends, colors, strict=True))
    spec: Json = {
        "visualization": {"timePreference": window},
        "formatting": _formatting(unit, decimals),
        "legend": legend,
    }
    if steps:  # states and counts change in steps, not in curves
        spec["chartAppearance"] = {"lineInterpolation": "step_after"}
    return _panel(
        title,
        "signoz/TimeSeriesPanel",
        spec,
        queries,
        request="time_series",
        description=description,
    )


def bars(
    title: str, *queries: Json, unit: str = "none", decimals: int = 0, description: str = ""
) -> Json:
    spec = {
        "visualization": {"timePreference": "global_time", "stackedBarChart": True},
        "formatting": _formatting(unit, decimals),
        "legend": {"position": "bottom"},
    }
    return _panel(
        title, "signoz/BarChartPanel", spec, queries, request="time_series", description=description
    )


def number(
    title: str,
    query: Json,
    *,
    unit: str = "none",
    decimals: int = 2,
    warn: float | None = None,
    alert: float | None = None,
    description: str = "",
) -> Json:
    """Single value of the period; ``warn``/``alert``: from what value it turns yellow/red."""
    thresholds = [
        {"value": value, "operator": "above_or_equal", "color": color, "format": "text"}
        for value, color in ((warn, YELLOW), (alert, RED))
        if value is not None
    ]
    spec = {
        "visualization": {"timePreference": "global_time"},
        "formatting": _formatting(unit, decimals),
        "thresholds": thresholds,
    }
    return _panel(
        title, "signoz/NumberPanel", spec, [query], request="scalar", description=description
    )


def listing(title: str, query: Json, fields: Sequence[Json], *, description: str = "") -> Json:
    spec = {"selectFields": list(fields)}
    return _panel(title, "signoz/ListPanel", spec, [query], request="raw", description=description)


def table(title: str, query: Json, *, decimals: int = 2, description: str = "") -> Json:
    spec = {
        "visualization": {"timePreference": "global_time"},
        "formatting": {"decimalPrecision": str(decimals)},
    }
    return _panel(
        title, "signoz/TablePanel", spec, [query], request="scalar", description=description
    )


# ================================================================== dashboards
def cell(panel_key: str, panel: Json, width: int, height: int = 6) -> Cell:
    return panel_key, panel, width, height


def dashboard(
    name: str,
    title: str,
    description: str,
    sections: Sequence[tuple[str, Sequence[Sequence[Cell]]]],
) -> Json:
    """One grid per section (with a title, collapsible); each row is filled from the left."""
    panels: Json = {}
    layouts: list[Json] = []
    for section, lines in sections:
        items: list[Json] = []
        y = 0
        for line in lines:
            x = 0
            for panel_key, panel, width, height in line:
                panels[panel_key] = panel
                ref = {"$ref": f"#/spec/panels/{panel_key}"}
                items.append({"x": x, "y": y, "width": width, "height": height, "content": ref})
                x += width
            y += max(height for _, _, _, height in line)
        display = {"title": section, "collapse": {"open": True}}
        layouts.append({"kind": "Grid", "spec": {"display": display, "items": items}})
    return {
        "schemaVersion": SCHEMA_VERSION,
        "image": "",
        "name": name,
        "generateName": False,
        "tags": TAGS,
        "spec": {
            "display": {"name": title, "description": description},
            "variables": [],
            "panels": panels,
            "layouts": layouts,
            "duration": "6h",
            "refreshInterval": "1m",
        },
    }


REGIME_HELP = (
    "Fechamento do BTC no candle do último ciclo de decisão acima (+) ou abaixo (−) da EMA200, "
    "em %. Abaixo de zero, o filtro de regime (D-016) bloqueia os setups de compra dos perfis "
    'que usam o filtro (regime_filter em "Últimos ciclos de decisão"): esses não abrem '
    "posição até o BTC fechar acima da EMA200. Perfis de família local (D-044) decidem pelos "
    "candles do próprio par e não leem este filtro."
)


def _operation() -> Json:
    profile, scope = key("profile", "attribute"), key("scope", "attribute")
    return dashboard(
        "trade-agent-operacao",
        "Trade Agent · Operação",
        "Patrimônio, resultado, risco e decisões do agente (métricas a cada minuto).",
        [
            (
                "Agora",
                [
                    [
                        cell(
                            "equity-now",
                            number("Patrimônio (USDT)", newest("trade_agent.equity")),
                            2,
                            3,
                        ),
                        cell(
                            "pnl-now",
                            number(
                                "Resultado do dia (USDT)",
                                newest("trade_agent.pnl.daily"),
                            ),
                            2,
                            3,
                        ),
                        cell(
                            "drawdown-now",
                            number(
                                "Drawdown",
                                newest("trade_agent.drawdown"),
                                unit="percent",
                                warn=5,
                                alert=10,
                                description="Queda desde o pico do patrimônio.",
                            ),
                            2,
                            3,
                        ),
                        cell(
                            "exposure-now",
                            number("Exposição (USDT)", newest("trade_agent.exposure")),
                            2,
                            3,
                        ),
                        cell(
                            "positions-now",
                            number(
                                "Posições ativas",
                                newest("trade_agent.positions.active"),
                                decimals=0,
                            ),
                            2,
                            3,
                        ),
                        cell(
                            "risk-now",
                            number(
                                "Pior estado do risco",
                                newest("trade_agent.risk.state", combine="max"),
                                decimals=0,
                                warn=1,
                                alert=2,
                                description="0 operando · 1 pausado · 2 parado · 3 vendendo tudo.",
                            ),
                            2,
                            3,
                        ),
                    ]
                ],
            ),
            (
                "Patrimônio e resultado",
                [
                    [
                        cell(
                            "equity",
                            series(
                                "Patrimônio, abertura do dia e pico (USDT)",
                                metric("trade_agent.equity", legend="patrimônio"),
                                metric(
                                    "trade_agent.equity.day_start",
                                    legend="abertura do dia",
                                    query="B",
                                ),
                                metric("trade_agent.equity.peak", legend="pico", query="C"),
                                colors=(SKY_BLUE, ORANGE, PURPLE),
                            ),
                            6,
                        ),
                        cell(
                            "pnl",
                            series(
                                "Resultado (USDT)",
                                metric("trade_agent.pnl.daily", legend="do dia"),
                                metric("trade_agent.pnl.realized", legend="realizado", query="B"),
                                metric("trade_agent.pnl.unrealized", legend="aberto", query="C"),
                                colors=(SKY_BLUE, ORANGE, PURPLE),
                            ),
                            6,
                        ),
                    ],
                    [
                        cell(
                            "pnl-scope",
                            series(
                                "Ganhos e perdas por escopo (USDT)",
                                metric("trade_agent.pnl.total", by=[scope], legend="{{scope}}"),
                                description=(
                                    "Resultado acumulado de cada escopo desde o início: realizado "
                                    "(posições encerradas) + aberto (a preço de venda). global é "
                                    "o agente todo."
                                ),
                            ),
                            6,
                        ),
                        cell(
                            "pnl-scope-today",
                            series(
                                "Ganhos e perdas por escopo do dia (USDT)",
                                sql(DAILY_SCOPE_PNL, legend="{{scope}}"),
                                window="last_1_day",
                                description=(
                                    "Resultado de cada escopo só no dia corrente, em UTC (o dia "
                                    "do agente, do resultado do dia e do Risk Guard): os ganhos e "
                                    "perdas por escopo a cada minuto menos os da primeira leitura "
                                    "do dia. Zera na virada do dia UTC (21h em Brasília) e não "
                                    "depende do intervalo selecionado (o gráfico mostra sempre as "
                                    "últimas 24 h). Sem leitura no dia (logo após a virada, com o "
                                    "agente parado) fica sem dados; reinícios do agente não zeram "
                                    "o dia."
                                ),
                            ),
                            6,
                        ),
                    ],
                    [
                        cell(
                            "drawdown",
                            series("Drawdown", metric("trade_agent.drawdown"), unit="percent"),
                            4,
                        ),
                        cell(
                            "exposure",
                            series("Exposição (USDT)", metric("trade_agent.exposure")),
                            4,
                        ),
                        cell(
                            "positions",
                            series(
                                "Posições ativas",
                                metric("trade_agent.positions.active"),
                                decimals=0,
                                steps=True,
                            ),
                            4,
                        ),
                    ],
                ],
            ),
            (
                "Ordens",
                [
                    [
                        cell(
                            "latest-orders",
                            table(
                                "Últimas ordens",
                                sql(LATEST_ORDERS),
                                decimals=4,  # the prices of the cheap assets
                                description=LATEST_ORDERS_HELP,
                            ),
                            12,
                            16,
                        )
                    ]
                ],
            ),
            (
                "Regime e setups",
                [
                    [
                        cell(
                            "regime-now",
                            number(
                                "BTC vs EMA200 agora",
                                newest("trade_agent.market.regime"),
                                unit="percent",
                                description=REGIME_HELP,
                            ),
                            2,
                        ),
                        cell(
                            "regime",
                            series(
                                "BTC vs EMA200 (%)",
                                metric(
                                    "trade_agent.market.regime",
                                    by=[key("timeframe", "attribute")],
                                    legend="{{timeframe}}",
                                ),
                                unit="percent",
                                steps=True,
                                description=REGIME_HELP,
                            ),
                            4,
                        ),
                        cell(
                            "setups",
                            bars(
                                "Setups e filtro de ruído (D-039) por perfil",
                                metric(
                                    "trade_agent.decision.setups",
                                    time_agg="increase",
                                    space="sum",
                                    by=[profile],
                                    legend="setups {{profile}}",
                                ),
                                metric(
                                    "trade_agent.decision.stop_noise",
                                    time_agg="increase",
                                    space="sum",
                                    by=[profile],
                                    legend="ruído D-039 {{profile}}",
                                    query="B",
                                ),
                                description=(
                                    "Setups encontrados nos ciclos de decisão e os que só o filtro "
                                    "de stop no ruído (D-039) removeu. Com o regime em baixa não "
                                    "há setup nenhum."
                                ),
                            ),
                            6,
                        ),
                    ]
                ],
            ),
            (
                "Risco e decisões",
                [
                    [
                        cell(
                            "risk-state",
                            series(
                                "Estado do risco por escopo",
                                metric(
                                    "trade_agent.risk.state",
                                    space="max",
                                    by=[scope],
                                    legend="{{scope}}",
                                ),
                                decimals=0,
                                steps=True,
                                description="0 operando · 1 pausado · 2 parado · 3 vendendo tudo.",
                            ),
                            6,
                        ),
                        cell(
                            "state-changes",
                            bars(
                                "Mudanças de estado",
                                metric(
                                    "trade_agent.risk.state_changes",
                                    time_agg="increase",
                                    space="sum",
                                    by=[scope, key("state", "attribute")],
                                    legend="{{scope}} → {{state}}",
                                ),
                            ),
                            6,
                        ),
                    ],
                    [
                        cell(
                            "cycles",
                            bars(
                                "Ciclos de decisão por perfil",
                                metric(
                                    "trade_agent.decision.cycles",
                                    time_agg="increase",
                                    space="sum",
                                    by=[profile],
                                    legend="{{profile}}",
                                ),
                            ),
                            6,
                        ),
                        cell(
                            "entries-exits",
                            bars(
                                "Entradas e saídas por perfil",
                                metric(
                                    "trade_agent.decision.entries",
                                    time_agg="increase",
                                    space="sum",
                                    by=[profile],
                                    legend="entradas {{profile}}",
                                ),
                                metric(
                                    "trade_agent.decision.exits",
                                    time_agg="increase",
                                    space="sum",
                                    by=[profile],
                                    legend="saídas {{profile}}",
                                    query="B",
                                ),
                            ),
                            6,
                        ),
                    ],
                    [
                        cell(
                            "last-cycles",
                            listing(
                                "Últimos ciclos de decisão",
                                rows("logs", where=f"{AGENT_LOGS} AND event = 'decision.cycle'"),
                                [
                                    key("profile", "attribute"),
                                    key("state", "attribute"),
                                    key("evaluated", "attribute"),
                                    key("research", "attribute"),
                                    key("family", "attribute"),
                                    key("regime_filter", "attribute"),
                                ],
                            ),
                            12,
                            7,
                        )
                    ],
                ],
            ),
        ],
    )


def _health() -> Json:
    span_name = key("name", "span")
    return dashboard(
        "trade-agent-saude",
        "Trade Agent · Saúde técnica",
        "Binance, relógio, tarefas de fundo, banco e logs de erro.",
        [
            (
                "Agora",
                [
                    [
                        cell(
                            "errors-now",
                            number(
                                "Falhas na Binance (5 min)",
                                newest("trade_agent.binance.error_rate"),
                                unit="percentunit",
                                warn=0.05,
                                alert=0.2,
                                description="Sem conexão, resultado desconhecido, 5xx, 418 e 429.",
                            ),
                            2,
                            3,
                        ),
                        cell(
                            "weight-now",
                            number(
                                "Peso usado (1 min)",
                                newest("trade_agent.binance.weight_used_1m"),
                                decimals=0,
                                warn=3000,
                                alert=5000,
                                description="Limite da Binance: 6000 por minuto.",
                            ),
                            2,
                            3,
                        ),
                        cell(
                            "clock-now",
                            number(
                                "Desvio do relógio",
                                newest("trade_agent.clock.offset"),
                                unit="ms",
                                decimals=0,
                                warn=500,
                                alert=1000,
                                description="Horário da Binance menos o relógio local.",
                            ),
                            2,
                            3,
                        ),
                        cell(
                            "log-errors-now",
                            number(
                                "Erros nos logs (período)",
                                events("logs", "count()", where=ERRORS),
                                decimals=0,
                                warn=1,
                            ),
                            2,
                            3,
                        ),
                        cell(
                            "job-failures-now",
                            number(
                                "Tarefas com falha (período)",
                                events("traces", "count()", where=f"{JOBS} AND has_error = true"),
                                decimals=0,
                                warn=1,
                            ),
                            2,
                            3,
                        ),
                        cell(
                            "requests-now",
                            number(
                                "Requisições à Binance (período)",
                                events("traces", "count()", where=EXCHANGE),
                                decimals=0,
                            ),
                            2,
                            3,
                        ),
                    ]
                ],
            ),
            (
                "Binance e relógio",
                [
                    [
                        cell(
                            "errors",
                            series(
                                "Falhas na Binance (janela de 5 min)",
                                metric("trade_agent.binance.error_rate"),
                                unit="percentunit",
                            ),
                            4,
                        ),
                        cell(
                            "weight",
                            series(
                                "Peso usado por minuto",
                                metric("trade_agent.binance.weight_used_1m"),
                                decimals=0,
                            ),
                            4,
                        ),
                        cell(
                            "clock",
                            series(
                                "Desvio do relógio",
                                metric("trade_agent.clock.offset"),
                                unit="ms",
                                decimals=0,
                            ),
                            4,
                        ),
                    ],
                    [
                        cell(
                            "endpoint-latency",
                            series(
                                "Latência p95 por endpoint da Binance",
                                events(
                                    "traces",
                                    "p95(duration_nano)",
                                    where=EXCHANGE,
                                    by=[span_name],
                                    legend="{{name}}",
                                    limit=10,
                                ),
                                unit="ns",
                            ),
                            6,
                        ),
                        cell(
                            "http-errors",
                            bars(
                                "Respostas de erro da Binance por status",
                                events(
                                    "traces",
                                    "count()",
                                    where=f"{EXCHANGE} AND http.response.status_code >= 400",
                                    by=[key("http.response.status_code", "attribute")],
                                    legend="HTTP {{http.response.status_code}}",
                                ),
                            ),
                            6,
                        ),
                    ],
                ],
            ),
            (
                "Tarefas e banco",
                [
                    [
                        cell(
                            "job-latency",
                            series(
                                "Duração p95 das tarefas",
                                events(
                                    "traces",
                                    "p95(duration_nano)",
                                    where=JOBS,
                                    by=[span_name],
                                    legend="{{name}}",
                                ),
                                unit="ns",
                            ),
                            6,
                        ),
                        cell(
                            "job-failures",
                            bars(
                                "Falhas por tarefa",
                                events(
                                    "traces",
                                    "count()",
                                    where=f"{JOBS} AND has_error = true",
                                    by=[span_name],
                                    legend="{{name}}",
                                ),
                            ),
                            6,
                        ),
                    ],
                    [
                        cell(
                            "db-latency",
                            series(
                                "Latência p95 do banco por operação",
                                events(
                                    "traces",
                                    "p95(duration_nano)",
                                    where=DATABASE,
                                    by=[span_name],
                                    legend="{{name}}",
                                    limit=10,
                                ),
                                unit="ns",
                            ),
                            6,
                        ),
                        cell(
                            "spans",
                            bars(
                                "Spans por componente",
                                events(
                                    "traces",
                                    "count()",
                                    where="service.name LIKE 'trade-agent.%'",
                                    by=[key("service.name", "resource")],
                                    legend="{{service.name}}",
                                ),
                            ),
                            6,
                        ),
                    ],
                ],
            ),
            (
                "Logs",
                [
                    [
                        cell(
                            "problems",
                            bars(
                                "Avisos e erros por serviço",
                                events(
                                    "logs",
                                    "count()",
                                    where=PROBLEMS,
                                    by=[
                                        key("service.name", "resource"),
                                        key("severity_text", "log"),
                                    ],
                                    legend="{{service.name}} {{severity_text}}",
                                ),
                            ),
                            12,
                        )
                    ],
                    [
                        cell(
                            "agent-problems",
                            listing(
                                "Últimos avisos e erros do agente",
                                rows("logs", where=f"{AGENT_LOGS} AND {PROBLEMS}"),
                                [key("event", "attribute"), key("error", "attribute")],
                            ),
                            12,
                            7,
                        )
                    ],
                ],
            ),
        ],
    )


def _llm() -> Json:
    model, purpose = key("model", "attribute"), key("purpose", "attribute")
    cost_help = (
        "Telemetria de uso observado nas respostas do LLM. Não inclui estimativas de reservas "
        "expiradas nem ajustes contábeis. O painel de custo do Grafana usa llm_usage e inclui "
        "esses lançamentos no dia UTC de origem; os totais podem divergir."
    )
    return dashboard(
        "trade-agent-llm",
        "Trade Agent · LLM",
        "Custo, tokens e latência do analista de mercado. O orçamento diário fica em "
        "config/research.yaml (budget.daily_usd). " + cost_help,
        [
            (
                "Período",
                [
                    [
                        cell(
                            "cost-now",
                            number(
                                "Custo no período (US$)",
                                metric(
                                    "trade_agent.llm.cost",
                                    time_agg="increase",
                                    space="sum",
                                    reduce="sum",
                                ),
                                decimals=4,
                                description=cost_help,
                            ),
                            3,
                            3,
                        ),
                        cell(
                            "tokens-now",
                            number(
                                "Tokens no período",
                                metric(
                                    "trade_agent.llm.tokens",
                                    time_agg="increase",
                                    space="sum",
                                    reduce="sum",
                                ),
                                decimals=0,
                            ),
                            3,
                            3,
                        ),
                        cell(
                            "calls-now",
                            number(
                                "Chamadas no período",
                                events("traces", "count()", where=LLM),
                                decimals=0,
                            ),
                            3,
                            3,
                        ),
                        cell(
                            "latency-now",
                            number(
                                "Latência p95 das chamadas",
                                events("traces", "p95(duration_nano)", where=LLM),
                                unit="ns",
                            ),
                            3,
                            3,
                        ),
                    ]
                ],
            ),
            (
                "Custo e uso",
                [
                    [
                        cell(
                            "cost",
                            bars(
                                "Custo por modelo e finalidade (US$)",
                                metric(
                                    "trade_agent.llm.cost",
                                    time_agg="increase",
                                    space="sum",
                                    by=[model, purpose],
                                    legend="{{model}} · {{purpose}}",
                                ),
                                decimals=4,
                                description=cost_help,
                            ),
                            6,
                        ),
                        cell(
                            "tokens",
                            bars(
                                "Tokens por direção",
                                metric(
                                    "trade_agent.llm.tokens",
                                    time_agg="increase",
                                    space="sum",
                                    by=[key("direction", "attribute")],
                                    legend="{{direction}}",
                                ),
                            ),
                            6,
                        ),
                    ],
                    [
                        cell(
                            "calls",
                            bars(
                                "Chamadas por modelo e finalidade",
                                events(
                                    "traces",
                                    "count()",
                                    where=LLM,
                                    by=[
                                        key("gen_ai.request.model", "attribute"),
                                        key("trade_agent.purpose", "attribute"),
                                    ],
                                    legend="{{gen_ai.request.model}} · {{trade_agent.purpose}}",
                                ),
                            ),
                            6,
                        ),
                        cell(
                            "latency",
                            series(
                                "Latência das chamadas",
                                events("traces", "p50(duration_nano)", where=LLM, legend="p50"),
                                events(
                                    "traces",
                                    "p95(duration_nano)",
                                    where=LLM,
                                    legend="p95",
                                    query="B",
                                ),
                                unit="ns",
                            ),
                            6,
                        ),
                    ],
                    [
                        cell(
                            "llm-calls",
                            listing(
                                "Últimas chamadas ao LLM",
                                rows("traces", where=LLM, limit=30),
                                [
                                    key("name", "span"),
                                    key("duration_nano", "span"),
                                    key("trade_agent.purpose", "attribute"),
                                    key("gen_ai.usage.input_tokens", "attribute"),
                                    key("gen_ai.usage.output_tokens", "attribute"),
                                    key("trade_agent.cost_usd", "attribute"),
                                ],
                            ),
                            12,
                            7,
                        )
                    ],
                ],
            ),
        ],
    )


def _containers() -> Json:
    service = key(COMPOSE_SERVICE)
    legend = "{{" + COMPOSE_SERVICE + "}}"

    def per_service(name: str, *, time_agg: str = "latest") -> Json:
        """One series per compose service; counters (``rate``) add up the interfaces."""
        space = "sum" if time_agg == "rate" else "avg"
        return metric(
            name, time_agg=time_agg, space=space, by=[service], legend=legend, where=CONTAINERS
        )

    return dashboard(
        "trade-agent-conteineres",
        "Trade Agent · Contêineres",
        "CPU, memória, rede e disco de cada contêiner do projeto (docker_stats, a cada 30 s).",
        [
            (
                "Agora",
                [
                    [
                        cell(
                            "cpu-now",
                            number(
                                "CPU de todos os contêineres",
                                metric(
                                    "container.cpu.utilization",
                                    space="sum",
                                    where=CONTAINERS,
                                    reduce="last",
                                ),
                                unit="percent",
                                decimals=1,
                            ),
                            4,
                            3,
                        ),
                        cell(
                            "memory-now",
                            number(
                                "Memória de todos os contêineres",
                                metric(
                                    "container.memory.usage.total",
                                    space="sum",
                                    where=CONTAINERS,
                                    reduce="last",
                                ),
                                unit="bytes",
                                decimals=1,
                            ),
                            4,
                            3,
                        ),
                        cell(
                            "containers-now",
                            number(
                                "Contêineres medidos",
                                metric(
                                    "container.memory.usage.total",
                                    space="count",
                                    where=CONTAINERS,
                                    reduce="last",
                                ),
                                decimals=0,
                            ),
                            4,
                            3,
                        ),
                    ]
                ],
            ),
            (
                "Uso por serviço",
                [
                    [
                        cell(
                            "cpu",
                            series(
                                "CPU por serviço",
                                per_service("container.cpu.utilization"),
                                unit="percent",
                            ),
                            6,
                        ),
                        cell(
                            "memory",
                            series(
                                "Memória por serviço",
                                per_service("container.memory.usage.total"),
                                unit="bytes",
                            ),
                            6,
                        ),
                    ],
                    [
                        cell(
                            "rx",
                            series(
                                "Rede recebida por serviço",
                                per_service("container.network.io.usage.rx_bytes", time_agg="rate"),
                                unit="binBps",
                            ),
                            4,
                        ),
                        cell(
                            "tx",
                            series(
                                "Rede enviada por serviço",
                                per_service("container.network.io.usage.tx_bytes", time_agg="rate"),
                                unit="binBps",
                            ),
                            4,
                        ),
                        cell(
                            "disk",
                            series(
                                "Disco (leitura + escrita) por serviço",
                                metric(
                                    "container.blockio.io_service_bytes_recursive",
                                    time_agg="rate",
                                    space="sum",
                                    by=[service],
                                    legend=legend,
                                    where=f"{CONTAINERS} AND operation IN ('read', 'write')",
                                ),
                                unit="binBps",
                            ),
                            4,
                        ),
                    ],
                    [
                        cell(
                            "memory-limit",
                            series(
                                "Memória em relação ao limite",
                                per_service("container.memory.percent"),
                                unit="percent",
                            ),
                            6,
                        ),
                        cell(
                            "log-volume",
                            bars(
                                "Linhas de log por serviço",
                                events(
                                    "logs",
                                    "count()",
                                    where="service.namespace = 'trade-agent'",
                                    by=[key("service.name", "resource")],
                                    legend="{{service.name}}",
                                ),
                            ),
                            6,
                        ),
                    ],
                ],
            ),
        ],
    )


LEADS = "service.name = 'trade-agent.leads'"
LEAD_REQUESTS = f"{LEADS} AND server.address = 'www.binance.com'"
LEADS_HELP = (
    "Perfis lead_consensus (D-052): seguem lead traders do Copy Trading Spot da Binance (os "
    "melhores, ou os que mais operam nos perfis de teste, D-054 e D-056) e só compram o que "
    "pelo menos min_backers deles compraram e os candles do próprio par confirmam (no de alto "
    "risco, D-056, só o teto do stop). Tamanho, stop e alvo são do perfil: nenhuma operação "
    "é copiada."
)


def lead_profiles(path: Path = CONFIG) -> list[str]:
    """The profiles of ``path`` that follow the lead traders (D-052): the decision metrics carry
    the profile's name, so the dashboard filters by them (generate it again after renaming or
    adding one: the sync test fails until then)."""
    names = sorted(
        name for name, p in load_strategy_config(path).profiles.items() if p.family.needs_leads
    )
    if not names:
        raise ValueError(f"nenhum perfil lead_consensus em {path}")
    return names


def _copy_trading() -> Json:
    profile = key("profile", "attribute")
    mine = "profile IN (" + ", ".join(f"'{name}'" for name in lead_profiles()) + ")"

    def counter(name: str, **kw: Any) -> Json:
        return metric(name, time_agg="increase", space="sum", where=mine, **kw)

    return dashboard(
        "trade-agent-copy-trading",
        "Trade Agent · Copy trading",
        "Lead traders do Copy Trading Spot da Binance seguidos pelos perfis lead_consensus "
        "(D-052): seleção, consenso, decisões, ordens e a fonte de dados.",
        [
            (
                "Agora",
                [
                    [
                        cell(
                            "leads-selected-now",
                            number(
                                "Traders acompanhados",
                                newest("trade_agent.leads.selected", combine="sum"),
                                decimals=0,
                                description=LEADS_HELP,
                            ),
                            2,
                            3,
                        ),
                        cell(
                            "leads-fresh-now",
                            number(
                                "Com leitura recente",
                                newest("trade_agent.leads.fresh", combine="sum"),
                                decimals=0,
                                description=(
                                    "Traders acompanhados cujos trades foram lidos há menos de "
                                    "max_data_age (90 min em lead_consensus_1h e "
                                    "lead_consensus_llm_4h, 45 nos perfis de teste): só esses "
                                    "contam no consenso."
                                ),
                            ),
                            2,
                            3,
                        ),
                        cell(
                            "leads-consensus-now",
                            number(
                                "Ativos com consenso de compra",
                                newest("trade_agent.leads.consensus", combine="sum"),
                                decimals=0,
                            ),
                            2,
                            3,
                        ),
                        cell(
                            "leads-entries-now",
                            number(
                                "Entradas (período)",
                                counter("trade_agent.decision.entries", reduce="sum"),
                                decimals=0,
                            ),
                            2,
                            3,
                        ),
                        cell(
                            "leads-exits-now",
                            number(
                                "Saídas (período)",
                                counter("trade_agent.decision.exits", reduce="sum"),
                                decimals=0,
                            ),
                            2,
                            3,
                        ),
                        cell(
                            "leads-errors-now",
                            number(
                                "Falhas na fonte (período)",
                                metric(
                                    "trade_agent.leads.errors",
                                    time_agg="increase",
                                    space="sum",
                                    reduce="sum",
                                ),
                                decimals=0,
                                warn=1,
                                description=(
                                    "Requisições aos endpoints do site da Binance (não "
                                    "documentados) que falharam ou foram recusadas."
                                ),
                            ),
                            2,
                            3,
                        ),
                    ]
                ],
            ),
            (
                "Traders e consenso",
                [
                    [
                        cell(
                            "leads-followed",
                            series(
                                "Traders acompanhados e com leitura recente",
                                metric(
                                    "trade_agent.leads.selected", space="sum", legend="acompanhados"
                                ),
                                metric(
                                    "trade_agent.leads.fresh",
                                    space="sum",
                                    legend="com leitura recente",
                                    query="B",
                                ),
                                decimals=0,
                                steps=True,
                                colors=(SKY_BLUE, ORANGE),
                                description=(
                                    "Sem leitura recente, o consenso não conta e o perfil não "
                                    "abre entradas."
                                ),
                            ),
                            6,
                        ),
                        cell(
                            "leads-consensus",
                            series(
                                "Ativos com consenso de compra",
                                metric(
                                    "trade_agent.leads.consensus",
                                    space="sum",
                                    by=[profile],
                                    legend="{{profile}}",
                                ),
                                decimals=0,
                                steps=True,
                                description=(
                                    "Ativos que os traders acompanhados compraram (compradores "
                                    "menos vendedores ≥ min_backers) na janela do consenso."
                                ),
                            ),
                            6,
                        ),
                    ],
                    [
                        cell(
                            "leads-cycles",
                            bars(
                                "Ciclos de decisão do copy trading",
                                counter(
                                    "trade_agent.decision.cycles",
                                    by=[profile],
                                    legend="{{profile}}",
                                ),
                            ),
                            6,
                        ),
                        cell(
                            "leads-entries-exits",
                            bars(
                                "Entradas e saídas do copy trading",
                                counter(
                                    "trade_agent.decision.entries",
                                    by=[profile],
                                    legend="entradas {{profile}}",
                                ),
                                counter(
                                    "trade_agent.decision.exits",
                                    by=[profile],
                                    legend="saídas {{profile}}",
                                    query="B",
                                ),
                            ),
                            6,
                        ),
                    ],
                ],
            ),
            (
                "Decisões",
                [
                    [
                        cell(
                            "leads-last-cycles",
                            listing(
                                "Últimos ciclos do copy trading",
                                rows(
                                    "logs",
                                    where=(
                                        f"{AGENT_LOGS} AND event = 'decision.cycle' "
                                        "AND family = 'lead_consensus'"
                                    ),
                                ),
                                [
                                    key("profile", "attribute"),
                                    key("state", "attribute"),
                                    key("leads.status", "attribute"),
                                    key("leads.selected", "attribute"),
                                    key("leads.fresh", "attribute"),
                                    key("setups", "attribute"),
                                ],
                                description=(
                                    "Cada ciclo com a leitura dos traders em que decidiu: o status "
                                    "('ok' ou o motivo de não haver entrada), traders "
                                    "acompanhados e com leitura recente, e os setups confirmados "
                                    "pelos candles. Quem comprou cada ativo está nos atributos "
                                    "leads.assets.* do log."
                                ),
                            ),
                            12,
                            7,
                        )
                    ],
                    [
                        cell(
                            "leads-selections",
                            listing(
                                "Seleções de traders",
                                rows(
                                    "logs",
                                    where=f"{AGENT_LOGS} AND event = 'leads.selected'",
                                    limit=20,
                                ),
                                [
                                    key("profile", "attribute"),
                                    key("pool", "attribute"),
                                    key("examined", "attribute"),
                                ],
                                description=(
                                    "Cada leitura do ranking (a cada 6 h): portfólios lidos e "
                                    "candidatos examinados; os seguidos estão em selected.* e as "
                                    "recusas por critério em rejected.*."
                                ),
                            ),
                            12,
                            5,
                        )
                    ],
                ],
            ),
            (
                "Fonte de dados",
                [
                    [
                        cell(
                            "leads-latency",
                            series(
                                "Latência p95 da fonte",
                                events(
                                    "traces",
                                    "p95(duration_nano)",
                                    where=LEAD_REQUESTS,
                                    by=[key("name", "span")],
                                    legend="{{name}}",
                                ),
                                unit="ns",
                            ),
                            4,
                        ),
                        cell(
                            "leads-http-errors",
                            bars(
                                "Respostas de erro da fonte por status",
                                events(
                                    "traces",
                                    "count()",
                                    where=f"{LEAD_REQUESTS} AND http.response.status_code >= 400",
                                    by=[key("http.response.status_code", "attribute")],
                                    legend="HTTP {{http.response.status_code}}",
                                ),
                                description=(
                                    "403, 418, 429 e 451 suspendem as requisições por backoff "
                                    "(1 h); as demais contam como falha da leitura."
                                ),
                            ),
                            4,
                        ),
                        cell(
                            "leads-warnings",
                            bars(
                                "Avisos da leitura dos traders",
                                events(
                                    "logs",
                                    "count()",
                                    where=f"{AGENT_LOGS} AND event LIKE 'leads.%' AND {PROBLEMS}",
                                    by=[key("event", "attribute")],
                                    legend="{{event}}",
                                ),
                            ),
                            4,
                        ),
                    ]
                ],
            ),
        ],
    )


def build() -> dict[str, Json]:
    boards = [_operation(), _health(), _llm(), _containers(), _copy_trading()]
    return {f"{board['name']}.json": board for board in boards}


def render(board: Json) -> str:
    return json.dumps(board, ensure_ascii=False, indent=2) + "\n"


# ================================================================== SigNoz API
class SigNozSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="TA_SIGNOZ_", env_file=".env", extra="ignore")
    api_key: SecretStr
    url: str = "http://127.0.0.1:8080"


def client(settings: SigNozSettings) -> httpx.Client:
    headers = {"SIGNOZ-API-KEY": settings.api_key.get_secret_value()}
    return httpx.Client(base_url=settings.url, headers=headers, timeout=30)


def _data(response: httpx.Response) -> Any:
    if response.is_error:
        raise RuntimeError(
            f"{response.request.method} {response.request.url.path}: {response.text}"
        )
    body = response.json()
    return body.get("data", body) if isinstance(body, dict) else body


def existing(http: httpx.Client) -> dict[str, str]:
    """``name`` → ``id`` of the dashboards already created."""
    data = _data(http.get("/api/v2/dashboards", params={"limit": 200}))
    listed = data.get("dashboards", []) if isinstance(data, dict) else data
    return {board["name"]: board["id"] for board in listed}


def apply(http: httpx.Client, boards: dict[str, Json]) -> None:
    ids = existing(http)
    for board in boards.values():
        name = board["name"]
        if name in ids:  # the update does not accept generateName
            body = {k: v for k, v in board.items() if k != "generateName"}
            _data(http.put(f"/api/v2/dashboards/{ids[name]}", json=body))
            print(f"atualizado: {name}")
        else:
            created = _data(http.post("/api/v2/dashboards", json=board))
            print(f"criado: {name} ({created.get('id', '?')})")


def _query(panel: Json) -> tuple[str, Json]:
    """The panel's request type and its composite query, as ``/api/v5/query_range`` takes them."""
    (query,) = panel["spec"]["queries"]
    plugin = query["spec"]["plugin"]
    if plugin["kind"] == "signoz/CompositeQuery":
        envelopes = plugin["spec"]["queries"]
    elif plugin["kind"] == "signoz/ClickHouseSQL":
        envelopes = [{"type": "clickhouse_sql", "spec": plugin["spec"]}]
    else:
        envelopes = [{"type": "builder_query", "spec": plugin["spec"]}]
    return query["kind"], {"queries": envelopes}


def _summary(data: Any) -> str:
    """How many series, rows or values the query returned."""
    results = (data.get("data") or {}).get("results") or []
    counts = []
    for result in results:
        if "aggregations" in result:  # time series
            counts.append(sum(len(a.get("series") or []) for a in result["aggregations"] or []))
        elif "rows" in result:  # list
            counts.append(len(result["rows"] or []))
        elif "data" in result:  # scalar
            counts.append(len(result["data"] or []))
    return "+".join(map(str, counts)) or "0"


def check(http: httpx.Client, boards: dict[str, Json], *, hours: float = 24) -> int:
    """Runs every panel query on the recent window; returns how many failed or came back
    empty (empty may just be a lack of events: no state change, no failure)."""
    end = int(time.time() * 1000)
    start = end - int(hours * 3_600_000)
    empty = 0
    for board in boards.values():
        print(f"== {board['spec']['display']['name']}")
        for panel in board["spec"]["panels"].values():
            title = panel["spec"]["display"]["name"]
            request, composite = _query(panel)
            body = {
                "schemaVersion": "v1",
                "start": start,
                "end": end,
                "requestType": request,
                "compositeQuery": composite,
            }
            try:
                found = _summary(_data(http.post("/api/v5/query_range", json=body)))
            except RuntimeError as exc:
                found = f"ERRO {exc}"
            if found.startswith("ERRO") or found.strip("0+") == "":
                empty += 1
            print(f"  {found:>8}  {title}")
    return empty


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--apply", action="store_true", help="cria ou atualiza no SigNoz")
    parser.add_argument("--check", action="store_true", help="roda cada consulta (24 h)")
    args = parser.parse_args(argv)
    boards = build()
    OUTPUT.mkdir(parents=True, exist_ok=True)
    for name, board in boards.items():
        (OUTPUT / name).write_text(render(board), encoding="utf-8", newline="\n")
        print(OUTPUT / name)
    if args.apply or args.check:
        with client(SigNozSettings()) as http:  # the key comes from the .env
            if args.apply:
                apply(http, boards)
            if args.check:
                print(f"consultas com erro ou sem dados: {check(http, boards)}")


if __name__ == "__main__":
    main()
