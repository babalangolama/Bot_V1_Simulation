# BTC 5-Minute Delta-Neutral Market Maker Bot for Polymarket

A modular, high-frequency algorithmic trading bot implementing a **delta-neutral market making** strategy for **Bitcoin (BTC) 5-Minute Price Prediction** markets on Polymarket (Polygon Network).

## Strategy Overview

The bot exploits the fundamental property of binary markets: **YES + NO = 1.0** at settlement. By accumulating both YES and NO shares at a combined cost (Set Cost) below 1.0, every balanced pair guarantees profit at redemption regardless of outcome.

### Core Cycle

1. **Cheap-First Entry**: Buy the cheaper side (ws-LOW) first — $10 cap
2. **Easy Balance**: Mean reversion makes the other side cheaper — balance when `projected_sc <= 0.99`
3. **WS-High Surplus**: After balance, build surplus on the likely winner (ws-HIGH side)
4. **Forced Rebalance**: Dynamic 2:1-4:1 ratio based on skew — prevents runaway imbalance

### Key Rules

| Rule | Description |
|------|-------------|
| **Golden Rule** | `yes_avg + no_avg < 0.99` — every set must be profitable |
| **Parity Supremacy** | Skew > 50%: block heavy-side, only allow light-side trades |
| **Twin-Buy** | When no shares held and `sum <= 1.01`: buy both sides atomically |
| **3:1 Rebalancing** | Dynamic forced rebalance ratio based on current skew |
| **Goal Met** | `skew < 0.5%` AND `sc < 0.993` AND `volume > $100` -> STOP |

## Architecture

The bot uses a **mixin-based modular architecture** — each concern is separated into its own module:

```
TradingBot (main.py)
    ├── RiskManagerMixin (risk_manager.py)
    │   ├── Phase determination (INITIAL/DYNAMIC/REBALANCE/SATURATED)
    │   ├── Skew calculation and limits
    │   ├── Capital usage tracking
    │   └── Goal met detection
    │
    ├── InventoryManagerMixin (inventory_manager.py)
    │   ├── Thread-safe inventory tracking
    │   ├── Weighted average entry cost updates
    │   ├── Position state persistence (JSON)
    │   └── Virtual ledger management
    │
    ├── SettlementMixin (settlement.py)
    │   ├── Virtual settlement execution (T-3s)
    │   ├── Pending redemption queue
    │   └── Simulation reporting
    │
    └── TradeExecutorMixin (trade_executor.py)
        ├── WebSocket price handler
        ├── Arbitrage opportunity detection
        ├── Liquidity sweep execution
        ├── Order placement (FOK logic)
        └── Post-balance continuation
```

### Supporting Modules

| Module | Purpose |
|--------|---------|
| `config.py` | All configuration constants (TPS, skew limits, SC thresholds, sizing) |
| `market_scanner.py` | BTC 5-min market discovery via predictive slug (`btc-updown-5m-{timestamp}`) |
| `market_client.py` | Polymarket CLOB API client + WebSocket subscription manager |

## Features

- **Phase-Based TPS**: Adaptive trade pacing (2.0 TPS initial, 1.5 TPS dynamic, 2.0 TPS final push)
- **Asymmetric Trade Sizing**: Cheap side gets 1.5x chunk, expensive side 0.75x
- **Final Parity Lock**: Last 90s — only light-side trades if skew > 10%
- **Patience Mode**: Short pause when temporarily at target (sc < 0.99, skew < 10%)
- **Spike Recovery**: 3.0 TPS burst when skew > 300%
- **Elastic Set Cost**: Allows up to 1.02 during critical skew correction
- **WebSocket-Driven HFT**: Sub-100ms latency, event-driven execution
- **Thread-Safe State**: All inventory access protected by `inventory_lock`
- **Simulation Mode**: Virtual $5000 capital for risk-free testing

## Setup

1. **Install Dependencies**:
   ```bash
   pip install -r requirements.txt
   ```

2. **Configure Environment**:
   Create a `.env` file:
   ```
   PRIVATE_KEY=your_polygon_wallet_private_key
   POLYMARKET_API_KEY=your_api_key
   POLYMARKET_SECRET=your_secret
   POLYMARKET_PASSPHRASE=your_passphrase
   ```

3. **Run the Bot**:
   ```bash
   python main.py
   ```

   The bot will automatically:
   - Find live BTC 5-minute prediction markets via predictive slug method
   - Subscribe to WebSocket price feeds for real-time trading
   - Execute the balance -> unbalance -> balance cycle
   - Switch to next market when current one expires
   - Re-scan every 30 seconds for new markets

## Trading Phases

| Phase | Trigger | TPS | Behavior |
|-------|---------|-----|----------|
| **INITIAL** | Market start | 2.0 | Cheap-side entry, $10 budget, fast twin-buy |
| **DYNAMIC_SKEW** | Phase 1 cap reached | 1.5 | Full strategy with dynamic skew decay |
| **FINAL_PUSH** | Last 60s | 2.0 | Aggressive parity alignment |
| **REBALANCE_ONLY** | Capital >= 80% | 1.5 | Only balance trades |
| **SATURATED** | Goal met | 0 | Stop all trading |

## Key Metrics

| Metric | Formula | Target |
|--------|---------|--------|
| **Set Cost** | `yes_avg + no_avg` | < 0.993 (goal met threshold) |
| **Projected SC** | Weighted avg after simulated buy | < 0.99 |
| **Skew** | `abs(yes - no) / min(yes, no) * 100` | < 0.5% at goal |

## Timing (5-Minute Market)

```
T=300s  Market Start — Full strategy active
  |
T=210s  Final Parity Lock activates (90s before expiry)
  |
T=60s   Final Push phase — aggressive light-side rebalancing
  |
T=30s   Balance-only window — stop speculative trades
  |
T=3s    Virtual Settlement — lock in capital
  |
T=0s    Market Expiry — switch to next market
```

## Risk Warnings

- This bot involves real financial risk
- Always test in simulation mode first (`simulation_mode=True`)
- Monitor positions and set cost regularly
- Ensure sufficient wallet balance for gas fees
