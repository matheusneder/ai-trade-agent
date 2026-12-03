# Operations runbook

> Procedures for whoever operates the agent. The current status and the production checklist are in [doc 04](04-status-and-go-live.md). **Golden rule:** the protections (OCO) live on Binance and keep working with the agent stopped. When in doubt, prefer `/halt` (keeps the protections) over `/flatten` (sells everything).
>
> The replies to the Telegram commands are in English. The rest of the agent's interface is in Portuguese: alerts, dashboard and panel names and alert titles are quoted here as they appear on screen.

## 1. Start and check

```bash
docker compose -f deploy/docker-compose.yml up -d     # the whole stack (agent and observability)
docker compose -f deploy/docker-compose.yml logs -f agent
```

**After updating the code** (`git pull`, a merged PR), rebuild the agent's image. `up -d` alone reuses the image already built (the `agent` service has `build:` and no tag), so the new code and migrations do not run. On 2026-10-18 a restart without `--build` kept an image from the day before, without migration 0005:

```bash
docker compose -f deploy/docker-compose.yml up -d --build
docker compose -f deploy/docker-compose.yml exec postgres psql -U trade_agent -d trade_agent -c "select version_num from alembic_version"   # the newest file in src/trade_agent/persistence/migrations/versions/
```

| Check | Where | Expected |
|-------|-------|----------|
| Agent started | `agent.started` log / Telegram `/status` | reconciliation without orphans; state `running` |
| Mode | `/status` (1st line) | "SIMULATION" while `TA_TRADING_ENABLED=false` |
| Telemetry | Grafana → *Saúde técnica* → "Segundos desde a última foto" | below 360 s |
| Heartbeat | Healthchecks.io dashboard (only with `TA_HEALTHCHECK_URL` set) | a ping every minute |
| Logs | Grafana → *Logs* | lines arriving from every service, no tracebacks |
| Traces | Grafana → *Explore* → *Traces* (Jaeger source) | traces arriving from each agent component |
| Ports | the check below, from the host | Grafana (302), SigNoz (200) and SigNoz's OTLP (404) answer |
| SigNoz | `http://127.0.0.1:8080` → *Services* and *Logs* | agent components, logs of every service and `trade_agent.*` metrics |

After starting or recreating the stack, check the ports from the host. `000` is a port with no answer: if the service is up, see the note about ports in §1.2.

```bash
for p in 3000 8080 14318; do curl -s -o /dev/null -m 5 -w "$p: %{http_code}\n" http://127.0.0.1:$p/; done
```

**Grafana and SigNoz from another device on the local network, only in development** (e.g. a phone on the same Wi-Fi): put `DEV_GRAFANA_UI_HOST=0.0.0.0` and/or `DEV_SIGNOZ_UI_HOST=0.0.0.0` (or the machine's LAN IP) in the `.env`, run `docker compose -f deploy/docker-compose.yml up -d` and open `http://<machine's LAN IP>:3000` (Grafana) or `:8080` (SigNoz); on Windows, `ipconfig` shows the IP. Only these UIs open: SigNoz's OTLP (14318), PostgreSQL and the other ports stay on `127.0.0.1`. The login is still required (in Grafana, admin / `GRAFANA_ADMIN_PASSWORD`, so never leave the default `admin`), but over plain HTTP: use it only on a trusted network. On Windows, the Rancher Desktop installation already lets `host-switch.exe` through the firewall (inbound, every profile), so with a variable on its UI answers on any network the machine joins. To close them, delete the lines and run the same command. Changing these variables also restarts the agent, which receives the whole `.env`: do it outside a decision cycle. On a VPS, leave them unset.

**Environment:** the **Spot Testnet** is for validating orders (spike and `pytest -m live`), not for the decision cycle. It is reset periodically and has only ~20 days of history (the signals need 201 candles and the universe, 30 days), besides artificial volumes. The universe ends up empty and the log shows `decision.empty_universe`. For *paper trading*, use **Demo Mode** (`TA_BINANCE_ENV=demo`, with keys created at demo.binance.com), which uses real market data.

The periodic tasks (risk, telemetry, news and heartbeat) run right at startup and then at every interval. The first decision cycle happens at the next 4h candle close (00, 04, 08, 12, 16 and 20 UTC).

Grafana listens only on `127.0.0.1:3000`. On a VPS, use a tunnel: `ssh -L 3000:127.0.0.1:3000 user@vps`, or the Cloudflare tunnel ([oci-deployment.md](oci-deployment.md), §10).

**Where the agent runs:** since 2026-11-30, on the OCI VM. The commands in this runbook run there, in `~/ai-trade-agent`. For access (an SSH tunnel to Grafana on 13000 and SigNoz on 18080), updates and rollback, see [oci-deployment.md](oci-deployment.md), §9. For HTTPS from any browser, through the Cloudflare tunnel, see §10 there. The Windows checkout keeps the lab, the tests and the dashboard generators. Its stack stays down: bringing it up with the same `.env` starts a second agent on the same Binance account.

### 1.1 Logs and the DEBUG level

`TA_LOG_LEVEL=DEBUG` in the `.env` (then `docker compose ... up -d agent`) shows the detail of each step. `INFO` goes back to the summary. The JSON logs carry an `event` field you can filter on:

| Event | What it shows |
|-------|---------------|
| `rest.request` / `rest.request_failed` | method, path (without the *query*), status, latency, used weight |
| `risk.snapshot` / `risk.evaluated` / `risk.hit_already_fired` / `risk.hit_unchanged` / `risk.trigger_rearmed` | equity, day open, peak, BTC 1h, peg, API errors; triggers met, the ones that already acted (D-026), the ones held back by a more restrictive state and the rearmed ones |
| `decision.cycle_start` / `decision.signal` / `decision.reading` / `decision.plan` / `decision.exit_check` / `decision.pre_trade_rejected` / `decision.entries_skipped_late` | eligible universe, score and setup per asset, the analyst's reading, ideas and rejections, exit check, a cycle too late for entries (D-051) |
| `position.sync` / `order.*` / `order_list.*` / `protection.replace` | the verdict of each sync and the path of each order |
| `reconcile.done` / `reconcile.position` / `reconcile.intent` | summary and detail of each reconciliation |
| `llm.request` / `llm.response` / `analyst.*` / `research.*` | model, tokens, cost and regime (never the content); collected sources and news |
| `runtime.job` / `runtime.task_failed` / `schedule.next_run` / `schedule.late` | duration of each task, failures with the task name, next decision cycle, a close missed while the host slept (D-051) |
| `telegram.*` / `alert.sent` / `heartbeat.ok` / `telemetry.recorded` | Telegram commands and calls, alerts, heartbeat and telemetry |

```bash
docker compose -f deploy/docker-compose.yml logs -f agent | grep -E '"event": "(risk|decision)\.'
```

Secrets never go to the logs: keys, signatures, passwords and tokens are masked (`***`) and the HTTP libraries (which log URLs with tokens) stay at `WARNING`.

**In Grafana (Loki):** Alloy sends the logs of every project container to Loki, where they are kept for 30 days, even after a `docker compose down`. The *Logs* dashboard filters by service, level and text. In *Explore* (*Logs* source), the labels are `service` and `level`, and the agent's `event` can be filtered without parsing the JSON:

```logql
{service="agent", level=~"error|critical"}                          # agent errors and tracebacks
{service="agent"} | event="risk.state_changed"                       # risk state changes
{service="agent"} | json | event="decision.cycle" | profile="momentum_alpha"
sum by (event) (count_over_time({service="agent"} | event!="" [1h]))  # most frequent events
```

A Python traceback arrives as a single entry, with `level="error"`. In PostgreSQL, `FATAL: terminating connection due to administrator command` on a restart is expected. The Alloy UI (`http://127.0.0.1:12345`) shows the discovered containers and the pipeline's health. On Windows with Rancher Desktop, it does not open (see the note about ports in §1.2).

### 1.2 Traces (OpenTelemetry and Jaeger)

Every agent task becomes a trace in Jaeger (7 days on disk): the risk check, the news collection, the reconciliation, each decision cycle, each Telegram command and the startup. Each component shows up as a service (`trade-agent.runtime`, `.risk`, `.decision`, `.research`, `.llm`, `.execution`, `.exchange`, `.reconcile`, `.db`, `.telegram`, `.telemetry`).

Jaeger publishes no ports on the host: Grafana and the agent reach it on the internal network, and every published port is one more NAT rule Rancher Desktop may leave stale (note below). The graph of who calls whom is also in Grafana (table below).

**Jaeger UI, only in development on Windows** (`http://127.0.0.1:16686`, with the **System Architecture** tab): the `jaeger-ui` relay comes turned off. To turn it on, put `DEV_JAEGER_UI=1` in the `.env` and run `docker compose -f deploy/docker-compose.yml up -d`. To turn it off, delete the line and run the same command. On Linux or Kubernetes, leave it off. The relay looks Jaeger up by name on every connection: recreating Jaeger does not bring the port down. Changing the variable also restarts the agent, which receives the whole `.env`: do it outside a decision cycle.

| Where | What for |
|-------|----------|
| Grafana → *Explore* → *Traces* → *Search* (service `trade-agent.runtime`, operation `job ...`) | the whole task, step by step, with the duration of each call; on each span, **Logs for this span** opens the logs in Loki |
| Grafana → *Explore* → *Traces* → *Search* (tag `error=true`) | failed traces: exception and message on the span |
| Grafana → *Explore* → *Logs* | an agent log with a `trace_id` shows **Abrir trace** (open trace) |
| Grafana → *Explore* → Jaeger source → *Dependency graph* | who calls whom among the components: the same graph as Jaeger's *System Architecture* tab |

**What each span records:** Binance (method, path without the query, status, used weight), SQL (statement with `$1`, `$2`..., never the values), LLM (model, purpose, tokens, cost and stop reason, never the content), Telegram (method and command, never the token or the text), decision (profile, evaluated, entries, exits and rejections), risk (equity, triggers and state changes). The heartbeat and the wait for Telegram messages produce no traces.

Jaeger is pinned at 2.20: 2.21 removed the v1 API that Grafana's datasource uses (a test fails if the version changes). With Jaeger down, the agent goes on normally and drops the spans.

**A port does not open on Windows, but the service is up?** With Rancher Desktop, the connection opens and the response never arrives. To confirm, test inside the VM: `rdctl shell -- wget -qO- http://127.0.0.1:8080/` answers. Rancher Desktop carries Windows traffic to the container with its own NAT rules (one per container IP, in the `nat` table, `DOCKER` chain), and there are three cases where the path fails:

- **Stale rule in front:** when a container stops, Rancher Desktop cannot delete its rule, because it no longer knows the IP. `rancher-desktop-guestagent.log` shows `--delete DOCKER ... --to-destination :16686` with `Bad rule`. If the container comes back with another IP, the old rule comes first and the port stops answering. That happened to Jaeger's 16686 and, after recreating the whole stack, to 4318 too. Every recreation of the stack can leave stale rules, for any port: to see all the rules of a port, run `rdctl shell -- sudo iptables -t nat -S DOCKER | grep "dport 4318 "`. Since then, Jaeger publishes no ports, and 16686 only opens through the development relay (above), which stays up when Jaeger is recreated. Recreating the container does not fix it. Restart Rancher Desktop (`rdctl shutdown` and open it again), which clears the rules. The containers come back on their own (`restart: unless-stopped`).
- **Missing Docker accept rule:** for each published port, Docker creates a rule that lets outside traffic reach the container. It has gone missing before, after recreating the stack and the machine waking up from sleep: SigNoz's 8080 stopped, with the right NAT rule. To confirm, run `rdctl shell -- sh -c 'nft list ruleset | grep "dport 8080 .*accept"'`; if nothing comes out, the rule is missing (`host-switch.log` shows `error dialing "192.168.127.2:8080": context deadline exceeded`). `docker restart <container>` makes Docker recreate the port's rules.
- **Container on several networks (Alloy, port 12345):** Rancher Desktop creates a rule for each network, and the first one wins. Docker only accepts the published port through the network it chose for that, and traffic coming in through the others is dropped. Restarting does not fix it. The Alloy UI is unreachable on Windows, but works on a Linux box with regular Docker, like the VPS. To check Alloy on Windows, use `rdctl shell -- wget -qO- http://127.0.0.1:12345/-/ready` (inside the VM) or the `{service="alloy"}` logs in Grafana.

That is why the project publishes only the ports used day to day (Grafana, SigNoz, SigNoz's OTLP, Alloy and Postgres), and the Jaeger UI only through the development relay (above). After recreating the stack, the port check in §1 shows right away whether a rule went stale.

### 1.3 SigNoz (traces, logs and metrics in one place)

SigNoz runs alongside Jaeger and Loki, for comparison (`http://127.0.0.1:8080`). On the first access, it asks you to create the admin account. It receives:

| Signal | From | What you can see |
|--------|------|------------------|
| Traces | the agent, with the same spans as Jaeger | *Services*: latency, throughput and errors per component and operation, computed from the spans; *Service Map*; LLM cost per model (from the tokens in the spans) |
| Logs | Alloy, with an OTLP copy of everything that goes to Loki | search by service, level and any field of the agent's JSON (`event`, `profile`, `symbol`...); each log with a `trace_id` opens the trace |
| Agent metrics | the agent, every minute | `trade_agent.equity`, `.drawdown`, `.pnl.*` (`.pnl.total` per scope: `global` and each profile, realized + open), `.exposure`, `.positions.active`, `.binance.error_rate`, `.binance.weight_used_1m`, `.clock.offset`, `.risk.state` (0 running, 1 paused, 2 halted, 3 flattening); counters `.llm.cost`, `.llm.tokens`, `.decision.cycles`, `.decision.entries`, `.decision.exits`, `.risk.state_changes` |
| Container metrics | `container-metrics` (OpenTelemetry Collector, `docker_stats` through the read-only proxy) | CPU, memory, network and disk of each project container |

SigNoz's internal logs (ClickHouse, keeper, migrations) go neither to Loki nor to SigNoz: see them with `docker compose ... logs <service>`. The agent sends traces to both destinations with separate queues: one being down does not affect the other.

**From another device on the local network** (a phone on the same Wi-Fi, only in development): `DEV_SIGNOZ_UI_HOST`, see §1.

**Dashboards** (under *Dashboards*, with the `projeto: trade-agent` tag):

| Dashboard | What for |
|-----------|----------|
| Trade Agent · Operação (operation) | equity, the day's result, drawdown, exposure, positions and the worst risk state right now; equity history (with the day open and the peak) and result; gains and losses per scope (realized + open, since the start) and, next to it, a chart of the same per scope for the current UTC day only (always the last 24 h; restarts at the UTC midnight, 21:00 in Brasília; the same in Grafana's *Visão geral*; ignores the selected time range); the 20 latest orders plus every open one, one row per position ("Últimas ordens", also in Grafana's *Visão geral*), read from the newest log of each position: positions without a log since the agent started writing the whole order in them, or whose last log is past SigNoz's log retention, are missing here and not in Grafana; risk state per scope; cycles, entries and exits per profile; the latest decision cycles |
| Trade Agent · Saúde técnica (technical health) | Binance failures and weight, clock offset, errors in the logs and failed tasks; p95 latency per Binance endpoint, per task and per database operation; error responses by status; spans per component; warnings and errors per service and the agent's latest ones |
| Trade Agent · LLM | cost, tokens, calls and latency in the period; cost per model and purpose, tokens per direction, p50/p95 latency and the latest calls |
| Trade Agent · Contêineres (containers) | CPU, memory, network and disk per compose service; memory relative to the limit; log lines per service |
| Trade Agent · Copy trading (D-052) | lead traders followed and with a recent reading, assets with a buy consensus, entries, exits and failed requests of the `lead_consensus` profiles; their cycles with the traders' reading and the ranking readings; p95 latency, error responses by status and warnings of the source (§2.8) |

The dashboards are code: the `scripts/signoz_dashboards.py` generator writes the JSON to `deploy/signoz/dashboards/` and applies them through the API. A test fails if the JSON files get out of date. Edit the generator, not the dashboard in the UI: applying again overwrites, by `name`, whatever was changed by hand. Applying requires the key of a service account with the *Editor* role (*Settings → Service Accounts*) in `TA_SIGNOZ_API_KEY` in the `.env`:

```bash
uv run python -m scripts.signoz_dashboards --apply   # creates or updates the five dashboards
uv run python -m scripts.signoz_dashboards --check   # runs every query over the last 24 h
```

In `--check`, an empty panel may just be a lack of events (no state change, no failure); an `ERRO` (error) means an invalid query.

**Deployment:** the manifests come from Foundry, SigNoz's official tool, from `deploy/signoz/casting.yaml` (pinned versions). To update the version, edit the casting and regenerate; a test fails if `pours/` gets out of date:

```bash
docker run --rm -v "$PWD/deploy/signoz:/work" -w /work signoz/foundryctl:v0.5.0 forge --no-ledger --no-updater
```

The local adjustments (ports only on `127.0.0.1`, OTLP on 14318, leaving 4318 free, log rotation) live in `deploy/signoz/compose.override.yaml`. At startup, a helper container downloads `histogram-quantile` from SigNoz's official GitHub releases (a ClickHouse function), as in the official deployment. SigNoz uses more memory than the rest of the stack (ClickHouse): on a VPS, set aside at least 4 GB for it.

## 2. Incidents

### 2.1 Agent down ("Agente sem telemetria" alert or Healthchecks.io)

1. The positions stay protected by the OCOs on Binance. There is no rush to sell.
2. `docker compose ... ps` and `logs --tail 200 agent`. Look for `runtime.task_failed`, `AlreadyRunningError` and database errors. If the container was removed, the logs from before the crash are still in the *Logs* dashboard. In Grafana → *Explore* → *Traces*, the search with `error=true` shows at which step the task failed.
3. Restart with `docker compose ... restart agent`. The startup applies the migrations, syncs the clock and **reconciles** everything: pending intents, positions and orphans.
4. Check `/status` and the *Posições* dashboard.

### 2.2 Unprotected position (critical alert)

The agent tries to re-protect right away. If the new OCO is rejected, it sells at market (*fail-safe*, D-007). If the alert persists:

1. See the event in the *Saúde técnica* dashboard → "Eventos altos e críticos" (high and critical events; e.g. `EXECUTION_RULE_PRICE_RANGE_EXCEEDED`, filter, balance).
2. `/halt <profile>` to block new entries while you investigate.
3. Protect it manually with `uv run trade-agent protect SYMBOL --qty ... --tp-pct ... --tp-trailing-bips ... --stop-pct ...` or close it with `trade-agent close`.

### 2.3 Circuit breaker tripped (`paused`, `halted`)

| State | What it means | What to do |
|-------|---------------|------------|
| `paused` with a deadline | automatic pause (e.g. a BTC drop, Fear & Greed, API errors, a pair-local profile's daily loss or losing streak) | nothing; it returns on its own at the end of the *cooldown* |
| `paused` without a deadline | reconciliation mismatch (an orphan, or an error in two reconciliations in a row) or `/pause` | diagnose and `/resume <scope>` |
| `paused` without a deadline, `drawdown do perfil: novas entradas só após revisão` | a pair-local profile fell `risk.max_drawdown_pct` below its peak (D-044); its protection and technical exits go on | review the profile's trades (*Performance* dashboard) and `/resume <profile>`: the drawdown counts again from the next reading |
| `halted` | drawdown from the peak, target reached or `/halt` | analyze the cause in the *Visão geral* dashboard and `/resume` when it is safe |
| `halted` after a flatten | *depeg* of the quote asset or `/flatten` | confirm the sells went through (*Posições* dashboard) before the `/resume` |

Each trigger alerts and acts once per occurrence (D-026). While the condition still holds (e.g. the 4 consecutive losses, which only reset with a winning trade), `/resume` and the end of the *cooldown* hold. The `/resume` reply lists those triggers. They only act again if the condition clears and comes back, or if it gets one full limit worse (4 → 8 consecutive losses; daily loss of 3% → 6%; drawdown of 15% → 30%). A trigger that occurred during a more restrictive state (e.g. a `/pause` without a deadline) acts on the first `/resume`: repeat the `/resume` if you want to go on anyway.

### 2.4 Banned IP (HTTP 418) or too many requests (429)

The errors carry the `Retry-After` reported by Binance, and an infrastructure failure rate above 20% in 5 min pauses entries for 30 min. On a 418, stop the agent (`/halt` and `docker compose ... stop agent`) until the ban ends. Review the "Peso usado (1 min)" (used weight) panel and lower the frequency of tasks if needed.

### 2.5 LLM analyst unavailable or out of budget

The analyst is off in every enabled profile since D-061, so this applies only once a profile has `llm.enabled: true` again (its other `llm` values are still in `config/profiles.yaml`; restart the agent after the edit). With it off, `/status` and `/report` keep showing the last reading, with its date, and the cycles' research status is `analista desabilitado`.

Each profile with the analyst on follows its `llm.on_failure` (`ta_only`, `ta_only_reduced` or `pause_entries`). See the *Decisões e pesquisa* dashboard ("Ciclos do analista por status", "Custo diário do LLM"). The daily cap lives in `config/research.yaml` (`budget.daily_usd`). It is checked once per research cycle (D-033): a cycle that started runs to the end, so the day may close slightly above the cap (by at most one cycle, about US$ 0.50). The profiles of the same timeframe share one research per close (D-032), so its `trigger` names both (`ciclo:swing_trend+momentum_alpha`).

### 2.6 Out-of-sync clock (`-1021 Timestamp outside recvWindow`)

The agent measures the offset between the local clock and Binance's at startup and every 10 minutes, and compensates for it in signed requests. Each measurement takes three samples and keeps the one with the shortest round trip, because opening the connection (TLS) shifts the estimate by hundreds of ms. If a request is still refused with `-1021`, it measures again and retries once. That is safe even for orders, because Binance refuses before executing. So a clock that jumps while the agent runs (NTP turned back on, a VM that woke up) no longer requires restarting the agent. In the logs:

- `rest.clock_jumped`: the offset changed by more than 1 s between two measurements;
- `rest.timestamp_rejected`: a request was refused and retried.

A large, persistent *offset* in the "Offset de relógio (ms)" panel (the `trade_agent.clock.offset` metric) means the host clock is not synchronized. Turn on NTP (Windows: *Set time automatically*, with the *Windows Time* service running; Linux: `timedatectl set-ntp true`). On Windows with Rancher Desktop, the VM follows the Windows clock.

### 2.7 No orders for days

Look first at the market regime: *Visão geral* → "Filtro de regime (BTC vs EMA200)", or *Decisões e pesquisa* → "BTC vs EMA200 (%)" and "Viradas de regime" (SigNoz: *Operação* → *Regime e setups*). While BTC closes its candle below its EMA 200, the regime filter (D-016) leaves the profiles that use it without a setup: that is the strategy, not a fault. Today they are `swing_trend`, `momentum_alpha` and `alt_atr`: "Setups e filtros por perfil" and "Ciclos de decisão" show each profile's `familia` and `usa_filtro` (SigNoz: `family` and `regime_filter` in "Últimos ciclos de decisão"). The pair-local families (D-044) decide on the pair's own candles and ignore the filter, so with BTC below its EMA 200 only `pair_pullback_1h` and `copy_trade_15m` can still open. The agent says on Telegram when the regime flips, naming the profiles of the timeframe that use the filter and the ones that do not (D-043, D-044). With the regime up, "Setups e filtros por perfil" shows where the setups went: removed by the stop-noise filter (`ruido_d039`, D-039) or found and refused (the `recusas` of "Ciclos de decisão": score, slots, asset already held, R:R). Only after that look for a fault: risk states (§2.3), failed tasks in *Saúde técnica* and an empty universe (`decision.empty_universe` in the logs). The `lead_consensus` family (D-052), today `copy_trade_15m`, has its own reasons: §2.8.

### 2.8 The `lead_consensus` profile opens nothing, or its source is down

The profile buys only what at least `min_backers` of its followed lead traders bought **and** its own candles confirm (doc 03, §6.4), so days without an entry are usually the strategy, as in §2.7. The *Copy trading* dashboard (Grafana and SigNoz) shows all of it; the queries below are the same data. Look in this order:

1. **What the last cycle read** (every 15 minutes in the flow test `copy_trade_15m`, D-054, the only one on since D-061; when they are on, one an hour in `lead_consensus_1h`, D-055, one every 4 h in `lead_consensus_llm_4h`, D-059, and every 15 minutes in `temp_cp_trade_high_risk_validation`, D-056): the `leads` field of the profile's `decision.cycle` event.

   ```sql
   SELECT created_at, payload->'leads' FROM events
   WHERE kind = 'decision.cycle' AND payload->>'profile' = 'copy_trade_15m'
   ORDER BY id DESC LIMIT 5;
   ```

   | `status` | Meaning | What to do |
   |----------|---------|------------|
   | `ok` | The reading is fresh. `assets` lists who bought and sold each asset: without a `"consensus": "buy"` there was nothing to confirm; with one and no entry, the cycle's `filtered` (the candles refused it) or `rejected` (price past what the traders paid, slots, risk budget) says why. In `lead_consensus_llm_4h` (D-059), `sem aprovação do analista` means the analyst gave the asset no opinion, a negative one or one below `llm.min_confidence` (its rationale is in the reading, `trade-agent research show`, and in that cycle's row of `research_reports`), and `exposição zero` that there was no valid reading at all (`pause_entries`) | nothing |
   | `nenhum trader selecionado` | The last ranking found nobody that passes `leads.selection` | see step 2 |
   | `ranking de traders vencido` | No ranking could be read for `max_ranking_age` (24 h), or none since the start | see step 3 |
   | `copy trading sem dados recentes` | The followed traders' trades could not be read for `max_data_age` (90 min; 45 in the flow tests) | see step 3 |

2. **Who is followed and who was refused**: the `leads.selected` event of each ranking (every 6 h) has the followed traders with their score and figures, `rejected`, how many portfolios each criterion refused, and `unread`, the followed traders it could not read and kept: their vote is unknown, so they block a buy consensus they could overturn until they are read again. In a falling market most Spot traders fail the recent gain and the positive weeks: on 2026-11-19, with BTC below its EMA 200 for four weeks, 1 portfolio of 150 was followed. That is the strategy declining to follow anybody. Loosening a threshold is a change of strategy: edit `leads.selection` in `config/profiles.yaml` and restart the agent.

   ```sql
   SELECT created_at, payload->'rejected', jsonb_array_length(payload->'selected') FROM events
   WHERE kind = 'leads.selected' ORDER BY id DESC LIMIT 4;
   ```

3. **The source**: a `leads.source_unavailable` event and the 🔴 Telegram alert mean a whole reading failed; `leads.source_recovered` ends it. The logs say what failed (`docker compose -f deploy/docker-compose.yml logs agent | grep '"leads\.'`): `leads.ranking_failed` and `leads.trades_failed` carry the error, and `leads.source_refused` (HTTP 403, 418, 429 or 451) the time until which the agent stops asking. `HTTP 451` is a restricted location, as in the API (doc 01, §2.5). An error that says `fora do formato esperado`, or one that repeats for hours with the website itself working, means Binance changed the endpoint: it is undocumented (doc 01, §2.6). Confirm it with the contract tests (`uv run pytest tests/contract`): the failing one names what changed, and the fix is in `leads/source.py`.

While the source is down the profile opens nothing, and nothing else is affected: the other profiles do not read it, and the profile's open positions keep their native protection, their own technical exit and `max_holding`. To turn the profile off, set `enabled: false` in `config/profiles.yaml` and restart the agent; its positions stay protected on Binance and are reconciled as usual, and its share of the capital stays unused until another enabled profile gets it.

`copy_trade_15m` (D-054; `temp_cp_trade_validation` until D-060) and `temp_cp_trade_high_risk_validation` (D-056) were made to run the flow: they follow the traders that trade most often, whatever their results, and buy on one of them. The second has no trend check, no extension check, a 10% stop cap and no pause of its own, so it buys in a local downtrend too: its results say nothing about the strategy. Its closed positions are left out of the global streak (`risk.global_streak: false`), so its losing trades do not pause every profile (`max_consecutive_losses`, §2.3); the other global stops still apply to it. It is off since D-060.

The flow works, and since D-061 `copy_trade_15m` is an experiment with an end. Count its trades from that deploy (2026-12-02 22:01:21 UTC), because the earlier ones are what suggested the gain:

```sql
SELECT count(realized_pnl) AS trades, round(avg(realized_pnl / entry_quote) * 100, 2) AS mean_net_pct,
       round(sum(realized_pnl), 2) AS pnl
FROM positions
WHERE profile = 'tcpv15m' AND state = 'closed' AND created_at >= '2026-12-02 22:01:21+00';
```

Turn it off (`enabled: false`, give its 0.20 to other profiles and restart the agent) if `mean_net_pct` is below 0 after 60 trades, or below 0.25 after 115. `realized_pnl` is after every fee, the ones paid in BNB included. The query counts from `created_at` because `opened_at` is only written when the position gets its protection: a position closed without one would be left out. At the pace of late November (19 trades in 13 days) that is about six and eleven weeks.

## 3. Telegram commands

| Command | Effect |
|---------|--------|
| `/status` | mode, states (global and per profile), positions and the analyst's latest reading |
| `/positions` · `/pnl [day\|week\|month]` · `/report` · `/config` | queries (`/pnl` without an argument: the last day) |
| `/pause [scope]` | no new entries; protections and rule-based exits go on |
| `/halt [scope]` | neither entries nor rule-based exits; protections kept |
| `/resume [scope]` | back to `running` (refused during a flatten) and lists the triggers that still hold (§2.3) |
| `/flatten [scope]` | cancels the protections and sells at market; asks for a confirmation code valid for 2 min |

Scope: `global` (default) or the profile name. Only the configured `TA_TELEGRAM_CHAT_ID` is served; messages from other chats are recorded as `telegram.unauthorized`.

## 4. Maintenance

- **Grafana's read-only user** on an existing database (the `deploy/postgres/init` script only runs on the first initialization of the volume):

  ```sql
  CREATE ROLE grafana_ro LOGIN PASSWORD '<GRAFANA_DB_PASSWORD>';
  GRANT CONNECT ON DATABASE trade_agent TO grafana_ro;
  GRANT USAGE ON SCHEMA public TO grafana_ro;
  GRANT SELECT ON ALL TABLES IN SCHEMA public TO grafana_ro;
  ALTER DEFAULT PRIVILEGES FOR ROLE trade_agent IN SCHEMA public GRANT SELECT ON TABLES TO grafana_ro;
  ```

- **Dashboards:** edit `scripts/grafana_dashboards.py` and run `uv run python -m scripts.grafana_dashboards`. A test fails if the versioned JSON files get out of date. Grafana here picks up a change in `deploy/grafana/dashboards` only when it starts: on 2026-11-19 the new *Copy trading* dashboard was still missing 10 minutes after the pull, and a 2026-10-28 change to *Decisões e pesquisa* had waited until a restart on 2026-11-03. So after deploying such a change, run `docker compose -f deploy/docker-compose.yml restart grafana`. Grafana and its alert rules stop for about 5 seconds, and the agent is not touched. The SigNoz dashboards are applied through its API instead: `uv run python -m scripts.signoz_dashboards --apply` (§1.3).
- **Logs (Loki and Alloy):** the retention lives in `deploy/loki/loki.yaml` (`retention_period`), and the processing (labels, levels, tracebacks) in `deploy/alloy/config.alloy`. The tests run this pipeline for real in containers. Alloy reads the Docker API through a read-only proxy (`docker-proxy`), on an internal network only the collectors (Alloy and `container-metrics`) reach, because inspecting a container shows its environment variables (the `.env` keys). Do not give any service direct access to `docker.sock`. Three precautions kept in the configuration:
  - **Read position:** Alloy keeps how far it read each container (`alloy` volume) by the target's labels. That is why discovery keeps only stable labels (id, name and service). With IP, network or port in the key, every Docker restart made Alloy re-read the containers' whole log. Loki refused the old lines (`entry too far behind`), and the burst filled SigNoz's queue.
  - **Proxy:** `deploy/docker-proxy/haproxy.cfg.template` is the image's template plus a backend for `docker logs --follow`, without the default 10-minute cut. With the cut, a quiet container's log dropped every 10 minutes (`could not transfer logs` in Alloy), and each reconnection duplicated in SigNoz the lines of the last second read. Loki drops those copies, SigNoz does not. When updating the proxy image, a test compares the template with the new original.
  - **Copy to SigNoz:** goes out in batches. Alloy's own failures to send to SigNoz stay only in Loki. If those failures were copied, each one would become one more send to the full queue: when it came up before SigNoz, Alloy once logged millions of `sending queue is full` lines per hour. A burst of `Exporting failed` in Loki means SigNoz is down or slow.
  - **Dropped noise:** `docker_stats` (`container-metrics`) logs `Could not inspect updated container ... No such container` as an error whenever a container vanishes before being inspected. The lab creates and removes dozens per hour (`docker compose run --rm`), and compose does the same when recreating. That combination is dropped in Alloy (counter `loki_process_dropped_lines_total{reason="container_gone"}`); the collector's other errors keep going through. The collector's startup warning `Unauthenticated TCP connection to Docker daemon is deprecated` is dropped too (`reason="proxy_plain_tcp"`): the endpoint is the read-only proxy on the internal `docker-api` network, not the daemon, so it only shows in `docker logs`. Real TLS there would mean managing certificates for a network only the two collectors reach.
- **Configuration:** `config/` is mounted into the agent's container. Edit the YAML files and run `docker compose ... restart agent` (no rebuild). A profile option the running image does not know (e.g. `break_even_intrabar`, D-047, like `min_stop_atr` in D-039) makes the agent refuse the file at startup and restart in a loop: merge such a change and rebuild the image (`up -d --build`) in the same step, never pull it into the main checkout and leave the old image running.
- **Restarting the agent:** the stop takes up to 30 s (`stop_grace_period`), the time to finish the task in progress. A decision cycle takes minutes and is interrupted; the startup reconciliation restores the state, but prefer to restart outside the first minutes after 00, 04, 08, 12, 16 and 20 h UTC (the 4h candle closes). If PostgreSQL stops first (every container stopped at once, without `docker compose down`, which stops the agent before the database), the stop still ends cleanly: the log shows `agent.stop_unrecorded` (the `agent.stopped` event did not reach the database) and `db.unlock_skipped` (the instance lock went with the database session).
- **`.env`:** `deploy/docker-compose.yml` always reads the `.env` at the repository root and does not start without it, with or without `--env-file` and from any folder. The services live in `deploy/stack.yml`; do not start `stack.yml` directly, because it falls back to the default values and Grafana cannot log in to the database (`password authentication failed for user "grafana_ro"`). The `.env` is read only when the container is created, and `restart` does not read it again. After editing it, run `docker compose ... up -d` (recreates the agent and Grafana). For Telegram, `TA_TELEGRAM_CHAT_ID` is your user's id (private chat with the bot), and you need to send `/start` to the bot once before it can write to you.
- **Changing `managed_capital`:** it counts as neither a gain nor a loss. The day open and the peak follow the change in capital (`risk.equity_rebased` log), and only the trading result weighs on the daily loss and the drawdown. The percentages start being computed over the new capital.
- **Changing parameters:** always through the lab (`lab/walk_forward.py`) and *paper trading* on Demo before production.
- **Reading the Demo results:** the Demo replays the public trades against its own copy of the book. In fast moves one side of that copy goes hollow for under a second, and the Demo prints prices the real market never had. On 2026-10-01..22, those prints armed and fired 3 of the 11 trailing take-profits (positions 25, 30 and 37: filled 4–11% below the trigger) and 3 stops. On the public tape, the same legs filled within 0.05% of the trigger. Before judging a profile by its Demo PnL, replay the exits on the production tape (read-only; public market data, no keys):

  ```
  uv run python -m scripts.demo_exit_audit --since 2026-10-01T00:00:00Z --until 2026-11-01T00:00:00Z
  ```

  For each position it shows the Demo exit, the exit the same legs would have had on `api.binance.com` (positions marked **(diverged)** left differently), each fill against its trigger, and the Demo PnL repriced at the production fill. A fill with no print at the bid within 60 s of its trigger is estimated at the 250 ms low and listed apart. The repriced PnL keeps the Demo's entry, quantity, fees and later adjustments: it diagnoses the exits, and it is neither an independently executed production portfolio nor proof that those fills were achievable. `--json` gives the same data as JSON. `--horizon-hours` (72) is how long the legs keep working after a Demo exit that production does not confirm. The model and its limits are in `src/trade_agent/demo_audit.py`. A `TAKE_PROFIT_LIMIT` is not a fix: its limit price does not trail, and when it triggers the OCO cancels the stop, so an unfilled limit leaves the position without a stop.
- **A/B tape (D-050):** the agent records what `lab.paper` replays, with independent pure-TA and TA + LLM accounts: one `tape_decisions` row per profile per cycle and, once a minute, the bid/ask of the symbols a paper account could hold (`tape_quotes`). The tables come with migration 0006, applied at the agent's next start, and the recording starts there: nothing before it can be replayed. To replay an interval:

  ```
  uv run python -m scripts.tape_export --since 2026-11-05T00:00:00Z --until 2026-12-05T00:00:00Z --output var/tape-2026-11.jsonl
  uv run python -m lab.paper var/tape-2026-11.jsonl --slippage-bps 5
  ```

  The export is read-only, needs only `TA_DATABASE_URL` and prints a summary (decisions per profile, quotes, distinct symbols, first and last instant, `dropped_candidates`). `--profiles name ...` narrows it, and is needed when a profile recorded in the interval no longer exists in `config/profiles.yaml`: `lab.paper` stops at its decisions otherwise. The replay is not a profitability approval, and research and infrastructure costs come off separately (`scripts.economic_report`).
  - **The 20% activation against the 13% (D-061):** `swing_trend` and `momentum_alpha` go back to 13% if, once 15 trades have passed +13%, the replay at 20% made less than the one at 13%. Copy `config/profiles.yaml` to `var/profiles-13.yaml`, put both `activation_pct: 20.0` back at `13.0` in the copy and replay the same tape with each file:

    ```
    uv run python -m scripts.tape_export --since 2026-12-02T22:01:21Z --until <now> --profiles swing_trend momentum_alpha --output var/tape-activation.jsonl
    uv run python -m lab.paper var/tape-activation.jsonl --slippage-bps 5 > var/activation-20.json
    uv run python -m lab.paper var/tape-activation.jsonl --slippage-bps 5 --profiles var/profiles-13.yaml > var/activation-13.json
    ```

    The `take_profit` trades of `results.pure_ta.trades` in the second file are the ones that passed +13%, and the two `results.pure_ta.pnl` are what to compare. On the 2023–2026 average, 25 to 30 trades a year pass +13%, so 15 take about half a year, longer than the 120 days of quotes the tape keeps. Export before the quotes expire, with no position open in the two profiles, and add up the differences of the exports.
  - **Settings:** `TA_TAPE_ENABLED=false` registers nothing (no table written, no request added). `TA_TAPE_QUOTE_RETENTION_DAYS` (120) prunes the quotes once per UTC day; decisions are not pruned. `TA_TAPE_WATCH_WINDOW_DAYS` overrides how long a symbol stays watched after its last setup (default: the longest enabled `max_holding` plus one day). Recreate the agent after changing them (`restart` does not read the `.env` again).
  - **Expected growth:** quotes are 1,440 rows per day per watched symbol, so 30 symbols give 43,200 rows per day, 5.2 million at 120 days. Measured with synthetic rows at the Demo's rate of 90 cycles a day with 46 candidates each: quotes 4.4 MB per day on disk and 0.46 MB in the dump, which stop growing at the retention (531 MB and 55 MB); decisions 0.73 MB per day on disk and 0.39 MB in the dump, which do not stop (88 MB and 46 MB at 120 days, about 270 MB and 140 MB per year). The database had 20 MB before the tape. `scripts.backup`, which the daily backup uses (below), keeps the whole dump in memory and peaks at about six times its size (640 MB for 100 MB; the dump had 25 MB on 2026-11-30). Lower the retention if that does not fit the host.
  - **Checking it:** the size of the tables and the symbols watched in the last hour:

    ```
    docker compose -f deploy/docker-compose.yml exec postgres psql -U trade_agent -d trade_agent -c "SELECT relname, n_live_tup, pg_size_pretty(pg_total_relation_size(relid)) FROM pg_stat_user_tables WHERE relname LIKE 'tape_%'" -c "SELECT count(DISTINCT symbol) FROM tape_quotes WHERE at > now() - interval '1 hour'"
    ```

    The warnings `decision.tape_failed` and `tape.quotes_failed` in the logs mean a gap in the tape, with no effect on trading.
  - **Size of a tape:** about 22 MB of JSONL per day at those rates, 80% of it decisions, and `lab.paper` reads the file into memory: 30 days (670 MB) took 22 s and 1.5 GB. Prefer shorter intervals; two exports do not add up, because each replay starts from empty accounts.
- **Backup (on the VM):** a systemd timer runs `deploy/backup/backup.sh` every day at 02:40 UTC. The script works in three steps:
  - **Dump:** `pg_dump -Fc` of `trade_agent`, inside the `postgres` container.
  - **Encrypt:** `scripts.backup` encrypts the dump in memory with `TA_BACKUP_KEY`, read from `~/.config/trade-agent-backup.env` (mode 600). The key is kept out of the `.env`, which the agent receives whole.
  - **Upload:** the OCI CLI puts `trade_agent-<UTC time>.dump.enc` in the private bucket `trade-agent-backups` (`sa-saopaulo-1`). It signs in as the instance (instance principal), so no OCI credential is stored on the VM.

  Only the encrypted file reaches the disk, in a temporary folder deleted after the upload. A lifecycle rule deletes objects after 30 days. The VM can create and read objects in the bucket, but cannot overwrite or delete them. The bucket shares the VM's OCI account and region, so losing the account loses both. The setup is in [oci-deployment.md](oci-deployment.md), §9.
  - **The key** has a copy in the password manager: without it no backup can be read, and the VM's copy goes with the VM.
  - **Checking it:**
    - `systemctl list-timers trade-agent-backup.timer` shows the last and the next run.
    - `journalctl -u trade-agent-backup -n 20` shows the `uploaded ...` line or the error.
    - The bucket's object list in the console shows what was stored.

    A failed run shows in `systemctl --failed`, but nothing alerts on it. To get alerts, add `TA_BACKUP_HEALTHCHECK_URL` to the same file: a Healthchecks.io check with a 1-day period, which the script pings after each upload. Without an alert, a job that stays broken for 30 days leaves the bucket empty, because the lifecycle rule keeps deleting.
  - **Backup now:** `sudo systemctl start trade-agent-backup` returns when the upload ends. On 2026-11-30 that took 8 s for 34 MB, with a memory peak of 207 MB.
  - **Restore drill:** into a throwaway database on the VM. `scripts.backup` decrypts in memory and refuses a target that does not end in `_restore_test` or is not empty. The drill restores without grants (`--no-privileges`).

    ```bash
    cd ~/ai-trade-agent
    export OCI_CLI_AUTH=instance_principal PATH=$HOME/.local/bin:$PATH
    name=$(oci os object list --bucket-name trade-agent-backups --prefix trade_agent- --all --query 'data[-1].name' --raw-output)
    oci os object get --bucket-name trade-agent-backups --name "$name" --file ~/"$name"
    docker compose -f deploy/docker-compose.yml exec postgres createdb -U trade_agent trade_agent_restore_test
    TA_BACKUP_KEY=$(sed -n 's/^TA_BACKUP_KEY=//p' ~/.config/trade-agent-backup.env) python3 -m scripts.backup restore-drill --container "$(docker compose -f deploy/docker-compose.yml ps -q postgres)" --database trade_agent_restore_test --user trade_agent --archive ~/"$name"
    docker compose -f deploy/docker-compose.yml exec postgres psql -U trade_agent -d trade_agent_restore_test -c "select version_num from alembic_version" -c "select count(*) from positions"
    docker compose -f deploy/docker-compose.yml exec postgres dropdb -U trade_agent trade_agent_restore_test
    rm ~/"$name"
    ```

    The list comes in name order, and the backup names sort by time, so `data[-1]` is the latest. The prefix leaves out any other object, such as the `policy-test.txt` of the permission test, and `--all` reads past the CLI's default of 100 items. Any other name from the list restores an older day. On 2026-11-30 the drill restored the first backup, taken at 15:58 UTC. The copy matched production as of the backup time: migration, tables, the `positions` table byte for byte, and the counts of fills, intents, orders and quotes.

    **If a step hangs, stop it with Ctrl+C. Never `kill` a process inside the `postgres` container.** A process started by `docker compose exec` loses its parent when its client dies, and becomes a child of PostgreSQL's main process. If it then dies from a signal, PostgreSQL restarts and drops every connection. That happened on 2026-11-30 at 16:04 UTC: the outage lasted 1 s with no data lost. But the agent lost its instance lock until it was restarted (`docker compose -f deploy/docker-compose.yml restart agent`).
  - **Losing the VM (steps 4 and 5 rehearsed):**
    1. Build a new VM ([oci-deployment.md](oci-deployment.md), §3–5).
    2. Point the dynamic group's rule at the new instance's OCID.
    3. Do step 2 of the backup setup ([oci-deployment.md](oci-deployment.md), §9). It installs the CLI, `python3-cryptography` and the timer, but write the key from the password manager to `~/.config/trade-agent-backup.env` instead of generating a new one.
    4. Start only PostgreSQL (`docker compose -f deploy/docker-compose.yml up -d postgres`). Run the drill above without the `dropdb` and `rm` lines.
    5. Swap the restored copy in:
       - `dropdb trade_agent` (empty on a new volume).
       - `ALTER DATABASE trade_agent_restore_test RENAME TO trade_agent`, run while connected to the `postgres` database.
       - Connect to `trade_agent` (`psql -U trade_agent -d trade_agent`). From there, run the `GRANT` and `ALTER DEFAULT PRIVILEGES` lines of the first item of this section again. The role already exists. From the `postgres` database, the schema grants would land in the wrong database, and Grafana would get *permission denied*.
    6. Start the stack (`up -d`) and run the checks of [oci-deployment.md](oci-deployment.md), §8. Apply the SigNoz dashboards again, because the new SigNoz starts empty (§6). Then delete the downloaded `~/"$name"`.

    **The rehearsal, on 2026-11-30:**
    - **Setup:** on the VM, in a throwaway `postgres:18.7` container that stood in for a new volume. It ran the same `deploy/postgres/init`, had no network and was removed afterwards.
    - **Steps 4 and 5:** took 19 s with the 34 MB backup.
    - **Data:** the recovered `trade_agent` matched production as of the backup time.
    - **Grafana's access:** `grafana_ro`, with its password over TCP as Grafana connects, could read every table, including one created after the swap. Its insert was refused.
    - **Not rehearsed:** steps 1–3 and 6 need a new VM.
- **Deprecated APIs:** the suite's `filterwarnings = ["error"]` already fails on any warning a test triggers. After upgrading a dependency or Python, also list what the type stubs mark as deprecated and the warnings shown without failing:

  ```
  uv run mypy --enable-error-code deprecated
  uv run pytest tests/unit tests/integration -o filterwarnings= -W always::DeprecationWarning -W always::PendingDeprecationWarning -W always::FutureWarning
  ```

  Code the tests do not run needs its own pass with `python -W always::DeprecationWarning`: the `alembic` CLI (`alembic.ini`) and `scripts/`, plus the lab's backtest with `-e PYTHONWARNINGS=always::DeprecationWarning` on the Freqtrade container. `re.match` and `peer.service` stay on purpose (D-042).
