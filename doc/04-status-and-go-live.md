# 04 — Current status and *go-live*

> Status on 2026-10-03: what has been validated, what is missing before trading real capital, how the project is tested, what it costs and the known risks.

## 1. Status

Every part of the architecture (doc 03) is implemented: exchange and execution, persistence and recovery, universe, signals, profiles and lab, LLM analyst, risk and Telegram, and observability.

The agent has been **paper trading in Demo Mode** since 2026-09-29, with the order lock on (`TA_TRADING_ENABLED=true`): the orders are real on Demo. Since 2026-11-30 it runs on an OCI Always Free VM in São Paulo ([oci-deployment.md](oci-deployment.md)). Before that it ran on a Windows box with Rancher Desktop. The profiles in use are `swing_trend` and `momentum_alpha` (doc 03, §8). Since 2026-12-02 the LLM analyst is off in every enabled profile (D-061).

| Validation | Result |
|------------|--------|
| Order types (spike) | 19/19 on the Spot Testnet, 2026-09-28 (doc 01, §3) |
| *Live* test (open, arm, adjust, close) | passed on the Spot Testnet |
| OPOCO on Demo | running since 2026-09-29; the protected quantity is the one received after the fee (doc 01, §3) |
| Chaos tests (crash after the intent and before sending, after sending and before recording, during an adjustment; exit and expired protection with the agent down; repeated restarts) | passed in the integration suite (`tests/integration/test_chaos.py`) |
| Lab | `swing_trend` and `momentum_alpha` with a positive out-of-sample expectancy, below BTC *buy & hold*; revised on 2026-10-16 with 5m intra-candle exits (D-034, [lab-results.md](lab-results.md)). `alt_atr` (5% of the capital, 2026-10-17, D-036) is experimental: +8.69% in 2025–2026, a holdout already used. The 20% take-profit activation of `swing_trend` and `momentum_alpha` (2026-12-02, D-061) beats the 13% on both lab periods and both baskets, but `swing_trend` lost 0.8 p.p. with it on 2026-09 and 2026-10: the Demo is its validation, with a stop criterion ([lab-results.md](lab-results.md), §2.13) |
| `lead_consensus_1h` (2026-11-19: 10% from `pair_breakout_1h` and `pair_range_1h`, D-052; then 40%, deciding every 10 minutes, with those two off and 10% from each of `swing_trend` and `momentum_alpha`, D-053; 20% since 2026-11-20, the other 20% lent to the flow test `temp_cp_trade_validation` (`copy_trade_15m` since D-060), D-054, which shares it with `temp_cp_trade_high_risk_validation` since the same day, 10% each, D-056 (since 2026-11-26 the flow test has 40%, with the high-risk one off and 10% from each of `swing_trend` and `momentum_alpha`, D-060); at each 1h close again since 2026-11-20, D-055; 10% since 2026-11-21, the other 10% given to `lead_consensus_llm_4h`, D-059; off since 2026-12-02, D-061) | no lab verdict is possible (the lead traders' trades have no history): the Demo is its validation. In 368 cycles there it never had the two buyers of an asset it needs, so it is off. Its data source is undocumented (doc 01, §2.6) |
| `lead_consensus_llm_4h` (2026-11-21, 10% from `lead_consensus_1h`, D-059: the same mechanism on 4h candles with looser rules of its own, and no entry without the LLM analyst's explicit opinion; off since 2026-12-02, D-061) | no lab verdict either. In 63 cycles it never saw two of its 4 to 6 traders on the same asset, so it is off. The approval cases of the analyst's evaluation are synthetic (doc 03, §7.5): how often the real web research covers an asset well enough for an approval is unknown until the Demo shows it |
| `copy_trade_15m` (the flow test of D-054, 20% since 2026-12-02, D-061) | the flow works on the Demo: selection, readings, consensus, entry, protection and exits. Its first 16 trades, 2026-11-22 to 2026-12-02, made +2.47 USDT (+0.30% net each on average), too few to tell from luck: it is off if the average is below zero after 60 more, or below +0.25% after 115 (runbook, §2.8) |
| Analyst evaluation | 36/36 cases on *prompt* v3, 2026-11-22, 100% of outputs valid against the schema and every critical case right. v3 removes the undue veto in `bybit-hack-exchange` that v1 and v2 gave in some runs (10 of 10 runs right on v3); v2 had passed 30 of the 31 earlier cases, 2026-11-21 (doc 03, §7.5) |
| Telegram alerts | in use: risk state changes, entries and exits, and the 3 Grafana rules |

**Demo up to 2026-10-03:** 5 positions. Four closed at the stop: two from the old `conservador` profile (MOVRUSDT, 2026-10-01) and two from `momentum_alpha` (GTCUSDT, 2026-10-02). One is open and protected (SUPERUSDT, `momentum_alpha`, since 2026-10-03). The 4 consecutive losses triggered the 12h global pause, which led to D-026.

## 2. *Go-live* checklist

- [ ] **4 weeks of Demo** (until about 2026-10-27) with **no** duplicate order and no `unprotected` position for more than 30 s.
- [ ] Reconciliation without unexplained mismatches.
- [ ] Maximum *drawdown* and daily loss within each profile's limits.
- [ ] Risk-adjusted result, after fees, compared with BTC *buy & hold*. While the analyst is off (D-061) every profile is "pure TA". Before turning it on again, compare each profile with a "pure TA" clone: the agent records the A/B tape, and `lab.paper` replays it with a pure-TA and a TA + LLM account (D-050; runbook, §4). **That comparison has not been run yet.**
- [ ] Every circuit breaker tested; `/halt` and `/flatten` tested from the phone.
- [ ] External heartbeat configured (`TA_HEALTHCHECK_URL`, empty today) and tested with the machine off.
- [ ] Agent on a VPS in an allowed region, with at least one restart with open positions. The VPS part is done: OCI São Paulo since 2026-11-30 ([oci-deployment.md](oci-deployment.md)). The move had no position open, so the restart with open positions is still to do.
- [ ] Production key with withdrawals disabled, IP-restricted and Spot only.
- [x] Automated, encrypted, off-machine backup, with a tested restore. Since 2026-11-30 the VM backs up daily, encrypted, to an OCI Object Storage bucket kept for 30 days. The restore drill passed the same day (runbook, §4).
- [ ] Runbook reviewed.

After the *go-live*: start with one profile and small capital (an amount you accept losing entirely) and increase it in steps, only after weeks within the risk limits at each step.

## 3. Testing strategy

| Layer | What it tests | How |
|-------|---------------|-----|
| Unit | Rounding and filters, sizing, OPOCO and OCO building, state machine, stop conditions, `MarketView` schema | `pytest`, with property-based tests (Hypothesis): "no order violates a filter", "risk ≤ limit" |
| Integration | Complete flows of execution, recovery, risk, decision, Telegram and analyst | In-memory simulated Binance (D-005), PostgreSQL in a container, simulated Bot API and Claude API |
| Chaos | Recovery and idempotency | The process dies at critical points (after the intent, after sending, during an adjustment), the position changes with the agent down, and the startup repeats. Network, clock, 418/429, invalid LLM JSON, partial fills and a second instance have their own tests in the layers above |
| Deployment | Compose, Grafana, Loki and Alloy, Jaeger, SigNoz | Real pipelines and queries in containers; dashboard generators compared with the versioned JSON |
| *Live* | Order types and the lifecycle of a position | `pytest -m live`, against Testnet or Demo |
| Lab | The technical part (setups and parameters per profile) | Freqtrade, *walk-forward* with fees (D-017) |
| LLM evaluation | Quality and safety of the `MarketView` | 31 labeled cases (D-021) |
| *Forward test* | The complete system | Demo Mode (in progress) |

100% line and branch coverage of `src/` (D-004), with `ruff` and `mypy` clean.

## 4. Costs (monthly)

| Item | Amount | Note |
|------|--------|------|
| Claude API | US$ 0 | The analyst is off since 2026-12-02 (D-061). When on: US$ 0.46 a reading, about US$ 32 a month on the 2023–2026 average and US$ 56.60 in October 2026, with a cap of US$ 5/day (`config/research.yaml`) |
| VPS | US$ 0 | OCI Always Free A1 (2 OCPUs, 12 GB) since 2026-11-30, on a Pay As You Go account kept inside the free allowance, with a budget alert at R$ 1 ([oci-deployment.md](oci-deployment.md)). The daily backups use the free Object Storage (about 1 GB of 10 GB) |
| Healthchecks.io, Grafana, Loki, Jaeger, SigNoz, Postgres | US$ 0 | Free tier and open source software |
| Trading fees | Variable | Typically 0.1% per side on a regular account. **It is the main cost of an active strategy** |

## 5. Risks

| Risk | Prob. | Impact | Mitigation |
|------|-------|--------|------------|
| Strategy without a real edge after fees | High | High | Out-of-sample *walk-forward*, Demo before production, gradual *go-live*; "do not trade" is a valid outcome |
| *Overfitting* in *hyperopt* | High | High | *Walk-forward*, median of the trainings and out-of-sample validation (the entry parameters vary a lot between trainings; [lab-results.md](lab-results.md)) |
| Unprotected position (partial fill, adjustment window, *price range*) | Low | High | FOK in both profiles, sell *fail-safe*, Grafana's "Posição sem proteção" alert, reconciliation every 5 min |
| LLM hallucinating or manipulated by *prompt injection* | Medium | Medium | Asymmetric authority, schema, required sources, limited weight and safe degradation |
| Changes in the Binance API | Medium | Medium | Own client with a small surface, following the changelog and *live* tests |
| LLM cost above the forecast | Low | Low | Daily cap, *prompt caching* and configurable models |
| Regulatory or location restriction | Low | High | VPS in an allowed region and a verified account |
| Tax obligations | Certain | Medium | Export of the trade journal (`fills`, costs, PnL) for the tax return. Consult an accountant |

## 6. Open decisions

1. **VPS:** decided and done. The agent runs on OCI Always Free Ampere A1 (2 OCPUs, 12 GB) in São Paulo (`sa-saopaulo-1`) since 2026-11-30, with a reserved IP. The procedure and the move's notes are in [oci-deployment.md](oci-deployment.md).
2. **Production account:** dedicated account and initial capital.
3. **LLM weight:** decided for now, the analyst is off (D-061). Turning it on again depends on the "pure TA" × "TA + LLM" A/B showing a gain above its cost, or on a much larger capital. The A/B's data source exists since D-050 (the tape the agent records, replayed by `lab.paper`), but it needs the analyst on in a profile to record its readings.
4. **Alert channel:** only Telegram, or e-mail too (through Healthchecks.io)?
5. **Observability in production:** keep Jaeger, Loki and SigNoz side by side, or keep just one (SigNoz is the heaviest)?

## 7. Possible improvements

- Correlation between the analyst's sentiment and the return of the following days.
- Extra research triggers: a strong BTC move, a burst of news about an asset in the portfolio, or a stale reading before an entry.
- An automatic daily report on Telegram.
- A mean-reversion setup for a sideways regime.
- An ML *ranking* model (e.g. LightGBM) trained offline, as one more score.
- Multi-agent research with a *bull/bear* debate, only if the A/B shows a gain from the single analyst.
