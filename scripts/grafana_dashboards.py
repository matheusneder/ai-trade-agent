"""Generates the Grafana dashboards (doc 03, §12.1) in ``deploy/grafana/dashboards``.

Dashboards as code: edit here and run ``uv run python -m scripts.grafana_dashboards``.
A test makes sure the versioned JSON files are in sync with this generator and that every
query runs: SQL on the database schema and LogQL on a Loki with the production configuration.

End-to-end smoke tests (``tests/grafana-dashboard-smoke-tests``, see its README.md) open every
dashboard in a real Grafana with synthetic data (``tests/support/grafana_seed.py``) and check
that each panel renders, that the values match the data and that the interactive elements work:

* every change to an existing dashboard requires running them
  (``uv run pytest tests/grafana-dashboard-smoke-tests``) and adjusting them to the change;
* every new chart, metric, indicator or feature comes with more test coverage (and, when it
  reads new data, with that data in the synthetic seed);
* the tests evolve together with the dashboards.
"""

import json
from pathlib import Path
from typing import Any

from trade_agent.strategy.profiles import load_strategy_config

OUTPUT = Path(__file__).resolve().parents[1] / "deploy" / "grafana" / "dashboards"
DATASOURCE = {"type": "grafana-postgresql-datasource", "uid": "trade-agent-pg"}
LOKI = {"type": "loki", "uid": "trade-agent-loki"}
CLOSED = "state = 'closed' AND realized_pnl IS NOT NULL"
LATEST = "id = (SELECT max(id) FROM telemetry_snapshots)"
PROBLEMS = 'level=~"warning|warn|error|critical|fatal"'
# backticks: a raw LogQL string, so a regex such as decision\.cycle needs no escaping
FILTERED = '{service=~"$service", level=~"$level"} |~ `(?i)$busca`'
# The result of each scope since the start of the current UTC day (the agent's day: the day's
# open, pnl.daily and the Risk Guard), whatever the dashboard's time range (no $__timeFilter;
# the panel shows "today so far"): per scope and per snapshot, the result of "Ganhos e perdas
# por escopo" minus the day's first one. ``now()`` appears once, so a test can evaluate the
# query at another instant.
DAILY_SCOPE_PNL = """
WITH bounds AS (
    SELECT date_trunc('day', instant, 'UTC') AS day_start, instant
    FROM (SELECT now() AS instant) AS clock
), today AS (
    SELECT at, 'global' AS escopo, realized_pnl + unrealized_pnl AS pnl
    FROM telemetry_snapshots, bounds WHERE at >= day_start AND at <= instant
    UNION ALL
    SELECT at, key, (value->>'pnl')::numeric
    FROM telemetry_snapshots, bounds, jsonb_each(profiles)
    WHERE at >= day_start AND at <= instant AND value->>'pnl' IS NOT NULL
)
SELECT at AS time, escopo AS metric,
    (pnl - first_value(pnl) OVER (PARTITION BY escopo ORDER BY at))::float AS value
FROM today ORDER BY 1, 2
"""
# One row per position, that is, per set of orders of one operation (the entry, its take-profit
# and stop, the market sell). The trigger only counts once closed: a sell that failed leaves its
# ``exit_reason`` on a position that went back to protected.
LATEST_ORDERS = """
SELECT created_at AS criada_em, closed_at AS vendida_em,
    CASE WHEN state = 'closed' THEN exit_reason END AS gatilho, symbol AS par,
    entry_quote::float AS valor_compra, exit_quote::float AS valor_venda,
    entry_qty::float AS quantidade, realized_pnl::float AS pnl, profile AS perfil,
    entry_price::float AS preco_compra, exit_price::float AS preco_venda
FROM (
    SELECT *, row_number() OVER (ORDER BY created_at DESC, id DESC) AS recency
    FROM positions WHERE state <> 'rejected'
) AS orders
WHERE recency <= 20 OR state <> 'closed'
ORDER BY created_at DESC, id DESC
"""
LATEST_ORDERS_HELP = (
    "As 20 ordens mais recentes e todas as que continuam abertas, uma linha por operação (a "
    "compra, o take profit e o stop loss juntos). Não depende do intervalo selecionado. Ordem "
    "aberta fica sem venda, gatilho e PnL. Entradas que a Binance recusou ou que expiraram sem "
    "comprar não aparecem. Valores totais e preços médios em USDT; o PnL já desconta as taxas."
)
# The 11 columns fit the dashboard's width, whole dates included, and the amounts keep the cents
# (Grafana's own choice is 3 significant digits)
LATEST_ORDERS_FIELDS = {
    "defaults": {"custom": {"minWidth": 80}},
    "overrides": [
        {
            "matcher": {"id": "byRegexp", "options": f"/^({columns})$/"},
            "properties": [{"id": name, "value": value}],
        }
        for columns, name, value in (
            ("criada_em|vendida_em", "custom.width", 160),
            ("valor_compra|preco_compra", "custom.width", 108),
            ("pnl", "custom.width", 66),
            ("valor_compra|valor_venda|pnl", "decimals", 2),
            ("preco_compra|preco_venda", "decimals", 4),
            ("quantidade", "unit", "string"),  # as traded, every decimal
        )
    ],
}
# The market regime that gates the setups of the profiles with the regime filter (D-016), as
# each decision cycle recorded it (D-043); the cycles before D-044 have no family nor filter flag
# (all legacy, with the filter)
WITH_REGIME = "kind = 'decision.cycle' AND jsonb_typeof(payload->'regime') = 'object'"
REGIME_SIDE = "CASE WHEN (payload->'regime'->>'up')::bool THEN 'alta' ELSE 'baixa' END"
REGIME_HELP = (
    "Fechamento do BTC no candle de 4h do último ciclo de decisão, acima (alta) ou abaixo "
    "(baixa) da EMA200, e a distância em %. Em baixa, o filtro de regime (D-016) bloqueia os "
    'setups de compra dos perfis que usam o filtro (coluna usa_filtro em "Setups e filtros por '
    'perfil"): esses não abrem posição até o BTC fechar acima da EMA200. Perfis de família '
    "local (D-044) decidem pelos candles do próprio par e não leem este filtro."
)
SETUPS_HELP = (
    "Por perfil, no período: família de estratégia (D-044), se usa o filtro de regime, ciclos "
    "de decisão, setups encontrados, setups que só o filtro de stop no ruído (D-039) removeu, "
    "padrões que um filtro da família local descartou, entradas abertas e ciclos com o regime "
    "em baixa (sem setup possível quando usa_filtro)."
)
# the family of a profile is its latest cycle's: max() would pick "legacy" over "lead_consensus"
CYCLE_FAMILY = "COALESCE(payload->>'family', 'legacy')"
CYCLE_FILTER = "COALESCE((payload->>'regime_filter')::bool, true)"
DAILY_SCOPE_PNL_HELP = (
    "Resultado de cada escopo só no dia corrente, em UTC (o dia do agente, do PnL do dia e do "
    "Risk Guard): os ganhos e perdas por escopo de cada foto menos os da primeira foto do dia. "
    "Zera na virada do dia UTC (21h em Brasília) e não depende do intervalo selecionado (o "
    "gráfico mostra sempre o dia até agora). "
    "Sem foto no dia (logo após a virada, com o agente parado) fica sem dados; reinícios do "
    "agente não zeram o dia."
)


# The profiles that follow Binance's lead traders (D-052): their positions carry the profile's
# code, so the dashboard filters by the codes of config/profiles.yaml (generate it again after
# renaming or adding one: the sync test fails until then)
CONFIG = Path(__file__).resolve().parents[1] / "config" / "profiles.yaml"
# A decision cycle of a lead_consensus profile: it records what the lead traders did (`leads`)
LEAD_CYCLE = "kind = 'decision.cycle' AND jsonb_typeof(payload->'leads') = 'object'"
LEAD_DECISION = """
COALESCE(
    CASE WHEN e.payload->'opened' @> jsonb_build_array(a.key) THEN 'entrada aberta' END,
    (SELECT x->>1 FROM jsonb_array_elements(e.payload->'exits') x WHERE x->>0 = a.key LIMIT 1),
    (SELECT 'recusada: ' || (x->>1) FROM jsonb_array_elements(e.payload->'rejected') x
        WHERE x->>0 = a.key LIMIT 1),
    (SELECT 'candles recusaram: ' || (x->>1)
        FROM jsonb_array_elements(COALESCE(e.payload->'filtered', '[]'::jsonb)) x
        WHERE x->>0 = a.key LIMIT 1),
    CASE a.value->>'consensus' WHEN 'buy' THEN 'compra sem entrada'
        WHEN 'sell' THEN 'venda sem posição' ELSE 'sem consenso' END
)
"""
"""What the cycle did with each asset the lead traders moved: the entry, the exit, the planner's
or the Risk Guard's refusal, the refusal of the pair's own candles, or nothing to act on."""
LEADS_HELP = (
    "Perfis lead_consensus (D-052): seguem lead traders do Copy Trading Spot da Binance (os "
    "melhores, ou os que mais operam nos perfis de teste, D-054 e D-056) e só compram o que "
    "pelo menos min_backers deles compraram e os candles do próprio par confirmam (no de alto "
    "risco, D-056, só o teto do stop). Tamanho, stop e alvo são do perfil: nenhuma operação "
    "é copiada."
)
DECISIONS_HELP = (
    "Cada ativo que os traders acompanhados movimentaram, em cada ciclo: quem comprou e quem "
    "vendeu (ids dos portfólios), o preço médio que pagaram e o que o ciclo fez. 'candles "
    "recusaram' é o consenso que o agente decidiu não seguir; 'recusada' é a recusa do "
    "planejamento ou do Risk Guard (preço além do que os traders pagaram, vagas, orçamento)."
)


def lead_codes(path: Path = CONFIG) -> list[str]:
    """The codes of the profiles of ``path`` that follow the lead traders (D-052)."""
    codes = sorted(
        p.code for p in load_strategy_config(path).profiles.values() if p.family.needs_leads
    )
    if not codes:
        raise ValueError(f"nenhum perfil lead_consensus em {path}")
    return codes


def latest_selection(path: Path = CONFIG) -> str:
    """Each profile's latest selection of traders, if younger than the profiles'
    ``max_ranking_age``: after it the profile follows nobody (D-052), so the last one of a
    disabled or renamed profile (D-060) stops counting."""
    ages = [
        p.leads.max_ranking_age for p in load_strategy_config(path).profiles.values() if p.leads
    ]
    if not ages:
        raise ValueError(f"nenhum perfil lead_consensus em {path}")
    seconds = int(max(ages).total_seconds())
    return (
        "id IN (SELECT max(id) FROM events WHERE kind = 'leads.selected' "
        f"AND created_at > now() - interval '{seconds} seconds' GROUP BY payload->>'profile')"
    )


def panel(
    title: str,
    sql: str,
    *,
    kind: str = "timeseries",
    fmt: str = "time_series",
    unit: str | None = None,
    w: int = 12,
    h: int = 8,
    description: str | None = None,
) -> dict[str, Any]:
    defaults: dict[str, Any] = {"unit": unit} if unit else {}
    described = {"description": description} if description else {}
    return {
        "type": kind,
        "title": title,
        **described,
        "datasource": DATASOURCE,
        "gridPos": {"w": w, "h": h},
        "targets": [
            {
                "refId": "A",
                "datasource": DATASOURCE,
                "editorMode": "code",
                "rawQuery": True,
                "format": fmt,
                "rawSql": " ".join(sql.split()),
            }
        ],
        "fieldConfig": {"defaults": defaults, "overrides": []},
        "options": {},
    }


def stat(
    title: str,
    sql: str,
    unit: str | None = None,
    w: int = 6,
    *,
    text: bool = False,
    description: str | None = None,
) -> dict[str, Any]:
    """Single-value panel; ``text`` also shows the text columns (the default reduction drops them)."""
    result = panel(
        title, sql, kind="stat", fmt="table", unit=unit, w=w, h=4, description=description
    )
    if text:
        result["options"]["reduceOptions"] = {
            "values": False,
            "calcs": ["lastNotNull"],
            "fields": "/.*/",
        }
    return result


def table(
    title: str, sql: str, w: int = 24, h: int = 9, *, description: str | None = None
) -> dict[str, Any]:
    return panel(title, sql, kind="table", fmt="table", w=w, h=h, description=description)


def today(chart: dict[str, Any]) -> dict[str, Any]:
    """The panel's own time range: the dashboard's UTC day so far ("Today so far")."""
    return chart | {"timeFrom": "now/d"}


def logql(
    title: str,
    expr: str,
    *,
    kind: str = "timeseries",
    instant: bool = False,
    legend: str | None = None,
    w: int = 12,
    h: int = 8,
) -> dict[str, Any]:
    """Panel over Loki: time series, ``stat``/``table`` (instant query) or ``logs``."""
    target: dict[str, Any] = {
        "refId": "A",
        "datasource": LOKI,
        "editorMode": "code",
        "expr": expr,
        "queryType": "instant" if instant else "range",
    }
    if legend:
        target["legendFormat"] = legend
    options: dict[str, Any] = {}
    if kind == "logs":
        options = {
            "showTime": True,
            "wrapLogMessage": True,
            "enableLogDetails": True,
            "sortOrder": "Descending",
            "dedupStrategy": "none",
        }
    return {
        "type": kind,
        "title": title,
        "datasource": LOKI,
        "gridPos": {"w": w, "h": h},
        "targets": [target],
        "fieldConfig": {"defaults": {}, "overrides": []},
        "options": options,
    }


def label_variable(name: str, label: str, all_value: str) -> dict[str, Any]:
    return {
        "name": name,
        "label": label,
        "type": "query",
        "datasource": LOKI,
        "query": f"label_values({name})",
        "refresh": 2,  # when the period changes
        "multi": True,
        "includeAll": True,
        "allValue": all_value,
        "current": {"text": "All", "value": "$__all"},
        "sort": 1,
    }


def dashboard(
    uid: str,
    title: str,
    panels: list[dict[str, Any]],
    *,
    since: str = "now-7d",
    variables: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    x = y = row_h = 0
    for index, p in enumerate(panels, start=1):
        grid = p["gridPos"]
        if x + grid["w"] > 24:
            x, y, row_h = 0, y + row_h, 0
        grid.update({"x": x, "y": y})
        x += grid["w"]
        row_h = max(row_h, grid["h"])
        p["id"] = index
    board: dict[str, Any] = {
        "uid": uid,
        "title": f"Trade Agent — {title}",
        "tags": ["trade-agent"],
        "timezone": "utc",
        "editable": True,
        "refresh": "1m",
        "schemaVersion": 41,
        "version": 1,
        "time": {"from": since, "to": "now"},
        "panels": panels,
    }
    if variables:
        board["templating"] = {"list": variables}
    return board


def build() -> dict[str, dict[str, Any]]:
    overview = dashboard("ta-overview", "Visão geral", [
        stat("Patrimônio", f"SELECT equity::float AS patrimonio FROM telemetry_snapshots WHERE {LATEST}", "currencyUSD", w=5),
        stat("PnL do dia", f"SELECT (equity - day_start_equity)::float AS pnl_dia FROM telemetry_snapshots WHERE {LATEST}", "currencyUSD", w=5),
        stat("Drawdown", f"SELECT drawdown_pct AS drawdown FROM telemetry_snapshots WHERE {LATEST}", "percent", w=5),
        stat("Posições ativas", f"SELECT active_positions AS posicoes, exposure::float AS exposicao FROM telemetry_snapshots WHERE {LATEST}", w=5),
        stat("Filtro de regime (BTC vs EMA200)", f"SELECT {REGIME_SIDE} AS regime, (payload->'regime'->>'distance_pct')::float AS distancia FROM events WHERE {WITH_REGIME} ORDER BY id DESC LIMIT 1", "percent", w=4, text=True, description=REGIME_HELP),
        panel("Patrimônio e pico", "SELECT at AS time, equity::float AS patrimonio, peak_equity::float AS pico FROM telemetry_snapshots WHERE $__timeFilter(at) ORDER BY 1", unit="currencyUSD"),
        panel("Drawdown (%)", "SELECT at AS time, drawdown_pct AS drawdown FROM telemetry_snapshots WHERE $__timeFilter(at) ORDER BY 1", unit="percent"),
        # the result since the start (realized + open) of the whole agent and of each profile
        panel("Ganhos e perdas por escopo (USDT)", "SELECT at AS time, 'global' AS metric, (realized_pnl + unrealized_pnl)::float AS value FROM telemetry_snapshots WHERE $__timeFilter(at) UNION ALL SELECT at AS time, key AS metric, (value->>'pnl')::float AS value FROM telemetry_snapshots, jsonb_each(profiles) WHERE $__timeFilter(at) AND value->>'pnl' IS NOT NULL ORDER BY 1, 2", unit="currencyUSD"),
        today(panel("Ganhos e perdas por escopo do dia (USDT)", DAILY_SCOPE_PNL, unit="currencyUSD", description=DAILY_SCOPE_PNL_HELP)),
        table("Últimas ordens", LATEST_ORDERS, h=14, description=LATEST_ORDERS_HELP) | {"fieldConfig": LATEST_ORDERS_FIELDS},
        table("Estado operacional", f"SELECT key AS escopo, value AS estado FROM telemetry_snapshots, jsonb_each_text(states) WHERE {LATEST} ORDER BY 1", w=8, h=8),
        table("Mudanças de estado (risco)", "SELECT created_at AS time, payload->>'scope' AS escopo, payload->>'state' AS estado, payload->>'reason' AS motivo, payload->>'source' AS origem FROM events WHERE kind = 'risk.state_changed' AND $__timeFilter(created_at) ORDER BY created_at DESC LIMIT 50", w=16, h=8),
        table("Última execução por tarefa", "SELECT kind AS tarefa, max(created_at) AS ultima FROM events WHERE kind IN ('agent.started', 'decision.cycle', 'risk.state_changed') GROUP BY kind ORDER BY 2 DESC", h=6),
    ])  # fmt: skip
    positions = dashboard("ta-positions", "Posições", [
        table("Posições ativas", "SELECT symbol AS ativo, profile AS perfil, state AS estado, entry_price::float AS entrada, protected_qty::float AS quantidade, (policy->>'stop_pct')::float AS stop_pct, (policy->>'take_profit_pct')::float AS tp_pct, (policy->>'take_profit_trailing_bips')::int AS trailing_bips, opened_at AS aberta_em, now() - opened_at AS tempo FROM positions WHERE state NOT IN ('closed', 'rejected') ORDER BY opened_at"),
        panel("PnL não realizado", "SELECT at AS time, unrealized_pnl::float AS nao_realizado FROM telemetry_snapshots WHERE $__timeFilter(at) ORDER BY 1", unit="currencyUSD"),
        panel("Exposição", "SELECT at AS time, exposure::float AS exposicao FROM telemetry_snapshots WHERE $__timeFilter(at) ORDER BY 1", unit="currencyUSD"),
        table("Encerradas no período", f"SELECT closed_at AS time, symbol AS ativo, profile AS perfil, exit_reason AS motivo, entry_price::float AS entrada, exit_price::float AS saida, realized_pnl::float AS pnl FROM positions WHERE {CLOSED} AND $__timeFilter(closed_at) ORDER BY closed_at DESC"),
    ])  # fmt: skip
    performance = dashboard("ta-performance", "Performance", [
        panel("PnL realizado acumulado", f"SELECT closed_at AS time, sum(realized_pnl) OVER (ORDER BY closed_at, id)::float AS pnl_acumulado FROM positions WHERE {CLOSED} AND $__timeFilter(closed_at) ORDER BY 1", unit="currencyUSD", w=24),
        stat("Trades", f"SELECT count(*) AS trades FROM positions WHERE {CLOSED} AND $__timeFilter(closed_at)"),
        stat("Taxa de acerto", f"SELECT coalesce(avg((realized_pnl > 0)::int) * 100, 0)::float AS acerto FROM positions WHERE {CLOSED} AND $__timeFilter(closed_at)", "percent"),
        stat("Profit factor", f"SELECT (sum(realized_pnl) FILTER (WHERE realized_pnl > 0) / nullif(-sum(realized_pnl) FILTER (WHERE realized_pnl < 0), 0))::float AS profit_factor FROM positions WHERE {CLOSED} AND $__timeFilter(closed_at)"),
        stat("Taxas pagas (USDT)", f"SELECT coalesce(sum((fees->>'USDT')::numeric), 0)::float AS taxas FROM positions WHERE {CLOSED} AND $__timeFilter(closed_at)", "currencyUSD"),
        table("Por perfil e ativo", f"SELECT profile AS perfil, symbol AS ativo, count(*) AS trades, sum(realized_pnl)::float AS pnl, (avg((realized_pnl > 0)::int) * 100)::float AS acerto FROM positions WHERE {CLOSED} AND $__timeFilter(closed_at) GROUP BY 1, 2 ORDER BY 4 DESC", w=16),
        table("Motivos de saída", f"SELECT exit_reason AS motivo, count(*) AS trades, sum(realized_pnl)::float AS pnl FROM positions WHERE {CLOSED} AND $__timeFilter(closed_at) GROUP BY 1 ORDER BY 2 DESC", w=8),
    ])  # fmt: skip
    research = dashboard("ta-research", "Decisões e pesquisa", [
        table("Ciclos de decisão", f"SELECT created_at AS time, payload->>'profile' AS perfil, payload->>'state' AS estado, (payload->>'dry_run')::bool AS simulacao, CASE WHEN jsonb_typeof(payload->'regime') = 'object' THEN {REGIME_SIDE} END AS regime, (payload->>'setups')::int AS setups, payload->>'stop_noise' AS ruido_d039, payload->>'research' AS analista, payload->>'opened' AS entradas, payload->>'exits' AS saidas, payload->>'rejected' AS recusas, {CYCLE_FAMILY} AS familia, {CYCLE_FILTER} AS usa_filtro, payload->>'filtered' AS filtrados FROM events WHERE kind = 'decision.cycle' AND $__timeFilter(created_at) ORDER BY created_at DESC LIMIT 200"),
        panel("BTC vs EMA200 (%)", f"SELECT date_trunc('hour', created_at) AS time, max((payload->'regime'->>'distance_pct')::float) AS distancia FROM events WHERE {WITH_REGIME} AND $__timeFilter(created_at) GROUP BY 1 ORDER BY 1", unit="percent", description="Fechamento do BTC no candle de cada ciclo de decisão, acima (+) ou abaixo (−) da EMA200. Abaixo de zero, o filtro de regime (D-016) bloqueia todos os setups de compra."),
        table("Setups e filtros por perfil", f"SELECT payload->>'profile' AS perfil, count(*) AS ciclos, sum((payload->>'setups')::int) AS setups, sum(jsonb_array_length(payload->'stop_noise')) AS ruido_d039, sum(jsonb_array_length(payload->'opened')) AS entradas, count(*) FILTER (WHERE (payload->'regime'->>'up')::bool IS FALSE) AS ciclos_regime_baixa, (array_agg({CYCLE_FAMILY} ORDER BY created_at DESC))[1] AS familia, bool_and({CYCLE_FILTER}) AS usa_filtro, sum(COALESCE(jsonb_array_length(payload->'filtered'), 0)) AS filtrados FROM events WHERE kind = 'decision.cycle' AND payload->'setups' IS NOT NULL AND $__timeFilter(created_at) GROUP BY 1 ORDER BY 1", w=12, h=8, description=SETUPS_HELP),
        table("Viradas de regime", "SELECT created_at AS time, payload->>'timeframe' AS timeframe, CASE WHEN (payload->>'up')::bool THEN 'alta' ELSE 'baixa' END AS regime, CASE WHEN jsonb_typeof(payload->'previous') <> 'boolean' THEN 'primeira leitura' WHEN (payload->>'previous')::bool THEN 'alta' ELSE 'baixa' END AS anterior, (payload->>'close')::float AS btc, (payload->>'ema_slow')::float AS ema200, (payload->>'distance_pct')::float AS distancia FROM events WHERE kind = 'market.regime_changed' AND $__timeFilter(created_at) ORDER BY created_at DESC LIMIT 50", h=7, description="Cada mudança do regime de mercado (BTC acima ou abaixo da EMA200), também enviada ao Telegram. A primeira leitura de cada timeframe só é registrada."),
        table("Última leitura do analista", "SELECT a->>'asset' AS ativo, (a->>'sentiment')::float AS sentimento, (a->>'confidence')::float AS confianca, (a->>'veto')::bool AS veto, a->>'rationale' AS justificativa FROM research_reports r, jsonb_array_elements(r.view->'assets') a WHERE r.id = (SELECT max(id) FROM research_reports WHERE status = 'ok')", w=16),
        stat("Regime do analista e exposição", "SELECT view->>'market_regime' AS regime, (view->>'exposure_multiplier')::float AS exposicao FROM research_reports WHERE id = (SELECT max(id) FROM research_reports WHERE status = 'ok')", w=8, text=True),
        panel("Custo diário do LLM", "SELECT date_trunc('day', at) AS time, sum(cost_usd)::float AS custo FROM llm_usage WHERE $__timeFilter(at) GROUP BY 1 ORDER BY 1", kind="barchart", unit="currencyUSD", description="Contabilidade em llm_usage: inclui estimativas de reservas expiradas e ajustes no dia UTC de origem. O custo no SigNoz usa apenas telemetria de respostas observadas e não inclui esses lançamentos; os totais podem divergir."),
        panel("Ciclos do analista por status", "SELECT date_trunc('day', created_at) AS time, count(*) FILTER (WHERE status = 'ok') AS ok, count(*) FILTER (WHERE status = 'failed') AS falhas FROM research_reports WHERE $__timeFilter(created_at) GROUP BY 1 ORDER BY 1", kind="barchart"),
        table("Notícias coletadas por fonte", "SELECT source AS fonte, count(*) AS noticias, count(*) FILTER (WHERE severity = 'critical') AS criticas FROM news_items WHERE $__timeFilter(published_at) GROUP BY 1 ORDER BY 2 DESC", h=7),
    ])  # fmt: skip
    health = dashboard("ta-health", "Saúde técnica", [
        stat("Segundos desde a última foto", "SELECT coalesce(extract(epoch FROM now() - max(at)), -1)::float AS atraso FROM telemetry_snapshots", "s"),
        stat("Intenções pendentes", "SELECT count(*) AS pendentes FROM intents WHERE status IN ('pending', 'unknown')"),
        stat("Posições sem proteção", "SELECT count(*) AS sem_protecao FROM positions WHERE state = 'unprotected'"),
        stat("Eventos críticos (24h)", "SELECT count(*) AS criticos FROM events WHERE severity = 'critical' AND created_at > now() - interval '24 hours'"),
        panel("Erros de API (%)", "SELECT at AS time, api_error_rate * 100 AS erros FROM telemetry_snapshots WHERE $__timeFilter(at) ORDER BY 1", unit="percent", w=8),
        panel("Peso usado (1 min)", "SELECT at AS time, used_weight_1m AS peso FROM telemetry_snapshots WHERE $__timeFilter(at) ORDER BY 1", w=8),
        panel("Offset de relógio (ms)", "SELECT at AS time, clock_offset_ms AS offset_ms FROM telemetry_snapshots WHERE $__timeFilter(at) ORDER BY 1", unit="ms", w=8),
        table("Eventos altos e críticos", "SELECT created_at AS time, kind AS evento, severity AS severidade, position_id AS posicao, payload::text AS detalhes FROM events WHERE severity IN ('high', 'critical') AND $__timeFilter(created_at) ORDER BY created_at DESC LIMIT 100"),
    ])  # fmt: skip
    lead = "profile IN (" + ", ".join(f"'{code}'" for code in lead_codes()) + ")"
    selection = latest_selection()
    leads = dashboard("ta-leads", "Copy trading", [
        stat("Traders acompanhados", f"SELECT coalesce(sum(jsonb_array_length(payload->'selected')), 0)::int AS traders FROM events WHERE {selection}", description=LEADS_HELP),
        stat("Última leitura dos traders", f"SELECT payload->'leads'->>'status' AS status, (payload->'leads'->>'fresh')::int AS com_leitura FROM events WHERE {LEAD_CYCLE} ORDER BY id DESC LIMIT 1", text=True, description="Status da leitura que o último ciclo usou ('ok' ou o motivo de não haver entrada) e quantos traders acompanhados tinham leitura recente."),
        stat("Posições abertas (copy trading)", f"SELECT count(*) AS posicoes, coalesce(sum(entry_quote), 0)::float AS custo FROM positions WHERE state NOT IN ('closed', 'rejected') AND {lead}"),
        stat("Resultado realizado (período)", f"SELECT coalesce(sum(realized_pnl), 0)::float AS pnl FROM positions WHERE {CLOSED} AND {lead} AND $__timeFilter(closed_at)", "currencyUSD"),
        table("Traders acompanhados agora", f"SELECT e.payload->>'profile' AS perfil, t->>'nickname' AS trader, t->>'id' AS portfolio, (t->>'score')::float AS nota, (t->>'roi_pct')::float AS roi_pct, (t->>'mdd_pct')::float AS drawdown_pct, (t->>'sharpe')::float AS sharpe, (t->>'positive_weeks')::float * 100 AS semanas_positivas_pct, (t->>'recent_gain_pct')::float AS ganho_30d_pct, (t->>'trades_per_day')::float AS operacoes_dia, (t->>'balance')::float AS saldo_proprio, (t->>'trading_days')::int AS dias FROM events e, jsonb_array_elements(e.payload->'selected') t WHERE e.{selection} ORDER BY 1, 4 DESC, 2", w=16, h=8, description="A última seleção de cada perfil, se mais nova que max_ranking_age (mais velha, o perfil não segue ninguém): nota (0 a 1), ROI e drawdown dos 90 dias do ranking, Sharpe, semanas positivas e ganho dos últimos 30 dias da curva de PnL, operações por dia (das mais recentes até agora; os perfis de teste seguem os que mais operam, D-054 e D-056) e o dinheiro do próprio trader no portfólio (USDT)."),
        table("Fonte de copy trading", "SELECT created_at AS time, payload->>'profile' AS perfil, CASE kind WHEN 'leads.source_unavailable' THEN 'indisponível' ELSE 'voltou a responder' END AS fonte FROM events WHERE kind IN ('leads.source_unavailable', 'leads.source_recovered') AND $__timeFilter(created_at) ORDER BY created_at DESC LIMIT 50", w=8, h=8, description="Leituras em que todas as requisições à fonte (endpoints do site da Binance, não documentados) falharam, e a volta. Sem leitura recente, o perfil não abre entradas."),
        panel("Consenso dos traders por ciclo", f"SELECT e.created_at AS time, count(a.key) FILTER (WHERE a.value->>'consensus' = 'buy') AS compra, count(a.key) FILTER (WHERE a.value->>'consensus' = 'sell') AS venda, count(a.key) FILTER (WHERE jsonb_typeof(a.value->'consensus') = 'null') AS sem_consenso FROM events e LEFT JOIN LATERAL jsonb_each(e.payload->'leads'->'assets') a ON true WHERE e.{LEAD_CYCLE} AND $__timeFilter(e.created_at) GROUP BY e.id, e.created_at ORDER BY 1", description="Ativos com consenso de compra (compradores menos vendedores ≥ min_backers), de venda, e movimentados sem consenso, a cada ciclo."),
        panel("Leitura dos traders por ciclo", f"SELECT date_trunc('day', created_at) AS time, count(*) FILTER (WHERE payload->'leads'->>'status' = 'ok') AS com_leitura, count(*) FILTER (WHERE payload->'leads'->>'status' <> 'ok') AS sem_leitura FROM events WHERE {LEAD_CYCLE} AND $__timeFilter(created_at) GROUP BY 1 ORDER BY 1", kind="barchart", description="Ciclos que decidiram com a leitura dos traders e ciclos sem ela (ranking vencido, nenhum trader selecionado ou fonte sem dados recentes): esses não abrem entradas."),
        table("Decisões por ativo", f"SELECT e.created_at AS time, e.payload->>'profile' AS perfil, e.payload->>'state' AS estado, a.key AS ativo, COALESCE(a.value->>'consensus', 'nenhum') AS consenso, jsonb_array_length(a.value->'buyers') AS compradores, jsonb_array_length(a.value->'sellers') AS vendedores, (a.value->>'avg_buy_price')::float AS preco_traders, {LEAD_DECISION} AS decisao, array_to_string(ARRAY(SELECT jsonb_array_elements_text(a.value->'buyers')), ', ') AS compraram, array_to_string(ARRAY(SELECT jsonb_array_elements_text(a.value->'sellers')), ', ') AS venderam FROM events e, jsonb_each(e.payload->'leads'->'assets') a WHERE e.{LEAD_CYCLE} AND $__timeFilter(e.created_at) ORDER BY e.created_at DESC, a.key LIMIT 500", h=10, description=DECISIONS_HELP),
        table("Ordens e trades do copy trading", f"SELECT COALESCE(opened_at, created_at) AS time, symbol AS ativo, profile AS perfil, state AS estado, entry_price::float AS entrada, exit_price::float AS saida, (policy->>'stop_pct')::float AS stop_pct, (policy->>'take_profit_pct')::float AS alvo_pct, entry_quote::float AS custo, realized_pnl::float AS pnl, exit_reason AS motivo, closed_at AS encerrada_em FROM positions WHERE {lead} AND (state NOT IN ('closed', 'rejected') OR $__timeFilter(updated_at)) ORDER BY 1 DESC LIMIT 200", description="Posições dos perfis lead_consensus: as abertas e as que mudaram no período (encerradas e entradas FOK não executadas)."),
        table("Seleções de traders", "SELECT created_at AS time, payload->>'profile' AS perfil, (payload->>'pool')::int AS ranking, (payload->>'examined')::int AS examinados, jsonb_array_length(payload->'selected') AS seguidos, (SELECT string_agg(r.key || ': ' || r.value, ', ' ORDER BY r.value::int DESC, r.key) FROM jsonb_each_text(payload->'rejected') r) AS recusas FROM events WHERE kind = 'leads.selected' AND $__timeFilter(created_at) ORDER BY created_at DESC LIMIT 50", h=7, description="Cada leitura do ranking (a cada 6 h): portfólios lidos, candidatos examinados, traders seguidos e quantos portfólios cada critério recusou."),
    ])  # fmt: skip
    search = {"name": "busca", "label": "Busca (regex)", "type": "textbox", "query": "", "current": {"text": "", "value": ""}}  # fmt: skip
    logs = dashboard("ta-logs", "Logs", [
        logql("Erros (24h)", 'sum(count_over_time({service=~"$service", level=~"error|critical|fatal"}[24h]))', kind="stat", instant=True, w=8, h=4),
        logql("Avisos (24h)", 'sum(count_over_time({service=~"$service", level=~"warning|warn"}[24h]))', kind="stat", instant=True, w=8, h=4),
        logql("Tracebacks do agente (24h)", 'sum(count_over_time({service="agent"} |~ "^Traceback" [24h]))', kind="stat", instant=True, w=8, h=4),
        logql("Linhas por nível", f"sum by (level) (count_over_time({FILTERED} [$__auto]))", legend="{{level}}"),
        logql("Avisos e erros por serviço", f'sum by (service) (count_over_time({{service=~"$service", {PROBLEMS}}} [$__auto]))', legend="{{service}}"),
        logql("Eventos do agente (período)", 'topk(15, sum by (event) (count_over_time({service="agent", level=~"$level"} | event != "" [$__range])))', kind="table", instant=True, w=8, h=12),
        logql("Avisos, erros e tracebacks", f'{{service=~"$service", {PROBLEMS}}}', kind="logs", w=16, h=12),
        logql("Logs", FILTERED, kind="logs", w=24, h=18),
    ], since="now-6h", variables=[
        label_variable("service", "Serviço", ".+"),
        label_variable("level", "Nível", ".*"),  # ".*" includes lines without a level
        search,
    ])  # fmt: skip
    return {
        "overview.json": overview,
        "positions.json": positions,
        "performance.json": performance,
        "research.json": research,
        "health.json": health,
        "logs.json": logs,
        "leads.json": leads,
    }


def render(board: dict[str, Any]) -> str:
    return json.dumps(board, indent=2, ensure_ascii=False) + "\n"


def main() -> None:
    OUTPUT.mkdir(parents=True, exist_ok=True)
    for name, board in build().items():
        (OUTPUT / name).write_text(render(board), encoding="utf-8", newline="\n")
        print(f"{OUTPUT / name}")


if __name__ == "__main__":
    main()
