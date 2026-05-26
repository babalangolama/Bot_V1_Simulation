"""
Inventory Manager Mixin for TradingBot.

Extracts inventory tracking, position state persistence, virtual ledger management,
and weighted average entry cost logic from main.py into a reusable mixin class.

All methods access self.* attributes that are initialized in TradingBot.__init__.
This mixin does not define __init__; it relies on the host class for initialization.
"""

import json
import logging
import os
import time
from decimal import Decimal, ROUND_DOWN
from typing import Dict, Optional

from config import PHASE1_INITIAL_ENTRY_CAP_USD

logger = logging.getLogger(__name__)


class InventoryManagerMixin:
    """
    Mixin providing inventory management, position state persistence,
    virtual ledger operations, and entry cost tracking for TradingBot.
    """

    def get_working_inventory(self) -> Dict[str, float]:
        """
        Get working inventory (virtual if in simulation mode, real otherwise).
        Used by decision logic to unify state access.
        """
        if self.simulation_mode:
            return self.virtual_inventory
        else:
            return self.inventory

    def get_working_costs(self) -> Dict[str, float]:
        """
        Get working entry costs (virtual if in simulation mode, real otherwise).
        Used by decision logic to unify state access.
        """
        if self.simulation_mode:
            return self.virtual_entry_costs
        else:
            return self.entry_costs

    def get_cached_balance(self) -> float:
        """
        Get USDC balance using local cache to avoid RPC bottleneck.
        In simulation mode, returns virtual_capital directly.
        In real mode, caches RPC result and refreshes every _balance_cache_ttl seconds.
        """
        if self.simulation_mode:
            return float(self.virtual_capital)

        now = time.time()
        if self._cached_usdc_balance is None or (now - self._balance_cache_time) > self._balance_cache_ttl:
            try:
                fresh_balance = self.market_client.get_usdc_balance()
                if fresh_balance is not None:
                    self._cached_usdc_balance = fresh_balance
                    self._balance_cache_time = now
                    logger.debug(f"[BALANCE-CACHE] Refreshed from RPC: ${fresh_balance:.2f}")
            except Exception as e:
                logger.warning(f"[BALANCE-CACHE] RPC refresh failed: {e}")

        return self._cached_usdc_balance if self._cached_usdc_balance is not None else 0.0

    def deduct_cached_balance(self, amount: float):
        """Deduct trade cost from local balance cache (avoids RPC call per trade)."""
        if self._cached_usdc_balance is not None:
            self._cached_usdc_balance = max(0.0, self._cached_usdc_balance - amount)

    def get_inventory_imbalance(self) -> float:
        """Calculate inventory imbalance (absolute difference between YES and NO shares)"""
        return abs(self.inventory["YES"] - self.inventory["NO"])

    def get_capital_utilization(self) -> float:
        """Calculate current capital utilization percentage"""
        if self.initial_capital <= 0:
            return 0.0

        # Calculate current exposure: (YES shares * YES price) + (NO shares * NO price)
        yes_value = self.inventory["YES"] * (self.entry_costs["YES"] if self.entry_costs["YES"] > 0 else 0.0)
        no_value = self.inventory["NO"] * (self.entry_costs["NO"] if self.entry_costs["NO"] > 0 else 0.0)
        self.current_exposure = yes_value + no_value

        utilization = (self.current_exposure / self.initial_capital) * 100.0
        return utilization

    def update_weighted_average_entry_cost(self, side: str, new_price: float, new_size: float):
        """
        Update weighted average entry cost after a successful purchase

        Formula: New_Avg = ((Old_Shares * Old_Avg) + (New_Shares * New_Price)) / (Old_Shares + New_Shares)

        Args:
            side: "YES" or "NO"
            new_price: Price of the new purchase
            new_size: Size of the new purchase in shares
        """
        side_upper = side.upper()
        current_shares = self.inventory[side_upper]
        current_avg = self.entry_costs[side_upper] if self.entry_costs[side_upper] > 0 else 0.0

        if current_shares > 0 and current_avg > 0:
            # Weighted average calculation
            old_total_value = current_shares * current_avg
            new_total_value = new_size * new_price
            new_avg = (old_total_value + new_total_value) / (current_shares + new_size)
        else:
            # First purchase of this side
            new_avg = new_price

        # Round to 4 decimals for precision
        self.entry_costs[side_upper] = round(new_avg, 4)

        logger.debug(
            f"[WEIGHTED_AVG] Updated {side_upper} entry cost: "
            f"{current_avg:.4f} -> {new_avg:.4f} "
            f"(Added {new_size:.2f} @ {new_price:.2f})"
        )

        # Persist new averages and totals
        self.save_position_state()

    def should_log(self, category: str) -> bool:
        """
        Log throttling helper: Returns True if enough time has passed since last log for this category.
        Prevents terminal spam during high-frequency trading.

        Categories: 'hft', 'status', 'skew', 'pacing', 'guard', etc.
        Max 1 log per second per category (excluding WebSocket price updates).
        """
        current_time = time.time()

        # Category-specific throttle tracking (use existing attributes where possible)
        throttle_attrs = {
            'hft': '_last_hft_log_time',
            'status': 'last_status_log_time',
            'skew': '_last_skew_log_time',
            'pacing': '_last_pacing_log_time',
            'guard': '_last_guard_log_time',
        }

        attr_name = throttle_attrs.get(category, f'_last_{category}_log_time')

        # Initialize attribute if doesn't exist
        if not hasattr(self, attr_name):
            setattr(self, attr_name, 0.0)

        last_time = getattr(self, attr_name)

        # Throttle: max 1 log per second
        if current_time - last_time >= 1.0:
            setattr(self, attr_name, current_time)
            return True
        return False

    def load_position_state(self):
        """
        Load persistent position memory (avg costs and totals) from JSON file.
        STALE STATE FIX: On restart, reset inventory to zero to prevent carrying
        stale data from a previous market session. Only load entry costs if
        they are from the current market (validated by slug match).
        """
        try:
            if os.path.exists(self.position_state_file):
                with open(self.position_state_file, "r") as f:
                    data = json.load(f)

                saved_slug = data.get("market_slug", "")
                total_yes = float(data.get("total_YES", 0.0) or 0.0)
                total_no = float(data.get("total_NO", 0.0) or 0.0)

                # Stale state guard: if saved slug doesn't match current, discard
                if saved_slug and self.current_slug and saved_slug != self.current_slug:
                    logger.warning(
                        f"[MEMORY] Stale position_state.json detected (slug: {saved_slug} != current: {self.current_slug}). "
                        f"Discarding stale state and starting clean."
                    )
                    self._reset_position_state()
                    return

                avg_yes = float(data.get("avg_cost_YES", 0.0) or 0.0)
                avg_no = float(data.get("avg_cost_NO", 0.0) or 0.0)

                if avg_yes > 0:
                    self.entry_costs["YES"] = avg_yes
                if avg_no > 0:
                    self.entry_costs["NO"] = avg_no

                last_trade = data.get("last_trade")
                if last_trade:
                    logger.info(
                        f"[MEMORY] Last trade: {last_trade.get('side')} {last_trade.get('size', 0):.2f} @ "
                        f"{last_trade.get('price', 0):.2f} | Order ID: {last_trade.get('order_id', 'N/A')}"
                    )

                if avg_yes > 0 or avg_no > 0:
                    logger.info(f"[MEMORY] Loaded Cost Basis: YES @ {self.entry_costs['YES']:.4f} | NO @ {self.entry_costs['NO']:.4f}")
                if total_yes > 0 or total_no > 0:
                    logger.info(f"[MEMORY] Loaded Inventory: YES={total_yes:.2f} | NO={total_no:.2f}")
            else:
                logger.info("[MEMORY] No existing position_state.json - will initialize from mid-prices")
        except Exception as e:
            logger.warning(f"[MEMORY] Could not load position state: {e}")

    def _reset_position_state(self):
        """
        TASK 3: Reset position state to zero (clean state for new market)
        """
        try:
            self.inventory = {"YES": 0.0, "NO": 0.0}
            self.entry_costs = {"YES": 0.0, "NO": 0.0}

            # Save to file
            state_data = {
                "avg_cost_YES": 0.0,
                "avg_cost_NO": 0.0,
                "total_YES": 0.0,
                "total_NO": 0.0
            }
            with open(self.position_state_file, "w") as f:
                json.dump(state_data, f, indent=2)

            logger.info("[STATE-RESET] Position state reset to zero (clean state)")
        except Exception as e:
            logger.warning(f"[STATE-RESET] Could not reset position state: {e}")

    def save_position_state(self, order_id: Optional[str] = None, side: Optional[str] = None, price: Optional[float] = None, size: Optional[float] = None):
        """
        Save persistent position memory (avg costs and totals) to JSON file.
        Also saves successful trade details for recovery on restart.

        Args:
            order_id: Order ID of successful trade (optional)
            side: "YES" or "NO" (optional)
            price: Execution price (optional)
            size: Order size (optional)
        """
        try:
            data = {
                "avg_cost_YES": float(self.entry_costs["YES"]),
                "avg_cost_NO": float(self.entry_costs["NO"]),
                "total_YES": float(self.inventory["YES"]),
                "total_NO": float(self.inventory["NO"]),
                "market_slug": self.current_slug or ""
            }

            # Save last successful trade if provided
            if order_id and side and price is not None and size is not None:
                data["last_trade"] = {
                    "order_id": str(order_id),
                    "side": str(side),
                    "price": float(price),
                    "size": float(size),
                    "timestamp": time.time()
                }

            # TASK: Atomic file write to prevent corruption during high-frequency updates
            import tempfile
            temp_file = tempfile.NamedTemporaryFile(
                mode='w',
                delete=False,
                dir=os.path.dirname(self.position_state_file) if os.path.dirname(self.position_state_file) else '.'
            )
            json.dump(data, temp_file, indent=2)
            temp_file.flush()
            os.fsync(temp_file.fileno())  # Ensure data is written to disk
            temp_file.close()
            os.replace(temp_file.name, self.position_state_file)  # Atomic rename
        except Exception as e:
            logger.warning(f"[MEMORY] Could not save position state: {e}")

    def load_virtual_ledger(self):
        """
        Load virtual ledger state from JSON file.
        Only carries over virtual_capital and cumulative stats.
        Shares, entry costs, and current_market_volume always reset to 0 on restart
        (prevents stale state from a previous market session).
        Thread-safe: writes to virtual_inventory and virtual_entry_costs under inventory_lock.
        """
        try:
            if os.path.exists(self.virtual_ledger_file):
                with open(self.virtual_ledger_file, "r") as f:
                    data = json.load(f)

                with self.inventory_lock:
                    loaded_capital = float(data.get("virtual_capital", 5000.0))
                    last_settlement = data.get("last_settlement_capital")
                    if loaded_capital == 0 and last_settlement is not None and last_settlement == 0:
                        self.virtual_capital = 0.0
                    elif loaded_capital == 0:
                        self.virtual_capital = 1000.0
                    else:
                        self.virtual_capital = loaded_capital
                    self.initial_capital = float(self.virtual_capital)
                    # Always start clean: no stale shares/costs from previous market
                    self.virtual_inventory = {"YES": 0.0, "NO": 0.0}
                    self.virtual_entry_costs = {"YES": 0.0, "NO": 0.0}
                    self.virtual_total_volume = float(data.get("virtual_total_volume", 0.0))
                    self.current_market_volume = 0.0  # Always reset per-market volume on restart
                    self.virtual_trades_count = int(data.get("virtual_trades_count", 0))
                virtual_start_time = data.get("virtual_start_time")
                if virtual_start_time:
                    self.virtual_start_time = float(virtual_start_time)

                logger.info(
                    f"[VIRTUAL-LEDGER] Loaded state: Capital=${self.virtual_capital:.2f} | "
                    f"Inventory=CLEAN (stale state discarded) | "
                    f"Volume=${self.virtual_total_volume:.2f} | Trades={self.virtual_trades_count}"
                )
                logger.info(f"[CAPITAL-CARRYOVER] Carried over capital: ${self.virtual_capital:.2f}")
            else:
                logger.info("[VIRTUAL-LEDGER] No existing virtual_ledger.json - starting fresh with $5000")
        except Exception as e:
            logger.warning(f"[VIRTUAL-LEDGER] Could not load virtual ledger: {e}")
            self.virtual_capital = 5000.0
            self.virtual_inventory = {"YES": 0.0, "NO": 0.0}
            self.virtual_entry_costs = {"YES": 0.0, "NO": 0.0}
            self.virtual_total_volume = 0.0
            self.current_market_volume = 0.0
            self.virtual_trades_count = 0
            self.virtual_start_time = time.time()

    def save_virtual_ledger(self, last_settlement_capital=None):
        """
        Save virtual ledger state to JSON file.
        Atomic write to prevent corruption during high-frequency updates.
        Thread-safe: reads virtual_inventory and virtual_entry_costs under inventory_lock.
        When called after settlement, pass last_settlement_capital so load can distinguish 0-from-settlement from corruption.
        """
        try:
            with self.inventory_lock:
                data = {
                    "virtual_capital": float(self.virtual_capital),
                    "virtual_inventory": {
                        "YES": float(self.virtual_inventory["YES"]),
                        "NO": float(self.virtual_inventory["NO"])
                    },
                    "virtual_entry_costs": {
                        "YES": float(self.virtual_entry_costs["YES"]),
                        "NO": float(self.virtual_entry_costs["NO"])
                    },
                    "virtual_total_volume": float(self.virtual_total_volume),
                    "current_market_volume": float(self.current_market_volume),
                    "virtual_trades_count": int(self.virtual_trades_count),
                    "virtual_start_time": float(self.virtual_start_time)
                    }
                if last_settlement_capital is not None:
                    data["last_settlement_capital"] = float(last_settlement_capital)
                elif os.path.exists(self.virtual_ledger_file):
                    try:
                        with open(self.virtual_ledger_file, "r") as f:
                            existing = json.load(f)
                        if "last_settlement_capital" in existing:
                            data["last_settlement_capital"] = float(existing["last_settlement_capital"])
                    except Exception:
                        pass

            # Atomic file write to prevent corruption
            import tempfile
            temp_file = tempfile.NamedTemporaryFile(
                mode='w',
                delete=False,
                dir=os.path.dirname(self.virtual_ledger_file) if os.path.dirname(self.virtual_ledger_file) else '.'
            )
            json.dump(data, temp_file, indent=2)
            temp_file.flush()
            os.fsync(temp_file.fileno())
            temp_file.close()
            os.replace(temp_file.name, self.virtual_ledger_file)
        except Exception as e:
            logger.warning(f"[VIRTUAL-LEDGER] Could not save virtual ledger: {e}")

    def _append_virtual_trade_analysis(self, timestamp: float, side: str, price: float, size: float, set_cost: float, skew_post_trade: float, phase: str, cash_after_trade: float, side_avg_after: float = 0.0, total_avg_after: float = 0.0):
        """Append one row to virtual_trades_analysis.csv. File created with header if missing. Persists across restarts; cleared only if user deletes file."""
        try:
            import csv
            filepath = getattr(self, "virtual_trades_analysis_file", "virtual_trades_analysis.csv")
            write_header = not os.path.exists(filepath)
            with open(filepath, "a", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                if write_header:
                    w.writerow(["Timestamp", "Side", "Price", "Size", "Set_Cost", "Skew_Post_Trade", "Phase", "Cash_After_Trade", "Side_Avg_After", "Total_Avg_After", "Available_Cash"])
                w.writerow([timestamp, side, price, size, set_cost, skew_post_trade, phase, cash_after_trade, side_avg_after, total_avg_after, cash_after_trade])
        except Exception as e:
            logger.debug(f"[VIRTUAL-TRADES-CSV] Could not append: {e}")

    def _virtual_execute_trade(self, side: str, price: float, size: float):
        """
        Execute a virtual trade in the simulator.

        Updates virtual inventory and entry costs using weighted average formula,
        deducts cost from virtual capital, and tracks volume and trade count.
        Thread-safe: all reads/writes to virtual_inventory and virtual_entry_costs under inventory_lock.
        Appends row to virtual_trades_analysis.csv after each trade.

        Args:
            side: "YES" or "NO" to buy
            price: Execution price per share
            size: Number of shares to buy
        """
        try:
            side_upper = side.upper()
            if side_upper not in ["YES", "NO"]:
                logger.warning(f"[VIRTUAL-LEDGER] Invalid side: {side}")
                return

            # Calculate trade cost
            trade_cost = price * size

            with self.inventory_lock:
                # $30 reserve: never drain below 30 (simulation integrity)
                if self.virtual_capital - trade_cost < 30.0:
                    logger.warning(
                        f"[VIRTUAL-LEDGER] $30 reserve: would have ${self.virtual_capital - trade_cost:.2f} after trade - skip"
                    )
                    return
                # Check if we have enough virtual capital
                if trade_cost > self.virtual_capital:
                    logger.warning(
                        f"[VIRTUAL-LEDGER] Insufficient capital: Need ${trade_cost:.2f}, have ${self.virtual_capital:.2f}"
                    )
                    return

                # Update weighted average entry cost (same formula as real trades)
                current_avg = self.virtual_entry_costs[side_upper] if self.virtual_entry_costs[side_upper] > 0 else 0.0
                current_shares = self.virtual_inventory[side_upper]

                if current_shares > 0 and current_avg > 0:
                    # Weighted average: (old_total_value + new_total_value) / (old_shares + new_shares)
                    old_total_value = current_shares * current_avg
                    new_total_value = size * price
                    new_avg = (old_total_value + new_total_value) / (current_shares + size)
                else:
                    # First purchase on this side
                    new_avg = price

                # Update virtual inventory and entry costs
                self.virtual_inventory[side_upper] += size
                self.virtual_entry_costs[side_upper] = round(new_avg, 4)

                # Deduct cost from virtual capital
                self.virtual_capital -= trade_cost

                # Update volume and trade count (both global and market-specific)
                self.virtual_total_volume += trade_cost  # Global cumulative volume
                self.current_market_volume += trade_cost  # Current market's volume only
                self.virtual_trades_count += 1

                # Metrics for analysis CSV (same skew formula as _hft_check_skew_tolerance)
                set_cost = self.virtual_entry_costs["YES"] + self.virtual_entry_costs["NO"]
                side_avg_after = float(self.virtual_entry_costs[side_upper])
                total_avg_after = set_cost
                yes_s, no_s = self.virtual_inventory["YES"], self.virtual_inventory["NO"]
                if yes_s == 0 and no_s == 0:
                    skew_post_trade = 0.0
                elif min(yes_s, no_s) == 0:
                    skew_post_trade = 100.0
                else:
                    skew_post_trade = abs(yes_s - no_s) / min(yes_s, no_s) * 100.0
                cash_after_trade = float(self.virtual_capital)
                timestamp = time.time()

            # Phase 1 Simulation Sync: Track initial entry spending (outside lock to avoid holding during I/O)
            if not self.phase1_completed:
                self.phase1_initial_entry_spent += trade_cost
                if self.phase1_initial_side is None:
                    self.phase1_initial_side = side_upper
                logger.info(f"[PHASE1-VIRTUAL] Initial entry spending: ${self.phase1_initial_entry_spent:.2f} / ${PHASE1_INITIAL_ENTRY_CAP_USD:.2f}")

                # Check if Phase 1 is complete
                if self.phase1_initial_entry_spent >= PHASE1_INITIAL_ENTRY_CAP_USD:
                    self.phase1_completed = True
                    logger.info(f"[PHASE-VIRTUAL] Phase 1 complete: ${self.phase1_initial_entry_spent:.2f} spent. Transitioning to Phase 2 (Dynamic Skew)")

            # Log virtual trade execution
            logger.info(
                f"[SIMULATOR] Executed Virtual {side_upper}: {size:.6f} shares @ ${price:.4f} | "
                f"Cost=${trade_cost:.2f} | Capital=${self.virtual_capital:.2f}"
            )

            # Persist virtual ledger state (uses virtual_* under its own lock if needed)
            self.save_virtual_ledger()

            # Append to analysis CSV (phase needs lock - call after we released)
            phase = self._determine_current_phase()
            self._append_virtual_trade_analysis(timestamp, side_upper, price, size, set_cost, skew_post_trade, phase, cash_after_trade, side_avg_after, total_avg_after)

        except Exception as e:
            logger.error(f"[VIRTUAL-LEDGER] Error executing virtual trade: {e}", exc_info=True)

    def _virtual_redeem_shares(self):
        """
        Virtual Redemption: When a market session ends (expires), determine the winning side based on final prices
        and redeem winning shares at $1.00 per share. Clear both inventories.

        Winner Logic:
        - IF best_ask_yes > 0.90, then YES won. Redeem virtual_inventory["YES"] * 1.00.
        - IF best_ask_no > 0.90, then NO won. Redeem virtual_inventory["NO"] * 1.00.
        - IF neither is > 0.90, wait for the next price update before redeeming.

        This ensures the $1000 capital is recycled and the bot can continue to the next 5m market.
        Thread-safe: virtual_inventory and virtual_entry_costs under inventory_lock.
        """
        try:
            with self.inventory_lock:
                yes_shares = self.virtual_inventory.get("YES", 0.0)
                no_shares = self.virtual_inventory.get("NO", 0.0)

            if yes_shares <= 0 and no_shares <= 0:
                logger.info("[VIRTUAL-REDEEM] No shares to redeem - inventory is empty")
                return

            # Get current market prices to determine winner
            best_ask_yes = self.market_client.current_ask_yes if self.market_client else None
            best_ask_no = self.market_client.current_ask_no if self.market_client else None

            # Determine winning side based on final prices (>0.90 threshold)
            winning_side = None
            winning_shares = 0.0

            if best_ask_yes is not None and best_ask_yes > 0.90:
                # YES won
                winning_side = "YES"
                winning_shares = yes_shares
            elif best_ask_no is not None and best_ask_no > 0.90:
                # NO won
                winning_side = "NO"
                winning_shares = no_shares
            else:
                # Neither side has reached >0.90 threshold - wait for next price update
                logger.debug(
                    f"[VIRTUAL-REDEEM] Winner not yet determined (YES: {best_ask_yes:.4f}, NO: {best_ask_no:.4f}). "
                    f"Waiting for price > 0.90 before redeeming."
                )
                return

            if winning_shares <= 0:
                logger.info(f"[VIRTUAL-REDEEM] No {winning_side} shares to redeem")
                with self.inventory_lock:
                    self.virtual_inventory = {"YES": 0.0, "NO": 0.0}
                    self.virtual_entry_costs = {"YES": 0.0, "NO": 0.0}
                self.save_virtual_ledger()
                return

            # Calculate redemption value ($1.00 per winning share)
            redemption_value = winning_shares * 1.0

            with self.inventory_lock:
                # Add redemption value to virtual capital and clear both inventories
                self.virtual_capital += redemption_value
                self.virtual_inventory = {"YES": 0.0, "NO": 0.0}
                self.virtual_entry_costs = {"YES": 0.0, "NO": 0.0}
                new_capital = self.virtual_capital

            self.save_virtual_ledger()  # Persist immediately so capital is never lost

            logger.info(
                f"[VIRTUAL-REDEEM] Redeemed {winning_shares:.6f} {winning_side} shares @ $1.00 = ${redemption_value:.2f} | "
                f"New Capital: ${new_capital:.2f} | Inventories cleared"
            )

        except Exception as e:
            logger.error(f"[VIRTUAL-REDEEM] Error redeeming virtual shares: {e}", exc_info=True)

    def _hft_update_inventory_on_match(self, side: str, filled_price: float, filled_size: float):
        """
        HFT: Immediately update inventory and weighted average cost when order matches

        Called immediately after place_market_order_hft returns status="matched"
        Uses ONLY actual fill data from CLOB API response (filled_price, filled_size)
        NO reliance on pre-calculated current_ask price - ensures Golden Rule math accounts for actual slippage

        Precision Guards:
        - filled_size: 6-decimal precision (0.000001) - Polymarket contract specification
        - Weighted average: 4-decimal precision (0.0001) - sufficient for cost basis

        Args:
            side: "YES" or "NO"
            filled_price: Actual fill price from CLOB API response (not pre-calculated)
            filled_size: Actual fill size from CLOB API response (not pre-calculated)
        """
        # Thread-Safe: Lock inventory updates to prevent race conditions
        with self.inventory_lock:
            side_upper = side.upper()

            # Precision Guard: Quantize filled_size to 6 decimals (maintains contract precision)
            filled_size_decimal = Decimal(str(filled_size)).quantize(Decimal('0.000001'), rounding=ROUND_DOWN)
            filled_price_decimal = Decimal(str(filled_price))

            # Update inventory immediately using actual fill size (6-decimal precision)
            current_inventory = Decimal(str(self.inventory.get(side_upper, 0.0)))
            new_inventory = current_inventory + filled_size_decimal
            self.inventory[side_upper] = float(new_inventory)

            # Update weighted average entry cost using Decimal math (4-decimal precision for avg)
            current_shares = current_inventory
            current_avg = Decimal(str(self.entry_costs.get(side_upper, 0.0)))

            if current_shares > 0 and current_avg > 0:
                # Weighted average: (Old_Shares * Old_Avg + New_Shares * New_Price) / (Old_Shares + New_Shares)
                # Uses actual fill data from API (accounts for slippage)
                new_avg = ((current_shares * current_avg) + (filled_size_decimal * filled_price_decimal)) / new_inventory
                self.entry_costs[side_upper] = float(new_avg.quantize(Decimal('0.0001'), rounding=ROUND_DOWN))
            else:
                # First purchase for this side - use actual fill price (4-decimal precision)
                self.entry_costs[side_upper] = float(filled_price_decimal.quantize(Decimal('0.0001'), rounding=ROUND_DOWN))

            logger.info(f"[HFT-INVENTORY] {side_upper} updated: {self.inventory[side_upper]:.6f} @ {self.entry_costs[side_upper]:.4f} (fill: {float(filled_size_decimal):.6f} @ {float(filled_price_decimal):.4f})")

            # Phase 1: Track initial entry spending
            if not self.phase1_completed:
                trade_cost = float(filled_size_decimal * filled_price_decimal)
                self.phase1_initial_entry_spent += trade_cost
                if self.phase1_initial_side is None:
                    self.phase1_initial_side = side_upper
                logger.info(f"[PHASE1] Initial entry spending: ${self.phase1_initial_entry_spent:.2f} / ${PHASE1_INITIAL_ENTRY_CAP_USD:.2f}")

                # Check if Phase 1 is complete
                if self.phase1_initial_entry_spent >= PHASE1_INITIAL_ENTRY_CAP_USD:
                    self.phase1_completed = True
                    logger.info(f"[PHASE] Phase 1 complete: ${self.phase1_initial_entry_spent:.2f} spent. Transitioning to Phase 2 (Dynamic Skew)")

            # Update position_state.json atomically
            self.save_position_state()
