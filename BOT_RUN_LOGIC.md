# Bot Run Logic - HFT Liquidity Sweeper Mode

## Architecture Overview

The bot operates in **HFT (High-Frequency Trading) WebSocket-driven mode** with real-time price updates and event-driven execution. All trading decisions are made based on WebSocket price feeds with sub-100ms latency.

### Key Optimizations

- **Zero-REST Latency**: Price flows directly from WebSocket → Order placement (Straight-Through Processing)
- **Thread-Safe State Management**: All inventory access protected by `inventory_lock` to prevent race conditions
- **Fill-or-Kill (FOK) Logic**: Non-matched orders automatically canceled to prevent maker status
- **Precise Inventory Updates**: Uses ONLY actual fill data from CLOB API (no pre-calculated prices)
- **Partial Fill Accounting**: Updates inventory even for partial fills (filled_size > 0 regardless of status)
- **Buffer Bias Correction**: Separates profit check (raw price) from order price (with slippage buffer)
- **Strict Token Filter**: Ignore WebSocket updates whose `asset_id` is not current market's YES/NO (prevents stale token leakage on market transition)
- **Skew-Prioritized Extreme Sweeping**: Allow light_side (rebalancing) when skew ≥ limit; block only heavy_side
- **Parity Supremacy**: When skew > 50%, block all heavy-side average-down; only light-side trades allowed. Light-side elasticity: allow projected set cost up to **1.15** when buying small_side and skew > 20% (parity over cost).
- **Atomic Set Formation (Twin-Buy)**: When `total_shares == 0`, attempt to buy **both** YES and NO in the same WebSocket update if `best_ask_yes + best_ask_no <= 1.01`.
- **Dynamic Average-Down Sizing**: Balanced (skew < 10%) → $2.00; unbalanced (skew > 30%) → heavy side $1.00, light side $6.00.
- **3:1 Interleaved Rebalancing**: Force 1 rebalance ($6) after every **3** successful average-down trades; counter resets only after rebalance.
- **Burst Volume Limit**: Max **$30** in any 1.0s sliding window; trades blocked if would exceed.
- **Zero-Tolerance Capital Preservation**: Block ANY trade if `Post_Trade_Surplus < 0` (projected cash - recovery cost - 30).
- **Conservative Standby Mode**: If `available_cash < 40` AND `skew < 0.5%` → MODE=Wait, STATUS=Standby (Goal Met).
- **$1.00 Minimum Order Enforcement**: Hard validation ensures all orders meet exchange minimum value requirement
- **Silent Error Handling**: Insufficient-funds errors logged cleanly without tracebacks to reduce log noise

```
┌─────────────────────────────────────────────────────────────┐
│  Bot Startup & Initialization                              │
└─────────────────────────────────────────────────────────────┘
         │
         ▼
┌─────────────────────────────────────────────────────────────┐
│  Market Scanner: Find BTC 5-Minute Market                 │
│  - Lock YES/NO Token IDs                                   │
│  - Set condition_id and market_id                          │
└─────────────────────────────────────────────────────────────┘
         │
         ▼
┌─────────────────────────────────────────────────────────────┐
│  Start WebSocket Subscription                              │
│  - URL: wss://ws-subscriptions-clob.polymarket.com/ws/market │
│  - Subscribe: {"assets_ids": [YES_TOKEN, NO_TOKEN],        │
│                "type": "market"}                            │
│  - Real-time best_bid_ask events                           │
└─────────────────────────────────────────────────────────────┘
         │
         ▼
┌─────────────────────────────────────────────────────────────┐
│  Main Execution Loop (Event-Driven)                        │
│  ────────────────────────────────────────────────────────  │
│  while self.running:                                        │
│    ├─ WebSocket Price Update Event                         │
│    │   └─ _hft_on_websocket_price_update()                │
│    │       ├─ Check arbitrage opportunity                  │
│    │       ├─ Execute liquidity sweep                      │
│    │       └─ Update inventory immediately                 │
│    │                                                        │
│    ├─ Handle Market Expiry (Background)                   │
│    ├─ Process Pending Redemptions (Background)            │
│    └─ Sleep 0.1s (prevent CPU spinning)                   │
└─────────────────────────────────────────────────────────────┘
```

## Market Expiry, 3s Settlement & Transition

### 30-Second Trading Rule

- When **time_remaining ≤ 30s**: stop all speculative trades.
- **Only allow** trades that rebalance (buy **small_side** to reduce skew).
- If **skew < HFT_GOAL_IMBALANCE_PCT** (0.5%): **do not trade** (balanced).

### 3-Second Virtual Settlement

- **Trigger**: `time_remaining ≤ 3.0` and `not settlement_executed` (simulation mode).
- **`_execute_virtual_settlement()`**:
  - Winner = side with **higher** live price (`current_ask_yes` vs `current_ask_no`).
  - **New_Capital = virtual_capital + (winning_side_shares × 1.0)** (losing side = 0).
  - Set `virtual_capital = New_Capital`, **`initial_capital = virtual_capital`** (ROI sync for new 5m seance), clear `virtual_inventory` and `virtual_entry_costs`, `save_virtual_ledger()`.
  - Log: `[VIRTUAL-SETTLEMENT] Market ending. Winner: {Side}. Adding {shares} to cash. New Capital: ${New_Capital}`.
- Set **`settlement_executed = True`** to avoid double counting. Reset to **False** in `find_and_setup_market` when a **new slug** is found.

### Transition & Share Reset

- When **endDate** is reached: call **find_and_setup_market()**; on success, **stop WebSocket**, **sleep 2s (Breather)**, **start WebSocket** with new token IDs, set **`_transition_phase = True`** and **`is_warming_up = True`**.
- **No trades** until the first WebSocket update that passes the **token filter** (then `_transition_phase = False`; first such update does not execute a trade).
- **Transition 10s Timeout**: If no WebSocket message within 10s of transition → revert to Discovery Mode (`current_market = None`, `_transition_phase = False`).

### Persistent API Discovery (5-Second Rule)

- In **find_and_setup_market**: Retry up to **5 times** with **1.0s delay** between attempts if:
  - No market returned from scanner.
  - Market returned but critical data missing: `yes_token_id`, `no_token_id`, or `endDate`/`time_remaining`.
- Log: `[TRANSITION] API data incomplete for {slug}. Retrying... (X/5)` or `[TRANSITION] No market yet. Retrying... (X/5)`.
- **Goal**: Allow indexer to populate new market details without losing the transition window.

### Transition Warm-up & WebSocket Breather

- **WebSocket Breather**: `time.sleep(2.0)` between `stop_websocket_subscription()` and `start_websocket_subscription()` to let Polymarket clear old subscriptions.
- **Warm-up State** (`is_warming_up`): True for first **5 seconds** after transition.
- During warm-up, if **`_hft_on_websocket_disconnect`** fires: **DO NOT** set `running = False`. Log `[TRANSITION] Connection blip during warm-up. Attempting silent recovery...` and attempt silent reconnect.
- Warm-up ends when first valid WS message received and 5s elapsed from `_transition_start_time`.

### ROI & Capital Synchronization

- After **`_execute_virtual_settlement`**: Set **`self.initial_capital = float(self.virtual_capital)`**.
- **`load_virtual_ledger`**: Also sets **`self.initial_capital = float(self.virtual_capital)`** for correct baseline on resume.
- **[STATUS]** line uses **`initial_capital`** for CAPITAL and ROI% (falls back to $1000 if `initial_capital <= 0`).

### Share Reset (find_and_setup_market)

- In **find_and_setup_market**, when **current_slug** changes:
  - **HARD RESET**: `inventory`, `entry_costs`, `virtual_inventory`, `virtual_entry_costs` = **0.0**.
  - **Keep** `virtual_capital` (from 3s settlement).
  - **`settlement_executed = False`** for the new market.
  - Call **save_virtual_ledger()** and **_reset_position_state()**.

### Virtual Ledger (Simulation)

- **load_virtual_ledger()**: restores **only** `virtual_capital`; shares (inventory / entry costs) always start at **0** for each 5m market.
- **Simulation capital reset**: If loaded `virtual_capital == 0`:
  - If `last_settlement_capital == 0` (saved after a settlement that left 0): **keep 0**.
  - Otherwise (no key or value ≠ 0): **reset to $1000** (treat as corruption/missing).
- **save_virtual_ledger(last_settlement_capital=X)**: Called after `_execute_virtual_settlement` with the new capital so the next load can distinguish "0 from settlement" from "0 from corruption". Normal saves preserve existing `last_settlement_capital` from file when the argument is not passed.
- No hard reset on init; capital persists across restarts and market transitions.

## Core Strategy: Phase-Based Risk Management with Initial Cap & Dynamic Decay Skew

### Strategy Principles

1. **Phase 1: Initial Entry Cap ($10 "First Shot")**: Strict $10 cap on first directional position for tighter rebalancing earlier in the 5m window
2. **Phase 2: Dynamic Time-Decay Skew**: Max skew decays from 50% to 0.5% over market lifetime (time-based risk reduction)
3. **Phase 3: Capital Saturation (80% Doyum Point)**: REBALANCE_ONLY mode at 80% capital usage, SATURATED (wait mode) if skew ≤ 0.5%
4. **Cheap-First Buffer Strategy**: Prioritize buying cheaper shares to lower weighted average and build "Golden Rule Budget"
5. **Extreme Liquidity Sweep**: Aggressively sweep cheap side when extreme price divergence (0.80/0.10 rule)
6. **Dynamic Set Cost Limits**: Tiered limits based on price levels (0.99 for cheap < 0.20, 0.98 for expensive > 0.70)
7. **Golden Rule Enforcement**: Always enforce `Average_Price_YES + Average_Price_NO < 0.99` across all phases
8. **Strict Inventory Balance (Parity Over Cost)**: When skew > 50%, block all heavy-side average-down; only allow light-side trades. When buying the light side and skew > 20%, allow projected set cost up to **1.15** so the bot can rebalance even at a slight premium rather than stay one-sided. Initial set formation uses **Twin-Buy** (both YES and NO in one update when total_shares == 0 and sum ≤ 1.01).

## Strict Inventory Balance (Parity Over Cost)

To avoid getting stuck one-sided (expensive side blocked by 1.02 limit while cheap side averages down), the bot enforces **parity over cost** and **atomic set formation**.

### 1. Parity Supremacy (Skew Correction)

- **When skew > 50%**: **Block all** average-down trades on the **heavy side** (the side we have more of). **Only** allow trades on the **light side** (the side we have less of).
- **Light-Side Elasticity**: When buying the **small_side** and **skew > 20%**, ignore the side’s avg_cost constraint and allow **projected_set_cost up to 1.15** (so we can buy the “expensive” leg at a slight premium rather than stay 100% one-sided).

### 2. Atomic Set Formation (Twin-Buy)

- When **total_shares == 0** (new market), the bot attempts to buy **both YES and NO** in the same WebSocket update.
- Allowed only if **current_price_yes + current_price_no ≤ 1.01**.
- Execution: one call to `_hft_execute_liquidity_sweep` with `twin_buy=True` and `best_ask_other`; execute path places both legs (e.g. $3 per side) in one go (simulation: two `_virtual_execute_trade`; real: two `place_market_order_hft` before clearing in-flight).

### 3. 3:1 Interleaved Rebalancing

- **Rule**: For every **3** successful average-down (Pathfinder) trades, the bot is **forced** to execute **1 rebalance** ($6.00) before any further average-down.
- **Counter**: `avg_down_counter` increments on each avg-down; when `>= 3`, only light-side rebalance allowed until executed.
- **Reset**: Counter resets to 0 only after successful rebalance trade.
- **Status**: `AVG_COUNT: X/3` in [STATUS] log.

### 4. Dynamic Average-Down Sizing

- **Skew < 10% (balanced)**: Use **$2.00** for average-down (more aggressive).
- **Skew > 30% (unbalanced)**: Use **$0.50 / $1.00** (min order) for average-down on the **heavy** side to slow it down; use **$6.00** when seeking the **light** side.

### 5. Continuous Pressure (Zero Identity)

- No price-identity check: **every** WebSocket message is evaluated. If skew is not balanced, the bot keeps trying to buy the light side even when the price is static.

### 6. Status Display

- **[STATUS]** shows **Current Set Price**: `(Live_YES + Live_NO)`; **RECOVERY_COST**; **SURPLUS**; **BURST_1S: $X/30**; **AVG_COUNT: X/3**.
- When skew is high (e.g. ≥ 50%), display **STATUS=REBALANCING_REQUIRED**.
- **LIQUIDITY_DEFICIT**: When SURPLUS < 0 → MODE=Wait.
- **Standby (Goal Met)**: When cash < 40 and skew < 0.5% → MODE=Wait.

### 7. Simulation Capital Reset

- At start of a market, if **virtual_capital == 0**: reset to **initial_capital** (e.g. $1000) **only if** that 0 was not from a settlement (using **last_settlement_capital** in the ledger: if `last_settlement_capital == 0` then keep 0; otherwise set to $1000).

---

## WebSocket Price Update Flow

```
WebSocket Message: best_bid_ask event
         │
         ▼
┌─────────────────────────────────────────────────────────────┐
│  _hft_on_websocket_price_update()                         │
│  ────────────────────────────────────────────────────────  │
│  Step 1: Strict Token Filter                              │
│  • asset_id = price_data.get("raw", {}).get("asset_id")   │
│  • IF asset_id not in [yes_token_id, no_token_id]: RETURN │
│  • Ensures only current market's tokens are processed     │
│  • After filter: had_transition = _transition_phase;      │
│    _transition_phase = False (WS synced with new market)  │
│                                                             │
│  Step 2: Glitch Guard (Outlier Prices)                   │
│  • IF best_ask_yes or best_ask_no <= 0.01 or >= 0.99:     │
│    → Log [GLITCH-GUARD] Ignoring outlier price; RETURN     │
│                                                             │
│  Step 3: In-Flight Order Check                            │
│  • IF self.hft_is_order_in_flight: RETURN (skip)          │
│  • Prevents multiple simultaneous orders                   │
│                                                             │
│  Step 4: Don't Trade on First New-Market Update          │
│  • IF had_transition: RETURN (WS synced, no trade this tick) │
│                                                             │
│  Step 5: 30s Safety Rule                                  │
│  • time_remaining = get_time_remaining_seconds()           │
│  • IF time_remaining <= 30 AND skew < HFT_GOAL_IMBALANCE_PCT: │
│    → RETURN (balanced; stop all speculative in last 30s)   │
│  • Rebalancing (skew > goal) still allowed via should_stop_trading │
│                                                             │
│  Step 6: Extract Price Data (Zero-REST)                   │
│  • best_ask_yes = price_data.get("best_ask_yes")         │
│  • best_ask_no = price_data.get("best_ask_no")           │
│  • Update self.market_client.current_ask_yes/current_ask_no │
│  • NO REST calls - prices from WebSocket only              │
│                                                             │
│  Step 7: Require Valid Market & Token IDs                 │
│  • IF not current_market or not yes_token_id/no_token_id: RETURN │
│                                                             │
│  Step 7.5: Atomic Set Formation (Twin-Buy)                 │
│  • working = get_working_inventory(); total_shares_ws = YES + NO │
│  • IF total_shares_ws == 0 AND (best_ask_yes + best_ask_no) <= 1.01: │
│    → _hft_execute_liquidity_sweep("YES", 3.0, best_ask_yes, twin_buy=True, best_ask_other=best_ask_no) │
│    → Log [TWIN-BUY] if executed; RETURN (do not run arb this tick) │
│                                                             │
│  Step 8: Enhanced Status Logging (throttled)              │
│  • _log_enhanced_status()                                  │
│  • Displays: PHASE, SKEW, SET_TOTAL, CurrentSetPrice, CAPITAL, STATUS │
│  • CurrentSetPrice = Live_YES + Live_NO; STATUS=REBALANCING_REQUIRED when skew ≥ 50% │
│                                                             │
│  Step 9: Check Arbitrage Opportunity (Thread-Safe)        │
│  • _hft_check_arbitrage_opportunity(best_ask_yes, best_ask_no) │
│  • Protected by inventory_lock (reads inventory safely)  │
│  • Phase-Based: Checks current phase first                │
│  • Skew-Prioritized: Extreme sweeps check skew BEFORE execution │
│  • Golden Rule: All opportunities check projected sum < 0.99 │
│                                                             │
│  Step 10: Check Skew Tolerance (Thread-Safe)              │
│  • _hft_check_skew_tolerance()                            │
│  • Phase 1: Bypass skew limit when either inventory is 0   │
│  • Phase 2+: Allow light_side when skew ≥ limit; block heavy_side only │
│                                                             │
│  Step 11: Execute Liquidity Sweep (Zero-REST)             │
│  • _hft_execute_liquidity_sweep(side, chunk_usd, current_ask) │
│  • Uses WebSocket current_ask directly (no REST call)    │
│  • Phase 1: Tracks spending in phase1_initial_entry_spent │
│  • Phase 2: Enforces dynamic max skew limits              │
│  • Phase 3: Only allows rebalancing trades                │
└─────────────────────────────────────────────────────────────┘
```

## Phase-Based Risk Management

### Phase Determination (`_determine_current_phase`)

```
┌─────────────────────────────────────────────────────────────┐
│  Phase Calculation Logic                                   │
│  ────────────────────────────────────────────────────────  │
│  Step 1: Calculate Capital Usage                          │
│  • capital_used = (yes_shares * yes_avg) +                │
│                   (no_shares * no_avg)                     │
│  • capital_usage_pct = (capital_used / initial_capital) * 100 │
│                                                             │
│  Step 2: Phase 3 Check (Capital Saturation)              │
│  • IF capital_usage_pct >= 80.0%:                         │
│    → Calculate current_skew = _hft_check_skew_tolerance() │
│    → IF current_skew <= 0.5%:                             │
│      → RETURN "SATURATED" (Wait Mode - stop all trading)   │
│    → ELSE:                                                 │
│      → RETURN "REBALANCE_ONLY" (can only rebalance)       │
│                                                             │
│  Step 3: Phase 1 Check (Initial Entry Cap)               │
│  • IF NOT phase1_completed:                               │
│    → RETURN "INITIAL"                                     │
│                                                             │
│  Step 4: Phase 2 (Dynamic Skew Mode)                     │
│  • RETURN "DYNAMIC_SKEW"                                  │
└─────────────────────────────────────────────────────────────┘
```

### Phase 1: Initial Entry Cap ($10 "First Shot")

```
┌─────────────────────────────────────────────────────────────┐
│  Phase 1 Logic: Gatekeeper Initial Entry                   │
│  ────────────────────────────────────────────────────────  │
│  Trigger: When bot starts new market session               │
│  (total_shares ≈ 0 OR phase1_completed = False)           │
│                                                             │
│  Rule 1: First Directional Position                        │
│  • IF total_shares == 0:                                   │
│    → Choose cheaper side: YES if best_ask_yes <= best_ask_no │
│    → Track initial side: phase1_initial_side = cheaper_side │
│    → Calculate size: min(HFT_INITIAL_ENTRY_USD,            │
│                        remaining_budget)                   │
│    → remaining_budget = $10.00 - phase1_initial_entry_spent │
│                                                             │
│  Rule 2: Continue on Initial Side Only                    │
│  • IF total_shares > 0 AND phase1_initial_side set:       │
│    → Can ONLY buy phase1_initial_side                      │
│    → IF phase1_initial_entry_spent < $10.00:              │
│      → Check if profitable (set_total <= limit)           │
│      → Calculate remaining_budget                          │
│      → IF remaining_budget >= HFT_MIN_CHUNK_USD:           │
│        → Return (phase1_initial_side, chunk_usd)           │
│                                                             │
│  Rule 3: Exit Condition                                    │
│  • IF phase1_initial_entry_spent >= $10.00:               │
│    → Set phase1_completed = True                           │
│    → Transition to Phase 2 (Dynamic Skew Mode)            │
│    → Log: "Phase 1 complete: $X.XX spent"                  │
│                                                             │
│  Tracking:                                                 │
│  • phase1_initial_entry_spent: Updated in                 │
│    _hft_update_inventory_on_match()                        │
│  • Trade cost = filled_size * filled_price                 │
│  • Accumulated until $10.00 cap reached                    │
└─────────────────────────────────────────────────────────────┘
```

### Phase 2: Dynamic Time-Decay Skew

```
┌─────────────────────────────────────────────────────────────┐
│  Phase 2 Logic: Dynamic Max Skew Decay                    │
│  ────────────────────────────────────────────────────────  │
│  Trigger: After Phase 1 completion                        │
│  (phase1_completed = True)                                 │
│                                                             │
│  Dynamic Max Skew Calculation:                            │
│  • Method: _calculate_dynamic_max_skew_pct()               │
│  • Formula: max(0.005, 0.50 * (remaining_time /           │
│             total_market_duration))                        │
│  • Starting Point: 50% (0.50) at market start             │
│  • Ending Point: 0.5% (0.005) at market expiry             │
│  • Decay: Linear over market lifetime                      │
│                                                             │
│  Skew Enforcement:                                         │
│  • Calculate current_skew = _hft_check_skew_tolerance()    │
│  • Calculate max_skew_pct = _calculate_dynamic_max_skew_pct() │
│  • IF current_skew > max_skew_pct:                         │
│    → Can ONLY buy under-weighted side (rebalance)          │
│    → IF yes_shares < no_shares: Buy YES only              │
│    → IF no_shares < yes_shares: Buy NO only               │
│    → ELSE: Reject (sides balanced or would increase skew)   │
│                                                             │
│  Example Timeline:                                         │
│  • Market Start (15 min remaining): max_skew = 50%        │
│  • Mid-Market (7.5 min remaining): max_skew = 25%         │
│  • Near Expiry (1 min remaining): max_skew = 3.3%         │
│  • At Expiry (0 min remaining): max_skew = 0.5%           │
└─────────────────────────────────────────────────────────────┘
```

### Phase 3: Capital Saturation (80% Doyum Point)

```
┌─────────────────────────────────────────────────────────────┐
│  Phase 3 Logic: Capital Saturation Protection            │
│  ────────────────────────────────────────────────────────  │
│  Trigger: capital_used >= 80% of initial_capital         │
│                                                             │
│  REBALANCE_ONLY Mode:                                      │
│  • Condition: capital_usage_pct >= 80% AND                 │
│               current_skew > 0.5%                          │
│  • Behavior:                                               │
│    → Prohibited from taking ANY trade that increases      │
│      current skew                                          │
│    → Can ONLY buy under-weighted side to rebalance         │
│    → Golden Rule Check: Ensure projected average sum < 0.99 │
│    → IF yes_shares < no_shares: Buy YES only              │
│    → IF no_shares < yes_shares: Buy NO only               │
│    → ELSE: Reject (sides balanced)                         │
│                                                             │
│  SATURATED Mode (Wait Mode):                               │
│  • Condition: capital_usage_pct >= 80% AND                 │
│               current_skew <= 0.5%                        │
│  • Behavior:                                               │
│    → Stop ALL trading activities                           │
│    → Monitor prices until expiry                           │
│    → No orders placed (return None from arbitrage check)   │
│    → Status: "Saturated (Wait Mode)"                        │
│                                                             │
│  Purpose: Prevent over-leveraging and maintain balance    │
│  at high capital usage                                     │
└─────────────────────────────────────────────────────────────┘
```

## Zero-Tolerance Capital Preservation

- **Universal Rule**: Before **ANY** trade (Pathfinder, Rebalance, Priority Zero, Twin-Buy), compute **Post-Trade Surplus**:
  - `Projected_Cash = available_cash - current_order_usd` (twin-buy: subtract both legs)
  - `Projected_Gap = abs(projected_yes - projected_no)` after trade
  - `Projected_Recovery_Cost = Projected_Gap × current_ask_of_light_side`
  - `Safety_Floor = 30.0`
  - `Post_Trade_Surplus = Projected_Cash - (Projected_Recovery_Cost + Safety_Floor)`
  - **BLOCK** if `Post_Trade_Surplus < 0`
- **No Bypasses**: Rebalance, Priority Zero, and all trade types are subject to this check.
- **Log**: `[HFT-GUARD] ZERO_TOLERANCE_BLOCK: Trade denied. Post-trade surplus would be $X.XX. Standing by...` (rate-limited, max 1/s).

## Burst Volume Limit ($30/s)

- **Limit**: Max **$30.00** USD in any 1.0-second sliding window.
- **Check**: If `current_order_usd + recent_burst_volume > 30`, skip the trade.
- **Log**: `[LIQUIDITY-GUARD] Burst limit reached ($30/s). Pausing execution.` (or twin-buy variant).
- **Status**: `BURST_1S: $X/30` in [STATUS] line.

## Arbitrage Opportunity Detection (`_hft_check_arbitrage_opportunity`)

```
┌─────────────────────────────────────────────────────────────┐
│  Step 0: Goal Met Standby & Phase Check                     │
│  ────────────────────────────────────────────────────────  │
│  • Goal Met Standby: IF cash < 40 AND skew < 0.5%:         │
│    → RETURN None (MODE=Wait, STATUS=Standby (Goal Met))    │
│  • current_phase = _determine_current_phase()              │
│  • IF current_phase == "SATURATED":                         │
│    → RETURN None (Wait Mode - no trading)                  │
│                                                             │
│  Step 1: Phase 3 REBALANCE_ONLY Check                     │
│  ────────────────────────────────────────────────────────  │
│  • IF current_phase == "REBALANCE_ONLY":                   │
│    → Determine under-weighted side                        │
│    → IF yes_shares < no_shares:                            │
│      → Check YES opportunity (set_total <= limit)          │
│      → Golden Rule Check: (projected_yes_avg + no_avg) < 0.99 │
│      → IF valid: Return ("YES", HFT_MIN_CHUNK_USD)        │
│    → IF no_shares < yes_shares:                            │
│      → Check NO opportunity (set_total <= limit)            │
│      → Golden Rule Check: (yes_avg + projected_no_avg) < 0.99 │
│      → IF valid: Return ("NO", HFT_MIN_CHUNK_USD)         │
│    → ELSE: Return None (sides balanced or would increase skew) │
└─────────────────────────────────────────────────────────────┘
         │
         ▼
┌─────────────────────────────────────────────────────────────┐
│  Priority 1: EXTREME LIQUIDITY SWEEP (0.80/0.15 Rule)    │
│  ────────────────────────────────────────────────────────  │
│  SKEW-PRIORITIZED: NEVER ignore skew filter              │
│  Parity protection is highest priority                    │
│                                                             │
│  IF (best_ask_yes > 0.80 AND best_ask_no < 0.15):        │
│    → Check set_total <= limit (0.99 for cheap < 0.20)     │
│    → IF profitable:                                       │
│      → Check skew tolerance: _hft_check_skew_tolerance()  │
│      → IF skew > 50% AND NO already heavy: SKIP           │
│      → ELSE: Aggressively sweep NO (cheap side)           │
│      → Use HFT_MAX_CHUNK_USD ($6.00)                     │
│                                                             │
│  IF (best_ask_no > 0.80 AND best_ask_yes < 0.15):        │
│    → Check set_total <= limit (0.99 for cheap < 0.20)     │
│    → IF profitable:                                       │
│      → Check skew tolerance: _hft_check_skew_tolerance()  │
│      → IF skew > 50% AND YES already heavy: SKIP           │
│      → ELSE: Aggressively sweep YES (cheap side)           │
│      → Use HFT_MAX_CHUNK_USD ($6.00)                     │
└─────────────────────────────────────────────────────────────┘
         │
         ▼
┌─────────────────────────────────────────────────────────────┐
│  Priority 2: PHASE 1 INITIAL ENTRY ($10 Cap)             │
│  ────────────────────────────────────────────────────────  │
│  • IF current_phase == "INITIAL":                         │
│    → IF total_shares == 0:                                │
│      → Choose cheaper side (YES if best_ask_yes <= best_ask_no) │
│      → Track: phase1_initial_side = cheaper_side           │
│      → Calculate: chunk_usd = min(HFT_INITIAL_ENTRY_USD,   │
│                                remaining_budget)           │
│      → remaining_budget = $10.00 - phase1_initial_entry_spent │
│      → IF chunk_usd >= HFT_MIN_CHUNK_USD: Return         │
│    → ELSE (have shares):                                   │
│      → Can ONLY buy phase1_initial_side                    │
│      → IF phase1_initial_entry_spent < $10.00:            │
│        → Check profitability (set_total <= limit)          │
│        → Calculate remaining_budget                         │
│        → IF remaining_budget >= HFT_MIN_CHUNK_USD:         │
│          → Return (phase1_initial_side, chunk_usd)         │
│      → ELSE:                                               │
│        → Set phase1_completed = True                       │
│        → Transition to Phase 2                            │
└─────────────────────────────────────────────────────────────┘
         │
         ▼
┌─────────────────────────────────────────────────────────────┐
│  Priority 3: PHASE 2 DYNAMIC SKEW ENFORCEMENT             │
│  ────────────────────────────────────────────────────────  │
│  • IF current_phase == "DYNAMIC_SKEW":                     │
│    → Calculate max_skew_pct = _calculate_dynamic_max_skew_pct() │
│    → Calculate current_skew = _hft_check_skew_tolerance() │
│    → IF current_skew > max_skew_pct:                       │
│      → Can ONLY buy under-weighted side                    │
│      → IF yes_shares < no_shares: Buy YES only            │
│      → IF no_shares < yes_shares: Buy NO only             │
│      → ELSE: Return None (skew too high, can't rebalance) │
└─────────────────────────────────────────────────────────────┘
         │
         ▼
┌─────────────────────────────────────────────────────────────┐
│  Priority 4: CHEAP-FIRST ARBITRAGE                        │
│  ────────────────────────────────────────────────────────  │
│  Build list of profitable opportunities:                   │
│                                                             │
│  Check YES Opportunity (if NO held):                      │
│  • set_total = NO_avg_cost + YES_ask                     │
│  • Dynamic Limit:                                          │
│    - 0.98 if YES_ask > 0.70 (expensive leg)              │
│    - 0.99 if YES_ask < 0.20 (cheap leg)                  │
│    - 0.985 otherwise (default)                            │
│  • IF set_total <= limit:                                 │
│    → Golden Rule Check: (projected_yes_avg + no_avg) < 0.99 │
│    → IF valid: Add ("YES", YES_ask, chunk_usd)           │
│                                                             │
│  Check NO Opportunity (if YES held):                      │
│  • set_total = YES_avg_cost + NO_ask                     │
│  • Dynamic Limit:                                          │
│    - 0.98 if NO_ask > 0.70 (expensive leg)               │
│    - 0.99 if NO_ask < 0.20 (cheap leg)                   │
│    - 0.985 otherwise (default)                            │
│  • IF set_total <= limit:                                 │
│    → Golden Rule Check: (yes_avg + projected_no_avg) < 0.99 │
│    → IF valid: Add ("NO", NO_ask, chunk_usd)             │
│                                                             │
│  Cheap-First Priority:                                     │
│  • Sort opportunities by price (ascending)                │
│  • Return cheapest opportunity (first in sorted list)      │
│  • Purpose: Lower weighted average faster                 │
└─────────────────────────────────────────────────────────────┘
```

## Liquidity Sweep Execution (`_hft_execute_liquidity_sweep`)

```
┌─────────────────────────────────────────────────────────────┐
│  Step 1: Transition Phase Check                             │
│  • IF self._transition_phase: RETURN False                 │
│  • No trades until WS synced with new market token IDs     │
│                                                             │
│  Step 2: Lock & Read Inventory (Thread-Safe)               │
│  • working_inventory, working_costs (yes/no shares, avgs) │
│                                                             │
│  Step 3: Glitch Guard (Extreme Prices)                     │
│  • small_side = "YES" if yes_shares < no_shares else "NO"  │
│  • IF price < 0.01 OR price > 0.99: RETURN False          │
│  • IF price >= 0.99 AND side != small_side: RETURN False   │
│  • (Allow 0.99 only for rebalancing / parity priority)     │
│                                                             │
│  Step 4: Calculate projected_cost (RAW current_ask)       │
│  • projected_yes_avg / projected_no_avg + other_side_avg   │
│  • current_total_avg = yes_avg + no_avg                    │
│                                                             │
│  Step 5: Parity Supremacy (Skew Correction)                │
│  • IF is_avg_down AND heavy_side AND skew_pct > 50%:      │
│    → RETURN False (block heavy-side average-down; only light side allowed) │
│  • Light-Side Elasticity: IF buying small_side AND skew > 20%: │
│    → allow projected_set_cost up to 1.15 (parity over cost) │
│                                                             │
│  Step 6: "Alsın Amk" Execution Rule                       │
│  • is_set_profitable = projected_cost < 0.99               │
│  • is_improvement = projected_cost < current_total_avg     │
│  • is_elastic_rebal = small_side, skew > 10%, cost ≤ 1.02  │
│  • is_light_elastic = small_side, skew > 20%, cost ≤ 1.15  │
│  • is_forced_rebal_allow = 3:1 forced rebalance, small_side, cost ≤ 1.05 │
│  • Twin-Buy: IF twin_buy AND yes_shares==0 AND no_shares==0: │
│    → allow IF (current_ask + best_ask_other) ≤ 1.01        │
│  • ELSE: allow IF (is_set_profitable OR is_improvement OR is_avg_down OR is_elastic_rebal) AND cost ≤ 1.02 OR is_priority_zero OR is_light_elastic │
│  • Rationale: Prioritize parity; buying expensive side at slight premium is better than staying one-sided │
│                                                             │
│  Step 6.5: Burst & Zero-Tolerance Guards                  │
│  • Burst: IF recent_1s_volume + order_usd > 30: BLOCK     │
│  • Zero-Tolerance: IF Post_Trade_Surplus < 0: BLOCK       │
│  • (Applies to single-order and twin-buy paths)           │
│                                                             │
│  Step 7: Dynamic Chunk Sizing                             │
│  • Priority Zero: $1.00; Twin-Buy: $3.00 per leg          │
│  • Average-down: skew < 10% → $2.00; skew > 30% heavy → $1.00; else $1.00 │
│  • Light side (rebalance): $6.00; Heavy side: $1.00        │
│                                                             │
│  Step 8: Calculate Aggressive Taker Price (Order Only)   │
│  • aggressive_price = raw_current_ask + 0.01               │
│  • Slippage buffer ONLY for order placement                │
│                                                             │
│  Step 9: Calculate Limit Price                           │
│  • IF held_avg > 0:                                        │
│    → max_price = 0.99 - held_avg                          │
│    → limit_price = min(aggressive_price, max_price)       │
│  • ELSE (no held side - first leg):                       │
│    → limit_price = aggressive_price (use freely)          │
│                                                             │
│  Step 10: Twin-Buy Execution (when total_shares == 0)    │
│  • IF twin_buy AND yes_shares==0 AND no_shares==0:        │
│    → Compute size_other = chunk_usd / best_ask_other; apply caps │
│    → _virtual_execute_trade(side); _virtual_execute_trade(other_side) │
│    → Simulation: return True; Real: place both orders, then return │
│                                                             │
│  Step 11: Calculate Share Size (High Precision)           │
│  • size_shares = chunk_usd / current_ask                  │
│  • Quantize to 6 decimals (0.000001) - Polymarket spec    │
│  • Apply dual-cap logic: USD cap ($1-$6) + Share cap (50)  │
│                                                             │
│  Step 11.5: $1.00 Minimum Order Value Enforcement        │
│  • Calculate order_value_usd = size_shares * current_ask   │
│  • IF order_value_usd < $1.00:                            │
│    → Log: "[MIN-VALUE] Order value too small ($X.XX < $1.00), skipping." │
│    → RETURN False (no order placed)                       │
│  • Exchange requirement: All orders must be >= $1.00 USD   │
│                                                             │
│  Step 12: Place Market Order (Zero-REST)                 │
│  • place_market_order_hft(token_id, "BUY", size_shares,   │
│                           limit_price=limit_price)         │
│  • limit_price is REQUIRED (no REST fallback)             │
│  • Price flows directly: WebSocket → Order placement      │
│                                                             │
│  Step 13: Partial Fill Accounting (Inventory Integrity)   │
│  • Extract filled_price and filled_size from API          │
│  • IF filled_size > 0 (regardless of status):             │
│    → Update inventory with partial fill data               │
│    → Protected by inventory_lock (thread-safe writes)    │
│    → Uses ONLY actual fill data (no pre-calculated prices)│
│    → Update self.inventory and self.entry_costs           │
│    → Save position_state.json atomically                  │
│                                                             │
│  Step 14: Fill-or-Kill (FOK) Logic                       │
│  • IF status == "matched":                                 │
│    → Fully matched - inventory already updated             │
│    → Return True                                           │
│  • ELIF status in ["partially_filled", "pending"]:       │
│    → Inventory already updated (partial fill)              │
│    → Cancel remaining order: self.cancel_order(order_id)   │
│    → Return True (partial fill occurred)                   │
│  • ELSE (status == "not_matched"):                        │
│    → No fill occurred - order already canceled            │
│    → Return False                                          │
│                                                             │
│  Step 15: Reset In-Flight Flag (finally block)            │
│  • self.hft_is_order_in_flight = False                    │
│  • Always executes (even on errors/cancellations)         │
│  • Prevents ghost locks                                    │
└─────────────────────────────────────────────────────────────┘
```

## Skew Tolerance Logic (`_hft_check_skew_tolerance`)

```
┌─────────────────────────────────────────────────────────────┐
│  Step 1: Calculate Skew Percentage                       │
│  • Thread-Safe: Protected by inventory_lock              │
│  • total_shares = yes_shares + no_shares                  │
│  • IF total_shares == 0: RETURN 0.0                       │
│  • skew = abs(yes_shares - no_shares) / total_shares * 100 │
│  • Return skew percentage (0-100)                          │
│                                                             │
│  Usage:                                                     │
│  • Phase 2: Compare against dynamic max_skew_pct           │
│  • Phase 3: Check if <= 0.5% for SATURATED mode           │
│  • Extreme Sweeps: Check if > 50% and side already heavy  │
└─────────────────────────────────────────────────────────────┘
```

## Enhanced Console Logging (`_log_enhanced_status`)

```
┌─────────────────────────────────────────────────────────────┐
│  Enhanced Status Display (Every WebSocket Price Update)   │
│  ────────────────────────────────────────────────────────  │
│  Format:                                                    │
│  [STATUS] PHASE={phase} | AVG_YES | AVG_NO | SET_TOTAL |   │
│           CurrentSetPrice: $(Live_YES+Live_NO) |            │
│           SKEW={current}% (Limit: {max}%) |                 │
│           LIVE: YES=... NO=... | CAPITAL: ... | STATUS=...  │
│                                                             │
│  Current Set Price: Live_YES + Live_NO (displayed as       │
│  CurrentSetPrice) so operator sees real-time set cost.     │
│                                                             │
│  Status Values (priority order):                             │
│  • SURPLUS < 0: "LIQUIDITY_DEFICIT" (MODE=Wait)            │
│  • Cash < 40, Skew < 0.5%: "Standby (Goal Met)" (MODE=Wait) │
│  • skew ≥ 50%: "REBALANCING_REQUIRED"                      │
│  • SATURATED: "Saturated (Wait Mode)"                      │
│  • INITIAL: "Initial Entry ($10 Cap)"                      │
│  • REBALANCE_ONLY / high skew: "REBALANCING (Buying Light Side: ...)" │
│  • DYNAMIC_SKEW: "Active"                                   │
│                                                             │
│  Skew Display:                                             │
│  • Current: Actual skew percentage                         │
│  • Limit: Dynamic max skew (Phase 2) or threshold (Phase 3) │
│                                                             │
│  Inventory Display:                                        │
│  • YES/NO shares and average cost; SET_TOTAL = yes_avg + no_avg │
│                                                             │
│  Capital Display:                                          │
│  • Capital used in USD and usage percentage                │
│                                                             │
│  Frequency: Throttled; called on WebSocket price updates   │
└─────────────────────────────────────────────────────────────┘
```

## State Management

### Thread-Safe Inventory Tracking

- **Lock**: `self.inventory_lock = threading.Lock()` (protects all inventory access)
- **Source**: Local `self.inventory` and `self.entry_costs` (updated immediately on trade match)
- **Update Trigger**: WebSocket order match response (status="matched")
- **Persistence**: `position_state.json` (updated atomically after each match)
- **Precision**: 
  - Share sizes: 6 decimals (0.000001) - Polymarket contract specification
  - Weighted averages: 4 decimals (0.0001) - sufficient for cost basis
- **Thread Safety**:
  - **Writes**: `_hft_update_inventory_on_match()` - protected by lock
  - **Reads**: `_hft_check_arbitrage_opportunity()`, `_hft_check_skew_tolerance()`, `_hft_execute_liquidity_sweep()`, `_determine_current_phase()`, `_calculate_capital_used()` - all protected by lock
  - **Purpose**: Prevents race conditions between WebSocket price updates and trade response updates

### Phase Tracking Variables

- **Phase 1 Tracking**:
  - `phase1_initial_entry_spent`: Accumulated spending in Phase 1 (updated in `_hft_update_inventory_on_match()`)
  - `phase1_initial_side`: Side (YES/NO) bought first in Phase 1
  - `phase1_completed`: Flag indicating Phase 1 completion
- **Market Timing**:
  - `market_start_time`: Timestamp when market session started (for Phase 2 decay calculation)
  - `market_total_duration`: Total market duration in seconds (for Phase 2 decay calculation)
  - `market_expiry_time`: Timestamp when market expires
- **Current Phase**: `current_phase` - Determined dynamically by `_determine_current_phase()`
- **Transition State**:
  - `_transition_phase`: True until first valid WS price for new tokens
  - `_transition_start_time`: When transition began; used for 10s timeout and warm-up
  - `is_warming_up`: True for first 5s after transition; disconnect during warm-up = silent reconnect
- **3:1 Rebalancing**: `avg_down_counter` - increments on avg-down; forced rebalance when >= 3

### Precise Inventory Updates

- **Fill Data Only**: Uses ONLY `filled_price` and `filled_size` from CLOB API response
- **No Pre-Calculated Prices**: Removed reliance on `current_ask` during inventory update
- **Slippage Accounting**: Golden Rule math accounts for actual slippage (not estimated)
- **Real-Time**: Inventory state updated within milliseconds of trade match
- **Partial Fill Accounting**: Updates inventory even for partial fills (filled_size > 0 regardless of status)
- **Thread-Safe Persistence**: All inventory updates protected by `inventory_lock` during FOK logic

### No Data API Reconciliation

- **Clean State**: Bot relies exclusively on local inventory variables
- **Updates**: WebSocket price updates and CLOB matching responses
- **No External Dependencies**: Data API calls removed from execution path
- **Real-Time**: Inventory state updated within milliseconds of trade match

## Dynamic Set Cost Limits (Tiered Approach)

```
Price-Based Limit Tiers:
├─ Cheap Leg (Price < 0.20):   Limit = 0.99
├─ Default (0.20 ≤ Price ≤ 0.70): Limit = 0.985
└─ Expensive Leg (Price > 0.70): Limit = 0.98 (conservative)
```

**Rationale**:
- **Cheap leg (< 0.20)**: More aggressive (0.99) to capture low-cost entries
- **Expensive leg (> 0.70)**: More conservative (0.98) to protect capital
- **Default (0.20-0.70)**: Balanced approach (0.985)

## In-Flight Order Safety

### Order Tracking

- **Flag**: `self.hft_is_order_in_flight = False`
- **Set**: Immediately before placing order
- **Reset**: In `finally` block after order response (success, failure, or cancellation)
- **Check**: At start of `_hft_on_websocket_price_update()` (early return if True)
- **Robustness**: Always reset in `finally` block (prevents ghost locks on errors)

### Fill-or-Kill (FOK) Logic

- **Non-Matched Orders**: Automatically canceled immediately
- **Purpose**: Prevents orders from sitting as "Maker" on the book
- **Implementation**: `place_market_order_hft()` calls `self.cancel_order(order_id)` if status != "matched"
- **Result**: Only instantaneous fills affect local inventory state
- **Partial Fill Handling**: If `filled_size > 0`, inventory is updated BEFORE canceling remaining order
- **Thread-Safe**: Inventory updates protected by `inventory_lock` during FOK cancellation

### WebSocket Disconnect Handling

- **On Disconnect**: Reset `self.hft_is_order_in_flight = False`
- **Transition Warm-up Exception**: If **`is_warming_up`** is True (first 5s after transition):
  - **DO NOT** set `running = False`
  - Log `[TRANSITION] Connection blip during warm-up. Attempting silent recovery...`
  - WebSocket thread continues reconnection; main loop keeps running
- **Normal Disconnect**:
  - Set `self.running = False` (pause trading)
  - Cancel all open orders
  - Log critical error
  - Automatic reconnection handled by WebSocket thread

## Error Handling

- **WebSocket Disconnect**: Pause trading, cancel orders, attempt reconnection
- **Order Placement Failure**: Log error, reset in-flight flag (finally block)
- **Price Guard / HFT-GUARD**: Rejection logged at DEBUG (projected cost not profitable nor improvement)
- **Skew Block (HFT-SKEW)**: Rejection logged at DEBUG
- **$1.00 Minimum Order Value**: If calculated order value < $1.00, skip order and log "[MIN-VALUE]" message
- **Insufficient Funds**: Silent handling - log "[INSUFFICIENT-FUNDS]" info message without traceback, skip order
- **Partial Fill Errors**: Update inventory with partial fill, then cancel remaining order
- **Exception in Price Update**: Log error, continue (next WebSocket event)
- **Market Not Found**: Exit bot

## Technical Constraints

- **Decimal Math**: All calculations use `Decimal` type for precision (explicit conversion before quantize operations)
- **Share Precision**: 6 decimals (0.000001) - Polymarket contract specification
- **Weighted Average Precision**: 4 decimals (0.0001) - sufficient for cost basis
- **Price Precision**: 2 decimals ($0.XX) - standard price format
- **$1.00 Minimum Order Value**: Hard enforcement - all orders must have `size_shares * price >= $1.00 USD` (exchange requirement)
- **Dual-Cap Position Sizing**: USD cap ($1.00-$6.00) + Share cap (max 50 shares), with $1.00 minimum value guarantee
- **Buffer Bias Correction**: Profit check uses raw `current_ask`, slippage buffer (+0.01) only for order price
- **Aggressive Taker Pricing**: `limit_price = current_ask + 0.01` (guaranteed fill, only for order placement)
- **Execution Rule ("Alsın Amk")**: Execute if **is_set_profitable** (projected_cost < 0.99) **OR** **is_improvement** (projected_cost < current_total_avg) **OR** **is_elastic_rebal** (small_side, skew > 10%, cost ≤ 1.02) **OR** **is_light_elastic** (small_side, skew > 20%, cost ≤ 1.15) **OR** **is_priority_zero** **OR** **twin_buy** (sum ≤ 1.01). Parity supremacy: when skew > 50%, block heavy-side average-down.
- **Glitch Guard**: Block price < 0.01 or > 0.99; allow 0.99 **only** for **small_side** (rebalancing).
- **Transition Phase**: No trades until first WS update for new market (WS synced with new token IDs). 10s timeout → Discovery Mode.
- **Zero-Tolerance Capital Preservation**: Block trade if Post_Trade_Surplus < 0; no bypasses.
- **Burst Limit**: $30/s sliding window.
- **3:1 Rebalancing**: Force rebalance after 3 avg-down trades.
- **Phase 1 Initial Cap**: $10.00 strict cap on first directional position
- **Phase 2 Dynamic Skew**: Max skew decays from 50% to 0.5% over market lifetime
- **Phase 3 Capital Saturation**: REBALANCE_ONLY at 80% capital usage, SATURATED (wait mode) if skew ≤ 0.5%
- **Skew Tolerance**: Phase 2 uses dynamic max skew (time-decay), Phase 3 uses 0.5% threshold
- **Skew-Prioritized**: Extreme sweeps NEVER ignore skew filter (parity protection is highest priority)
- **In-Flight Protection**: Single order at a time (prevents race conditions)
- **Thread Safety**: All inventory access protected by `inventory_lock`
- **Zero-REST Latency**: `limit_price` required parameter (no REST fallback in HFT mode)
- **Fill Data Only**: Inventory updates use ONLY actual `filled_price` and `filled_size` from API
- **Partial Fill Accounting**: Updates inventory if `filled_size > 0`, regardless of order status
- **Strict Token Filter**: Ignore WS updates for tokens not in current market (prevents stale token leakage on transition).
- **Enhanced Logging**: Status includes **CurrentSetPrice** (Live_YES + Live_NO), **REBALANCING_REQUIRED** when skew ≥ 50%; throttled
- **Silent Insufficient-Funds**: Balance-related exceptions caught and logged as info messages without tracebacks

## Performance Characteristics

- **Latency**: Sub-100ms from WebSocket price update to order placement
- **Zero-REST Path**: Price flows directly from WebSocket → Order placement (Straight-Through Processing)
- **Execution**: Event-driven (no polling delays)
- **Updates**: Real-time inventory updates on trade match (zero-wait verification)
- **Partial Fill Handling**: Inventory updated immediately for any fill (even partial), remaining order canceled
- **Throughput**: Multiple orders per second possible (no cooldown if conditions match)
- **State Sync**: No Data API overhead in execution path
- **Thread Safety**: Lock-protected inventory access prevents race conditions
- **FOK Efficiency**: Non-matched orders canceled immediately (no maker status accumulation)
- **Buffer Bias Prevention**: Profit checks use raw prices, preventing false rejections
- **3s Virtual Settlement**: At 3s before endDate, convert winning shares to cash (winner = higher live price); capital persists into next market with 0 shares