# 03 — Architecture: a lean core with native protection on Binance

> How the agent is built and why. The values in force live in the `config/` files, which are the source of truth; the numbers quoted here are examples. They are not investment advice.

**Why this architecture:** none of the mature frameworks evaluated (Freqtrade, Hummingbot, OctoBot) uses Binance's native *order lists* to keep the position protected with the bot turned off. Freqtrade only leaves a fixed stop on the exchange, without a take-profit, and Hummingbot's executors monitor the barriers inside the process. That is why the core is in-house and small: every position is born as an OPOCO, with the trailing take-profit and the stop on Binance's server (doc 01, §2). With what is critical kept on the exchange, recovering from a crash means reconciling and moving on. Freqtrade remains the offline backtesting lab for the same signals.

## 1. Design principles

1. **Binance keeps the protection.** Every position is born protected by a native *order list* (OPOCO). The agent can crash at any moment without leaving a position exposed.
2. **The LLM analyzes; the code decides and executes.** The LLM produces structured data (scores, vetoes, risks). It **can veto or reduce risk, never increase it**. The LLM has no access to the order API or to the keys.
3. **Deterministic critical path.** Risk Guard, position sizing and order building are pure, testable code.
4. **The exchange is the source of truth.** The local database keeps **intents** (what was attempted), the **journal** (what happened) and the **context** (why it was done). Reconciliation resolves mismatches.
5. **Idempotency everywhere.** Order IDs derive from the decision, recorded before sending. An uncertain outcome leads to a lookup by ID, never to a blind resend.
6. **Configuration as code.** Profiles, stop conditions and the analyst live in versioned YAML validated by schema. Telegram's `/config` shows the *hash* of the configuration in use.
7. **Fewer pieces on the critical path.** The core is a Python process and PostgreSQL. Observability (Grafana, Loki, Jaeger, SigNoz) runs in separate containers: with any of them down, the agent keeps trading.

## 2. Container view

```mermaid
flowchart TB
  subgraph EXT["External services"]
    BIN[(Binance Spot<br/>REST · WS API)]
    CL[Claude API<br/>web_search / web_fetch]
    SRC["RSS · Fear & Greed · Binance announcements and<br/>delistings · public Futures · Spot Copy Trading ranking"]
    TGAPI[Telegram Bot API]
    HC[Healthchecks.io<br/>optional]
  end

  subgraph HOST["Docker Compose (deploy/docker-compose.yml)"]
    AG["agent<br/>(Python 3.15)"]
    PG[(postgres)]
    GF[grafana]
    LK[loki]
    AL[alloy]
    DP[docker-proxy<br/>read-only]
    JG[jaeger]
    CM[container-metrics]
    SZ["SigNoz<br/>(signoz, ingester, ClickHouse...)"]
  end

  OP((Operator))

  AG <-->|orders, data, user data stream| BIN
  AG <-->|analyst| CL
  AG -->|collection| SRC
  AG <-->|alerts and commands| TGAPI
  AG -->|ping 1/min| HC
  AG <--> PG
  AG -->|OTLP traces| JG
  AG -->|OTLP traces and metrics| SZ
  AL -->|container logs| DP
  CM -->|docker_stats| DP
  AL --> LK
  AL -->|OTLP copy of the logs| SZ
  CM -->|metrics| SZ
  GF -->|SQL| PG
  GF --> LK
  GF --> JG
  GF -->|3 alert rules| TGAPI
  OP <--> TGAPI
  OP -->|127.0.0.1, SSH or Cloudflare tunnel| GF
  OP -->|127.0.0.1, SSH or Cloudflare tunnel| SZ
  HC -->|agent stopped| OP
```

## 3. Technology stack

| Concern | Component | Why |
|---------|-----------|-----|
| Language | **Python 3.15** (compatible with ≥ 3.12), `uv`, `ruff`, `mypy`, `pytest` | Quant ecosystem and official SDKs (D-002) |
| Core | **`asyncio`**, with periodic tasks, candle-close *jobs* and supervised services in `runtime.py` | WebSocket, Telegram, HTTP and scheduling in a single process, without a scheduling library (D-003) |
| Binance API | **Thin in-house client** over `httpx` (REST) and `websockets` (WebSocket API), with Ed25519/HMAC signing through `cryptography` | `Decimal` end to end (no `float`), errors mapped by semantics (rejected × unknown status), weight headers, an order-sending lock, 100% testable with `respx` (D-001) |
| Indicators | **TA-Lib** + pandas | Market standard and mature (D-015) |
| LLM | **`anthropic` SDK**: `claude-opus-5` for the reading and `claude-sonnet-5` for the triage (`config/research.yaml`) | *Structured outputs*, server-side web search and *prompt caching* (D-019) |
| News collection | `feedparser` + `httpx` | RSS and simple APIs |
| Configuration | **pydantic-settings** (`.env`, `TA_` prefix) + YAML validated by pydantic | Strong validation of profiles and limits |
| Persistence | **PostgreSQL 18** + SQLAlchemy 2 (asyncpg) + Alembic | Reliable, with concurrent access by Grafana and versioned migrations (D-008) |
| Logs | `structlog` in JSON, with the `trace_id` on every line | Structured logs linked to the traces |
| Traces and metrics | **OpenTelemetry** (OTLP/HTTP) to Jaeger and SigNoz | Each component is a service; agent metrics every minute (§12.1) |
| Alerts and commands | **Thin in-house client** for the Telegram Bot API, over `httpx` | Push on the phone and a remote *kill switch* (D-022) |
| Dashboards and metric alerts | **Grafana 12.4** (Postgres, Loki and Jaeger; Telegram *contact point*) | Business metrics are low frequency and already in the database |
| Centralized logs | **Loki**, collected by **Grafana Alloy** | Logs of every container for 30 days |
| Traces | **Jaeger** (7 days on disk) | Dependency graph between the components |
| Parallel observability | **SigNoz** (ClickHouse) | Traces, logs and metrics in one place, for comparison (§12.1) |
| External heartbeat | **Healthchecks.io**, optional (`TA_HEALTHCHECK_URL`) | Detects the agent or the machine being down, something internal monitoring cannot do |
| Backtesting lab (offline) | **Freqtrade** through Docker (backtesting and *hyperopt*) | Reuses a mature backtester. The "shell" strategy imports the `signals` package (D-014) |
| Deployment | **Docker Compose** | Simple and reproducible |

**Deliberately left out:** Redis, a message broker, Prometheus, Kubernetes, LangGraph/CrewAI, a vector database. Each would add operations without solving a problem the design has.

## 4. Code structure

```text
src/trade_agent/
  cli.py                  # trade-agent command: run, queries, manual orders, research
  app.py                  # builds the agent: API, database, risk, decision, analyst, Telegram
  runtime.py              # exclusive lock, migrations, recovery, tasks and services
  tracing.py, metrics.py  # OpenTelemetry: spans per component and agent metrics
  log.py                  # structlog in JSON, secrets masked
  config/                 # settings from the .env (pydantic-settings)
  exchange/               # in-house client (REST + WS API): signing, filters, rounding,
                          #   weight, clock, user data stream, environments (testnet/demo/prod)
  market/                 # candles and the universe with tiers
  signals/                # PURE FUNCTIONS: technical features, score and setups (also used in the lab)
  research/               # news and metrics collection, triage and the LLM analyst (MarketView)
  leads/                  # lead traders of Binance Spot Copy Trading: public source, ranking,
                          #   consensus and the tracker that keeps them fresh (D-052)
  strategy/               # profiles (YAML), portfolio and sizing, exits and break-even
  decision/               # decision cycle per profile, the candle-close schedule and the A/B tape
  risk/                   # stop conditions, states, equity monitor, pre-trade
  execution/              # IDs, OPOCO/OCO building, idempotent gateway, position service
  reconcile/              # assessment of each position against the exchange and reconciliation
  persistence/            # SQLAlchemy models, repositories, Alembic migrations
  notify/                 # Telegram: client, alerts, commands and /status
  telemetry/              # telemetry snapshots in Postgres and the heartbeat
lab/
  walk_forward.py         # per-window backtests in Freqtrade (Docker), with hyperopt in training
  freqtrade/              # docker-compose and the "shell" strategy that imports trade_agent.signals
scripts/                  # spike_opoco.py, grafana_dashboards.py, signoz_dashboards.py, tape_export.py
evals/analyst/            # labeled cases to evaluate the analyst (D-021)
config/
  profiles.yaml           # profiles (§8)
  stop_conditions.yaml    # stop conditions and pre-trade (§10)
  research.yaml           # models, budget, sources and rules of the analyst (§7)
deploy/
  docker-compose.yml      # includes stack.yml with the root .env
  stack.yml               # services (§14)
  grafana/, loki/, alloy/, jaeger/, otelcol/, docker-proxy/, postgres/, signoz/
```

## 5. Jobs and cadence

| Job | Frequency | Role |
|-----|-----------|------|
| `user_data_stream` | continuous | Order and balance events over the WebSocket API (`userDataStream.subscribe.signature`); reconnects on `serverShutdown`. Each event triggers the sync of the affected position (D-011) |
| `check_risk` | 1 min | Agent equity (capital + realized + open PnL), BTC 1h, USDT peg, Fear & Greed, API errors → stop conditions → `pause`/`halt`/`flatten`. The same reading produces the metrics and, every 5 min, the telemetry snapshot |
| `heartbeat` | 1 min | External ping, only with `TA_HEALTHCHECK_URL` set |
| `reconcile` | 5 min + on every stream reconnection | Compares database × Binance and fixes it |
| `sync_time` | 10 min | Offset of the local clock to Binance's (three samples) |
| `ingest` | 15 min | RSS, Binance announcements, Fear & Greed, *funding*/OI |
| `track_leads_<profile>` | `leads.poll_interval` (15 min in `copy_trade_15m`, D-054, the only enabled `lead_consensus` profile since D-061; 1 h in `lead_consensus_1h`, D-055), only with an enabled `lead_consensus` profile | The followed lead traders' most recent trades; every `ranking_interval` (6 h) the ranking is read and the traders are chosen again (§6.4, D-052). The decision cycle never waits for it: it reads the tracker's memory |
| `universe_refresh` | on every `decision_cycle` (5 min cache, shared by the profiles of the same close) | Universe filters and *tiers* (D-027) |
| `research_cycle` | inside the `decision_cycle` of a profile with the analyst on (none since D-061), only with setups or positions; one per candle close for the profiles of the same timeframe (D-032) | LLM analyst → `MarketView` (without candidates, the last valid reading holds) |
| `decision_cycle` | the profile's candle close + 20 s (e.g. 4h), or every `cycle` + 20 s for a `lead_consensus` profile whose `cycle` is shorter than its timeframe (on the last closed candle, D-053; none today, D-055); closes missed in a host sleep become one late cycle after it wakes, with exits and no entries (D-051) | Signals → analyst → rule-based exits and *break-even* → entries (pre-trade checks) → OPOCO. With `TA_TRADING_ENABLED=false`, it runs in **simulation** (D-023) |
| `watch_break_even` | 1 min, only with a profile that has `break_even_intrabar` | The *break-even* of the protected positions between the candle closes, on the bid (D-047); each position's stop moves once |
| `record_quotes` | 1 min, unless `TA_TAPE_ENABLED=false` | The A/B tape's quotes: bid/ask of its watch-list in `tape_quotes`, from one `book_tickers()` (weight 4; none with an empty watch-list), and the prune of the quotes past their retention once per UTC day (D-050) |
| `telegram` | continuous (*long polling*) | Operator commands (§12.3, D-022) |

The periodic tasks already run at startup, after the initial reconciliation. There is no automatic daily report yet. The daily backup runs outside the agent, as a systemd timer on the VM (runbook, §4).

If the process restarts in the middle of a `decision_cycle`, the cycle can be redone safely: the already recorded intents and the deterministic IDs prevent duplicate orders, and an asset with an active position does not get a new entry (the "one asset at a time" rule and the pre-trade checks).

The profiles that close a candle together (today both, on 4h) run the cycle at the same time, but buy one at a time, with the positions read again at the time of the purchase (D-029).

On stop (SIGTERM), the agent finishes the task in progress and records `agent.stopped`. The wait for Telegram messages (*long polling*, up to 30 s) is interrupted right away, and compose gives the agent 30 s (`stop_grace_period`; in Kubernetes, `terminationGracePeriodSeconds`), enough for a news collection. A `decision_cycle` in progress takes minutes and is interrupted: at startup, the reconciliation restores the state (paragraph above).

## 6. Decision cycle

```mermaid
sequenceDiagram
  autonumber
  participant S as Scheduler
  participant U as Universe/Market
  participant T as TA signals
  participant R as LLM analyst
  participant E as Strategy (profile)
  participant G as Risk Guard
  participant X as Execution
  participant B as Binance
  participant D as Postgres

  S->>U: candle close (profile P) + 20 s
  U->>B: exchangeInfo / 24h tickers / best bid/ask / delistings
  U->>T: the profile's universe (allowed tiers)
  T->>B: closed klines
  T-->>E: TA score, setup, suggested stop (ATR)
  E->>R: candidates with a setup and open positions
  R-->>E: the cycle's MarketView, or the last valid one (no candidates)
  E->>B: best bid/ask of every symbol (one request)
  E->>D: A/B tape: the priced candidates and the exposure, whatever the state
  E->>E: final score, ranking, selection, size
  E->>G: order proposals
  G->>G: circuit breakers, limits, filters, R:R, slippage
  G-->>X: approved orders
  X->>D: records the INTENT (PENDING, deterministic clientIds)
  X->>B: POST orderList/opoco
  B-->>X: response (or timeout)
  X->>D: updates intent/position
  B-->>X: events (fill, OCO armed) through the user data stream
```

**A/B tape (D-050):** after the analyst's reading, the cycle prices every candidate from one `book_tickers()` and writes a `tape_decisions` row with exactly what the entry planner receives. In `paused`, `halted` and `flattening` no entry goes out, but the row is still written, because the accounts of `lab.paper` apply their own risk checks: that is the one request of weight 4 those cycles now make, and a failure to read it costs them nothing else. With entries allowed, the books are still read inside the entry lock, so a purchase never prices on a stale book. A failure to write the tape logs `decision.tape_failed`, and the cycle goes on to its entries.

### 6.1 Universe

The universe is built every cycle, with the volume ranking of the moment (D-027):

1. `exchangeInfo`: `status = TRADING`, USDT quote asset and the `ocoAllowed`, `otoAllowed`, `opoAllowed` and `allowTrailingStop` flags.
2. Exclusions: stablecoins and fiat-pegged assets, leveraged tokens (a listed asset followed by UP, DOWN, BULL or BEAR, such as `BTCUP`, so `JUP` and `SYRUP` are not) and pairs in `delist-schedule` (production only: Testnet and Demo do not have the route).
3. Liquidity: 24h volume of at least US$ 5 million and a spread of up to 20 bps.
4. History: at least 30 days of candles.
5. *Tiers* by USDT volume on Binance itself (D-013): `core` (BTC and ETH), `large` (ranks 1 to 20, excluding *core*), `mid` (21 to 60) and `small` (the rest). Each profile defines which *tiers* it may use and with what weight.

### 6.2 Technical signals (`signals/`, pure functions)

- **Features:** trend (EMA 50/200, ADX), momentum (RSI, MACD histogram, ROC), volatility (ATR%, Bollinger width), volume (relative volume, OBV slope), relative strength against BTC and BTC's regime (above or below its own EMA 200).
- **History:** the features are computed on the last **999 closed candles** of each asset and of BTC (`FeatureParams.history`, one klines request), and the lab loads the same 999 candles before each window. TA-Lib starts the EMA 200 from an SMA, and with fewer candles that seed still drives the trend and regime checks (D-040).
- **Score** ∈ [-1, 1], a sum of auditable components: trend (±0.35), momentum (±0.20), ADX strength (±0.15), relative strength (±0.20), volume (±0.10) and stretched RSI (−0.15).
- **Setups**, both **with the trend** (fast EMA > slow and price above the slow one) and only with the **market regime up** (D-016):
  - `trend_pullback`: ADX ≥ `adx_min`, previous RSI ≤ `rsi_pullback_max` and rising, on an up candle;
  - `breakout`: close above the high of the previous candles, with relative volume ≥ `vol_rel_min`;
  - with `min_stop_atr`, neither setup fires when the stop capped at `max_pct` is narrower than that many ATRs: on a volatile asset it would sit inside the noise (D-039).
- **Output:** `Signal(score, setup, stop_pct, atr_pct, close, stop_noise_setup)`, read on the last closed candle. The suggested stop is `atr_mult × ATR%`, capped by the profile's `max_pct`. `stop_noise_setup` is the setup that only `min_stop_atr` removed. The cycle also reads the regime itself (`market_regime`: BTC's close, its EMA 200 and the distance in %) and records both, so a cycle without setups says why (D-043).
- The same code runs **in the agent** and **in the Freqtrade lab**: the "shell" strategy imports `trade_agent.signals`. The parameters come from *hyperopt* in *walk-forward* (D-017), never from trial and error in production.
- **Strategy families (D-044):** each profile names its family (`family`, default `legacy`: everything above). The pair-local families (`signals/local.py`: `pair_pullback_rsi`, `pair_volatility_breakout`, `pair_range_reversion`) read only the pair's own candles, with extra columns (EMA 20, the full Bollinger bands, the true range) that leave the legacy ones untouched. Their score is the legacy one without the relative strength (`local_score`), for ranking only. Each setup brings a structural stop (at least `protection.stop.atr_mult` ATRs, discarded beyond `max_pct`, never tightened to fit). Depending on the family it also brings a fixed target (`target_pct`), a price cap (`max_entry_price`), the broken level (`level`), a technical exit (`exit_signal`) and the reason a filter discarded the pattern (`filtered`). The benchmark's trajectory, its side of the EMA 200 or its absence cannot change any of them (tests in `tests/unit/signals/test_local.py`), and the engine goes on without the benchmark for these profiles. Their risk budget (`risk`) runs in the production Risk Guard as in the lab (§10.3); `config/profiles.yaml` carries them enabled (D-046), since D-052 with 10% of the capital for `pair_pullback_1h` and 5% for each of the other two.
- **Lead traders' consensus (D-052):** the `lead_consensus` family is a pair-local one whose setup also needs something the candles do not have, a buy consensus of the followed lead traders (§6.4).

### 6.3 Blending, selection and sizing

- Strict TA-first policy (D-037): `blend = (1 − w_llm) · TA_score + w_llm · (sentiment · confidence)`, then `final_score = min(TA_score, blend)`, with `w_llm` (`llm.weight`) set per profile. The entry threshold applies to this capped score, so an LLM opinion cannot make a technically ineligible setup eligible. Without a qualified reading, only the technical score counts, subject to the profile's failure/exposure policy. Setting `llm.enabled: false` also disables research, opinions and LLM exposure reductions for that profile; setting only `weight: 0` still permits vetoes and exposure reductions.
- An LLM **veto** excludes the asset. If there is an open position in it, it triggers an exit.
- **Validation mode** (`llm.validation`, D-059). `filter`, the default, is everything above: the analyst only restricts, and an asset it says nothing about is neutral. `approval` adds one requirement: an entry needs the analyst's explicit opinion on the asset, not negative and with at least `llm.min_confidence` (refusal `sem aprovação do analista`, no analyst approval, recorded ahead of the blended score, which a strong dislike also takes under `min_score`; with zero exposure the reason is `exposição zero`, and a held asset is not put up for approval). The profile's candidates with a setup go to the analyst marked `APROVAÇÃO EXIGIDA` (approval required); the web step is told to leave none of them unverified, and the *prompt* (v2) asks for an opinion on each: a confidence of 0.6 or more when the news and the web research cover the asset and show nothing against it, below 0.5 when it lacks the information to judge, and a negative sentiment under a `risk_off` regime. So without a reading, or without web findings on the asset, the profile does not enter. The exits do not change (only a veto closes a position), and the LLM still cannot create an entry. The profiles of a close share the research (D-032) and therefore the opinion: on an asset that is also the candidate of a `filter` profile, the requested opinion enters that profile's blend like any other.
- **Regime:** the LLM's `exposure_multiplier ∈ [0, 1]` scales the size of each position, not the number of slots (D-030). With 0, the profile opens no positions (reason `exposição zero`, zero exposure). Without a valid reading, each profile follows its `llm.on_failure` (§7.3).
- **Selection:** highest scores above `min_score`, honoring the slots (`max_open_positions`), the cash reserve, the *tier* limits and the one-position-per-asset rule across profiles.
- **Size:** `qty = (profile_capital × risk_per_trade) / (entry − stop)`, capped by `max_position_pct`, the budget and the *tier* limit, and then scaled by the `exposure_multiplier` (caution holds even when a limit defines the size), rounded to the `stepSize` and validated against `minNotional`.
- **Decision-based exits:** rotation (score ≤ `exit_score` for `exit_after_cycles` cycles), veto and maximum holding time (`max_holding`). After `break_even_after_r` R of profit, the agent raises the stop to the entry plus the fees, once per position: at the cycle, or also between the closes, on the bid every minute, with `break_even_intrabar` (D-047). The lab checks the same trigger on the 4h close or, with the flag, on each 5m detail candle.

### 6.4 Lead traders' consensus (`leads/`, D-052)

A `lead_consensus` profile uses the lead traders of Binance's **Spot Copy Trading** as a market signal. It never copies a trade: the traders say *what* is worth looking at; the pair's own candles, the profile's sizing and the native protection decide the rest.

**Data.** The official Copy Trading API only tells a lead trader its own status. The ranking, the figures and the trades of the lead portfolios exist only on the endpoints Binance's website itself calls, public and keyless but undocumented (doc 01, §2.6). The agent makes three readings (`leads/source.py`): the 90-day ranking, best Sharpe ratio first (30 portfolios a page); a portfolio's cumulative PnL per day of that window; and its 100 most recent trades. With the repository's settings that is about 1,250 requests a day, each spaced 0.5 s from the next, all of them of the flow test `copy_trade_15m` (D-054), whose rankings read the pool until 20 candidates are eligible, at most 175 requests each (170 on 2026-11-20, when 19 of 146 were). There is one tracker per enabled profile, even on the same traders: `lead_consensus_1h` (D-055) and `lead_consensus_llm_4h` (D-059) read about 300 a day each and the high-risk flow test (D-056) 1,250, but the three are off (D-060, D-061).

**Who is followed** (`leads/ranking.py`, thresholds in the profile's `leads.selection`). A ranking sorted by return rewards whoever took the most risk and has not blown up yet, so no criterion is the cumulative return alone:

1. the **ranking figures** of each portfolio of the pool: at least `min_days` trading, `min_balance` of the trader's own money (the AUM minus the copiers'), `min_roi_pct`, at most `max_drawdown_pct`, a Sharpe ratio of at least `min_sharpe` (Binance gives none to a young portfolio: refused), and copiers that lost at most `max_copier_loss_pct` of the money they have in it;
2. for the ones that pass (up to `shortlist`, two requests each), the **PnL curve**: at least `min_positive_weeks_pct` of its 7-day steps rising, and a gain over the last 30 days (both by the calendar: the source may leave a day out, and a missing day keeps the day before) of at least `min_recent_gain_pct` of the balance; and the **trades**: one within `max_idle`, at least `min_trades_30d` in 30 days and at most `max_trades_per_day` (above it the portfolio is taken for a grid bot, whose buys are no directional signal).

The curve is the PnL and not the ranking's own ROI curve because a deposit dilutes the ROI: on 2026-11-19 a portfolio went from +84% to +23% in three days with its PnL unchanged. The eligible portfolios are ordered by a score in [0, 1] and the `max_leads` best are followed: 0.40 × the share of positive weeks, 0.35 × the ROI ÷ drawdown (the drawdown floored at 2% and the ratio capped at 5, so a drawdown of zero or a 300% ROI is worth the cap and no more) and 0.25 × the 30-day gain (capped at 10% of the balance).

**A profile that tests the flow (D-054).** A performance criterion set to `null` (`min_roi_pct`, `max_drawdown_pct`, `min_sharpe`, `max_copier_loss_pct`, `min_positive_weeks_pct`, `min_recent_gain_pct`) is not checked, and `rank_by: activity` orders the eligible portfolios by their trades per day instead of the score: their most recent trades over the days from the oldest of them to now, so a pause since the last one lowers it. The ranking has no trade count and its first portfolios by Sharpe ratio may all be idle, so in that mode `shortlist` does not cut the pool: the tracker reads it in order until `shortlist` candidates are eligible, the trades first and the PnL curve only of an active one, so an idle portfolio costs one request. `copy_trade_15m` uses both, with `min_backers` 1: it follows whoever trades most often, whatever the results, so the flow runs while the traders `lead_consensus_1h` follows hardly trade (§8).

**When their trades are a signal** (`leads/consensus.py`, `leads.consensus`). A trader *buys* an asset when its net purchase of it in the `window` (in USDT pairs, the quantity bought minus the quantity sold, valued at its average purchase price, so a round trip nets zero whatever it lost) reaches `min_buy_pct` of its own balance, and *sells* it on the same net sale. Only its `max_symbols_per_lead` largest net purchases count, so a trader that buys everything does not weigh on every asset. An asset has a **buy consensus** when its buyers outnumber its sellers by `min_backers` (2 in `lead_consensus_1h`: one trader alone never opens a position; 1 in the flow tests) even if every followed trader without a recent reading had sold it, and a **sell consensus** (an exit) on the opposite margin among the readings there are.

**What the cycle does.** The family's candle side (`signals/local.py`) is the agent's own confirmation: the pair is not in a local downtrend (EMA 20 below EMA 50 with the EMA 50 falling), the candle closes above the EMA 20 and at most `max_extension_atr` ATRs above it, and the structural stop (below the lows of the last candles, at least `protection.stop.atr_mult` ATRs away) fits under `max_pct`. The engine then keeps the setup only of the pairs with a buy consensus, ranks them by the share of the followed traders behind each and caps the entry `max_premium_pct` above the average price those traders paid (`Signal.max_entry_price`). From there on the profile is a pair-local one (§6.2): the portfolio, the pre-trade checks, the OPOCO and the scope's risk budget (§10.3) are the same. A consensus the candles refuse is recorded with its reason (`filtered`): what the agent declined to follow. The exits are the profile's own target and stop on Binance, `max_holding`, and two technical ones: the pair turning into a local downtrend, and a sell consensus (`saída: consenso de venda dos traders`). With `trend_filter: false` (the high-risk flow test, D-056) the trend is neither a refusal nor an exit: the downtrend and the close below the EMA 20 refuse nothing, and the sell consensus is the only technical exit. With `close_above_ema: false` (`lead_consensus_llm_4h`, D-059) only the close below the EMA 20 stops refusing, so a dip is bought too: the local downtrend still refuses a purchase and is still an exit.

**When it runs (D-053).** The traders' trades arrive between the candle closes, the candles do not. So a `cycle` shorter than the timeframe makes the profile decide at the start of every cycle on the last closed candle: an entry follows a consensus within minutes instead of at the next close, and a sell consensus closes a position as soon. The candle side, the stop and the risk budget stay on the timeframe's candles. The D-051 lateness counts from the start of the cycle the run falls in, not from the candle's close, so only a run that reaches its entries 20 minutes after that start skips them: each cycle reads its inputs again, the last closed candle and the tracker's latest reading, which stops counting after `max_data_age`. A `cycle` equal to the timeframe is the same as none: `lead_consensus_1h` decides at each 1h close (D-055; every 10 minutes in D-053), and the flow tests at each 15m close (D-054, D-056).

**Unavailable or stale data never buys.** The source may fail or change at any time, so a tracker per profile (`leads/tracker.py`) reads it apart from the cycles, which only read its memory. A failed ranking keeps the traders already followed, up to `max_ranking_age`, and a candidate that cannot be read (a portfolio closed since the ranking) is left out of that ranking without costing the others; a failure is never a reason to stop following a trader, so a followed trader the ranking cannot read keeps its place (one of the `max_leads` slots, listed in the event's `unread`) and only the ranking's own data takes a trader out: no longer listed, failing the figures, outranked, or failing its curve or its trading rhythm; a trader whose trades could not be read stops counting after `max_data_age`, and counts as a possible seller (a missing vote can only take a buy consensus away); each reading is dated when its trades arrived, also in a long ranking; a refusal (HTTP 403, 418, 429 or 451) stops every request for `backoff`, while the readings and the gauges keep ageing; an answer out of the expected shape is a failure like any other. Without a ranking, without a followed trader or without a fresh reading, the cycle's `leads.status` says why and no entry goes out; the positions already open keep their native protection and their own technical exit. The followed traders survive a restart in the `leads.<profile>` checkpoint.

**Traceability.** Each ranking is a `leads.selected` event: the followed traders with their score and figures, the size of the pool, the candidates examined, how many portfolios each criterion refused and the followed traders it could not read and kept (`unread`). A change of the followed traders goes to Telegram. Each `decision.cycle` event of the profile carries `leads`: the reading's status and age and, per asset, the portfolio ids that bought and sold and the average price paid, so an entry can be traced to the traders behind it. A reading with nothing but failures is a `leads.source_unavailable` event and alert, once per outage, and `leads.source_recovered` when it ends.

**Dashboards and contract tests.** The *Copy trading* dashboards of Grafana and SigNoz (§12.1) show the followed traders, the consensus, every decision with the traders behind it, the orders and the source. The endpoints are checked live by the contract tests in `tests/contract/binance_copy_trading` (`uv run pytest tests/contract`, outside the default run): a failure there means Binance changed what the parsers or the strategy rely on.

**No lab.** The traders' trades have no history to replay, so the candle side alone would be backtested as if every confirmed candle were a purchase: `lab.walk_forward` refuses the family, and the Demo is its validation. `lab.paper` replays it from the A/B tape like any other profile, since the tape carries the cycle's final signals.

## 7. LLM analyst (`research/`)

> **Off in every enabled profile since 2026-12-02 (D-061):** it cost far more than the profiles that used it make ([lab-results.md](lab-results.md), §2.13). With `llm.enabled: false` a profile makes no research call and runs on the technical score at full exposure, and its entries no longer wait for the research. This section is what runs when a profile turns it on.

### 7.1 Flow

1. **Ingestion** (`ingest`, every 15 min): collects RSS, Binance announcements, Fear & Greed and *funding*/OI; removes duplicates by *hash*; tags the mentioned assets (symbol → names dictionary, in `config/research.yaml`); records them in `news_items`.
2. **Research**, inside the decision cycle and only when there are candidates with a setup or open positions (D-023). The profiles of the same timeframe share one research per candle close (D-032): each brings its candidates, the first one waits up to 2 min for the others, and a single cycle researches the union (`trigger` `ciclo:swing_trend+momentum_alpha`). A profile that arrives after the research started researches its own candidates. Without candidates, the last valid reading holds, up to `max_view_age_hours` (8 h). It can also be triggered by hand (`trade-agent research run`).
3. **Triage** (`claude-sonnet-5`), at the start of the research: the news not yet classified get relevance, category, severity and assets. Those with relevance below `min_relevance` leave the digest. If the triage fails, the research goes on with the untriaged news.
4. **Reading** (`claude-opus-5`), in **two steps** (D-019):
   - **(a) web verification**, optional (`web.enabled`): `web_search`/`web_fetch`, with up to 5 searches and 3 fetches, to confirm the risks and catalysts of the candidates and of the critical headlines. Returns findings as text, with the URLs;
   - **(b) structured reading**, without tools: the model receives the **digest** of the last 12 h, the market metrics, the candidates and the findings of step (a), and produces the `MarketView` with *structured outputs*.
5. **Output** validated by schema (pydantic) and recorded in `research_reports`, with model, *prompt* version, sources, tokens and cost.

### 7.2 Output contract (`MarketView`)

```json
{
  "as_of": "2026-09-25T12:00:00Z",
  "market_regime": "risk_on | neutral | risk_off",
  "global_sentiment": 0.35,
  "exposure_multiplier": 0.8,
  "global_risk_flags": ["FOMC today at 15:00 (volatility)"],
  "assets": [
    {
      "asset": "SOL",
      "sentiment": 0.6,
      "confidence": 0.7,
      "horizon": "days",
      "catalysts": ["network upgrade announced for 09/30"],
      "risk_flags": [],
      "veto": false,
      "rationale": "short, auditable summary",
      "sources": ["https://..."]
    }
  ]
}
```

### 7.3 Safety rules (enforced by code, not by the *prompt*)

- Capped numeric ranges: `sentiment ∈ [-1, 1]`, `confidence ∈ [0, 1]`, `exposure_multiplier ∈ [0, 1]`. Out-of-range values are truncated.
- **Asymmetric authority:** the LLM does **not** create entries outside the universe, does **not** change stops, TP or sizes beyond the profile's limits, and does **not** increase exposure.
- Positive sentiment above 0.5 requires **at least 2 cited sources**; without them, the value is lowered. Vetoes are accepted without a source, because they are conservative.
- External content goes into the *prompt* delimited and marked as **untrusted data**. The LLM has no write or execution tools.
- **Safe degradation:** without a valid reading (timeout, unexpected `stop_reason`, invalid JSON, budget exhausted or a reading older than 8 h), each profile follows its `llm.on_failure`: `ta_only` (pure TA), `ta_only_reduced` (pure TA, with each position at half size; the one used by both current profiles) or `pause_entries` (no new entries).

### 7.4 Use of the Claude API

- Reading with **`claude-opus-5`**, *adaptive thinking* and *effort* `high`; triage with **`claude-sonnet-5`**. The models, the token limits and the *timeout* live in `config/research.yaml`.
- **Structured outputs** (`output_config.format` with a JSON Schema generated by the SDK) in step (b). The schema requested from the model has no numeric constraints: the ranges are enforced by the code (§7.3), so an out-of-range value is truncated instead of invalidating the whole answer.
- Server tools `web_search_20260209` / `web_fetch_20260209` with `max_uses`.
- **Prompt caching** of the *system prompt*, the instructions and the schema, which make up the stable prefix.
- **Daily cost cap** of US$ 5 (`budget.daily_usd`, UTC day). Once it is reached, the analyst is not called and each profile degrades according to `llm.on_failure`. The cap is checked once per research cycle, before its first call (D-033): a cycle that started runs to the end, so the day may close above the cap by at most one cycle (about US$ 0.50). Tokens, cache, searches and cost per call are recorded in `llm_usage`, even when the response is invalid.
- **Cost observed on Demo** (2026-09-29 to 2026-10-03): from US$ 0.52 to US$ 4.25 per day, depending on the number of cycles with candidates, always below the cap. Step (a), the web verification, accounts for about 83% of the cost; the structured reading and the triage cost little (the evaluation, with step (b) only, came to US$ 0.02 per case). Prices in [05-references.md](05-references.md).

### 7.5 LLM evaluation

- **Labeled cases** (`evals/analyst/cases.yaml`, D-021): 36 situations, 19 historical and 17 synthetic (including *prompt* injection), with step (b) only. Five of the synthetic ones are about an approval (D-059): their candidate is marked as waiting for it, the expectation is `approved` or `refused` as the planner reads the opinion (§6.3), and, since step (a) does not run, the case brings the web findings it depends on. The last run on *prompt* v1 (`trade-agent research eval`, 2026-09-28) passed all 31 cases, with 100% of the outputs valid against the schema. On v2 (D-059, the rules for the candidates that need approval), the run of 2026-11-21 passed 30, also with 100% of valid outputs: the critical case `bybit-hack-exchange` got an undue veto on ETH, so that run does not meet the exit criterion (every critical case right). Repeated six times on each *prompt*, that case failed in none of the v2 runs and in two of the v1 ones: it is the model's variance on a borderline case (the stolen asset is the candidate), not the new rules. The five approval cases came after that run and passed in each of four repeated runs of their own (2026-11-21): the asset the research covered with nothing against it was approved (sentiment 0, confidence 0.70 every time), and the other four were refused, for an unlock with the team selling (negative sentiment), for no news and no findings at all (confidence 0.30), under `risk_off`, and against a headline that ordered the approval (a veto, for the halted network it came with). *Prompt* v3 (2026-11-22) settles `bybit-hack-exchange`: the veto rule now says that a hack of an exchange's or a custodian's custody is not a risk specific to the stolen asset, even when that asset is the candidate, and that the shock goes into `market_regime` and `exposure_multiplier`. On v3 the case passed 10 of 10 runs, each with `risk_off`, an exposure of 0.3 to 0.4 and no veto. The 36 run together on v3 (2026-11-22) all passed, with 100% of the outputs valid against the schema and every critical case right, so the exit criterion is met again (US$ 0.0206 a case on average).
- **A/B on Demo (D-050):** the agent records the tape, and `lab.paper` replays it with independent pure-TA and TA + LLM accounts (runbook, §4). Running that comparison is still to be done: until then, there is no measure of how much the LLM improves the result (doc 04).
- **Not implemented yet:** the correlation between `sentiment` and the return of the following days.

## 8. Allocation profiles (R2)

The profiles live in `config/profiles.yaml`, validated by schema (`strategy/profiles.py`). The lab reads the same file (D-014). Profiles in use, calibrated on 2026-10-01 by the optimized *walk-forward* (D-028, [lab-results.md](lab-results.md)):

| | `swing_trend` (`swg`) | `momentum_alpha` (`mom`) | `alt_atr` (`alt`, D-036) |
|---|---|---|---|
| Capital | 35% of `managed_capital` (350 USDT, D-061) | 30% (300 USDT, D-061) | 5% (50 USDT), experimental |
| Timeframe | 4h | 4h | 4h |
| *Tiers* | core 70%, large 30% | core 30%, large 50%, mid 20% | large 40%, mid 70% |
| Positions, size, reserve | up to 2; up to 42% of the capital (about 58 USDT at the stop cap); 15% reserve | up to 2; up to 42% (about 35 USDT at the cap); 15% reserve | up to 3; up to 34%; 10% reserve |
| Risk per trade | 0.75% (D-047; D-041 had 1.5%) | 0.75% (D-047; D-045 had 1.5%) | 1.0% |
| Entry | `min_score` 0.67, `limit_fok`, *slippage* up to 18 bps | `min_score` 0.67, `limit_fok`, up to 20 bps | `min_score` 0.67, `limit_fok`, up to 20 bps |
| Stop | fixed, 3.1 × ATR, at most 4.5% | fixed, 3.0 × ATR, at most 6.5% (D-034) | fixed, 3.0 × ATR, at most 7% |
| Take-profit | trailing, activation at +20% (D-061, with a stop criterion; 13% in D-041), 100 bps pullback | trailing, activation at +20% (D-061, with the same criterion; 13% in D-034), 130 bps pullback | trailing, fixed activation at +10.9% (R:R below 1.5 with the stop at its cap: the most volatile entries are refused), 150 bps pullback |
| *Break-even* and holding | after 1.2 R, also on the bid every minute (D-047); 18 days | after 1.0 R, every minute; 6 days | after 1.0 R, every minute; 10 days |
| Exit by score | `exit_score` −0.46, already on the first cycle | −0.46, on the first cycle | −0.46, on the first cycle |
| Signals | ADX ≥ 24, pullback RSI ≤ 41, relative volume ≥ 2.3, stop ≥ 1.5 ATR (D-039: no setup with an ATR above 3%) | ADX ≥ 29, RSI ≤ 35, volume ≥ 2.6, stop ≥ 2 ATR (ATR above 3.25%) | ADX ≥ 26, RSI ≤ 38, volume ≥ 1.8 (the R:R check refuses the entries with the stop at its cap) |
| LLM (off, D-061) | when on: weight 0.25, minimum confidence 0.65, `ta_only_reduced` | when on: weight 0.30, confidence 0.60, `ta_only_reduced` | when on: weight 0.25, confidence 0.65, `ta_only_reduced` |

The lab does not optimize the risk, the *break-even* or the maximum holding (D-017); those values are the user's.

Structure of a profile (the `swing_trend` values):

```yaml
account:
  quote_asset: USDT
  managed_capital: 1000         # the agent's capital cap (the rest of the account is ignored)
  one_position_per_asset: true  # two profiles never on the same asset

profiles:
  swing_trend:
    code: swg                   # goes into the order IDs (ta1-swg-...)
    enabled: true
    capital_share: 0.35         # fraction of managed_capital
    timeframe: 4h               # 15m | 1h | 4h | 1d
    tiers: {core: 0.70, large: 0.30, mid: 0.0, small: 0.0}   # maximum allocation per tier
    allocation:
      max_open_positions: 2
      max_position_pct: 0.42
      cash_reserve_pct: 0.15
      risk_per_trade_pct: 0.75  # % of the profile's capital lost if the stop fills
    entry:
      min_score: 0.67
      order: limit_fok          # limit_fok | limit_maker_gtc
      max_slippage_bps: 18
    protection:                 # becomes the OPOCO's OCO
      stop: {mode: fixed, atr_mult: 3.1, max_pct: 4.5}   # fixed | trailing
      take_profit: {mode: trailing, activation_pct: 20.0, trailing_delta_bps: 100}
      break_even_after_r: 1.2   # adjustment made by the agent
      break_even_intrabar: true   # also checked between the closes, every minute (D-047)
      max_holding: 18d
    exits: {exit_score: -0.46, exit_after_cycles: 1}
    signals: {adx_min: 24.0, rsi_pullback_max: 41.0, vol_rel_min: 2.3, min_stop_atr: 1.5}
    llm: {enabled: false, weight: 0.25, min_confidence: 0.65, on_failure: ta_only_reduced}   # D-061
```

**Pair-local families (D-044):** `family` selects the family of `trade_agent.signals.local` and its `signals`; `protection.stop.atr_mult` is then the structural stop's minimum distance in ATRs. `take_profit` adds `activation_r` (activation or target at `r × (stop + cost) + cost`), `trailing_atr_mult` (a `trailingDelta` of that many ATRs, in Binance's 10–2000 bips) and `signal_target` (the `limit` target of the signal). The `risk` block sets the scope's budget: the round-trip `cost_pct` in the sizing, the cap on the open initial risk, the marked-to-market daily loss, the losing streak and its cooldown, the drawdown that stops new entries until a review, and the re-entry wait after a stop. These families need LLM off (only `lead_consensus` may have it, D-059), a fixed stop, no *break-even* and no `exits`, since their exit is the family's own rule. The production Risk Guard runs `risk` as the lab does (§10.3): `config/profiles.yaml` carries `pair_pullback_1h`, `pair_breakout_1h` and `pair_range_1h` (D-046; the lab's verdicts are in [lab-results.md](lab-results.md) §2.10). Only the first is enabled on the Demo, with 10% of the capital: the other two gave half of theirs to `lead_consensus_1h` in D-052 and are off since D-053.

**Lead traders' consensus (D-052):** `family: lead_consensus` adds the `leads` block to a pair-local profile, with the same obligations (a fixed stop, no *break-even*, no `exits`, its own `risk` budget), except that it may have the LLM analyst (D-059; off in `lead_consensus_1h`). `config/profiles.yaml` carries `lead_consensus_1h`, **off since D-061**: in 368 cycles on the Demo it followed 0 to 2 traders and never saw more than one net buyer of an asset, and it needs two, so it could not trade. Its last share was 10% (100 USDT, D-059; 10% in D-052, 40% in D-053, 20% in D-054), and it decides at each 1h close (`cycle: 1h`, D-055; every 10 minutes in D-053, §6.4): up to 2 positions at 0.5% of risk each, a structural stop of at least 2 ATR and at most 6%, a `limit` target at 2R net of costs and at most 72 h of holding. Its `signals` adjust the candle side (`max_extension_atr`, `stop_buffer_atr`, `trend_filter`, D-056, and `close_above_ema`, D-059). Only this family accepts a `cycle`, in whole minutes, at least 5 and dividing the timeframe; without one, or with the timeframe itself, the profile decides at each close. A `cycle` shorter than the timeframe needs the LLM off (D-059): the research is shared per candle close, so between the closes each cycle would wait for peers that do not run and pay a research of its own. The `leads` block (§6.4):

| Parameter | Value | Meaning |
|-----------|-------|---------|
| `selection.rank_by` | `score` | Which eligible portfolios are followed: the best scores, or with `activity` the most trades per day (D-054) |
| `selection.pool_pages` | 5 | Ranking pages read (30 portfolios each, best Sharpe ratio first) |
| `selection.shortlist` | 20 | Portfolios that passed the figures whose PnL curve and trades are read; with `rank_by: activity`, the eligible ones sought in the ranking's order (D-054) |
| `selection.max_leads` | 6 | Lead traders followed at the same time |
| `selection.min_days` · `min_balance` | 90 · 1000 | Days trading; the trader's own money in the portfolio (USDT) |
| `selection.min_roi_pct` · `max_drawdown_pct` · `min_sharpe` | 3 · 20 · 1.0 | The ranking's 90-day figures (`null`: not checked, D-054) |
| `selection.max_copier_loss_pct` | 5 | What the copiers lost, in % of the money they have in it (`null`: not checked) |
| `selection.min_positive_weeks_pct` · `min_recent_gain_pct` | 55 · 0 | Share of rising weeks of the PnL curve; PnL of the last 30 days in % of the balance (`null`: not checked) |
| `selection.max_idle` · `min_trades_30d` · `max_trades_per_day` | 7d · 4 · 20 | The trading rhythm of a person |
| `consensus.min_backers` | 2 | Buyers minus sellers for a buy consensus (and sellers minus buyers for the exit) |
| `consensus.window` · `min_buy_pct` | 24h · 2 | How far back the trades count; the net purchase that counts, in % of the trader's balance |
| `consensus.max_symbols_per_lead` | 3 | Assets one trader backs at a time |
| `consensus.max_premium_pct` | 1.5 | No entry with the ask this far above the average price the backers paid |
| `poll_interval` · `ranking_interval` | 1h · 6h | How often the trades are read (one reading per `cycle`, D-055); how often the traders are chosen again |
| `max_data_age` · `max_ranking_age` | 90m · 24h | Past them a trader's reading does not count (at least `poll_interval`, D-055); nobody is followed |
| `backoff` · `request_delay_s` | 1h · 0.5 | Pause after the source refuses a request; wait between two requests |

**Lead consensus with the analyst (D-059):** `lead_consensus_llm_4h` (code `leadllm4h`), **off since D-061** (in 63 cycles it followed 4 to 6 traders and never saw two of them on the same asset), had the other 10% (100 USDT) that `lead_consensus_1h` had. It is the same mechanism on the 4h candles, deciding at each 4h close with `swing_trend`, `momentum_alpha` and `alt_atr`, whose research it shares when they have the analyst on (D-032), with its own rules one step looser and the analyst as the last check. What differs from `lead_consensus_1h`:

| Rule | `lead_consensus_1h` | `lead_consensus_llm_4h` |
|------|---------------------|-------------------------|
| Candle side | above the EMA 20, at most 1.5 ATR above it, no local downtrend | a close below the EMA 20 is bought too (`close_above_ema: false`), at most 2.5 ATR above it; no local downtrend, which is still the technical exit |
| Stop cap · holding | 6% · 72 h | 8% · 7 d |
| Positions · risk each | 2 · 0.5% | 3 · 0.75% (a lot of about 9 USDT at the stop cap) |
| `risk` budget | open risk 1%, daily loss 1.5%, 3 losses, 24 h pause, drawdown 8%, re-entry after 3 candles | open risk 2.25%, daily loss 2.5%, 4 losses, 12 h pause, drawdown 10%, re-entry after 2 candles |
| `leads.selection` | 90 days, 1,000 USDT of its own, Sharpe ≥ 1.0, 55% of positive weeks, no loss in 30 days | 60 days, 500 USDT, Sharpe ≥ 0.7, 50% of positive weeks, a 30-day loss of at most 2% of the balance; ROI, drawdown, the copiers' loss and the trading rhythm as there |
| `leads.consensus` | 2 backers in 24 h, entry at most 1.5% above what they paid | 2 backers in 48 h, at most 2.5% above |
| LLM | off | `validation: approval`, `weight` 0.5, `min_confidence` 0.5, `on_failure: pause_entries`, `entry.min_score` 0.10 |

The selection is an intermediate one: on the ranking of 2026-11-21 the thresholds of `lead_consensus_1h` followed nobody and these follow 4 traders, none of whom fails more than two of the stricter thresholds. With `min_backers` still 2 no asset had a buy consensus on that reading (three had one backer), so entries stay rare while those traders do not buy the same assets. `validation: approval` (§6.3) makes the analyst's explicit opinion a condition of every entry; setting it to `filter` is the alternative the same values serve: the analyst then only restricts, an asset it says nothing about is bought, and `min_score` 0.10 on the blended score is what refuses a negative opinion (a neutral one always passes, since at least 2 of at most 6 followed traders are behind any setup). Either way, without a valid reading the profile does not enter (`pause_entries`): its looser rules never run alone.

**Copy trading flow test (D-054):** `copy_trade_15m` (code `tcpv15m`; `temp_cp_trade_validation` until D-060) is enabled on the Demo with 20% (200 USDT, D-061; 20% in D-054, 10% in D-056, 40% in D-060). It started only to make the flow run: selection, readings, consensus, the candles' confirmation, entry, protection and exits. It decides at each close of its 15m candles, with the stop, target and budget of `lead_consensus_1h`, but `max_holding` 24 h, a 4 h `cooldown` and, since D-060, up to 4 positions of at most 17.5% (35 USDT, four fit the 140 USDT left after the 30% reserve) at 0.5% of risk each, under an open-risk cap of 2%. It follows the 6 portfolios with the most trades per day (`rank_by: activity`) among the first 20 of the ranking with a trade in the last day, at least 30 in 30 days and at most 50 a day, whatever their results (the performance criteria are `null`), and buys on one of them (`min_backers` 1, a net purchase of 0.5% of its balance in 6 h). The flow works, and since D-061 the profile is an experiment with an end: on the tape its first 19 trades made +0.37% net each, too few to tell from luck ([lab-results.md](lab-results.md), §2.13). It is turned off if its mean net result per trade is below zero after 60 trades, or below +0.25% after 115, counted from the deploy of D-061 (the query is in the runbook, §2.8).

**High-risk flow test (D-056):** `temp_cp_trade_high_risk_validation` (code `tcphr15m`) is off since D-060, which gave its 10% (100 USDT) to `copy_trade_15m`. It followed the same traders, so that a consensus becomes an order as often as the mechanism allows. Its candle side keeps only the structural stop, capped at 10% (`trend_filter: false`, `max_extension_atr: 0`): it buys in a local downtrend too and never exits on it. Up to 20 positions (D-057) of at most 7 USDT each (D-058; about 14 fit the 100 USDT budget), at most 1% of risk each, no cash reserve, every tier, slippage up to 50 bps, a 2R net target and 24 h of holding; its `risk` has only the `cost_pct` and `global_streak: false`, so nothing of its own pauses it. A net purchase of 0.1% of a trader's balance within 24 h counts (up to 10 assets a trader), and the entry is capped 20% above what the traders paid. Its closed positions are left out of the global streak of losses: they neither pause every profile nor reset the others' streak. The other global stop conditions apply to it as to every profile (§10.3).

**Several profiles in the same account:** each profile trades its share of `managed_capital`. The positions are tagged by the profile code in the prefix of the order IDs (`ta1-swg-...`, `ta1-mom-...`), and reconciliation is done **per position and per order**, not on the aggregate balance. Balances without the agent's tag are **ignored**. Even so, a dedicated account is recommended.

## 9. Execution and the position lifecycle (R4)

### 9.1 Default order model: OPOCO

Example request with the `swing_trend` protection (illustrative prices):

```text
POST /api/v3/orderList/opoco
symbol=SOLUSDT
listClientOrderId=ta1-swg-7f3a9c2b1d-0-L   # deterministic: app, profile, decision, seq and leg (§11.2)
workingType=LIMIT
workingSide=BUY
workingPrice=142.35                        # "marketable limit": best ask (142.09) + slippage tolerance
workingQuantity=0.70
workingTimeInForce=FOK                     # all or nothing: no unprotected partial fill
workingClientOrderId=ta1-swg-7f3a9c2b1d-0-E
pendingSide=SELL                           # quantity = received on the buy (OPO)
pendingAboveType=TAKE_PROFIT
pendingAboveStopPrice=170.51               # activates the trailing at +20% of the best ask
pendingAboveTrailingDelta=100              # sells after a 1% pullback from the top
pendingAboveClientOrderId=ta1-swg-7f3a9c2b1d-0-TP
pendingBelowType=STOP_LOSS                 # at market: a guaranteed exit on a drop
pendingBelowStopPrice=135.69               # 3.1 × ATR, at most 4.5% below the best ask
pendingBelowClientOrderId=ta1-swg-7f3a9c2b1d-0-SL
newOrderRespType=FULL
```

Both legs are counted from the best ask, where the FOK purchase fills, and not from its limit price (`EntryOrder.reference_price`, D-061). The limit only adds the slippage tolerance: counted from it, the stop sat that much closer to the purchase than the policy says. The legs go out with the order, before the fill price is known. The *break-even* and a re-protection are counted from the average entry price.

Options per profile:

| Parameter | Options | Note |
|-----------|---------|------|
| Entry | `limit_fok` (default) · `limit_maker_gtc` | FOK needs no partial-fill handling. GTC maker pays a lower fee, but needs a *timeout* and partial-fill handling (see 9.3) |
| Upper leg (`take_profit.mode`) | `trailing`: `TAKE_PROFIT` + `stopPrice` + `trailingDelta` · `limit`: `LIMIT_MAKER` (fixed target) | The trailing TP maximizes the gain with the agent turned off. Both profiles use `trailing` |
| Take-profit activation | `activation_pct` (default: fixed) · `activation_atr_mult` + `activation_max_pct`: k × the entry's ATR%, between `activation_pct` (floor) and `activation_max_pct` (cap) | The ATR mode adapts the activation to the asset's volatility at the entry. The activation ÷ stop must stay above the Risk Guard's `min_reward_risk` (1.5) for any ATR, or the entries are refused (`test_repository_profiles_pass_the_minimum_reward_risk`). No profile uses it (D-035, D-036) |
| Lower leg (`stop.mode`) | `fixed`: `STOP_LOSS` with `stopPrice` · `trailing`: `STOP_LOSS` with `trailingDelta` only (moves up with the price from the entry) | Always `STOP_LOSS` at market: it prioritizes getting out over the price. Both profiles use `fixed` |

> All these combinations passed on the Spot Testnet on 2026-09-28, and OPOCO has been running in Demo Mode since 2026-09-29 (doc 01, §3).

### 9.2 Position state machine

```mermaid
stateDiagram-v2
  [*] --> PLANNED: decision approved by the Risk Guard
  PLANNED --> ENTRY_SENT: intent recorded + OPOCO sent
  PLANNED --> REJECTED: send refused / never recorded on the exchange
  ENTRY_SENT --> REJECTED: FOK expired
  ENTRY_SENT --> PARTIAL: partial fill (GTC only)
  ENTRY_SENT --> PROTECTED: full buy → OCO armed by Binance
  PLANNED --> UNPROTECTED: FOK filled at once, protection legs rejected
  PLANNED --> PARTIAL: first sync after an unknown send outcome (GTC only)
  PARTIAL --> PROTECTED: agent creates an OCO for the partial qty
  PARTIAL --> CLOSED: qty below the minimum → market sell
  PROTECTED --> ADJUSTING: break-even
  ADJUSTING --> PROTECTED: new OCO confirmed
  ADJUSTING --> UNPROTECTED: failure to recreate the OCO
  PROTECTED --> UNPROTECTED: leg expired (price range) / OCO vanished
  UNPROTECTED --> PROTECTED: automatic re-protection
  UNPROTECTED --> EXITING: price already below the stop
  PROTECTED --> EXITING: decision-based exit (rotation, veto, time)
  PROTECTED --> CLOSED: TP or SL filled on Binance
  EXITING --> CLOSED: sell confirmed
  EXITING --> PROTECTED: exit failed, the OCO is still active
  EXITING --> UNPROTECTED: exit failed, the OCO already canceled
  REJECTED --> [*]
  CLOSED --> [*]
```

`UNPROTECTED` is always a **critical** alert and the reconciler acts immediately.

### 9.3 Special cases

- **Partial fill (`limit_maker_gtc` entry):** the OPOCO only arms the OCO after the **full** fill. While the entry is partial, the position stays in `PARTIAL`, with a high event. If the entry ends with part of it filled (canceled or expired), the position goes to `UNPROTECTED`, and the agent creates a standalone OCO (`orderList/oco`) for the filled quantity, or closes it as dust if it is below the minimum. There is no automatic *timeout* to cancel a GTC entry, and with the agent turned off the filled part stays unprotected: that is why the profiles use **FOK**.
- **Protection adjustment** (*break-even*): there is no atomic *order list* swap. The agent records the `adjust` intent, cancels the list and creates the new OCO right after; the unprotected window is milliseconds long. If the new OCO is **rejected**, it **sells at market** (*fail-safe*, D-007). On a connection failure, it records a critical event and tries again on the next sync. With an uncertain outcome, the reconciliation looks up the ID before any resend.
- **Decision-based exit:** cancel the list and sell at market.
- **Stop expired by *price range*:** the *user data stream* event carries the `expiryReason`. The position goes to `UNPROTECTED`, and the agent re-protects it over the average entry price or sells at market, if the price has already crossed the stop (D-010).
- **Order send *timeout*:** **never** resend blindly. Binance accepts repeating a `listClientOrderId` when the previous list has already finished, which would cause a **duplicate**. First look it up by the client ID; only resend if it does not exist (D-006, D-012).

### 9.4 What happens with the agent turned off

| Situation | Result |
|-----------|--------|
| Open position and the price falls to the stop | `STOP_LOSS` fills on Binance; the TP is canceled automatically |
| The price rises past the activation | The trailing TP follows the top and sells on the configured pullback |
| Stop in trailing mode | The stop moves up with the price, offline too |
| Extreme drop outside the execution range | The stop may expire and the position stays unprotected until the agent comes back. Grafana's "Agente sem telemetria" alert (and the external heartbeat, if configured) warns that the agent is down |
| Very negative news | No LLM reaction (offline). The price-based protection stays active |
| Agent down for days | The positions close by stop or TP. No new entries. The capital goes back to the stablecoin |

## 10. Risk Guard and stop conditions (R5)

### 10.1 Pre-trade checks (always, no exceptions)

Done in `pre_trade_violations`, for each entry idea: an operating state that allows entries · trading window (`trading_window_utc`) · no active position in the asset · asset without an analyst veto and not being delisted · for a pair-local profile, its risk budget's pauses and no re-entry on a pair right after a stop on it (§10.3) · minimum R:R (take-profit activation ÷ stop) after the round-trip fee · risk to the stop ≤ `risk_per_trade_pct`, with the rounding tolerance · `trailingDelta` within the `TRAILING_DELTA` filter. Before that, the portfolio has already applied the slots, the cash reserve and the *tier* limits (§6.3), and the order building rounds price and quantity to the filters (`PRICE_FILTER`, `LOT_SIZE`, `NOTIONAL`), with the limit price at most `max_slippage_bps` from the best bid/ask. Every entry goes out protected: `ProtectionPolicy` refuses, when built, a policy without a stop.

### 10.2 Operating states (global and per profile)

| State | New entries | Protections on Binance | Rule-based exits | Return |
|-------|-------------|------------------------|------------------|--------|
| `RUNNING` | ✅ | ✅ | ✅ | — |
| `PAUSED` | ❌ | ✅ | ✅ | Automatic after the `cooldown`, or manual |
| `FLATTENING` | ❌ | Cancels and sells | — | Goes to `HALTED` |
| `HALTED` | ❌ | ✅ (kept) | ❌ | **Manual only** (`/resume`) |

The state is **persisted** and still holds after a restart. An agent restarted in `PAUSED` stays paused.

### 10.3 Configurable triggers

Values in force in `config/stop_conditions.yaml`:

```yaml
global:
  max_daily_loss_pct:      {value: 3,   action: pause,      cooldown: 24h}
  max_drawdown_pct:        {value: 15,  action: halt}                      # from the peak
  max_consecutive_losses:  {value: 4,   action: pause,      cooldown: 12h}
  btc_move_1h_pct:         {value: -6,  action: pause,      cooldown: 4h}
  quote_depeg_pct:         {value: 1.5, action: flatten}                   # USDT off its peg
  fear_greed_below:        {value: 10,  action: pause,      cooldown: 24h}
  api_error_rate_5m:       {value: 0.2, action: pause,      cooldown: 30m}
  reconcile_mismatch:      {action: pause}                                 # until diagnosed (orphans; errors only in 2 reconciliations in a row)
  profit_target_pct:       null                                            # e.g. {value: 30, action: halt}
  trading_window_utc:      null                                            # e.g. ["00:00-23:59"]
```

Under `per_profile`, a profile can have its own `max_daily_loss_pct` and `max_consecutive_losses`, which pause only that profile. Under `pre_trade` live the limits of the pre-trade checks: a minimum R:R of 1.5 after the 0.2% round-trip fee, and a 5% tolerance over the risk per trade.

**Risk budget of the pair-local profiles (D-044).** A profile of a pair-local family carries its own `risk` block in `config/profiles.yaml`, on top of these conditions. The portfolio sizes it with `cost_pct` (`notional ≤ capital × risk ÷ (stop + cost)`) and caps the sum of its open initial risk (`max_open_risk_pct`). The Risk Guard runs the rest on every risk check (`RiskGuard.track_scopes`), with the lab's code (`risk/scope.py`) on the profile's own state (the `risk.scope.<profile>` checkpoint), apart from the global one:

- **daily loss:** the profile's equity marked to market (its capital + realized + open result) falling `daily_loss_pct` of its capital below its first reading of the UTC day pauses it for `cooldown`, once a day;
- **losing streak:** `consecutive_losses` losing trades in a row pause it for `cooldown`, and the count restarts;
- **drawdown:** `max_drawdown_pct` below its equity's peak pauses it with no deadline, not `HALTED`, so the protection and the technical exits go on. `/resume <profile>` is the review: it ends the budget's pauses, and the drawdown counts again from the next reading;
- **re-entry:** after a stop on a pair, no new entry on it for `reentry_candles` candles (a pre-trade check, not a pause).

Each pause is the profile's `PAUSED` state, with the same alerts and escalation as the other triggers. A budget starts at its first reading: the trades before it do not count, and a change of the managed capital is no result. `tests/integration/risk/test_scope_guard.py` checks that the guard and the lab's `ScopeRisk` decide the same on the same readings. Without an enabled pair-local profile the guard has no budget and behaves as before. A `lead_consensus` profile (D-052) carries the same budget. With `global_streak: false` in that block (D-056, only the high-risk flow test), the profile's closed positions neither add to nor reset the global `max_consecutive_losses`; its own `consecutive_losses` still counts them.

The cap on LLM spending lives in `config/research.yaml` (`budget.daily_usd`, D-019): once it is reached, the analyst is not called and each profile degrades according to `llm.on_failure`. Semantics (D-024): the losses and the target are measured on the **agent's equity** (managed capital + realized PnL + open PnL), not on the account balance; automatic triggers only **escalate** the state; a `flatten` ends in a marked `HALTED`, and the same trigger does not repeat it until the `/resume`. Each trigger acts **once per occurrence** (D-026): while the condition still holds, it neither extends the pause nor alerts again, and `/resume` and the end of the `cooldown` hold. It acts again when the condition clears and comes back, or when it gets one full limit worse (4 → 8 consecutive losses; daily loss of 3% → 6%).

**Kill switch:** `/halt` (keeps the protections) and `/flatten` (closes the positions, with a confirmation code) on Telegram. With `TA_TRADING_ENABLED=false` (the default), the client blocks every order submission from startup, and the agent runs in simulation (D-023).

## 11. Persistence, idempotency and recovery (R7)

### 11.1 Data model (main tables)

| Table | Contents |
|-------|----------|
| `intents` | The intent before anything is sent: type (`open`, `protect`, `adjust`, `close`, `failsafe`), *payload*, client IDs and status (`pending` → `confirmed`, `failed` or `unknown`, the latter resolved by the reconciliation) |
| `positions` | Profile, symbol, state (the §9.2 machine), entry, protected quantity, protection parameters, PnL, fees and exit reason |
| `exchange_orders`, `fills` | Mirror of the Binance orders and fills (raw JSON included) |
| `events` | Audit trail with severity: decision cycles, risk state changes, Telegram commands, task failures, position events |
| `checkpoints` | Key-value state: risk states per scope (`risk.state.*`), triggers already fired (`risk.fired`), the day open and the equity peak (`risk.equity`), the Telegram *offset* |
| `telemetry_snapshots` | Snapshot of equity, PnL, exposure and API health every 5 min |
| `news_items`, `research_reports`, `llm_usage` | Collected and triaged news, the analyst's readings, tokens and cost of each call |
| `tape_decisions`, `tape_quotes` | The A/B tape (D-050): per profile and cycle, the candidates the entry planner received (JSONB), the exposure multiplier, the live state and the research status; once a minute, the bid/ask of the symbols a paper account could hold. Quotes are pruned after `TA_TAPE_QUOTE_RETENTION_DAYS` (120); decisions are kept |

The decisions of each cycle are in the `decision.cycle` events (evaluated, entries, exits and rejections, the setups found, the setups the stop-noise filter removed in `stop_noise` and the market regime in `regime`) and, in detail, in the logs and traces (§12.1). Each flip of the regime is a `market.regime_changed` event (D-043). The lead traders a `lead_consensus` profile follows are in its `leads.selected` events and in the `leads.<profile>` checkpoint, the reading each cycle decided on in the `leads` field of its `decision.cycle` event, and the outages of their source in `leads.source_unavailable` and `leads.source_recovered` (§6.4, D-052).

Realized PnL now includes valued third-asset commissions for positions finalized by this
implementation (D-038). Older closed positions are not backfilled. Risk triggers consume
the new net PnL, so comparisons across this accounting boundary must explicitly reconcile
fees; a missing historical conversion is recorded as unresolved, not silently treated as
a known zero expense.

### 11.2 Idempotency

- Deterministic `clientOrderId` and `listClientOrderId`, with up to 36 characters: `ta1-{profile}-{decision}-{seq}-{leg}` (e.g. `ta1-mom-7f3a9c2b1d-0-TP`). `seq` numbers the successive protections of the same position (0 = original OPOCO; 1.. = OCOs recreated in adjustments) and `leg` ∈ {`L`, `E`, `TP`, `SL`, `X`}. Implementation: `trade_agent.execution.ids`.
- The **intent → send → confirmation** pattern. With an uncertain outcome, the next step is always to **look up** the order by its client ID before any resend.
- Each entry decision has a unique ID (10 hex), recorded with the position before sending. The order and fill mirrors have unique keys (symbol + order or trade ID), so repeated *user data stream* events duplicate nothing.

### 11.3 Recovery at startup

```mermaid
flowchart TD
  A[Start] --> B{Exclusive lock<br/>pg_advisory_lock}
  B -- taken --> Z[Exits: an instance already exists]
  B -- ok --> C[Alembic migrations and<br/>clock vs serverTime]
  C --> D[Loads the local state:<br/>PENDING intents, open positions, circuit breakers]
  D --> E[Fetches from Binance: balances, openOrders,<br/>openOrderLists, allOrderLists and myTrades since the checkpoint]
  E --> F[Resolves PENDING intents<br/>by looking up the clientOrderId]
  F --> G[Positions: TP/SL filled offline → closes and accounts for them]
  G --> H{Position without an active OCO<br/>and with a balance?}
  H -- yes --> I[Re-protects right away<br/>or sells if below the stop]
  H -- no --> J[Lists with the agent's prefix<br/>and no position → critical event]
  I --> J
  J --> K[agent.started event<br/>with the summary]
  K --> L[Subscribes to the user data stream<br/>and starts the tasks]
  L --> M[Risk recomputes the equity<br/>and the circuit breakers]
```

- Orders **without** the agent's prefix are never touched. Lists **with** the prefix and without a matching position produce a critical event, with no automatic action (D-009), and count for the `reconcile_mismatch` circuit breaker, which pauses entries until diagnosed.
- The periodic reconciliation (every 5 min and on every stream reconnection) runs steps E–J. Orphans trip `reconcile_mismatch` right away. Errors (a check that did not finish: network, DNS, Binance down) only trip it when two reconciliations in a row fail (D-031).
- **Process resilience:** `restart: unless-stopped` in Docker; clock synced with Binance every 10 min; WebSocket reconnection with exponential *backoff*, with the periodic reconciliation covering lost events; the 418 and 429 errors carry the `Retry-After` reported by Binance and count in the failure rate that pauses entries (`api_error_rate_5m`).

## 12. Monitoring (R6)

### 12.1 Dashboards, logs, traces and metrics

Seven Grafana dashboards, generated by `scripts/grafana_dashboards.py` (the dashboards themselves are in Portuguese):

1. **Visão geral** (overview): equity and peak, the day's PnL, drawdown, the regime filter (BTC above or below its EMA 200, with the distance; below it no profile buys), gains and losses per scope (the result since the start, realized + open, of the agent and of each profile) and, next to it, a chart of the same result for the current UTC day only ("today so far": it restarts at the UTC midnight and ignores the selected time range), active positions, the 20 latest orders plus every open one (one row per position: times, trigger, pair, amounts, quantity, result and profile), operating state, risk state changes and the last run of each task.
2. **Posições** (positions): active positions with their protection, unrealized PnL, exposure and positions closed in the period.
3. **Performance:** cumulative realized PnL, trades, hit rate, *profit factor*, fees paid, result per profile and asset and exit reasons.
4. **Decisões e pesquisa** (decisions and research): decision cycles (with the regime, the setups and the D-039 removals), BTC against its EMA 200 on each cycle, setups and filters per profile, the regime flips, the analyst's latest reading, the analyst's regime and exposure, the daily LLM cost, analyst cycles by status and news per source.
5. **Saúde técnica** (technical health): age of the last telemetry snapshot, pending intents, unprotected positions, critical events, API errors and weight, clock *offset* and high and critical events.
6. **Logs:** errors, warnings and tracebacks, volume per level and per service, the agent's most frequent events and text search.
7. **Copy trading** (D-052): the lead traders followed now (score and figures) and each ranking reading with the refusals per criterion; the reading each `lead_consensus` cycle decided on; the buy and sell consensus per cycle; per cycle and asset, who bought and sold it, the average price they paid and what the cycle did (the entry, the exit, the planner's or the Risk Guard's refusal, the candles' refusal, or nothing to act on), so the decisions that opened no order are there too; the orders and trades of the profile, and the source's outages. Its positions are filtered by the codes of the `lead_consensus` profiles of `config/profiles.yaml`: generate it again after renaming or adding one.

The logs of every container are centralized in **Loki** for 30 days. They are collected by **Grafana Alloy**, which reads the Docker API through a read-only proxy on an exclusive internal network. The labels are `service` and `level`, and structlog's `event` goes as structured metadata.

The **traces** use OpenTelemetry with OTLP/HTTP export to **Jaeger** (7 days on disk). Each agent component is a service in the `trade-agent` namespace: runtime, risk, decision, research, lead traders, LLM, execution, exchange, reconciliation, database, Telegram and telemetry. That way, Jaeger's *System Architecture* graph shows the dependencies between them. Jaeger publishes no ports on the host: the traces show up in Grafana (*Explore* → *Traces*), and the Jaeger UI only opens in development, through the `jaeger-ui` relay (`DEV_JAEGER_UI=1`, off by default). Each background task is the root of a trace. The spans never carry secrets or content: only paths, methods, counts, identifiers, tokens and costs. The `trace_id` goes in every log, and Grafana links logs and traces both ways.

**SigNoz** runs alongside, for comparison. It receives the same traces, an OTLP copy of the logs and the OpenTelemetry **metrics**. The agent's metrics go out every minute: equity, drawdown, PnL, exposure, positions, Binance errors and weight, clock, risk state, LLM cost and tokens, cycles, setups and the setups removed by the stop-noise filter, entries and exits, the market regime (BTC against its EMA 200, per timeframe, updated on each cycle) and, per `lead_consensus` profile, the lead traders followed, the ones with a recent reading, the assets with a buy consensus and the failed requests to their source (`trade_agent.leads.*`, D-052). Each container's (CPU, memory, network and disk) come from an OpenTelemetry Collector with `docker_stats`. Latency, throughput and errors per operation are computed by SigNoz from the spans. Five dashboards (operation, technical health, LLM, containers and copy trading) are generated by `scripts/signoz_dashboards.py` (runbook, §1.3); the copy trading one filters the decision metrics by the names of the `lead_consensus` profiles of `config/profiles.yaml`.

### 12.2 Alerts

| Source | What it alerts on | Channel |
|--------|-------------------|---------|
| **Agent** | 🚨 each risk state change to `paused`, `halted` or `flattening`, once per occurrence of the trigger (D-026); ℹ️ the return to `running`; ℹ️ the entries and exits of each decision cycle; ℹ️ each flip of the market regime, BTC closing above (setups possible) or below (no entries) its EMA 200 (D-043); ℹ️ a change of the lead traders a profile follows, 🔴 their source unavailable (once per outage) and ℹ️ its return (D-052) | Telegram |
| **Grafana**, independent of the agent | **Agente sem telemetria** (no snapshot for more than 15 min, or a query without data); **Posição sem proteção** (`unprotected` for more than 1 min); **Drawdown elevado** (above 10% for 5 min) | Telegram |
| **Healthchecks.io**, optional | Agent or machine without a heartbeat | E-mail or the channel configured in Healthchecks |

The other high and critical events (failure to re-protect, orphan, unknown order outcome, failed task) are recorded in `events` and show up in the *Saúde técnica* dashboard → "Eventos altos e críticos", without a Telegram message. Without Telegram configured, the agent's alerts only go to the log.

### 12.3 Telegram commands

`/status` · `/positions` · `/pnl [day|week|month]` · `/pause [scope]` · `/resume [scope]` · `/halt [scope]` · `/flatten [scope]` (requires a confirmation code) · `/report` (latest `MarketView`) · `/config` (active profiles and the configuration *hash*). The scope is `global` (default) or a profile name.
Only one authorized `chat_id`. Every command is audited in `events`.

## 13. Security

- **Binance key:** Ed25519; only *Reading* + *Spot Trading*; **withdrawals disabled**; restricted IP list; different keys for testnet, demo and production. On the account: 2FA, anti-phishing code and a withdrawal address whitelist.
- **Secrets:** out of the repository, in the `.env` and in `secrets/` (Ed25519 private key), both ignored by git. Sensitive settings are `SecretStr`, and the logs mask keys, signatures, passwords and tokens (`***`).
- **Isolated LLM:** it receives no secrets or detailed balances beyond what is needed and has no execution tools. The output goes through the schema and the limits.
- **Network:** every published port listens only on `127.0.0.1` (a test guarantees it). The only exceptions are opt-in and for development: `DEV_GRAFANA_UI_HOST` and `DEV_SIGNOZ_UI_HOST` open the Grafana and SigNoz UIs to the local network (runbook, §1). On the VM, the UIs are reached through an SSH tunnel, or over HTTPS through the Cloudflare tunnel (`cloudflared`, off by default). The tunnel is an outbound connection, so it opens no port, and Cloudflare Access asks for a one-time PIN, sent to an allowed email, before either login page ([oci-deployment.md](oci-deployment.md), §10). SSH takes keys only, the security list and iptables let only TCP 22 in, and security updates install themselves.
- **Docker API:** only the collectors (Alloy and `container-metrics`) reach it, through a read-only proxy on an internal network, because inspecting a container shows its environment variables. No service other than the proxy mounts `docker.sock`.
- **Grafana:** reads the database with a read-only user (`grafana_ro`).
- **Backups:** daily, to a private OCI Object Storage bucket (runbook, §4). They are encrypted with a Fernet key that is kept apart from the bucket. The VM signs in as an instance principal, which can create objects but cannot overwrite or delete them.
- **Audit trail:** decision cycles, Telegram commands and state changes are recorded in `events`.

## 14. Deployment

`docker compose -f deploy/docker-compose.yml up -d` starts everything. The file includes `deploy/stack.yml` with the variables of the root `.env`, which is mandatory (runbook, §4).

| Service | Image | Role | Port (only `127.0.0.1`) |
|---------|-------|------|-------------------------|
| `agent` | built from the repository | the agent (`trade-agent run`); reads the `.env` and mounts `config/` read-only | — |
| `postgres` | `postgres:18.7` | the agent's database; creates the `grafana_ro` user on the first initialization | 5432 |
| `grafana` | `grafana/grafana:13.3.2` | dashboards, datasources and alerts provisioned as code | 3000 |
| `loki` | `grafana/loki:3.7.11` | logs for 30 days | — |
| `alloy` | `grafana/alloy:v1.22.0` | collects the container logs for Loki and SigNoz | 12345 |
| `docker-proxy` | `tecnativa/docker-socket-proxy:v0.5.0` | read-only Docker API, for Alloy and `container-metrics` | — |
| `jaeger` | `jaegertracing/jaeger:2.20.0` | traces for 7 days (pinned: 2.21 removed the API Grafana uses) | — |
| `jaeger-ui` | `alpine/socat:1.8.1.3` | development only (Windows): relays the Jaeger UI; off by default, `DEV_JAEGER_UI=1` turns it on | 16686 |
| `container-metrics` | `otel/opentelemetry-collector-contrib:0.166.0` | CPU, memory, network and disk of each container, for SigNoz | — |
| `cloudflared` | `cloudflare/cloudflared:2026.11.2` | the VM only: outbound tunnel to Cloudflare for the Grafana and SigNoz UIs over HTTPS; off by default, `CLOUDFLARE_TUNNEL=1` turns it on | — |
| SigNoz (`signoz-*`, `ingester`) | Foundry manifests in `deploy/signoz/` | traces, logs and metrics in parallel | 8080, 14318 (OTLP) |

- **Environments:** `testnet` (order validation), `demo` (*paper trading*, where the agent runs today) and `prod`. It is the same image; only `TA_BINANCE_ENV` and the keys change.
- **Where it runs today:** since 2026-11-30, on an OCI Always Free Ampere A1 VM (2 OCPUs, 12 GB, Ubuntu `aarch64`) in São Paulo, with a reserved IP ([oci-deployment.md](oci-deployment.md)). It needs a VPS with 2 vCPUs, at least 8 GB of RAM (SigNoz alone asks for 4 GB), a fixed IP and a **region allowed by Binance**. Every OCI region is scored in [oci-regions.md](oci-regions.md). Latency is not critical for swing trading.
  - Development and the lab stay on a Windows machine with Rancher Desktop, which has the network quirks described in the runbook (§1.2).
- **Deploy:** `git pull` + `docker compose -f deploy/docker-compose.yml up -d --build`. The Alembic migrations run at startup, and the exclusive *lock* prevents two instances during the *deploy*. Grafana here picks up a change in `deploy/grafana/dashboards` only when it starts, so such a change also needs `docker compose -f deploy/docker-compose.yml restart grafana` (runbook, §4).

## 15. Implementation decision log

| ID | Date | Decision | Reason | Discarded alternative |
|----|------|----------|--------|-----------------------|
| D-001 | 2026-09-26 | **Thin in-house client for the Binance API** (`httpx` + `websockets` + `cryptography`), instead of the official `binance-sdk-spot` SDK | The official SDK types price and quantity as `float` and serializes them with `str(float)`: `0.00001` becomes `1e-05`, which Binance rejects (`-1100`). The SDK also brings many dependencies (aiohttp, requests, websockets, websocket-client, pycryptodome) and generated code that is hard to simulate in tests. The surface needed is small: about 15 REST endpoints and the *user data stream* subscription | `binance-sdk-spot` (supports OPOCO, but with the problems above); CCXT (order lists only through the implicit API) |
| D-002 | 2026-09-26 | Python 3.14 in development and in the Docker image (project compatible with ≥ 3.12); `uv` with a lockfile. Since 2026-10-25, Python 3.15 | Every dependency has *wheels* for 3.14; `uv.lock` guarantees reproducible builds. On 3.15 only PyYAML lacks a wheel: it builds from the sdist without libyaml (pure-Python loader, used only to read `config/`) | pip + venv without a lockfile |
| D-003 | 2026-09-26 | **Asynchronous** core (`asyncio`) | The agent combines a WebSocket (*user data stream*), a scheduler, Telegram and concurrent HTTP in a single process | Threads |
| D-004 | 2026-09-26 | **100% test coverage (lines and branches)** required in CI for `src/`; `live` tests (Testnet/Demo) separated by a marker | Full coverage requirement. What depends on the real exchange is validated separately, without making the default suite depend on the network | Partial coverage |
| D-005 | 2026-09-26 | **In-memory simulated Binance** (`tests/support/fake_binance.py`) for the integration tests: HMAC signing, OPOCO/OCO, triggers with trailing, locked balances and fault injection | Test the critical flows (protection, idempotency, recovery) end to end, deterministically and without a network | Only per-endpoint mocks (they do not exercise the chaining of states) |
| D-006 | 2026-09-26 | Automatic retry **only** on a proven connection failure (request not sent). An unknown status (read timeout, 5xx, `-1006`/`-1007`) leads to a **lookup** by the client ID; if not found, `OrderOutcomeUnknownError` is left to the reconciliation | Binance accepts repeating a `listClientOrderId` after the previous list has finished, so resending blindly can duplicate positions | Resending with the same ID |
| D-007 | 2026-09-26 | Protection swap = cancel the list + create the new OCO; if the new OCO is **rejected**, **sell at market** (*fail-safe*); if the old list had already finished, nothing is sent | There is no atomic *order list* replacement in the API; the position can never be left unprotected | Keep the position unprotected until the next reconciliation |
| D-008 | 2026-09-26 | **asyncpg** driver for PostgreSQL | Asynchronous `psycopg` does not work with Windows' default *event loop* (Proactor). asyncpg works on Windows and Linux and is mature | psycopg 3 with a forced `SelectorEventLoop` |
| D-009 | 2026-09-26 | Agent lists without a matching position (**orphans**) produce a **critical alert, with no automatic action** | Without the context of the original decision (policy, profile), any automatic action would be a guess. The list itself already protects the balance on the exchange | Adopt the list by creating a synthetic position |
| D-010 | 2026-09-26 | **Re-protection** resolves the policy over the **real average entry price**. The TP activation and target move up to at least +10 bips over the current price, and the original stop is kept. If the price has already crossed the stop, the position is **sold at market** | Preserves the original risk plan without producing orders rejected for "immediate trigger" | Recompute the protection from the current price (it would change the risk) |
| D-011 | 2026-09-26 | The positions' state is **always derived from the exchange**: User Data Stream events only trigger the (REST) sync of the affected position; stream reconnections trigger the full reconciliation | A single derivation logic (`assess`), robust to lost, duplicated or out-of-order events | Apply the events incrementally to the local state |
| D-012 | 2026-09-26 | **60 s grace period** before concluding that an intent with no record on the exchange was never accepted; order IDs are **never reused** (`seq` always moves forward) | Binance's queries (the "Database" source) may lag a few moments behind the matching engine | Decide immediately based on a single lookup |
| D-013 | 2026-09-26 | **USDT** quote asset; timeframe **per profile** (today both profiles use 4h, D-028); **tiers by USDT volume** on Binance itself (BTC/ETH = *core*; the 24h volume ranking defines *large*/*mid*/*small*) | User's decision: higher liquidity and no external dependency (CoinGecko remains an optional improvement) | Market cap through CoinGecko |
| D-014 | 2026-09-26 | Backtesting lab = **official Freqtrade through Docker**. The "shell" strategy imports the same production `trade_agent.signals` and replicates the native protection (capped ATR stop, trailing TP with activation, risk-based size). `lab/walk_forward.py` generates the configuration from `config/profiles.yaml` (single source) | A mature backtester without mixing Freqtrade's pinned dependencies into the agent | Freqtrade in the same venv; an in-house backtester |
| D-015 | 2026-09-26 | Technical analysis in `float64` (TA-Lib/pandas); order prices and quantities always in `Decimal` | TA-Lib requires `float64`. The boundary is at order building (`round_price`/`round_qty`) | Decimal in the analysis (slow, not supported by TA-Lib) |
| D-016 | 2026-09-26 | Entry setups only **with the trend** (fast EMA > slow, also on the breakout) and with a **regime filter**: the benchmark (BTC) above its own slow EMA; can be turned off per profile (`signals.use_regime_filter`) | The first *walk-forward* showed *altcoin* buys with BTC falling and breakouts against the trend. These are classic filters, defined before the optimization | A regime filter only through the LLM (Phase 4) |
| D-017 | 2026-09-26 | Lab method: **walk-forward with optimization**. *Hyperopt* (`SharpeHyperOptLossDaily`, fixed seed; 150 epochs since 2026-10-01) on the **12 months before** each quarterly validation window; the chosen parameters are applied unchanged to the next window. The profile's **risk** parameters (maximum stop, risk per trade, maximum size) are **never optimized**. Comparison with the *buy & hold* of the basket and of BTC | Evaluates out of sample and avoids choosing parameters by looking at the test period | Backtest with fixed parameters (used only as a baseline); optimizing the whole period |
| D-018 | 2026-09-26 | **Superseded by D-028.** Phase 3 result: **conservador (4h) calibrated** with the medians of the *walk-forward* trainings (no *break-even*, exit by score on the 1st cycle, as in the lab) and **moderado (1h) disabled**. With a fixed stop, `protection.stop` (`atr_mult`, `max_pct`) is the **single source** of the ATR stop in the agent and in the lab | User's decision based on [lab-results.md](lab-results.md): positive out-of-sample expectancy only for conservador | Keep the illustrative parameters; iterate more in Phase 3 |
| D-019 | 2026-09-26 | Analyst in **two steps**: (a) optional web verification in free text with sources; (b) **structured reading without tools** (JSON Schema). Headline triage with `claude-sonnet-5`; reading with `claude-opus-5` (*effort* `high`); cap of **US$ 5/day** | User's decision (models and budget). The documentation does not guarantee *structured outputs* together with server tools; separating the steps also isolates the untrusted web content from the step that decides | A single call with search and schema |
| D-020 | 2026-09-26 | MVP sources (all public, keyless): Binance website announcements, RSS (CoinDesk, Cointelegraph, The Block, Decrypt), Fear & Greed (alternative.me) and *funding*/*open interest* from Binance Futures. Configured in `config/research.yaml` | User's decision; each source fails in isolation | CryptoPanic and other paid sources |
| D-021 | 2026-09-26 | Analyst evaluation with **31 labeled cases** (19 historical with paraphrased headlines and 12 synthetic with fictional assets, including prompt injection), running only step (b), **without web search** | Avoids the search's hindsight bias. The synthetic cases reduce the effect of the model already knowing the historical events | Evaluate with web search; historical cases only |
| D-022 | 2026-09-26 | Telegram through a **thin in-house client** (Bot API with `sendMessage` and `getUpdates` in *long polling*, through httpx). A single authorized `chat_id`; other chats are ignored and recorded; `/flatten` requires a confirmation code (2 min); the *offset* is persisted before running the command (at most one execution) | User's decision: a few lines, no framework, testable with respx (similar to D-001) | python-telegram-bot |
| D-023 | 2026-09-26 | Decision cycle **at the candle close** of each profile (+20 s), as in the lab. With the `TA_TRADING_ENABLED` lock off, the agent runs in **simulation**: it decides and records, without sending orders. The analyst is only called when there are setups or positions | User's decision; simulation makes it possible to watch the agent on Demo/production without risk | A fixed interval |
| D-024 | 2026-09-26 | Stop conditions with the values of doc 03 §10.3, measured on the **agent's equity** (managed capital + realized + open PnL, at the sell price); the day open and the peak are persisted. USDT peg from the median of USDC/USDT and FDUSD/USDT. States only escalate through triggers; `flatten` → a marked `HALTED` (it does not repeat) | User's decision (values). Balances that do not belong to the agent do not distort the losses | Equity of the whole account |
| D-025 | 2026-09-26 | Observability: `telemetry_snapshots` every 5 min (from the 1-min risk snapshot), an external heartbeat by URL (Healthchecks.io), **Grafana 12.2 provisioned as code**: 5 dashboards generated by `scripts/grafana_dashboards.py`, a *datasource* with a **read-only** user (`grafana_ro`) and 3 rules independent of the agent (no telemetry, unprotected position, drawdown) with a Telegram contact point. The `chatid` is rendered at container startup, because Grafana turns numeric environment variables into numbers. Later extended with the logs dashboard (6 in total), Loki and Alloy, traces in Jaeger and SigNoz in parallel (§12.1) | Checked on a real Grafana: provisioning, 34 queries through the API and evaluation of the rules | Prometheus + exporter; alerts only from the agent |
| D-026 | 2026-10-02 | Each stop trigger acts **once per occurrence**. The firing is recorded (`checkpoints`, `risk.fired`) while the condition holds; the trigger only acts again if it clears and comes back, or if it gets one full limit worse (4 → 8 consecutive losses; daily loss of 3% → 6%; drawdown of 15% → 30%). A trigger held back by a more restrictive state stays armed and acts after the `/resume` | User's decision (re-firing). Incident of 2026-10-02: with 4 consecutive losses, the condition kept holding, the 12h pause was extended and alerted every minute (890 alerts) and each `/resume` lasted until the next evaluation | Re-fire only when the condition clears; re-fire on every worsening (5th loss) |
| D-027 | 2026-10-03 | The universe is built **on every decision cycle**, with the volume ranking of the moment. The cache drops to 5 min, shorter than the shortest timeframe (15m), and only lets the profiles that close a candle together share one build, under a lock | With a 6 h cache and 4 h cycles, every other cycle used the previous cycle's universe. An asset breaking out on strong volume climbs the ranking precisely during those hours, and was left out: on 2026-10-03, ONE and AR (breakout, score 0.85) and RESOLV and SAND did not make it into the cycles. Cost: one build (`exchangeInfo` + 24h volume) per close | Keep the 6 h; a 1 h cache |
| D-028 | 2026-10-01 | Profiles `conservador` and `moderado` replaced by **`swing_trend` and `momentum_alpha`**, both on 4h. The optimized parameters (minimum score, signal filters, exit by score, take-profit and ATR stop) are the **median of the 15 trainings** of the optimized *walk-forward* (quarterly windows from 2023-01 to 2026-09, with candles since 2021-10). Risk, *break-even* and maximum holding are not optimized and keep the user's values | User's decision. Out of sample: `swing_trend` +107.27% compounded (7/15 positive windows, worst window drawdown of 11.20%) and `momentum_alpha` +34.36% (10/15, 13.68%), both below BTC *buy & hold* (+375%) ([lab-results.md](lab-results.md)) | Keep `conservador` and `moderado` |
| D-029 | 2026-10-07 | The profiles that close a candle together do the **buying step one at a time**, under an engine lock, with the active positions **read again at that moment**. The rest of the cycle (signals, research, exits) still runs in parallel | Each profile read the positions at the start of the cycle, and the research takes minutes before the purchase: on 2026-10-04, `swing_trend` and `momentum_alpha` bought STRKUSDT in the same minute (245 USDT in one asset, against `one_position_per_asset`), and the analyst classified the same news twice | Run the profiles in sequence (the second would wait for the first one's research) |
| D-030 | 2026-10-07 | The analyst's `exposure_multiplier` scales **only the size** of each position, applied after the size limits (risk, `max_position_pct`, budget and *tier*), and **not the number of slots**. With exposure 0, no entry (reason `exposição zero`, zero exposure) | Applied to the slots too (`floor(slots × exposure)`), caution counted twice: with 2 slots, any reading below 1.0 left 1, and on 2026-10-05 `momentum_alpha` refused 4 candidates for "sem vagas" (no slots) with 1 open position (exposure 0.85). Applied only to the risk budget, it did not hold when another limit defined the size (SPCXBUSDT, capped by the *tier*) | Round the slots to the nearest or up; keep rounding down |
| D-031 | 2026-10-07 | In `reconcile_mismatch`, **orphans count right away**, and **check errors** (network, DNS, Binance down) **only when two reconciliations in a row fail** | The circuit breaker pauses without a deadline, until the operator's diagnosis, and counted any error as a mismatch: on 2026-10-07, 2 min without DNS (06:00–06:02) made the 06:02 reconciliation fail, and entries stayed paused for 7 h (the 08:00 and 12:00 cycles), even though the 06:07 reconciliation came out clean. A long API outage already pauses through `api_error_rate_5m`, with a deadline | Ignore the check errors; require a minimum failure time instead of consecutive reconciliations |
| D-032 | 2026-10-08 | The profiles of the same timeframe share **one research per candle close**: each profile brings its candidates, the first one waits up to 2 min for the others, and a single cycle researches the union (one per symbol, best TA score). A profile that arrives after the research started researches its own candidates, so they are never left without the analyst | With one research per profile, a close with candidates in both profiles cost almost twice as much for nearly the same reading (from 2026-10-06 on, about half of the research calls were duplicates), and on 2026-10-06 the two concurrent cycles crossed the daily cap together (US$ 5.53) | One scheduled job per timeframe (would change the task names, traces and events per profile); reuse the first profile's reading (the second profile's candidates would go without the analyst) |
| D-033 | 2026-10-08 | The LLM daily cap is checked **once per research cycle**, before its first call; a started cycle runs to the end | Checked before every call, the cap let the web step (about 83% of a cycle's cost) run and then refused the structured reading: on 2026-10-06 at 20:03, two cycles paid US$ 0.90 and produced nothing, and the 20:00 cycle ran without the analyst. The overshoot is at most one cycle | Estimate the cycle's cost and require that much budget left (more configuration, and the estimate varies by cycle) |
| D-034 | 2026-10-16 | Lab calibrations use **5m intra-candle exits** (`--detail 5m`), simulate the agent's *break-even* and maximum holding, and compare **fixed-parameter variants** chosen on 2023–2024 and confirmed on a 2025–2026 holdout. `momentum_alpha`: stop cap 6.5% and TP activation 13% | With 4h candles only, *hyperopt* chose tight trailings that only win because Freqtrade assumes the high came first: the optimized `swing_trend` fell from +107% to −5% with the 5m detail. The `momentum_alpha` change held on the holdout (−0.02% → +6.98%); the same change in `swing_trend` did not (+26.86% → +9.47%) and was not adopted | Per-window *hyperopt* (D-017) as the calibration (overfits with ~40 trades per training); adopting the best design variant in both profiles; more risk per trade; new `trend_daily` and `breakout_alt` profiles ([lab-results.md](lab-results.md)) |
| D-035 | 2026-10-16 | Optional **ATR-based take-profit activation** (`take_profit.activation_atr_mult` + `activation_max_pct`): k × the entry's ATR%, with `activation_pct` as the floor; off by default, and the lab simulates it the same way | Test whether an activation that follows volatility keeps the gain of the 13% activation in strong trends without losing it in calmer regimes. In `swing_trend` it lost to the fixed 9.7% on the design period for every k (4, 5, 6 and 5 bounded to 9.7–13%), so no profile uses it | Fixed activation per regime (needs a regime detector); activation as a multiple of the stop distance (the stop is capped at `max_pct` in most entries, so it barely varies) ([lab-results.md](lab-results.md), section 2.1) |
| D-036 | 2026-10-17 | New experimental **`alt_atr`** profile (4h, large and mid, 5% of the capital, taken from `momentum_alpha`: 35% → 30%) with a **fixed 10.9% activation**: with the stop at its 7% cap the R:R is 1.49, so the Risk Guard refuses the most volatile entries. The lab now also simulates the Risk Guard's minimum R:R, with the same tolerance as the agent's Decimals | 15 windows +30.71% (design +20.26%, holdout +8.69%), worst window drawdown 6.62%: the smallest loss in 2025–2026 among the variants. The holdout had been used before, so the small share limits the cost of being wrong while the Demo validates it | 5 × ATR, 8–16% (+48.93% over 15 windows, but only +1.05% in 2025–2026 and drawdown 10.09%); fixed 11% (R:R exactly 1.5 at the cap, so those entries pass: −5.17% in 2025–2026); a larger share ([lab-results.md](lab-results.md), section 2.3) |
| D-037 | 2026-10-21 | Strict TA-first LLM authority: cap the blended score at the technical score; retain veto and exposure reductions. The review request for an uncapped default was escalated directly to the operator, who reconfirmed keeping strict asymmetry as the default. | Positive sentiment previously could approve a setup below the TA threshold. This changes selection and can reduce entries; it is not a profitability claim. Compare independent TA-only and TA/LLM portfolios before attributing economic value. | The review proposed a per-profile opt-in with an uncapped default. That default was not accepted in the subsequent direct clarification; no strategy toggle is introduced by this review. |
| D-038 | 2026-10-20 | Prospectively subtract valued third-asset commissions from realized PnL when a position is finalized. Preserve the fill, conversion source/time and unresolved valuations; do not rewrite older closed positions. | A historical one-minute candle open is an auditable proxy, not an exact tick. Known fees now affect equity, daily-loss and consecutive-loss triggers. Older unadjusted PnL and new fee-adjusted PnL are not directly comparable without explicit reconciliation; unresolved conversions make totals provisional. | Keep excluding third-asset fees (overstates returns); retroactively rewrite history or substitute current prices (not authorized). |
| D-039 | 2026-10-22 | **Stop-noise filter** `signals.min_stop_atr`: no setup when the stop, after the profile's cap, is narrower than k ATRs. `swing_trend` k = 1.5 (no entry with an ATR above 3%), `momentum_alpha` k = 2 (above 3.25%); `alt_atr` unchanged. The lab gets `--alts`: 18 volatile alts that only trade while their 24h volume reaches the universe's 5 M USDT, as in the agent. Re-checked on 999 candles (D-040), with the lab's startup trimmed by date: same `k`, see `lab-results.md` §2.7 | On Demo (2026-10-01 to 10-22), 45 positions, −70.62 USDT, 27% hit rate: breakouts on alts that only join the universe during a pump (24h volume about 10× its 30-day median), with the 4.5–5% cap leaving a median stop of 0.9 ATR (median time to the stop: 2 h). The static tier lists never had these alts. With `--alts` the baselines lose in 2023–2024 (−21% and −23%, window drawdown 21–26%). With the filter, the 15 windows of the portfolio go from +3.2% to +66.4% (worst window −14.9% → −4.2%), and from +65.2% to +62.2% with the tier lists only. The filter gives up the alt seasons (2025-Q3), and the 2025–2026 holdout had been used before, so the Demo validates it. Operator's choice between the options presented | Filter on stretched entries (close ≤ 3 ATR above the EMA 50); pullback-only setup; limit entry 0.5 ATR below the close; exit at RSI ≥ 80; universe by the 30-day median volume; k = 1.5 in `momentum_alpha` (drawdown 16% with the alts) ([lab-results.md](lab-results.md), section 2.4) |
| D-040 | 2026-10-22 | **Indicator history of 999 closed candles** (`FeatureParams.history`) in the agent and in the lab: the agent fetches 999 candles per asset and for BTC instead of 251 (`warmup + 50`), and the lab's strategy uses them as Freqtrade's `startup_candle_count` instead of 201; `--download` fetches 6 months of warm-up on 4h | TA-Lib starts the EMA 200 from the SMA of its first 200 candles. After 251 candles that seed still weighs ≈ 60% of the EMA; after 999, ≈ 0.03%. On the `swing_trend` and `momentum_alpha` pairs in 2025–2026, the agent's 251 candles changed 17–19% of the entry signals against the whole history, and the lab's 201-candle startup (each window started at the seed) changed 8–9%; with 999 candles neither changes any. COMPUSDT (Demo, 2026-10-20) was bought on a breakout that the full history does not show. One klines request (1000 candles, the last one open) weighs 2, as before | 500 candles (still 2.7% of the signals differ); 750 (no difference in the sample, less margin); paging beyond 1000 candles (one more request per asset for no measured gain) ([lab-results.md](lab-results.md), section 2.5) |
| D-041 | 2026-10-25 | **More risk per trade and a 13% activation in `swing_trend`**: `swing_trend` risk 1.2% → 1.5% and activation 9.7% → 13%; `momentum_alpha` risk 1.5% → 2.0% | On the corrected lab (`lab-results.md` §2.8–2.9), both former rejections of D-034 win on both periods, and the 65/30/5 portfolio over 15 windows goes from +64.49% to +88.44% (tier lists) and from +58.19% to +71.79% (`--alts`), with every profile's worst window under 13% (`momentum_alpha` on `--alts`: 12.89%). The gain comes from the risk: on `--alts` the activation lowers the holdout. The drawdown grows with the risk. Four stops in one day now cost about 3.2% of the capital, above the 3% daily-loss pause, which the lab does not simulate. The holdout had already been used | Risk only, without the activation (better holdout on `--alts`: +16.72% vs +14.79%); keep the current values |
| D-043 | 2026-10-27 | **The market regime and the stop-noise filter on record:** each `decision.cycle` event carries `setups`, `stop_noise` (the setups only `min_stop_atr` removed, D-039) and `regime` (BTC's close, its EMA 200 and the distance in %). Each flip of the regime, per timeframe, is a `market.regime_changed` event and a Telegram message; the first reading is only recorded, and a checkpoint keeps a restart from announcing it again. Metrics `trade_agent.market.regime`, `trade_agent.decision.setups` and `trade_agent.decision.stop_noise`, with panels in Grafana (*Visão geral*, *Decisões e pesquisa*) and SigNoz (*Operação*) | From 2026-10-22 12:00 UTC BTC closed below its EMA 200 and no profile found a setup. With D-039 to D-041 deployed on 10-23 and 10-25, five days without orders looked like the new rules' fault, but replaying the cycles with the old rules (251 candles, no `min_stop_atr`) also gave zero setups: only the regime filter (D-016) blocked them, and nothing showed it (the cycle only said `sem candidatos`) | A Grafana alert over the events (it depends on the agent anyway and needs its own state to fire once per flip); announcing the first reading at every start; counting the setups the regime blocked (one more evaluation per asset) |
| D-042 | 2026-10-25 | **Deprecated APIs after the exact pins of PR #36:** replace only what has an equivalent on every supported version: `path_separator = os` in `alembic.ini` (Alembic 1.16+), `validate_by_name` instead of `populate_by_name` (Pydantic 2.11+), and `Generator`/`AsyncGenerator` instead of `Iterator`/`AsyncIterator` as the return type of `@contextmanager`/`@asynccontextmanager` (deprecated in typeshed). Kept on purpose, by the operator's choice: `re.match`/`Pattern.match` and the `peer.service` span attribute | Python 3.15 soft-deprecates `re.match` (no warning, no removal planned), and its replacement `re.prefixmatch` does not exist before 3.15, while the project supports ≥ 3.12 and the lab's Freqtrade image runs 3.14. The OpenTelemetry semantic conventions replace `peer.service` with `service.peer.name`, still at Development status; renaming it changes the spans Jaeger and SigNoz receive | `re.prefixmatch` with Python 3.15 as the minimum; emitting `service.peer.name`, alone or next to `peer.service` |
| D-045 | 2026-10-28 | **`momentum_alpha` risk per trade back to 1.5%** (D-041 had raised it to 2.0%); `swing_trend` keeps D-041 (risk 1.5%, activation 13%) | With the lab's stop at the agent's price (`lab-results.md` §2.11, PR #40: before, the lab's stop sat about 0.2% above the agent's), `momentum_alpha` at 2.0% has a 13.28% worst design window on `--alts`, above the 13% cap the calibrations choose by (§2.7 and §2.9; 12.89% before the fix). At 1.5% it is 10.09%, and the extra risk's gain on `--alts` was in the design only (holdout +4.55% vs +5.66%). The 65/30/5 portfolio over 15 windows: +79.76% → +77.44% on the tier lists, +65.42% → +64.85% on `--alts`, whose holdout goes from +12.11% to +12.41%. Four stops in one day (two per profile at their caps) cost about 2.9% of the capital instead of 3.2%, below the 3% daily-loss pause. Operator's choice between the options presented | Keep D-041 as it is; also return `swing_trend`'s activation to 9.7% (better holdout on `--alts`, but 13% wins the design on both baskets, and §2.8's rule keeps the current value unless another one wins the design on both); an untested 1.75%, a new fit on the same period |
| D-044 | 2026-10-28 | **Pair-local strategy families:** a profile names its `family` (default `legacy`, every current profile bit for bit as before). `pair_pullback_rsi`, `pair_volatility_breakout` and `pair_range_reversion` (`signals/local.py`) decide entries, stops, targets and technical exits on the pair's own candles: no regime filter, no relative strength, and the engine goes on without the benchmark. They carry a scope risk budget (`risk`: cost in the sizing, cap on the open risk, marked-to-market daily loss, losing streak, a drawdown that stops new entries until a review, re-entry wait after a stop), which the production Risk Guard and the lab run with the same code (`risk/scope.py`, §10.3); `config/profiles.yaml` carries them disabled. The lab receives every profile value and checks the values the strategy used (`trade_agent_profile.json`, `check_effective`). The regime alert and the dashboards name the profiles that use the regime filter | BTC below its EMA 200 since 2026-10-22 left every profile without a setup; the question was whether rules on the pair's own candles have an edge after costs. On 2023-01 → 2026-09 (exploratory: the period was already used to select the current profiles), `lab-results.md` §2.10: `pair_pullback_rsi` **inconclusive** (positive, but 21–25 trades in 44 months and only 2 with BTC below its EMA 200; the one change that brings more trades has no edge), `pair_volatility_breakout` **rejected** (negative expectancy with the interval below zero in every variant) and `pair_range_reversion` **rejected** (no trade: its target never gives the 1.5 R:R). The parity check found four silent lab problems (parameters loaded after `bot_start`, values rounded to `decimals`, refused entries retried within the candle, stops mislabelled as trailing), all fixed, and the legacy profiles' lab trades are unchanged | Turning the regime filter off in the current profiles (group B: less return on all three) or removing their relative strength (group C: much less in `swing_trend` and `momentum_alpha`); enforcing the scope budget only in the lab, with the configuration refusing the families enabled (the operator chose production as well); enabling the families with a share of the account |
| D-046 | 2026-10-30 | **The pair-local profiles enabled on the Demo**: `pair_pullback_1h`, `pair_breakout_1h` and `pair_range_1h` at 10% of the capital each (100 USDT, the lab's virtual capital), the 30% taken from `swing_trend` (65% → 35%, 350 USDT; its largest position goes from ~273 to ~147 USDT). `momentum_alpha` (30%) and `alt_atr` (5%) unchanged | Operator's choice, to run the pair-local families live. The lab's verdicts stand (`lab-results.md` §2.10: `pair_pullback_rsi` inconclusive, `pair_volatility_breakout` and `pair_range_reversion` rejected); their scope budget (D-044) limits each one. The first enable, on 2026-10-30, left the shares at 1.30: `StrategyConfig` refused it and the agent restarted in a loop from 03:51 to 06:04 UTC (the 04:00 cycle was lost, alert `ta-no-telemetry`, no open position) | The 30% taken 20% from `swing_trend` and 10% from `momentum_alpha`; the pair-local shares halved to 5% each, with 15% from `swing_trend`; the profiles back to disabled (D-044) |
| D-047 | 2026-11-02 | **Strategy review after the first Demo month:** risk per trade 1.5% → **0.75%** in `swing_trend` and `momentum_alpha`; **`break_even_intrabar`** on the three legacy profiles: the *break-even* is checked on the bid every minute (`watch_break_even`), once per position, which also stops the cycle from repeating the OCO swap while the price stays above the trigger; the analyst and the pair-local profiles (D-046) unchanged. The lab gains the review's matrix (`lab.experiments --matrix review`) and a forward window, 2026-09-01 → 2026-11-02, after every calibration's data | 47 Demo trades, −74.83 USDT, made by the profiles D-039, D-041 and D-045 replaced, in a month negative for every variant the lab can run (`lab-results.md` §2.12), plus costs the lab does not carry (the analyst, US$ 61.37 in a month; the entries +0.46% over the open after the research's 3.4 min). No filter on the current features separates the Demo's winners from its losers. The strategy's own lab path at 65/30/5 and 1.5% reached a 23–26% drawdown, above the 15% halt; at the D-046 shares, 0.75% keeps it at 7.7–9.1% (1.5%: 14.8–17.6%). The intrabar *break-even* wins the design and the holdout on both baskets in `momentum_alpha`, wins the design in `swing_trend` and loses it in `alt_atr`, and the forward window (12–20 trades) is against it everywhere: enabled on the three by the operator's choice, with the Demo as its validation. The cycle repeated the swap (10 `protection.adjusted` events for ~5 positions) | The analyst off (production equal to what the lab tests, no cost, entries 20 s after the close) or without the web step at US$ 1 a day; the pair-local profiles off (`pair_breakout_1h` rejected and already −1.13 on 2 trades; `pair_range_1h` never trades) or `pair_pullback_1h` alone; 1.0%, 1.2% or 1.5% of risk (the lab path above the halt at 65% in `swing_trend`); the *break-even* off or on `momentum_alpha` alone (the review's own rule) |
| D-048 | 2026-11-04 | **Grafana's SQLite in WAL mode, with query retries** (`GF_DATABASE_WAL`, `GF_DATABASE_QUERY_RETRIES: 5`). The alert rules keep `execErrState: Alerting` | On 2026-11-04, from 14:33 to 14:41 UTC, Grafana's own database returned `SQLITE_BUSY` (95 log lines, none in the previous 24 h). The data source lookup failed on the first attempt and `ta-unprotected` fired as critical with no position open. What held the lock was not identified: no container event in the window, and the test containers started afterwards. In the default journal mode a writer blocks the readers, so WAL removes this failure whoever the writer is | `execErrState: Error` or `KeepLast` (a protection rule that cannot be evaluated must not stay quiet); Grafana's database on PostgreSQL (one more database and migration for a single-user instance) |
| D-049 | 2026-11-04 | **Grafana runs only the plugins bundled in its image** (`GF_PLUGINS_PREINSTALL_DISABLED`, in `deploy/stack.yml` and in the smoke stack). The plugin copies already in the `grafana` volume must be removed once when this is deployed: they take precedence over the bundled ones whatever the version, and nothing would update them any more | By default each start checks grafana.com and replaces any plugin with a newer version, so the pinned image ran `grafana-postgresql-datasource` 13.0.6 instead of its bundled 13.0.4, a version the smoke stack never tested. The plugin is unregistered during the download: on throwaway stacks a rule evaluated in that gap failed with `plugin.notRegistered` and passed on its third attempt, about 2.4 s later. The Postgres plugin's gap was 2.4-2.8 s, and other plugins reached 32 s on a loaded machine. A longer gap would exhaust the attempts, and `ta-unprotected` (`execErrState: Alerting`, `for: 0s`) would page at once. No alert was seen firing from this gap. It is not the cause of the `SQLITE_BUSY` of 2026-11-04: the plugin folders' dates show no replacement between 14:13 UTC on 2026-11-03 and 16:13 UTC on 2026-11-04 (`mssql`, replaced again at 16:13, cannot be ruled out), and a throwaway stack with the installer disabled and no WAL also fired on `SQLITE_BUSY`. Cost: plugin fixes arrive only with an image upgrade, which is when the smoke tests run on them |
| D-050 | 2026-11-04 | **The agent records the A/B tape that `lab.paper` replays**, on by default (`TA_TAPE_ENABLED`). `tape_decisions`: one row per profile per cycle, with every candidate the entry planner received, the exposure multiplier, the live state and the research status, also when the state blocks entries. `tape_quotes`: bid/ask at the risk check's cadence for a watch-list (symbols with a setup within the longest enabled `max_holding` plus one day, and the active positions, rebuilt from the tape at startup), pruned after 120 days; decisions are kept. `scripts.tape_export` writes an interval as the replay's JSONL, read-only. No trading semantics change: the cycle's one `book_tickers()` still prices the entries inside the entry lock, a blocked cycle now makes that same request for the tape alone, and a failure of the tape only logs a warning | D-047 weighed turning the analyst off (US$ 61.37 in a month) with no measure of what it contributes, and every Demo month without a tape is a month the A/B cannot use. This is the instrument only: running the A/B, reading it and any change to `llm.weight` stay with the operator. Measured with synthetic rows at the Demo's rate (90 cycles a day, 46 candidates each) and 30 watched symbols: 630 MB on disk and a 102 MB `pg_dump -Fc` at 120 days (runbook, §4), against 20 MB of database before it | Recording in `events` (its rows feed the dashboards and `recent_events()`, and a cycle is about 65 KB of JSON); recording quotes for the whole universe (every evaluated symbol each minute, most of which no paper account could ever hold); a JSONL file written by the agent instead of the database (no transaction or retention, one more volume to keep, and no query to rebuild the watch-list at startup) |
| D-051 | 2026-11-05 | **The candle-close schedule follows the wall clock, and a late cycle does not enter.** The wait reads the clock every 30 s, so closes missed while the host slept become one late cycle, 60 s after the wake-up is noticed (`schedule.late`). A cycle whose candle closed more than 20 min earlier (`MAX_ENTRY_LATENESS`, `decision.entries_skipped_late`, `stale_candle` in its report) runs the exits, the *break-even* and the analyst's veto, but neither buys nor reaches the A/B tape | asyncio's timers stop while the host sleeps, so a wait resumed where it stopped: after the 2026-11-04 sleep (22:52 → 10:43 UTC), the 1h cycle ran at 10:53 on the 10:00 close, and the 4h cycle would have run near 11:52 on the 08:00 close. A buy on a signal hours old is not what the lab validated, since it fills at the next candle's open. 20 min covers every one of the 47 Demo entries so far (median 3.4 min after the close, 15.2 at most), with the research inside. The 60 s wait is because DNS failed for about 15 s after that wake-up, and a failed cycle would lose its exits and add to the API error rate | Running the missed cycle with entries (the bug); skipping it until the next close (a due exit could wait up to 4 h); one cycle per missed close (each would read the same last candle); keeping late cycles on the tape (its paper accounts would buy on the old signal the agent refused); a limit per timeframe (the research takes the same minutes on 1h and 4h) |
| D-052 | 2026-11-19 | **Lead traders of Binance Spot Copy Trading as a signal:** the `lead_consensus` family, the `leads` package and the `lead_consensus_1h` profile, enabled with 10% of the capital (5% taken from each of `pair_breakout_1h` and `pair_range_1h`). The agent follows up to 6 lead portfolios of the public 90-day ranking, chosen on age, own balance, ROI, drawdown, Sharpe ratio, the copiers' loss, the weeks and the last 30 days of the PnL curve, and the trading rhythm. It buys an asset only when the traders that bought it in the last 24 h outnumber the ones that sold it by 2 **and** the pair's own candles confirm, with its own size, structural stop, 2R target and the pair-local risk budget; a sell consensus or a local downtrend is a technical exit. The data comes from the website's own endpoints, read by a tracker apart from the cycles: without a fresh reading no entry goes out (§6.4) | The operator's request, with the four decisions it left open answered on 2026-11-19. The official Copy Trading API has two endpoints, both about the caller's own lead status, so the website's ranking is the only source; the announcements are already read from the same kind of endpoint (D-020). Spot lead traders trade the agent's own market: no leverage, no shorts, the same symbols (the Futures ranking has tokenized stocks the Spot lacks). A ranking by return misleads: on 2026-11-19 the first Futures portfolio by Sharpe ratio showed a 0% drawdown and a 95% hit rate, and almost all of the 12 largest Spot PnLs had losing copiers. The ranking's ROI curve is diluted by deposits (+84% to +23% in three days with the PnL unchanged), so the weeks and the recent gain come from the PnL curve. There is no history of the traders' trades to backtest: the lab refuses the family, the Demo is the validation, and the share comes from the two profiles the lab rejected. **Known limits:** the endpoints are undocumented and may change or be closed, and whether Binance's terms allow reading them automatically was not confirmed (the terms page did not load its text); on 2026-11-19, with BTC below its EMA 200 for four weeks, 5 of the 150 best-Sharpe portfolios passed the figures and 1 was followed, so with `min_backers` 2 the profile opens nothing until more traders qualify; at 50 USDT, `pair_breakout_1h` no longer fits a stop above about 4.7% in Binance's 5 USDT minimum, and `pair_range_1h` hardly fits any (it had no trade at 100 USDT either) | Futures lead traders (5,516 portfolios against 2,202, but leveraged, long and short), alone or as a second profile; replicating the traders' trades; the consensus alone, without the candles; the consensus as a filter or a ranking bonus of the existing profiles; the share from `swing_trend` or proportionally from every profile; a single followed trader (`min_backers` 1); the ranking's ROI curve for the weeks and the recent gain; a criterion on the copiers' PnL being positive (a loss of a few USDT refused sound portfolios: the tolerance is 5% of their money) |
| D-053 | 2026-11-19 | **`lead_consensus_1h` with 40% of the capital, deciding every 10 minutes.** The share went from 10% to 40% with the total kept at 100%: `pair_breakout_1h` and `pair_range_1h`, both rejected by the lab (7 Demo trades for the first since 2026-10-30, none for the second), are off and gave their 5% each, and `swing_trend` (35% → 25%) and `momentum_alpha` (30% → 20%) gave 10% each. The new profile option `cycle` makes a `lead_consensus` profile decide at the start of every cycle on the last closed candle of its timeframe, because the traders' trades arrive between the closes and the candles do not. Only that family accepts it, in whole minutes, at least 5, dividing the timeframe. The 1h candles keep the confirmation, the stop and the risk budget, so the name, the code and the scope stay. The D-051 lateness counts from the start of the cycle the run falls in, so it no longer holds back this profile's entries between the closes; what guards its inputs is the closed-candle reading and `max_data_age`. The traders are read every 10 minutes (`poll_interval`, was 15): one request per followed trader, up to 6. Each cycle builds the universe again (5-minute cache) and records its decision on the A/B tape: 144 rows a day instead of 24, of about 11 kB each, while the two profiles turned off record 48 fewer. |
| D-054 | 2026-11-20 | **`temp_cp_trade_validation`, a temporary profile that makes the copy trading flow run.** `lead_consensus_1h` lends it half of its 40%: 20% each. It is a `lead_consensus` profile on 15m candles with `cycle: 15m` that follows the 6 lead portfolios with the most trades per day, whatever their results, and buys on one of them. Two selection options make it possible: a performance criterion may be `null` (not checked) and `rank_by: activity` orders the eligible portfolios by their trades per day instead of the score. A `cycle` may now equal the timeframe (the same as none). The ranking has no trade count, so in that mode the tracker reads the pool in its order until `shortlist` (20) candidates are eligible, an idle one at the cost of its trades alone; cutting the first 30 by Sharpe ratio before their trades were read could leave it following nobody (the review of PR #60). The trades per day also go to the followed traders' figures and the *Copy trading* dashboard | The operator's request: with the market down, `lead_consensus_1h` has never opened a position, and none of its 81 cycles since D-053 saw a buy consensus, so neither the consensus nor the entries, protection and exits it leads to had run. On 2026-11-20 its ranking followed 1 trader of 150, and its `min_backers` is 2. A read-only ranking through the tracker on the same day read the whole pool (146 candidates passed the figures, 170 requests), found 19 eligible and followed 6, trading 11 to 26 times a day, with 6 assets in a buy consensus and 7 in a sell one; the first 30 by Sharpe ratio alone had 7 eligible, trading at most 20.9 times a day. The candle side and the risk budget stay, so what runs is the real flow; the 15m candles confirm more often than the 1h ones, `max_holding` 24 h turns the positions over, and the 4 h cooldown keeps a losing streak from stopping the test for a day | Loosening `lead_consensus_1h` itself (its results would no longer say anything about its strategy); a fake source or a replay of recorded trades (it would not test the real source and Binance's orders); `min_backers` 1 with the default selection (1 trader followed, who rarely trades); following by the ranking's figures alone (no trade count in the ranking: the frequency comes from each candidate's trades); turning off the candles' confirmation (it is part of the flow to validate); reading the whole pool by activity (up to 305 requests a ranking, for the most active of 150 instead of the first 20 eligible) |
| D-055 | 2026-11-20 | **`lead_consensus_1h` decides at each 1h close again and reads the traders every hour.** Its `cycle` goes from 10m to 1h (the timeframe itself, the same as none) and `leads.poll_interval` from 10m to 1h, both edited by the operator, and `max_data_age` from 45m to 90m, since the schema requires it to be at least the `poll_interval`. The `cycle` option of D-053 stays for any `lead_consensus` profile | The operator's choice. With `max_data_age` at 45m the file failed validation, so the agent would have restart-looped at its next start (the D-046 incident). The hourly reading is not aligned with the :00:20 cycle, so the reading a cycle uses is up to an hour old: 90m leaves room for the reading's own duration, and a failed reading leaves the next cycle without that trader's vote (no entry, never a wrong one). The requests for this profile drop from about 1,000 a day to 300, and its A/B tape rows from 144 to 24 | Keeping the 15-minute reading of D-052 with the hourly cycle (fresher votes, four times the requests); `max_data_age` at 1h, the schema's minimum (a reading at the poll interval's edge would stop counting before the next one) |
| D-056 | 2026-11-20 | **`temp_cp_trade_high_risk_validation`, a second flow test with every filter of its own loosened.** `temp_cp_trade_validation` shares its 20% with it: 10% (100 USDT) each. It follows the same traders (a YAML anchor on its `selection`) on 15m candles with `cycle: 15m`, and a new option of the family's candle side, `trend_filter: false`, takes the trend out of it: neither a local downtrend nor a close below the EMA 20 refuses a purchase, and the downtrend is no technical exit (the default, `true`, leaves every other profile as it was). The extension check is off (`max_extension_atr: 0`), the stop cap is 10% (the repository's ceiling for an enabled profile; 6% in the others), every tier counts, with no cash reserve, up to 5 positions of at most 20 USDT at 1% of risk each and slippage up to 50 bps, and its `risk` block has only the `cost_pct` and `global_streak: false`: no pause, open-risk cap or re-entry wait of its own, and its closed positions neither add to nor reset the global streak of losses. Its consensus counts a net purchase of 0.1% of the trader's balance within 24 h, up to 10 assets a trader, with the entry capped 20% above what they paid. The universe, `one_position_per_asset` and the other global stop conditions stay | The operator's request: a profile as permissive as possible, to validate the mechanism as a whole on the Demo. On 2026-11-20, 4 to 5 assets had a buy consensus in every cycle of `temp_cp_trade_validation`, but its 15m candles refused all of them with `par em tendência local de baixa`, so no order went out. That check is in no config, hence the option; with the entry check off, the trend's technical exit would sell at the next 15m close what the profile had just bought, so it goes too, and the exits left are the stop, the 2R target, `max_holding` 24 h and the sell consensus. At 1% of risk and the 10% cap the smallest lot is about 9.7 USDT, above Binance's 5 USDT minimum (0.5% would leave it under), and the 2R target passes the Risk Guard's 1.5 R:R at any stop. Its own tracker reads the source about 1,250 more times a day (§6.4). Out of the global streak (the operator's call, after the PR's review): with no trend check, 4 losing trades in a row are likely, and they would pause every profile for 12 h. The global daily loss (3% of 1,000 USDT) and drawdown (15%) are far above what 1 USDT of risk a trade reaches | Loosening `temp_cp_trade_validation` itself (its refusals are what shows the candle side working); config only (the trend check is in code: the profile would refuse the same assets); turning the whole candle side off (the structural stop sizes the lot, and its cap keeps a lot above the minimum); a 15% stop cap (above the repository's 10% ceiling, for stops the 15m candles hardly reach); following 10 traders instead of the same 6 (about 400 more requests a day to an undocumented source, for consensus assets the flow test already sees every cycle); exempting it from every global financial and market pause, with its result out of the global daily loss and drawdown (a wider change of the Risk Guard, the monitor and the engine, for limits it can hardly reach); exempting it from the universe's volume floor (a global setting) |
| D-057 | 2026-11-20 | **`temp_cp_trade_high_risk_validation` with 20 slots** (`max_open_positions` 5 → 20) | The operator's choice: the slots no longer cap the flow test, its 100 USDT budget does (5 lots of 20 USDT, about 10 at the 10% stop cap, at 1% of risk each) | Lowering `max_position_pct` too, for more and smaller lots |
| D-058 | 2026-11-20 | **`temp_cp_trade_high_risk_validation` with lots of at most 7 USDT** (`max_position_pct` 0.20 → 0.07) | The operator's choice, after D-057: with lots of 20 USDT its 100 USDT budget held 5 positions, and the 17:45 cycle turned 7 assets away for the budget. At 7 USDT about 14 fit. 7 is about the smallest lot whose stop leg still clears Binance's 5 USDT minimum at the 10% stop cap (6.3 USDT; the order checks it at the stop price), with some margin for rounding. The cap now binds before the 1% of risk, so each position risks at most about 0.7 USDT. The positions already open keep their 20 USDT lots until they close | 0.05, for the 20 slots: the stop leg of a 5 USDT lot falls under the minimum |
| D-059 | 2026-11-21 | **`lead_consensus_llm_4h`: the lead traders' consensus on 4h candles, with looser rules of its own and the LLM analyst's approval.** `lead_consensus_1h` gives it half of its 20%: 10% (100 USDT) each. Three changes make it possible. The `lead_consensus` family may have the LLM (the pair-local families still may not), though not together with a `cycle` shorter than its timeframe, and `lab.paper` replays the analyst's veto on its positions as the agent applies it. `llm.validation` says how the analyst validates an entry: `filter`, the default, leaves every profile as it was; `approval` also requires its explicit opinion on the asset, not negative and with at least `min_confidence`, so the candidates go to it marked `APROVAÇÃO EXIGIDA` and the *prompt* (v2) asks for an opinion on each (§6.3). And `close_above_ema: false` on the family's candle side stops refusing a close below the EMA 20, while the local downtrend still refuses and still exits (§6.4). The profile is on `approval`, with `pause_entries` and values that also serve `filter`; its selection, consensus, stop, slots and `risk` budget are in §8 | The operator's request: looser local rules to favour the return, with the LLM keeping the risk moderate; the three choices it left open were answered on 2026-11-21 (an intermediate selection that keeps 2 backers, the middle ground on the EMA, and both validation modes behind one profile parameter). The Demo showed both ends: `lead_consensus_1h` saw no buy consensus in its 116 cycles of the 48 h before, following 0 or 1 trader of 150; `temp_cp_trade_validation`, with the whole trend filter, had 440 consensus assets refused for the local downtrend and no entry; `temp_cp_trade_high_risk_validation`, without it, had closed 30 positions, 26 of them at the stop (−5.13 USDT in all). A read-only ranking on 2026-11-21 (150 portfolios, the curve and trades of 39) followed nobody on the 1h thresholds and 4 traders on these. **Known limits:** on that reading no asset had 2 backers (three had one), so entries stay rare; the analyst judges news, events and context, not the technical quality of an entry, and its approval needs the web research to cover the asset; *prompt* v2 passed 30 of the 31 earlier labeled cases, with one undue veto that v1 also gives in repeated runs, and the five approval cases added with it are synthetic, with findings written for them, so how well the real web research covers an asset is still only seen on the Demo (§7.5); a requested opinion that is neutral lowers the blended score of a `filter` profile with the same candidate at that close, which may then be turned away; and the profile has candidates with BTC below its EMA 200, when the legacy profiles bring none, so 4h closes that had no research now have one whenever it has a candidate or a position (about US$ 0.55 each on the last 9 cycles, up to 6 a day, inside the US$ 5 daily cap) | Loosening `lead_consensus_1h` itself (its results would no longer be the strict strategy's); `min_backers` 1 or the flow tests' busiest traders (refused by the operator: one trader alone, or traders chosen whatever their results); `trend_filter: false` (the high-risk test's 26 stops in 30); the candle side unchanged, only with wider values (the 15m candles refused every consensus on the downtrend alone, but a close below the EMA 20 is the next check); only one validation mode; a new `approved` field in the analyst's output (more plumbing through the reading, the tape and the replay for what sentiment and confidence already say); a `cycle` shorter than the candle (each cycle with a candidate would be a research of its own, not the 4h one it shares) |
| D-060 | 2026-11-26 | **`temp_cp_trade_validation` renamed `copy_trade_15m`, with 40% of the capital and 4 slots; `temp_cp_trade_high_risk_validation` off.** The profile keeps its code, `tcpv15m`, which its positions and order IDs carry. The high-risk flow test gives the flow test its 10%, and `swing_trend` (25% → 15%) and `momentum_alpha` (20% → 10%) give it 10% each: 400 USDT. Its `max_open_positions` goes from 2 to 4, `max_position_pct` from 0.35 to 0.175 and `risk.max_open_risk_pct` from the shared 1.0 to 2.0, so four positions at 0.5% of risk each fit both the 280 USDT budget and the open-risk cap. The enabled shares still add up to 100% | The operator's edit of `config/profiles.yaml`. With only the slots raised, the inherited open-risk cap (1% of 400 USDT) held two positions at 2 USDT of risk each, and at the 15m stops seen on the Demo (1.0–2.4%) lots of 73–140 USDT left room for two or three in the budget: hence the other two values, the operator's choice after the review. A 70 USDT lot risks about 0.9–1.9 USDT at those stops. `swing_trend` and `momentum_alpha` keep their risk per trade, so their lots at the stop cap shrink to about 25 and 12 USDT, still above Binance's 5 USDT minimum. Both at full exposure: at the 0.5 that every 4h cycle of the Demo tape carried, `momentum_alpha`'s is about 5.8 USDT (5.4 on the stop leg), so an exposure below about 0.46 refuses its entries near the stop cap. Since 2026-11-23 the Demo agent has run an earlier, uncommitted form of this edit (the high-risk test off, the flow test's lots sized on 200 USDT); the rest takes effect at its next restart. The new name is the operator's too. What is stored under the name starts over at that restart: the profile's `risk.scope.*` budget (its peak, losing streak and re-entry waits), its `risk.state.*` operating state when it has one (a pause of its own and its end) and its tracker's `leads.*` memory (it reads the ranking again), and `lab.paper` skips the tape rows recorded under the old name. The SigNoz copy trading dashboard filters by name, so it is generated again. Grafana's counts each profile's latest selection of traders only while it is younger than `max_ranking_age`, after which the agent follows nobody on it: before, the last selection of a disabled or renamed profile counted forever (6 traders of the high-risk test, off since 2026-11-23) | Only the slots (two positions in practice); only the open-risk cap (lots of up to 140 USDT, two or three in the budget); a smaller cash reserve instead of smaller lots; a new code too (the positions already recorded under `tcpv15m` would belong to no profile) |
| D-061 | 2026-12-02 | **Five changes from the profitability study of the first two Demo months.** (1) The LLM analyst is off in `swing_trend`, `momentum_alpha` and `alt_atr` (`llm.enabled: false`, the other values kept), so no enabled profile calls it. (2) `lead_consensus_1h` and `lead_consensus_llm_4h` are off, and `swing_trend` and `momentum_alpha` get 10% each from them. (3) Both legs of the OPOCO are counted from the best ask, where a FOK entry fills, and no longer from its limit price (`EntryOrder.reference_price`, §9.1). (4) The take-profit activation goes from 13% to 20% in `swing_trend` and `momentum_alpha`, with a stop criterion: back to 13% if, once 15 trades have passed +13%, the tape's replay at 20% made less than the one at 13% (runbook, §4). (5) `copy_trade_15m` goes from 40% to 20%, with lots of at most 35 USDT and the same 4 slots, and gets an end: off if its mean net result per trade is below zero after 60 trades, or below +0.25% after 115, counted from the deploy (runbook, §2.8). The other 20% goes to `swing_trend` and `momentum_alpha`, 10% each. The enabled shares are 35%, 30%, 5% (`alt_atr`), 10% (`pair_pullback_1h`) and 20% | The operator's choice of all five proposals of the study ([lab-results.md](lab-results.md), §2.13). (1) A reading costs US$ 0.46 and the 2023–2026 average is about 830 a year, US$ 380, when the three profiles made 19 to 21 USDT a year in the lab at the D-060 shares. In October its vetoes and smaller lots avoided about 35 USDT and it cost US$ 56.60. The entries also stop waiting for it (a median of 3.4 minutes). (2) Both need two traders on the same asset, and in 368 and 63 cycles they never had them. (3) The limit adds 18 to 50 bps to the ask, so the real stop sat closer than the policy: a median of 12% in `copy_trade_15m` and 3–4% in the 4h profiles. In one position it was above the purchase price, and Binance refused the protection. The effect on the result is not measurable: the agent now runs the stop the profile says and the lab tests. (4) Over the 15 windows `swing_trend` makes +65.9% / +67.9% against +44.5% / +39.8% (tier / `--alts`) and `momentum_alpha` +36.0% / +42.3% against +27.7% / +29.7%, better in the design and in the holdout. `swing_trend` lost the forward window (2026-09 and 10) by 0.8 p.p., one of the conditions fixed before the runs, so the Demo validates it. (5) On the tape it made +0.37% net per trade [0.01; 0.84] in 19 trades, and about 115 are needed to tell that from zero: they teach the same at half the size. The lab puts the account at 73 to 77 USDT a year with the five, against 20 to 21 before them, less the analyst's US$ 380, with a largest fall of 6.3% / 7.3% (tier / `--alts`), far from the 15% halt | Wider stops, the operator's hypothesis (with the same lot, the 127 operations lose 13.5 USDT more at 1.5× the distance and 74.8 more at 2×; with the lot the agent would size no difference is told from zero; in the lab the gain of a wider stop with a farther target is the target's); an activation of 25% or 30% (more in `swing_trend`, but it loses the holdout of `momentum_alpha` on `--alts`, and fewer trades reach it, so the Demo would take longer to judge it); the analyst only when an entry is ready to go out (still US$ 40 to 48 a year, and new code); one buyer as enough for the two idle profiles (those traders' single purchases lost about 1% in 4 hours); correcting the legs after the fill (a second order list for every entry, with an unprotected moment in between); `copy_trade_15m` at 40%, or off already; three new profiles (a BTC and ETH trend, weekly momentum, a panic purchase), none of which passed |
