"""
Trade Executor Mixin for TradingBot.

Provides order placement, execution, HFT arbitrage checking, WebSocket price handling,
inventory sync, and all trade-related methods. Mixed into TradingBot via Python MRO.
"""
import logging
import math
import os
import json
import random
import time
import threading
from typing import Optional, Dict, Tuple, List
from decimal import Decimal, ROUND_DOWN

from config import (
    MIN_SHARES, MIN_PRICE, MAX_PRICE,
    HFT_MIN_CHUNK_USD, HFT_MAX_CHUNK_USD, HFT_MAX_SHARES,
    HFT_SKEW_TOLERANCE_PCT, HFT_GOAL_IMBALANCE_PCT,
    HFT_PROJECTED_SET_COST_LIMIT, HFT_INITIAL_ENTRY_USD,
    LIMIT_CHEAP_LEG, LIMIT_DEFAULT, LIMIT_EXPENSIVE_LEG,
    LAST_30S_STOP_TRADING_SECONDS,
    PHASE1_INITIAL_ENTRY_CAP_USD,
    PHASE2_MAX_SKEW_START_PCT, PHASE2_MAX_SKEW_END_PCT,
    PHASE3_CAPITAL_SATURATION_PCT, PHASE3_SATURATION_SKEW_THRESHOLD,
    STATUS_LOG_INTERVAL,
    MAX_TRADES_PER_SECOND, MIN_TRADE_INTERVAL_MS,
    SKEW_CRITICAL_THRESHOLD, SKEW_WARNING_THRESHOLD, SKEW_MAX_THRESHOLD,
    SKEW_TARGET_MIN, SKEW_TARGET_MAX,
    SKEW_BALANCING_MULTIPLIER_CRITICAL, SKEW_BALANCING_MULTIPLIER_WARNING,
    SKEW_SET_COST_RELAXED,
    OPPORTUNISTIC_DISCOUNT_HIGH_CAPITAL,
    OPPORTUNISTIC_DISCOUNT_MEDIUM_CAPITAL,
    OPPORTUNISTIC_DISCOUNT_LOW_CAPITAL,
    EXPENSIVE_PRICE_SKIP_THRESHOLD,
    INITIAL_POSITION_MIN_SHARES, INITIAL_POSITION_MAX_SHARES,
    DYNAMIC_POSITION_MIN_USD, DYNAMIC_POSITION_MAX_USD,
    BALANCING_POSITION_MIN_USD, BALANCING_POSITION_MAX_USD,
    PHASE1_CAPITAL_TARGET_PCT, PHASE2_CAPITAL_TARGET_PCT,
    PHASE1_TRADE_COUNT, MARKET_DURATION_SECONDS,
    GOAL_MET_VOLUME_USD, GOAL_MET_SKEW_MAX, GOAL_MET_SET_COST_MAX,
    MAX_PORTFOLIO_USAGE_PCT,
    FINAL_PARITY_LOCK_SECONDS, FINAL_PARITY_LOCK_SKEW_PCT,
    ASYM_CHEAP_PRICE_THRESHOLD, ASYM_CHEAP_MULTIPLIER,
    ASYM_MID_CHEAP_THRESHOLD, ASYM_MID_CHEAP_MULTIPLIER,
    ASYM_EXPENSIVE_PRICE_THRESHOLD, ASYM_EXPENSIVE_MULTIPLIER,
    LAST_30S_REBALANCE_CHUNK_MULTIPLIER,
    PATIENCE_MODE_MAX_SECONDS, PATIENCE_MODE_SET_COST_MAX,
    PATIENCE_MODE_SKEW_MAX_PCT, PATIENCE_MODE_MIN_SHARES,
)

logger = logging.getLogger(__name__)


class TradeExecutorMixin:
    """Mixin providing trade execution, HFT, and WebSocket handling methods for TradingBot."""

    def _resolve_avg_cost(self, side_label: str, shares: float, entry_cost: float,
                          fallback_bid: Optional[float], fallback_ask: Optional[float]) -> Optional[float]:
        """Resolve average cost for a side, falling back to mid-price if entry_cost is missing."""
        if entry_cost > 0:
            return entry_cost
        if shares <= 0:
            return 0.0
        # Have shares but no cost tracked - use mid-price fallback
        if fallback_bid is not None and fallback_ask is not None:
            mid = (fallback_bid + fallback_ask) / 2.0
            logger.debug(f"[PROFIT-GUARD] {side_label} entry_cost missing for {shares:.2f} shares - using mid-price {mid:.4f}")
            return mid
        prices = self.get_market_prices()
        if prices:
            idx = 0 if side_label == "YES" else 2  # bid index
            mid = (prices[idx] + prices[idx + 1]) / 2.0
            logger.debug(f"[PROFIT-GUARD] {side_label} entry_cost missing - using current mid-price {mid:.4f}")
            return mid
        logger.error(f"[PROFIT-GUARD] Cannot calculate {side_label} fallback: No market prices available")
        return None

    def _get_mid_price(self, side_label: str, fallback_bid: Optional[float],
                       fallback_ask: Optional[float]) -> Optional[float]:
        """Get mid-price for a side from fallback or market data."""
        if fallback_bid is not None and fallback_ask is not None:
            mid = (fallback_bid + fallback_ask) / 2.0
            logger.debug(f"[MEMORY] Side {side_label} empty. Using mid-price {mid:.4f} for 0.99 check.")
            return mid
        prices = self.get_market_prices()
        if prices:
            idx = 0 if side_label == "YES" else 2
            return (prices[idx] + prices[idx + 1]) / 2.0
        return None

    def check_weighted_average_golden_rule(
        self,
        side: str,
        new_price: float,
        new_size: float,
        max_total_cost: float = 0.99,
        fallback_bid_yes: Optional[float] = None,
        fallback_ask_yes: Optional[float] = None,
        fallback_bid_no: Optional[float] = None,
        fallback_ask_no: Optional[float] = None
    ) -> Tuple[bool, float]:
        """
        STRICT Total Package Cost Enforcement (The 0.99 Guard)

        Before ANY order is placed, calculate the Projected Weighted Average Cost.
        Total_Set_Cost = Projected_Avg_BuySide + Current_Avg_OtherSide
        ONLY place the order if Total_Set_Cost < max_total_cost

        Returns:
            Tuple of (is_valid: bool, projected_total_cost: float)
        """
        yes_shares = self.inventory["YES"]
        no_shares = self.inventory["NO"]

        # Resolve average costs with mid-price fallback
        yes_avg_cost = self._resolve_avg_cost("YES", yes_shares, self.entry_costs["YES"],
                                               fallback_bid_yes, fallback_ask_yes)
        if yes_avg_cost is None:
            return (False, 999.0)

        no_avg_cost = self._resolve_avg_cost("NO", no_shares, self.entry_costs["NO"],
                                              fallback_bid_no, fallback_ask_no)
        if no_avg_cost is None:
            return (False, 999.0)

        # Determine buy side vs other side
        is_yes = side.upper() == "YES"
        buy_shares = yes_shares if is_yes else no_shares
        buy_avg = yes_avg_cost if is_yes else no_avg_cost
        other_shares = no_shares if is_yes else yes_shares
        other_avg = no_avg_cost if is_yes else yes_avg_cost
        buy_label = "YES" if is_yes else "NO"
        other_label = "NO" if is_yes else "YES"
        fb_bid_other = fallback_bid_no if is_yes else fallback_bid_yes
        fb_ask_other = fallback_ask_no if is_yes else fallback_ask_yes

        # Calculate projected weighted average for the buy side
        if buy_shares > 0:
            projected_avg_buy = (buy_shares * buy_avg + new_size * new_price) / (buy_shares + new_size)
        else:
            projected_avg_buy = new_price

        # Total package cost = projected buy side avg + other side avg
        if other_shares > 0:
            total_package_cost = projected_avg_buy + other_avg
        else:
            # Other side empty - use mid-price as temporary cost basis
            mid_other = self._get_mid_price(other_label, fb_bid_other, fb_ask_other)
            if mid_other is not None:
                total_package_cost = projected_avg_buy + mid_other
            else:
                total_package_cost = projected_avg_buy + new_price
                logger.debug(f"[PROFIT-GUARD] Cannot get {other_label} mid-price - using conservative estimate")

        # Round to 2 decimals (prevents 0.991 from passing)
        total_package_cost = round(total_package_cost, 2)
        is_valid = total_package_cost < max_total_cost

        return (is_valid, total_package_cost)
    
    def initialize_cost_basis_if_needed(self, bid_yes: float, ask_yes: float, bid_no: float, ask_no: float):
        """
        Initialize cost basis from mid-prices if no memory exists.
        
        Sync Logic:
        - If blockchain says we hold shares on a side but avg_cost is 0 (memory missing),
          set avg_cost to current mid-price ONE TIME for that side.
        """
        try:
            mid_yes = round((bid_yes + ask_yes) / 2.0, 4)
            mid_no = round((bid_no + ask_no) / 2.0, 4)
            changed = False
            
            # If we have shares but no avg cost, initialize that side from mid-price
            if self.inventory["YES"] > 0 and self.entry_costs["YES"] <= 0:
                self.entry_costs["YES"] = mid_yes
                changed = True
            if self.inventory["NO"] > 0 and self.entry_costs["NO"] <= 0:
                self.entry_costs["NO"] = mid_no
                changed = True
            
            # If we have no shares but also no memory at all, initialize both to mid so new trades can proceed
            if self.inventory["YES"] <= 0 and self.inventory["NO"] <= 0 and self.entry_costs["YES"] <= 0 and self.entry_costs["NO"] <= 0:
                self.entry_costs["YES"] = mid_yes
                self.entry_costs["NO"] = mid_no
                changed = True
            
            if changed:
                logger.info(
                    f"[MEMORY] Initialized/Recovered Cost Basis from mid-prices: "
                    f"YES @ {self.entry_costs['YES']:.4f} | NO @ {self.entry_costs['NO']:.4f}"
                )
                self.save_position_state()
        except Exception as e:
            logger.warning(f"[MEMORY] Could not initialize cost basis: {e}")
    
    def calculate_rebalancing_size(self, needed_shares: float, price: float) -> float:
        """
        Calculate rebalancing order size ensuring it meets platform minimums
        
        TASK: Strict Parity Enforcement (No Overshooting)
        Rule: If Needed_Shares * Limit_Price < 1.05, CANCEL THE TRADE.
        Do NOT round up to 1.05 if it results in buying more than the actual imbalance.
        
        Args:
            needed_shares: The exact shares needed to balance (might be small, e.g., 0.67)
            price: The limit price for the order
            
        Returns:
            Final order size in shares, or 0.0 if trade should be canceled (too small to meet minimums without overshooting)
        """
        import math
        
        # Minimum USD value with buffer (use consistent MIN_VAL constant)
        MIN_VAL = 1.05
        
        # TASK: Strict Parity Enforcement - Check if needed_shares * price < 1.05
        needed_value = needed_shares * price
        if needed_value < MIN_VAL:
            # Imbalance is too small to meet $1.05 minimum without overshooting
            logger.info(
                f"[WAITING-FOR-PARITY] Imbalance is too small ({needed_shares:.2f} shares) to meet $1.05 minimum "
                f"at current price ({price:.2f}). Waiting for gap to reach fillable size. "
                f"(Current value: ${needed_value:.2f} < ${MIN_VAL:.2f})"
            )
            return 0.0  # Cancel the trade - don't overshoot
        
        # Calculate minimum shares required for USD value
        min_shares_for_usd = math.ceil(MIN_VAL / price)
        
        # Final size: max of needed_shares, 5.0 shares, and USD minimum
        # Note: At this point, needed_shares * price >= 1.05, so rounding up is acceptable
        final_size = max(needed_shares, MIN_SHARES, min_shares_for_usd)
        
        # Verify final USD value
        final_usd_value = final_size * price
        if final_usd_value < MIN_VAL:
            final_size = math.ceil(MIN_VAL / price)
            final_usd_value = final_size * price
        
        # Log if we're overshooting (but only if it's a small overshoot due to rounding)
        if final_size > needed_shares:
            overshoot = final_size - needed_shares
            overshoot_pct = (overshoot / needed_shares * 100) if needed_shares > 0 else 0
            logger.info(
                f"[REBALANCE] Overshooting: Need {needed_shares:.2f} shares, but buying {final_size:.2f} "
                f"to meet minimums (${final_usd_value:.2f} >= ${MIN_VAL:.2f}, {final_size:.2f} >= {MIN_SHARES}). "
                f"Overshoot: {overshoot:.2f} shares ({overshoot_pct:.1f}%)"
            )
        
        return final_size
    
    
    def calculate_target_bid_prices(
        self, 
        best_bid_YES: float, 
        best_ask_YES: float, 
        best_bid_NO: float, 
        best_ask_NO: float
    ) -> Optional[Tuple[float, float, str]]:
        """
        Calculate target bid prices for Maker strategy with STRICT 2-decimal precision
        
        Polymarket ONLY accepts prices with 2 decimal places ($0.XX only)
        
        Calculation Logic:
        - expensive_side = "YES" if best_ask_YES >= best_ask_NO else "NO"
        - If Expensive is YES:
          - limit_price_YES = round(best_ask_YES - 0.01, 2)
          - limit_price_NO = round(0.99 - limit_price_YES, 2)
        - Else (Expensive is NO):
          - limit_price_NO = round(best_ask_NO - 0.01, 2)
          - limit_price_YES = round(0.99 - limit_price_NO, 2)
        
        Args:
            best_bid_YES: Best bid price for YES token (highest buyer)
            best_ask_YES: Best ask price for YES token (lowest seller)
            best_bid_NO: Best bid price for NO token (highest buyer)
            best_ask_NO: Best ask price for NO token (lowest seller)
            
        Returns:
            Tuple of (limit_price_YES, limit_price_NO, expensive_side) or None if invalid
        """
        # Determine the "Expensive Side" (higher Best Ask)
        expensive_side = "YES" if best_ask_YES >= best_ask_NO else "NO"
        
        # TASK 2: Decouple Market Sum from Trade Decisions
        # NEW LOGIC: Simply calculate target bid prices based on best_ask - 0.01
        # Ensure they are within the new 0.02 - 0.98 range
        # NO market sum check here - weighted average will handle profit validation
        
        # Calculate with STRICT 2-decimal precision
        if expensive_side == "YES":
            # Expensive is YES: round(best_ask_YES - 0.01, 2)
            limit_price_YES = round(best_ask_YES - 0.01, 2)
            # Ensure it doesn't exceed MAX_PRICE (0.98)
            limit_price_YES = min(limit_price_YES, MAX_PRICE)
            # Ensure it doesn't go below MIN_PRICE (0.02)
            limit_price_YES = max(limit_price_YES, MIN_PRICE)
            # For NO: Use best_ask_NO - 0.01 (or best_bid_NO + 0.0001) as fallback
            # But we'll let the weighted average check determine if it's profitable
            limit_price_NO = round(best_ask_NO - 0.01, 2)
            limit_price_NO = min(limit_price_NO, MAX_PRICE)
            limit_price_NO = max(limit_price_NO, MIN_PRICE)
        else:
            # Expensive is NO: round(best_ask_NO - 0.01, 2)
            limit_price_NO = round(best_ask_NO - 0.01, 2)
            # Ensure it doesn't exceed MAX_PRICE (0.98)
            limit_price_NO = min(limit_price_NO, MAX_PRICE)
            # Ensure it doesn't go below MIN_PRICE (0.02)
            limit_price_NO = max(limit_price_NO, MIN_PRICE)
            # For YES: Use best_ask_YES - 0.01 (or best_bid_YES + 0.0001) as fallback
            limit_price_YES = round(best_ask_YES - 0.01, 2)
            limit_price_YES = min(limit_price_YES, MAX_PRICE)
            limit_price_YES = max(limit_price_YES, MIN_PRICE)
        
        # CRITICAL: Final rounding to ensure strict 2-decimal precision
        limit_price_YES = round(limit_price_YES, 2)
        limit_price_NO = round(limit_price_NO, 2)
        
        # TASK 2: REMOVED market sum check - weighted average will handle profit validation
        # The bot no longer logs "Price sum exceeds profit target" as a reason to skip
        
        # Verify prices are within valid range (0.02 - 0.98)
        if limit_price_YES < MIN_PRICE or limit_price_YES > MAX_PRICE:
            logger.warning(f"[MAKER] YES price out of range: {limit_price_YES:.2f} (must be {MIN_PRICE}-{MAX_PRICE})")
            return None
        if limit_price_NO < MIN_PRICE or limit_price_NO > MAX_PRICE:
            logger.warning(f"[MAKER] NO price out of range: {limit_price_NO:.2f} (must be {MIN_PRICE}-{MAX_PRICE})")
            return None
        
        return (limit_price_YES, limit_price_NO, expensive_side)
    
    def _place_single_order(self, token_id: str, side: str, price: float, size: float, max_total_cost: float = 0.99, is_rebalancing: bool = False) -> bool:
        """
        Place a single order for a specific side (internal helper)
        Respects order locking - only places if no active order exists
        Checks Weighted Average Golden Rule before placing
        
        Args:
            token_id: Token ID for the order
            side: "YES" or "NO"
            price: Limit price (must be 2-decimal precision)
            size: Order size in shares
            
        Returns:
            True if order placed, False otherwise
        """
        # TASK 2: ONE ORDER MAXIMUM ENFORCEMENT
        # Check if there's already an active order for this side
        if self.has_active_order_for_side(side):
            logger.debug(f"[ORDER-JANITOR] Order lock active for {side} - skipping new order (ONE order maximum)")
            return False
        
        # TASK 2: Additional check - ensure we don't have orders on BOTH sides
        orders_by_side = self.get_active_orders_by_side()
        other_side = "NO" if side == "YES" else "YES"
        if len(orders_by_side[other_side]) > 0:
            logger.warning(
                f"[ORDER-JANITOR] Cannot place {side} order - {other_side} order already exists. "
                f"ONE order maximum enforced. Total orders: {len(orders_by_side['YES']) + len(orders_by_side['NO'])}"
            )
            return False
        
        # Phase-aware per-side cooldown: Uses TPS-derived interval instead of fixed 5s
        # Real mode keeps blockchain sync cooldown; simulation uses TPS-based interval
        now_ts = time.time()
        if self.simulation_mode:
            effective_cooldown = self.get_min_trade_interval_ms() / 1000.0  # Phase-based: 0.33s - 1.0s
        else:
            effective_cooldown = self.order_cooldown_seconds  # Real mode: keep 5s for blockchain safety
        if now_ts - self.last_order_time[side] < effective_cooldown:
            remaining = effective_cooldown - (now_ts - self.last_order_time[side])
            logger.debug(f"[WAIT] Cooldown active for {side} ({remaining:.1f}s remaining)")
            return False
        
        # TASK 1: Fix Token-Price Routing (The Switch)
        # Verification Step: Before signing ANY order, verify token ID matches side
        if side == "YES":
            expected_token_id = self.yes_token_id
            if token_id != expected_token_id:
                logger.error(
                    f"[VERIFY] ❌ TOKEN MISMATCH! Side: YES | Expected TokenID: {expected_token_id} | "
                    f"Received TokenID: {token_id} | Price: {price:.2f}"
                )
                return False
        elif side == "NO":
            expected_token_id = self.no_token_id
            if token_id != expected_token_id:
                logger.error(
                    f"[VERIFY] ❌ TOKEN MISMATCH! Side: NO | Expected TokenID: {expected_token_id} | "
                    f"Received TokenID: {token_id} | Price: {price:.2f}"
                )
                return False
        else:
            logger.error(f"[VERIFY] ❌ Invalid side: {side}")
            return False
        
        # TASK 1: Log verification before placing order
        logger.info(f"[VERIFY] TokenID: {token_id} | Side: {side} | Price: {price:.2f} | Size: {size:.2f}")
        
        # CRITICAL: Ensure price is exactly 2 decimals
        final_price = round(float(price), 2)
        
        # TASK 2: Fine-Tune the 400 Error Buffer (Alchemy Optimized)
        # Add 0.8-second sleep IMMEDIATELY before fetching USDC balance
        # This is enough time for Alchemy to see the panic_cancel_all() result while keeping cycle under 5 seconds
        time.sleep(0.8)
        
        # TASK 2: AFFORDABILITY CHECK (No More 400 Errors)
        # Double-check USDC available with 5% buffer for gas/slippage (cached to avoid RPC bottleneck)
        import math
        order_value_usd = final_price * size
        current_usdc = self.get_cached_balance()
        if current_usdc is None or current_usdc == 0:
            logger.debug(f"[BALANCE-GUARD] Cannot verify USDC balance - skipping order for safety")
            return False
        
        # TASK 4: Robust Affordability Check
        # Rule: max_cash_shares = (current_usdc * 0.95) / price
        # This leaves 5% for gas/slippage and prevents "not enough balance" errors
        max_cash_shares = (current_usdc * 0.95) / final_price
        final_size = min(size, max_cash_shares)
        
        if size > max_cash_shares:
            logger.debug(
                f"[AFFORDABILITY-GUARD] Order size reduced: {size:.2f} -> {final_size:.2f} shares "
                f"(Available: ${current_usdc:.2f}, 5% buffer for gas). Original value: ${order_value_usd:.2f}"
            )
            size = final_size
            # Ensure minimums are still met
            min_shares_for_usd = math.ceil(1.05 / final_price)
            size = max(size, 5.0, min_shares_for_usd)
            order_value_usd = final_price * size
        
        # TASK 4: Check if final_size < 5.0 (cannot afford minimum)
        if final_size < 5.0:
            logger.warning(
                f"[CASH-STRAP] Cannot afford minimum 5 shares. "
                f"Final size: {final_size:.2f} < 5.0. Available: ${current_usdc:.2f}. Waiting for capital."
            )
            return False
        
        # Final check: if still can't afford even minimum, block the order
        if order_value_usd > current_usdc * 0.95:
            logger.debug(
                f"[BALANCE-GUARD] Order blocked: Cannot afford even minimum order. "
                f"Order value: ${order_value_usd:.2f} > Available (95%): ${current_usdc * 0.95:.2f}"
            )
            return False
        
        # TASK 4: Kill Individual "Average Down" Blocks
        # DELETED: All logic that blocks a trade if new_price > current_avg
        # Parity is more important. If buying the missing side increases that side's individual average
        # but the TOTAL PORTFOLIO AVG stays <= 0.99, the trade MUST execute.
        # Only the total portfolio weighted average check matters now.
        
        # CRITICAL: Check Weighted Average Golden Rule before placing order
        # This ensures the projected weighted average cost stays < 0.99 (1% minimum profit)
        # Get current market prices for fallback if entry_cost is missing
        prices = self.get_market_prices()
        fallback_bid_yes = fallback_ask_yes = fallback_bid_no = fallback_ask_no = None
        if prices:
            fallback_bid_yes, fallback_ask_yes, fallback_bid_no, fallback_ask_no = prices
        # TASK 2: Portfolio Recovery Mode (0.99 or Nothing)
        # Given that current inventory cost is ~1.00, bot must enter "Lurking Mode"
        # FORBIDDEN from buying ANY more shares unless result makes Weighted_Avg_YES + Weighted_Avg_NO <= 0.99
        is_valid, projected_total_cost = self.check_weighted_average_golden_rule(
            side, final_price, size, max_total_cost=max_total_cost,
            fallback_bid_yes=fallback_bid_yes, fallback_ask_yes=fallback_ask_yes,
            fallback_bid_no=fallback_bid_no, fallback_ask_no=fallback_ask_no
        )
        if not is_valid:
            logger.warning(
                f"[LURKING-MODE] Trade rejected: Total portfolio cost would reach {projected_total_cost:.2f} >= {max_total_cost:.2f}. "
                f"Entering Lurking Mode - waiting for 0.99 opportunity. ({side} @ {final_price:.2f}, {size:.2f} shares)"
            )
            return False
        
        logger.info(
            f"[PROFIT-CHECK] Projected Set Cost: {projected_total_cost:.2f} | Limit: 0.99 | "
            f"Placing {side} order: {size:.2f} shares at {final_price:.2f}"
        )
        
        result = self.market_client.place_limit_order(
            token_id,
            "BUY",
            final_price,
            size
        )
        
        if result:
            # CRITICAL: Extract order ID from response (py-clob-client format)
            # The response from create_and_post_order may be a dict or a string
            order_id = None
            
            # Try to extract from dict
            if isinstance(result, dict):
                # Try all possible keys (py-clob-client may use different formats)
                order_id = (
                    result.get("orderID") or 
                    result.get("order_id") or 
                    result.get("id") or 
                    result.get("hash") or
                    result.get("orderHash") or
                    result.get("order_hash") or
                    # Sometimes the response is nested
                    (result.get("data", {}).get("orderID") if isinstance(result.get("data"), dict) else None) or
                    (result.get("result", {}).get("orderID") if isinstance(result.get("result"), dict) else None)
                )
            elif isinstance(result, str):
                # Response is directly a string (order ID)
                order_id = result
            else:
                # Try to convert to string
                order_id = str(result) if result else None
            
            if not order_id:
                # Last resort: log the full response for debugging and try to extract
                logger.warning(f"Could not extract order ID from response. Response type: {type(result)}, Value: {result}")
                # Try to get any string-like value from the response
                if isinstance(result, dict):
                    # Get first non-empty string value
                    for key, value in result.items():
                        if isinstance(value, str) and value and len(value) > 10:  # Order IDs are typically long strings
                            order_id = value
                            logger.info(f"Extracted order ID from key '{key}': {order_id}")
                            break
                    # If still not found, try nested structures
                    if not order_id:
                        for key, value in result.items():
                            if isinstance(value, dict):
                                nested_id = value.get("orderID") or value.get("order_id") or value.get("id")
                                if nested_id:
                                    order_id = str(nested_id)
                                    logger.info(f"Extracted order ID from nested key '{key}': {order_id}")
                                    break
                if not order_id:
                    # Last resort: use string representation if it looks like an order ID
                    result_str = str(result)
                    if len(result_str) > 10 and not result_str.startswith('{'):
                        order_id = result_str
                    else:
                        order_id = "Unknown"
                        logger.error(f"Failed to extract order ID - using 'Unknown'. Full response: {result}")
            
            # CRITICAL: DO NOT manually update inventory (removed: self.inventory[side] += size)
            # Inventory will be synced from real API data in next cycle via sync_real_inventory()
            # Entry cost will be updated when order fills (via update_weighted_average_entry_cost)
            # Note: We can't update weighted average here because we don't know if the order will fill
            
            # Track active order
            self.active_orders[side] = {
                "order_id": order_id,
                "timestamp": time.time(),
                "token_id": token_id,
                "price": final_price,
                "size": size
            }
            
            # TASK 1: Order Status Polling - Check order status immediately and poll if needed
            self._poll_order_status(order_id, side, final_price, size)
            
            # Set per-side cooldown to avoid double-buying due to chain lag
            self.last_order_time[side] = time.time()
            logger.debug(f"[WAIT] Cooldown active for {side} (Syncing with blockchain...)")
            
            # CRITICAL: Persist successful trade immediately to JSON (order_id, price, size)
            self.save_position_state(order_id=order_id, side=side, price=final_price, size=size)
            
            logger.info(f"✓ Order placed: {side} {size:.2f} shares at {final_price:.2f} | Order ID: {order_id}")
            logger.debug(f"[SYNC] Inventory will be synced from API in next cycle (not manually updated)")
            return True
        else:
            logger.error(f"✗ Order failed: {side}")
            return False
    
    def _poll_order_status(self, order_id: str, side: str, expected_price: float, expected_size: float, max_polls: int = 10):
        """
        TASK 1: Poll order status using CLOB SDK get_order() method
        
        Args:
            order_id: The order ID to poll
            side: "YES" or "NO"
            expected_price: Expected fill price
            expected_size: Expected fill size
            max_polls: Maximum number of polls (default 10 = 20 seconds total)
        """
        if not order_id or order_id == "Unknown":
            logger.warning(f"[ORDER-POLL] Cannot poll order status - invalid order ID")
            return
        
        try:
            for poll_count in range(max_polls):
                order_data = self.market_client.get_order(order_id)
                
                if not order_data:
                    logger.debug(f"[ORDER-POLL] Order {order_id} not found (may be too new), waiting...")
                    time.sleep(2)
                    continue
                
                # Extract status (handle different response formats)
                status = (
                    order_data.get("status") or 
                    order_data.get("orderStatus") or
                    order_data.get("state") or
                    str(order_data.get("status", "")).lower()
                )
                
                # Normalize status to lowercase
                if isinstance(status, str):
                    status = status.lower()
                
                # Check if order is filled
                if status in ["filled", "FILLED", "complete", "COMPLETE"]:
                    # Extract actual fill price and size
                    fill_price = order_data.get("price") or order_data.get("fillPrice") or expected_price
                    fill_size = order_data.get("filled") or order_data.get("filledSize") or order_data.get("size") or expected_size
                    
                    # Update weighted average entry cost with actual fill data
                    if fill_size and fill_size > 0:
                        self.update_weighted_average_entry_cost(side, float(fill_price), float(fill_size))
                        logger.info(
                            f"[ORDER-FILLED] {side} order {order_id} FILLED via SDK: "
                            f"{fill_size:.2f} shares @ {fill_price:.2f}"
                        )
                    
                    # Clear active order tracking
                    self.active_orders[side] = None
                    return
                
                # Check if partially filled
                elif status in ["partially_filled", "PARTIALLY_FILLED", "partial"]:
                    filled = order_data.get("filled") or order_data.get("filledSize") or 0.0
                    total_size = order_data.get("size") or expected_size
                    fill_pct = (float(filled) / float(total_size) * 100) if total_size > 0 else 0
                    logger.info(
                        f"[ORDER-PARTIAL] {side} order {order_id} partially filled: "
                        f"{filled:.2f}/{total_size:.2f} shares ({fill_pct:.1f}%)"
                    )
                    # Continue polling
                
                # Check if canceled or rejected
                elif status in ["canceled", "CANCELED", "cancelled", "rejected", "REJECTED"]:
                    logger.debug(f"[ORDER-CANCELED] {side} order {order_id} was canceled/rejected")
                    self.active_orders[side] = None
                    return
                
                # Wait 2 seconds before next poll
                if poll_count < max_polls - 1:
                    time.sleep(2)
            
            # Max polls reached - order still pending
            logger.debug(f"[ORDER-POLL] {side} order {order_id} still pending after {max_polls * 2}s - will check in next cycle")
            
        except Exception as e:
            logger.error(f"[ORDER-POLL] Error polling order {order_id}: {e}", exc_info=True)
    
    def place_balanced_entry(
        self, 
        target_bid_YES: float, 
        target_bid_NO: float, 
        expensive_side: str,
        best_ask_YES: float = None,
        best_ask_NO: float = None
    ) -> bool:
        """
        Place SINGLE-LEG entry when inventory is balanced (Imbalance < 0.5)
        
        TASK 2: ABSOLUTE "EXPENSIVE-SIDE ONLY" RULE
        - Compare best_ask_YES and best_ask_NO immediately
        - Identify the expensive_side
        - Attempt to place a limit order ONLY for that side
        - If order is placed (returns True), IMMEDIATELY return True and exit
        - DO NOT attempt to place an order for the other side in the same cycle
        
        Args:
            target_bid_YES: Target bid price for YES token (2-decimal precision)
            target_bid_NO: Target bid price for NO token (2-decimal precision)
            expensive_side: "YES" or "NO" (the higher-priced side from calculate_target_bid_prices)
            best_ask_YES: Best ask price for YES (for verification)
            best_ask_NO: Best ask price for NO (for verification)
            
        Returns:
            True if order placed, False otherwise
        """
        # TASK 2: Compare best_ask prices to identify expensive side (double-check)
        if best_ask_YES is not None and best_ask_NO is not None:
            if best_ask_YES >= best_ask_NO:
                expensive_side = "YES"
            else:
                expensive_side = "NO"
            logger.debug(f"[EXPENSIVE-SIDE] Verified: {expensive_side} (YES ask: {best_ask_YES:.4f}, NO ask: {best_ask_NO:.4f})")
        
        # Determine which side to buy (expensive side ONLY)
        if expensive_side == "YES":
            side_to_buy = "YES"
            token_id = self.yes_token_id
            price = target_bid_YES
        else:
            side_to_buy = "NO"
            token_id = self.no_token_id
            price = target_bid_NO
        
        # Check for active orders on this side (order locking)
        if self.has_active_order_for_side(side_to_buy):
            logger.info(f"[MAKER] Active order exists for {side_to_buy} - skipping to avoid stacking")
            return False
        
        # TASK 2: Initial Entry (0-0 State) - Place $11.00 USD order on expensive side ONLY
        # Calculate order size for exactly $11.00 USD
        import math
        order_size_usd = 11.00
        order_size = order_size_usd / price
        # Ensure minimums are met
        MIN_VAL = 1.05
        MIN_SHARES = 5.0
        min_shares_for_usd = math.ceil(MIN_VAL / price)
        order_size = max(order_size, MIN_SHARES, min_shares_for_usd)
        
        logger.info(
            f"[INITIAL-ENTRY] Placing $11.00 limit bid for {side_to_buy} (expensive side) "
            f"at {price:.2f} ({order_size:.2f} shares = ${order_size * price:.2f}). "
            f"Returning immediately - will check for rebalancing in next cycle after fill."
        )
        
        result = self._place_single_order(
            token_id,
            side_to_buy,
            price,
            order_size
        )
        
        if result:
            logger.info(
                f"[EXPENSIVE-SIDE-ONLY] Order placed: {side_to_buy} @ {price:.2f}. "
                f"IMMEDIATELY returning - will check for rebalancing in next cycle after fill."
            )
            return True  # IMMEDIATELY return True and exit - DO NOT attempt other side
        else:
            logger.warning(f"[EXPENSIVE-SIDE-ONLY] Failed to place order for {side_to_buy} - will retry next cycle")
            return False
    
    # place_rebalancing_order() DELETED - Legacy Maker Strategy code, not used in HFT mode
    # HFT mode uses _hft_check_skew_tolerance() and _hft_check_arbitrage_opportunity() for inventory balance
    # All references to MAX_IMBALANCE_SHARES removed - HFT uses HFT_SKEW_TOLERANCE_PCT instead
    
    def refresh_stale_orders(
        self, 
        limit_price_YES: float, 
        limit_price_NO: float,
        best_bid_YES: float,
        best_ask_YES: float,
        best_bid_NO: float,
        best_ask_NO: float
    ) -> bool:
        """
        Check for stale orders (> 10 seconds old) and refresh them (Maker Strategy)
        Uses our own order tracking (self.active_orders) for accurate timing
        
        Args:
            limit_price_YES: Limit bid price for YES token
            limit_price_NO: Limit bid price for NO token
            best_bid_YES: Best bid price for YES token
            best_ask_YES: Best ask price for YES token
            best_bid_NO: Best bid price for NO token
            best_ask_NO: Best ask price for NO token
        
        Returns:
            True if any orders were refreshed, False otherwise
        """
        current_time = time.time()
        refreshed = False
        
        # Check YES orders
        if self.active_orders["YES"]:
            tracked_time = self.active_orders["YES"].get("timestamp", 0)
            if (current_time - tracked_time) > self.order_timeout_seconds:
                order_id = self.active_orders["YES"].get("order_id")
                if order_id:
                    logger.warning(f"[STALE-REFRESH] YES order {order_id} is stale (>10s) - canceling")
                    if self.market_client.cancel_order(order_id):
                        self.active_orders["YES"] = None
                        refreshed = True
        
        # Check NO orders
        if self.active_orders["NO"]:
            tracked_time = self.active_orders["NO"].get("timestamp", 0)
            if (current_time - tracked_time) > self.order_timeout_seconds:
                order_id = self.active_orders["NO"].get("order_id")
                if order_id:
                    logger.warning(f"[STALE-REFRESH] NO order {order_id} is stale (>10s) - canceling")
                    if self.market_client.cancel_order(order_id):
                        self.active_orders["NO"] = None
                        refreshed = True
        
        return refreshed
    
    def get_active_orders_by_side(self) -> Dict[str, List[Dict]]:
        """
        Get active orders grouped by side (YES/NO)
        
        Returns:
            Dictionary with 'YES' and 'NO' keys, each containing list of orders for that side
        """
        all_orders = self.market_client.get_open_orders()
        orders_by_side = {"YES": [], "NO": []}
        
        for order in all_orders:
            token_id = order.get("token_id") or order.get("tokenId") or ""
            if token_id == self.yes_token_id:
                orders_by_side["YES"].append(order)
            elif token_id == self.no_token_id:
                orders_by_side["NO"].append(order)
        
        return orders_by_side
    
    def cancel_stale_tracked_orders(self) -> bool:
        """
        IMMEDIATE POST-TRADE CANCELLATION: Cancel orders tracked in self.active_orders that are older than 10 seconds.
        Do not wait for the next cycle's "refresh" check - use strict timestamp comparison.
        
        Returns:
            True if any stale orders were canceled, False otherwise
        """
        canceled_any = False
        current_time = time.time()
        
        # Check YES order
        if self.active_orders["YES"]:
            tracked_time = self.active_orders["YES"].get("timestamp", 0)
            if (current_time - tracked_time) > self.order_timeout_seconds:
                order_id = self.active_orders["YES"].get("order_id")
                if order_id:
                    logger.warning(f"[STALE-CANCEL] YES order {order_id} is stale (>10s) - canceling immediately")
                    if self.market_client.cancel_order(order_id):
                        self.active_orders["YES"] = None
                        canceled_any = True
        
        # Check NO order
        if self.active_orders["NO"]:
            tracked_time = self.active_orders["NO"].get("timestamp", 0)
            if (current_time - tracked_time) > self.order_timeout_seconds:
                order_id = self.active_orders["NO"].get("order_id")
                if order_id:
                    logger.warning(f"[STALE-CANCEL] NO order {order_id} is stale (>10s) - canceling immediately")
                    if self.market_client.cancel_order(order_id):
                        self.active_orders["NO"] = None
                        canceled_any = True
        
        return canceled_any
    
    def check_and_refresh_stale_orders(self, target_bid_YES: float, target_bid_NO: float) -> bool:
        """
        Check for stale orders (> 10 seconds old) and refresh them (Maker Strategy)
        Uses our own order tracking (self.active_orders) for accurate timing
        
        Args:
            target_bid_YES: Target bid price for YES token (for recalculation after cancel)
            target_bid_NO: Target bid price for NO token (for recalculation after cancel)
        
        Returns:
            True if any orders were refreshed, False otherwise
        """
        current_time = time.time()
        orders_by_side = self.get_active_orders_by_side()
        refreshed = False
        
        # Check YES orders using our tracking
        if self.active_orders["YES"]:
            tracked_time = self.active_orders["YES"].get("timestamp", 0)
            if (current_time - tracked_time) > self.order_timeout_seconds:
                order_id = self.active_orders["YES"].get("order_id")
                if order_id:
                    logger.warning(f"[MAKER] YES order {order_id} is stale (>10s) - canceling and refreshing...")
                    self.market_client.cancel_order(order_id)
                    self.active_orders["YES"] = None  # Clear tracking
                    refreshed = True
        
        # Also check actual YES orders from API (in case tracking is out of sync)
        for order in orders_by_side["YES"]:
            order_id = order.get("order_id") or order.get("id") or order.get("orderId")
            if order_id and self.active_orders["YES"] and self.active_orders["YES"].get("order_id") != order_id:
                # Found an order we're not tracking - cancel it (orphaned order)
                logger.warning(f"[MAKER] Found untracked YES order {order_id} - canceling...")
                self.market_client.cancel_order(order_id)
                refreshed = True
        
        # Check NO orders using our tracking
        if self.active_orders["NO"]:
            tracked_time = self.active_orders["NO"].get("timestamp", 0)
            if (current_time - tracked_time) > self.order_timeout_seconds:
                order_id = self.active_orders["NO"].get("order_id")
                if order_id:
                    logger.warning(f"[MAKER] NO order {order_id} is stale (>10s) - canceling and refreshing...")
                    self.market_client.cancel_order(order_id)
                    self.active_orders["NO"] = None  # Clear tracking
                    refreshed = True
        
        # Also check actual NO orders from API (in case tracking is out of sync)
        for order in orders_by_side["NO"]:
            order_id = order.get("order_id") or order.get("id") or order.get("orderId")
            if order_id and self.active_orders["NO"] and self.active_orders["NO"].get("order_id") != order_id:
                # Found an order we're not tracking - cancel it (orphaned order)
                logger.warning(f"[MAKER] Found untracked NO order {order_id} - canceling...")
                self.market_client.cancel_order(order_id)
                refreshed = True
        
        return refreshed
    
    def has_active_order_for_side(self, side: str) -> bool:
        """
        Check if there is an active order for a specific side
        
        Args:
            side: "YES" or "NO"
            
        Returns:
            True if active order exists, False otherwise
        """
        orders_by_side = self.get_active_orders_by_side()
        return len(orders_by_side[side]) > 0
    
    def sync_real_inventory(self) -> bool:
        """
        Sync inventory with real-time blockchain data (Ground Truth)
        
        Fetches actual token balances directly from Polygon blockchain using ERC1155 balanceOf.
        Also accounts for pending limit orders (shares "on the way").
        
        Returns:
            True if sync successful, False otherwise
        """
        # Initialize variables at the very top to prevent NameError
        usdc_balance = 0.0
        real_yes_inventory = 0.0
        real_no_inventory = 0.0
        
        try:
            if not self.yes_token_id or not self.no_token_id:
                logger.warning("[SYNC] Cannot sync inventory: Token IDs not set")
                return False
            
            # TASK 2: Trade Reconciliation - Check CLOB SDK trades first (fast)
            try:
                trades = self.market_client.get_trades()
                if trades:
                    # Load current position state
                    known_trades = set()
                    if os.path.exists(self.position_state_file):
                        try:
                            with open(self.position_state_file, "r") as f:
                                data = json.load(f)
                                # Extract known trade IDs from position state
                                last_trade = data.get("last_trade", {})
                                if last_trade:
                                    known_trades.add(str(last_trade.get("order_id", "")))
                        except:
                            pass
                    
                    # Check for new trades not in our memory
                    for trade in trades:
                        trade_order_id = str(trade.get("order_id") or trade.get("id") or "")
                        if trade_order_id and trade_order_id not in known_trades:
                            # New trade found - update memory automatically (Self-Healing)
                            trade_side = trade.get("side", "").upper()
                            trade_price = float(trade.get("price", 0))
                            trade_size = float(trade.get("size", 0))
                            
                            if trade_side in ["YES", "NO"] and trade_price > 0 and trade_size > 0:
                                logger.info(
                                    f"[TRADE-RECONCILE] Found new trade in CLOB: "
                                    f"{trade_side} {trade_size:.2f} @ {trade_price:.2f} (Order: {trade_order_id})"
                                )
                                # Update weighted average with actual trade data
                                self.update_weighted_average_entry_cost(trade_side, trade_price, trade_size)
                                # Update position state
                                self.save_position_state(
                                    order_id=trade_order_id,
                                    side=trade_side,
                                    price=trade_price,
                                    size=trade_size
                                )
            except Exception as e:
                logger.debug(f"[TRADE-RECONCILE] CLOB trade reconciliation failed (non-critical): {e}")
            
            # TASK: Real-Time Web3 On-Chain Inventory Sync (Bypasses Indexer Lag)
            import time as time_module
            sync_start_time = time_module.time()
            
            # TASK: Fetch real-time on-chain balances using direct Web3 calls
            onchain_balances = self.market_client.get_onchain_balances(
                yes_token_id=self.yes_token_id,
                no_token_id=self.no_token_id,
                timeout=2.0  # 2s timeout for RPC reliability
            )
            
            if onchain_balances is None:
                logger.critical("[ONCHAIN] Failed to fetch on-chain balances - STOPPING sync to avoid decisions based on failed calls")
                return False
            
            # TASK: Extract on-chain balances (real-time, no indexer lag)
            web3_yes = onchain_balances.get('yes', 0.0)
            web3_no = onchain_balances.get('no', 0.0)
            web3_usdc = onchain_balances.get('usdc', 0.0)
            
            logger.info(f"[ONCHAIN] Real-time balances: YES={web3_yes:.2f}, NO={web3_no:.2f}, USDC=${web3_usdc:.2f}")
            
            # TASK: Hybrid State Management - Update sizes from Web3, preserve avg_cost from position_state.json
            try:
                # Read existing state to preserve avg_cost (blockchain doesn't store this)
                state_data = {}
                if os.path.exists(self.position_state_file):
                    with open(self.position_state_file, "r") as f:
                        state_data = json.load(f)
                
                # TASK: Update sizes (Real-Time) from Web3 results
                state_data["total_YES"] = float(web3_yes)
                state_data["total_NO"] = float(web3_no)
                
                # TASK: Preserve avg_cost (Memory/API) - only update if we have new data
                # If blockchain shows a change that we haven't recorded, keep existing avg_cost
                # avg_cost will be updated when trades are confirmed
                if "avg_cost_YES" not in state_data:
                    state_data["avg_cost_YES"] = 0.0
                if "avg_cost_NO" not in state_data:
                    state_data["avg_cost_NO"] = 0.0
                
                # TASK: Atomic write (write to temp file, then rename)
                import tempfile
                temp_file = tempfile.NamedTemporaryFile(mode='w', delete=False, dir=os.path.dirname(self.position_state_file) if os.path.dirname(self.position_state_file) else '.')
                json.dump(state_data, temp_file, indent=2)
                temp_file.flush()
                os.fsync(temp_file.fileno())  # Ensure data is written to disk
                temp_file.close()
                os.replace(temp_file.name, self.position_state_file)  # Atomic rename
                
                # Update in-memory inventory (sizes from Web3)
                self.inventory["YES"] = float(web3_yes)
                self.inventory["NO"] = float(web3_no)
                
                # Preserve entry costs from state (not updated from blockchain)
                self.entry_costs["YES"] = state_data.get("avg_cost_YES", 0.0)
                self.entry_costs["NO"] = state_data.get("avg_cost_NO", 0.0)
                
                sync_latency_ms = (time_module.time() - sync_start_time) * 1000
                logger.info(f"[PERF] Web3 on-chain sync took {sync_latency_ms:.1f}ms")
                logger.debug(f"[ONCHAIN] Position state updated: YES={web3_yes:.2f} @ {self.entry_costs['YES']:.4f}, NO={web3_no:.2f} @ {self.entry_costs['NO']:.4f}")
                
                return True
                
            except Exception as e:
                logger.warning(f"[ONCHAIN] Failed to update position_state.json: {e}")
                return False
                logger.debug("[INVENTORY-SYNC] Data API unavailable or ignored, using fallback...")
                
                # Try CLOB API first
                api_inventory = self.market_client.get_api_inventory(
                    yes_token_id=self.yes_token_id,
                    no_token_id=self.no_token_id
                )
                
                if api_inventory:
                    usdc_balance = api_inventory.get('usdc', 0.0)
                    real_yes_balance = api_inventory.get('yes', 0.0)
                    real_no_balance = api_inventory.get('no', 0.0)
                    sync_latency_ms = (time_module.time() - sync_start_time) * 1000
                    logger.debug(f"[PERF] CLOB API fallback took {sync_latency_ms:.1f}ms")
                else:
                    # Final fallback: Blockchain (Ground Truth)
                    blockchain_start_time = time_module.time()
                    usdc_balance = self.market_client.get_usdc_balance()
                    real_yes_balance = self.market_client.get_token_balance(self.yes_token_id)
                    real_no_balance = self.market_client.get_token_balance(self.no_token_id)
                    blockchain_latency_ms = (time_module.time() - blockchain_start_time) * 1000
                    logger.debug(f"[PERF] Blockchain fallback took {blockchain_latency_ms:.1f}ms")
                    
                    # Safety: If any value returns None, the bot MUST return False and stop the current cycle
                    if usdc_balance is None or real_yes_balance is None or real_no_balance is None:
                        logger.critical(
                            "[BLOCKCHAIN-SYNC] CRITICAL: Blockchain query failed (returned None). "
                            "Stopping cycle to avoid decisions based on failed API calls."
                        )
                        if os.path.exists(self.position_state_file):
                            try:
                                with open(self.position_state_file, "r") as f:
                                    data = json.load(f)
                                    json_yes = float(data.get("total_YES", 0.0))
                                    json_no = float(data.get("total_NO", 0.0))
                                    if json_yes > 0.01 or json_no > 0.01:
                                        logger.warning(
                                            f"[BLOCKCHAIN-SYNC] JSON shows shares (YES={json_yes:.2f}, NO={json_no:.2f}) but blockchain query failed. "
                                            f"Waiting for blockchain sync before trading."
                                        )
                            except:
                                pass
                        return False
            
            total_sync_latency_ms = (time_module.time() - sync_start_time) * 1000
            logger.info(f"[PERF] Total inventory sync took {total_sync_latency_ms:.1f}ms (Data API: {'✓' if data_api_positions and not should_ignore_api_cycle else '✗'})")
            
            # Get pending orders to account for "on-the-way" shares
            orders_by_side = self.get_active_orders_by_side()
            
            # Calculate pending shares from open orders
            pending_yes = 0.0
            for order in orders_by_side["YES"]:
                # Extract order size (may be in different fields)
                order_size = (
                    float(order.get("size", 0)) or
                    float(order.get("quantity", 0)) or
                    float(order.get("amount", 0)) or
                    0.0
                )
                pending_yes += order_size
            
            pending_no = 0.0
            for order in orders_by_side["NO"]:
                order_size = (
                    float(order.get("size", 0)) or
                    float(order.get("quantity", 0)) or
                    float(order.get("amount", 0)) or
                    0.0
                )
                pending_no += order_size
            
            # Real inventory = Balance in wallet + Pending limit order size
            real_yes_inventory = real_yes_balance + pending_yes
            real_no_inventory = real_no_balance + pending_no
            # usdc_balance already assigned above from get_usdc_balance()
            
            # CRITICAL: Overwrite inventory with real data (DO NOT use +=)
            old_yes = self.inventory["YES"]
            old_no = self.inventory["NO"]
            
            self.inventory["YES"] = real_yes_inventory
            self.inventory["NO"] = real_no_inventory
            
            # RESET LOGIC: If blockchain shows 0.0 shares for a side and there are NO pending orders,
            # immediately reset entry_costs[side] to 0.0 and update position_state.json
            if real_yes_inventory == 0.0 and pending_yes == 0.0:
                if self.entry_costs["YES"] > 0:
                    logger.info(f"[RESET] YES inventory is 0.0 with no pending orders - resetting entry_cost from {self.entry_costs['YES']:.4f} to 0.0")
                    self.entry_costs["YES"] = 0.0
                    self.save_position_state()
            
            if real_no_inventory == 0.0 and pending_no == 0.0:
                if self.entry_costs["NO"] > 0:
                    logger.info(f"[RESET] NO inventory is 0.0 with no pending orders - resetting entry_cost from {self.entry_costs['NO']:.4f} to 0.0")
                    self.entry_costs["NO"] = 0.0
                    self.save_position_state()
            
            # Calculate real imbalance
            real_imbalance = abs(real_yes_inventory - real_no_inventory)
            
            # Detect existing wallet bloat (large imbalance from previous trades)
            if real_imbalance > 5.0:
                logger.warning(
                    f"[SYNC] Detected existing wallet bloat: YES: {real_yes_inventory:.2f}, NO: {real_no_inventory:.2f} "
                    f"(Imbalance: {real_imbalance:.2f} shares). Entering Rescue Mode."
                )
            
            # CRITICAL: If we previously had capital but USDC fetch returns 0, treat as sync failure and stop cycle
            # (usdc_balance was already checked for None above)
            if self.initial_capital > 0 and usdc_balance == 0.0:
                logger.critical(
                    f"[BLOCKCHAIN-SYNC] CRITICAL: USDC balance fetch returned $0.00 while initial_capital=${self.initial_capital:.2f}. "
                    f"Stopping cycle to avoid decisions based on failed API calls."
                )
                return False
            
            # Logging Ground Truth: Log every successful sync with blockchain data
            logger.info(
                f"[BLOCKCHAIN-SYNC] USDC: ${usdc_balance:.2f} | YES: {real_yes_inventory:.2f} | NO: {real_no_inventory:.2f} | "
                f"Imbalance: {real_imbalance:.2f}"
            )
            
            # Clean, concise sync log (only log if there's a significant change or first sync)
            if abs(old_yes - real_yes_inventory) > 0.01 or abs(old_no - real_no_inventory) > 0.01:
                # Only warn about mismatch if it's NOT caused by pending orders
                # (If old inventory + pending = new inventory, it's just an unfilled order, not a real mismatch)
                yes_mismatch = abs(old_yes - real_yes_inventory) > 0.01
                no_mismatch = abs(old_no - real_no_inventory) > 0.01
                
                # Check if mismatch is due to pending orders (expected behavior)
                expected_yes = old_yes + pending_yes
                expected_no = old_no + pending_no
                is_expected_yes = abs(expected_yes - real_yes_inventory) < 0.01
                is_expected_no = abs(expected_no - real_no_inventory) < 0.01
                
                # Additional detailed log if significant change detected
                logger.debug(
                    f"[BLOCKCHAIN-SYNC] Inventory change detected: "
                    f"YES {old_yes:.2f} -> {real_yes_inventory:.2f} | "
                    f"NO {old_no:.2f} -> {real_no_inventory:.2f}"
                )
                
                # Only warn if mismatch is NOT expected (not due to pending orders)
                if yes_mismatch and not is_expected_yes:
                    logger.warning(
                        f"[SYNC] YES inventory change: {old_yes:.2f} -> {real_yes_inventory:.2f} "
                        f"(Diff: {real_yes_inventory - old_yes:.2f}, not from pending orders)"
                    )
                if no_mismatch and not is_expected_no:
                    logger.warning(
                        f"[SYNC] NO inventory change: {old_no:.2f} -> {real_no_inventory:.2f} "
                        f"(Diff: {real_no_inventory - old_no:.2f}, not from pending orders)"
                    )
            else:
                logger.debug(
                    f"[SYNC] Wallet Ground Truth: Y={real_yes_inventory:.2f} | N={real_no_inventory:.2f} | "
                    f"Balance=${usdc_balance:.2f} | Imbalance={real_imbalance:.2f}"
                )
            
            return True
            
        except Exception as e:
            logger.error(f"Error syncing real inventory: {e}", exc_info=True)
            return False
    
    def sync_order_tracking(self):
        """
        Sync our order tracking with actual orders from API
        Clears tracking for orders that no longer exist
        """
        orders_by_side = self.get_active_orders_by_side()
        
        # Check if tracked YES order still exists
        if self.active_orders["YES"]:
            tracked_order_id = self.active_orders["YES"].get("order_id")
            order_exists = any(
                (o.get("order_id") or o.get("id") or o.get("orderId")) == tracked_order_id
                for o in orders_by_side["YES"]
            )
            if not order_exists:
                logger.debug("Tracked YES order no longer exists - clearing tracking")
                self.active_orders["YES"] = None
        
        # Check if tracked NO order still exists
        if self.active_orders["NO"]:
            tracked_order_id = self.active_orders["NO"].get("order_id")
            order_exists = any(
                (o.get("order_id") or o.get("id") or o.get("orderId")) == tracked_order_id
                for o in orders_by_side["NO"]
            )
            if not order_exists:
                logger.debug("Tracked NO order no longer exists - clearing tracking")
                self.active_orders["NO"] = None
    
    def panic_cancel_all(self) -> bool:
        """
        Panic Cancel Janitor: Cancel ALL open orders for both YES and NO tokens.
        This ensures a "Clean Slate" at the start of every cycle.
        
        Returns:
            True if cancellation succeeded (or no orders to cancel), False if cancellation failed
        """
        try:
            if not self.yes_token_id or not self.no_token_id:
                logger.warning("[PANIC-CANCEL] Token IDs not set - cannot cancel orders")
                return True  # Not a failure, just no tokens set yet
            
            # Cancel all orders for both YES and NO tokens
            token_ids = [self.yes_token_id, self.no_token_id]
            canceled_count = self.market_client.cancel_all_orders(token_ids=token_ids)
            
            if canceled_count > 0:
                logger.warning(f"[PANIC-CANCEL] Canceled {canceled_count} stale order(s) at cycle start")
            else:
                logger.debug("[PANIC-CANCEL] No open orders to cancel - clean slate")
            
            # Clear our order tracking since we just canceled everything
            self.active_orders["YES"] = None
            self.active_orders["NO"] = None
            
            return True
        except Exception as e:
            logger.critical(f"[PANIC-CANCEL] CRITICAL: Failed to cancel orders: {e}", exc_info=True)
            return False
    
    # execute_trading_cycle() DELETED - Replaced by HFT WebSocket-driven execution in run()
    
    def _hft_check_arbitrage_opportunity(self, best_ask_yes: float, best_ask_no: float) -> Optional[Tuple[str, float, float, bool, bool]]:
        """
        HFT: Phase-Based Arbitrage. Priority Zero (Double-Win) checked first.
        
        Returns:
            (side_to_buy, chunk_usd, current_ask, is_avg_down, is_priority_zero) if opportunity exists, None otherwise.
            is_priority_zero: (price < side_avg) AND (side == small_side) -> absolute execution, ignore 1.02/skew/throttle.
        """
        # === INVENTORY READ ===
        with self.inventory_lock:
            working_inventory = self.get_working_inventory()
            working_costs = self.get_working_costs()
            yes_shares = working_inventory.get("YES", 0.0)
            no_shares = working_inventory.get("NO", 0.0)
            yes_avg = working_costs.get("YES", 0.0)
            no_avg = working_costs.get("NO", 0.0)
        
        # === GOAL MET CHECK (Priority 1) ===
        if self.check_goal_met(yes_shares, no_shares):
            return None  # Goal achieved - no more trading!

        # === SHORT PATIENCE MODE (Priority 1.5) ===
        # When set_cost < 0.99, skew < 10%, and sufficient shares: pause briefly
        # Prevents unnecessary trades when we're temporarily at a good state
        # Competitor data shows 2-3 min gaps — we limit to 5-8s for 5-min markets
        total_shares = yes_shares + no_shares
        set_cost_patience = yes_avg + no_avg
        current_skew_patience = self._hft_check_skew_tolerance()
        if (total_shares >= PATIENCE_MODE_MIN_SHARES and
                0 < set_cost_patience < PATIENCE_MODE_SET_COST_MAX and
                current_skew_patience < PATIENCE_MODE_SKEW_MAX_PCT):
            now = time.time()
            if not hasattr(self, '_patience_mode_start') or self._patience_mode_start == 0:
                self._patience_mode_start = now
                logger.info(
                    f"[PATIENCE] Entering patience mode: set_cost={set_cost_patience:.4f}, "
                    f"skew={current_skew_patience:.1f}%, shares={total_shares:.0f}"
                )
            elapsed = now - self._patience_mode_start
            if elapsed < PATIENCE_MODE_MAX_SECONDS:
                return None  # Stay patient
            else:
                logger.info(f"[PATIENCE] Exiting after {elapsed:.1f}s — resuming normal trading")
                self._patience_mode_start = 0
        else:
            # Conditions not met — reset patience timer
            if hasattr(self, '_patience_mode_start') and self._patience_mode_start > 0:
                self._patience_mode_start = 0

        # === SPIKE RECOVERY MODE CHECK ===
        # Update spike recovery mode status based on current skew
        in_spike_recovery = self.check_spike_recovery_mode(yes_shares, no_shares)
        # Goal Met Standby (priority 2): Cash < 40 and Skew < 0.5% -> no opportunities
        current_skew_early = self._hft_check_skew_tolerance()
        if self.simulation_mode:
            with self.inventory_lock:
                standby_cash = float(self.virtual_capital)
        else:
            standby_cash = self.get_cached_balance()
            standby_cash = standby_cash if standby_cash is not None else 0.0
        if standby_cash < 40.0 and current_skew_early < 0.5:
            return None  # Standby (Goal Met) - no trading
        # === PULLBACK CHECK (High Priority) ===
        # Check if we need aggressive set cost pullback
        needs_pullback, pb_side, pb_price, pb_chunk, pb_mult = self.needs_set_cost_pullback(best_ask_yes, best_ask_no)
        if needs_pullback:
            if self.should_log('hft'):
                logger.info(f"[PULLBACK-TRIGGER] Set cost too high! {pb_side} @ ${pb_price:.3f}, chunk=${pb_chunk:.0f} ({pb_mult}x)")
            return (pb_side, pb_chunk, pb_price, True, False)
        
        # === PRIORITY ZERO: Double-Win (CAPITAL-ADAPTIVE OPPORTUNISTIC) ===
        # Get capital for adaptive discount
        if self.simulation_mode:
            p0_capital = float(self.virtual_capital)
        else:
            p0_capital = self.get_cached_balance()
        
        # Capital-adaptive discount for Priority Zero - RELAXED for light side!
        if p0_capital > 2500:
            p0_discount = 0.03  # 3% discount (0.03 ucuz) - GEVŞEK!
        elif p0_capital > 500:
            p0_discount = 0.025  # 2.5% discount
        else:
            p0_discount = 0.02  # 2% discount when desperate
        
        # OPPORTUNISTIC Priority Zero: Light side gets RELAXED discount requirement!
        # If set_cost < 0.99, we have room - take light side opportunities!
        # BUT ALWAYS respect 200 shares limit!
        set_cost_current = yes_avg + no_avg
        
        if yes_avg > 0 and best_ask_yes < yes_avg * (1.0 - p0_discount):
            if yes_shares < no_shares:  # Light side
                # Check 200 shares limit even for Priority Zero!
                if not self.should_disable_average_down("YES", yes_shares, no_shares):
                    return ("YES", 1.0, best_ask_yes, True, True)
        
        if no_avg > 0 and best_ask_no < no_avg * (1.0 - p0_discount):
            if no_shares < yes_shares:  # Light side
                # Check 200 shares limit even for Priority Zero!
                if not self.should_disable_average_down("NO", yes_shares, no_shares):
                    return ("NO", 1.0, best_ask_no, True, True)
        
        # === SPIKE RECOVERY MODE (Priority: Immediate after Priority Zero) ===
        # When skew > 300%, aggressively buy light side to reduce skew quickly!
        # - NO discount requirement (speed > price optimization)
        # - Larger trade size (3x normal = $3 instead of $1)
        # - Still respect: 1) Hybrid skew limit, 2) Projected set cost < 0.99
        if in_spike_recovery:
            if yes_shares < no_shares and yes_avg > 0:
                chunk_usd = 3.0
                chunk_size = chunk_usd / best_ask_yes
                projected_set_cost, _ = self.calculate_projected_set_cost("YES", best_ask_yes, chunk_size, yes_shares, no_shares, yes_avg, no_avg)
                if not self.should_disable_average_down("YES", yes_shares, no_shares) and projected_set_cost < 0.99:
                    if self.should_log('hft'):
                        logger.info(f"[SPIKE-RECOVERY] Buying YES (light) @ ${best_ask_yes:.3f}, chunk=${chunk_usd:.1f}")
                    return ("YES", chunk_usd, best_ask_yes, True, True)

            if no_shares < yes_shares and no_avg > 0:
                chunk_usd = 3.0
                chunk_size = chunk_usd / best_ask_no
                projected_set_cost, _ = self.calculate_projected_set_cost("NO", best_ask_no, chunk_size, yes_shares, no_shares, yes_avg, no_avg)
                if not self.should_disable_average_down("NO", yes_shares, no_shares) and projected_set_cost < 0.99:
                    if self.should_log('hft'):
                        logger.info(f"[SPIKE-RECOVERY] Buying NO (light) @ ${best_ask_no:.3f}, chunk=${chunk_usd:.1f}")
                    return ("NO", chunk_usd, best_ask_no, True, True)
        
        # EXTRA LIGHT SIDE BOOST: If light side and set_cost < 0.985, accept light side buying!
        # BUT still respect: 1) 200 shares limit, 2) projected set cost < 0.99!
        # Threshold 0.985 allows more room for light side buying (0.99 - 0.985 = 0.005)
        if set_cost_current < 0.985:
            if yes_shares < no_shares and yes_avg > 0:
                chunk_size = 1.0 / best_ask_yes
                projected_set_cost, _ = self.calculate_projected_set_cost("YES", best_ask_yes, chunk_size, yes_shares, no_shares, yes_avg, no_avg)
                if not self.should_disable_average_down("YES", yes_shares, no_shares) and projected_set_cost < 0.99:
                    return ("YES", 1.0, best_ask_yes, True, True)

            if no_shares < yes_shares and no_avg > 0:
                chunk_size = 1.0 / best_ask_no
                projected_set_cost, _ = self.calculate_projected_set_cost("NO", best_ask_no, chunk_size, yes_shares, no_shares, yes_avg, no_avg)
                if not self.should_disable_average_down("NO", yes_shares, no_shares) and projected_set_cost < 0.99:
                    return ("NO", 1.0, best_ask_no, True, True)
        
        # === CALCULATE GLOBAL CONSTRAINTS ===
        current_phase = self._determine_current_phase()
        
        # Calculate base dynamic max skew limit (absolute hard ceiling)
        # Phase 1 (INITIAL): Allow 80% skew during initial position building (was 999=unlimited)
        # 80 shares absolute limit ALWAYS enforced via should_disable_average_down()
        if current_phase == "INITIAL":
            base_max_skew = 80.0  # Phase 1: 80% max (enough for twin-buy asymmetry, not unlimited)
        else:
            base_max_skew = self._calculate_dynamic_max_skew_pct()

        # === PRICE-BASED SKEW RELAXATION ===
        # If current_ask < 0.20 (Cheap Sweep opportunity), relax skew limit by 50% (was 2x)
        # 80 shares absolute limit ALWAYS enforced via should_disable_average_down()
        effective_max_skew = base_max_skew
        if best_ask_yes < 0.20 or best_ask_no < 0.20:
            effective_max_skew = base_max_skew * 1.5  # 50% relaxation (was 2x)
            logger.debug(f"[SKEW-RELAX] Cheap sweep detected (price < 0.20). Skew % limit relaxed: {base_max_skew:.1f}% -> {effective_max_skew:.1f}%")
        
        # Use effective_max_skew for all subsequent checks
        max_skew_limit = effective_max_skew
        
        # Calculate current skew
        current_skew = self._hft_check_skew_tolerance()
        
        # Phase 3: SATURATED - Stop all trading
        if current_phase == "SATURATED":
            return None  # Wait mode - no trading allowed
        
        # Thread-Safe: Lock inventory reads to prevent race conditions with trade updates
        with self.inventory_lock:
            working_inventory = self.get_working_inventory()
            working_costs = self.get_working_costs()
            yes_shares = working_inventory.get("YES", 0.0)
            no_shares = working_inventory.get("NO", 0.0)
            yes_avg = working_costs.get("YES", 0.0)
            no_avg = working_costs.get("NO", 0.0)
        
        # Calculate inventory delta and skew
        total_shares = yes_shares + no_shares
        
        # Dynamic Liquidity Reserve (Rebalance Insurance): Needed_USD = abs(yes-no)*ask_light; Threshold = Needed_USD + 30
        light_side_ask = best_ask_yes if yes_shares < no_shares else best_ask_no
        light_side_ask_f = float(light_side_ask)
        needed_usd_reserve = abs(yes_shares - no_shares) * light_side_ask_f
        threshold_reserve = needed_usd_reserve + 30.0
        if self.simulation_mode:
            with self.inventory_lock:
                cash_for_reserve = float(self.virtual_capital)
        else:
            cash_for_reserve = self.get_cached_balance()
            cash_for_reserve = cash_for_reserve if cash_for_reserve is not None else 0.0
        reserve_lock = cash_for_reserve < threshold_reserve  # Block heavy Pathfinder when below threshold
        
        # Universal Capital-Aware Pathfinder Guard: block ANY avg-down if post-trade (cash - trade_usd) < Safety_Threshold
        # Safety_Threshold = New_Recovery_Cost + 30; New_Recovery_Cost = New_Gap * light_side_ask (after trade)
        pathfinder_order_usd = 3.5
        
        def _universal_liquidity_risk_pathfinder(buy_yes: bool) -> bool:
            if buy_yes:
                ask = float(best_ask_yes) if best_ask_yes and best_ask_yes > 0 else 0.5
                new_yes = yes_shares + pathfinder_order_usd / ask
                new_no = no_shares
            else:
                ask = float(best_ask_no) if best_ask_no and best_ask_no > 0 else 0.5
                new_yes = yes_shares
                new_no = no_shares + pathfinder_order_usd / ask
            new_gap = abs(new_yes - new_no)
            light_ask_after = best_ask_yes if new_yes < new_no else best_ask_no
            light_ask_after = float(light_ask_after) if light_ask_after and light_ask_after > 0 else 0.5
            new_recovery_cost = new_gap * light_ask_after
            safety_threshold = new_recovery_cost + 30.0
            return (cash_for_reserve - pathfinder_order_usd) < safety_threshold
        
        # DYNAMIC FORCED REBALANCE: threshold changes with skew level
        # Skew < 15%: 4:1 (relaxed), Skew 15-30%: 2:1, Skew > 30%: always force (only light-side)
        dynamic_rebal_threshold = self.get_dynamic_forced_rebalance_threshold()
        force_rebalance_mode = getattr(self, "avg_down_counter", 0) >= dynamic_rebal_threshold
        
        # === TREND-NAVIGATOR PATHFINDER (CAPITAL-ADAPTIVE OPPORTUNISTIC Average-Down) ===
        # TIMING IS EVERYTHING: Wait for GOOD volatility opportunities based on capital level.
        # High capital = patient (10% discount), Low capital = less patient (5% discount)
        if not force_rebalance_mode:
            # Get current capital for adaptive discount threshold
            if self.simulation_mode:
                current_capital = float(self.virtual_capital)
            else:
                current_capital = self.get_cached_balance()
            
            # SET COST BASED OPPORTUNISTIC PATIENCE: Discount requirement depends on current set cost!
            # Logic: If set cost is already low, we don't need to wait for big discounts
            set_cost_for_patience = yes_avg + no_avg
            
            if set_cost_for_patience < 0.96:
                # Set cost is excellent (<0.96) - don't require discount at all!
                discount_threshold = 0.0  # No discount needed
                patience_mode = "ZERO-PATIENCE (Set<0.96)"
            elif set_cost_for_patience < 0.98:
                # Set cost is good (0.96-0.98) - require minimal discount
                discount_threshold = 0.01  # 1% discount
                patience_mode = "LOW-PATIENCE (Set<0.98)"
            elif set_cost_for_patience < 0.985:
                # Set cost is acceptable (0.98-0.985) - require moderate discount
                discount_threshold = 0.02  # 2% discount
                patience_mode = "MEDIUM-PATIENCE (Set<0.985)"
            else:
                # Set cost is high (>0.985) - require high discount (capital-adaptive)
                if current_capital > 2500:
                    discount_threshold = OPPORTUNISTIC_DISCOUNT_HIGH_CAPITAL / 100.0  # 3%
                    patience_mode = "HIGH-PATIENCE (Set>0.985, Capital>2500)"
                elif current_capital > 500:
                    discount_threshold = OPPORTUNISTIC_DISCOUNT_MEDIUM_CAPITAL / 100.0  # 2.5%
                    patience_mode = "MEDIUM-PATIENCE (Set>0.985, Capital>500)"
                else:
                    discount_threshold = OPPORTUNISTIC_DISCOUNT_LOW_CAPITAL / 100.0  # 2%
                    patience_mode = "LOW-PATIENCE (Set>0.985, Capital<500)"
            
            yes_discount_target = yes_avg * (1.0 - discount_threshold) if yes_avg > 0 else 0
            no_discount_target = no_avg * (1.0 - discount_threshold) if no_avg > 0 else 0
            
            # OPPORTUNISTIC AVERAGE DOWN: Only buy if good discount
            ad_yes = yes_avg > 0 and best_ask_yes < yes_discount_target
            ad_no = no_avg > 0 and best_ask_no < no_discount_target
            
            # EXPENSIVE PRICE GUARD: Skip if price > avg * 1.03 (3% expensive)
            # BUT if light side and set_cost < 0.985, ALLOW IT (we have room!)
            set_cost_avg_down = yes_avg + no_avg
            light_side_bypass = set_cost_avg_down < 0.985
            
            if yes_avg > 0 and best_ask_yes > yes_avg * EXPENSIVE_PRICE_SKIP_THRESHOLD:
                # Light side gets bypass if we have room
                if not (yes_shares < no_shares and light_side_bypass):
                    ad_yes = False  # Too expensive, wait
            if no_avg > 0 and best_ask_no > no_avg * EXPENSIVE_PRICE_SKIP_THRESHOLD:
                # Light side gets bypass if we have room
                if not (no_shares < yes_shares and light_side_bypass):
                    ad_no = False  # Too expensive, wait
            
            # SKEW GUARD: Disable average down if trying to buy heavy side
            if ad_yes and self.should_disable_average_down("YES", yes_shares, no_shares):
                if self.should_log('skew'):
                    logger.debug(f"[SKEW-GUARD] Average down blocked for YES (heavy side or >200 share diff)")
                ad_yes = False
            if ad_no and self.should_disable_average_down("NO", yes_shares, no_shares):
                if self.should_log('skew'):
                    logger.debug(f"[SKEW-GUARD] Average down blocked for NO (heavy side or >200 share diff)")
                ad_no = False
            
            # LOG PATIENCE MODE
            if ad_yes or ad_no:
                if self.should_log('hft'):
                    logger.info(f"[{patience_mode}] Discount threshold: {discount_threshold*100:.0f}%. Capital: ${current_capital:.0f}")
            if ad_yes or ad_no:
                would_heavy_yes = yes_shares >= no_shares
                would_heavy_no = no_shares >= yes_shares
                liquidity_risk_yes = _universal_liquidity_risk_pathfinder(True)
                liquidity_risk_no = _universal_liquidity_risk_pathfinder(False)
                blocked_yes = reserve_lock or liquidity_risk_yes
                blocked_no = reserve_lock or liquidity_risk_no
                if ad_yes and ad_no:
                    if would_heavy_yes and not blocked_yes:
                        return ("YES", 3.5, best_ask_yes, True, False)
                    if would_heavy_no and not blocked_no:
                        return ("NO", 3.5, best_ask_no, True, False)
                    if ad_yes and not would_heavy_yes and not blocked_yes:
                        return ("YES", 3.5, best_ask_yes, True, False)
                    if ad_no and not would_heavy_no and not blocked_no:
                        return ("NO", 3.5, best_ask_no, True, False)
                    return None
                if ad_yes and not blocked_yes:
                    return ("YES", 3.5, best_ask_yes, True, False)
                if ad_no and not blocked_no:
                    return ("NO", 3.5, best_ask_no, True, False)
        
        # 2:1 Forced Rebalance: when avg_down_counter >= 2, only allow light-side rebalance ($6) until reset
        if force_rebalance_mode:
            if yes_shares < no_shares:
                return ("YES", float(HFT_MAX_CHUNK_USD), best_ask_yes, False, False)  # Light side; execute will allow cost 1.02
            elif no_shares < yes_shares:
                return ("NO", float(HFT_MAX_CHUNK_USD), best_ask_no, False, False)
            # Balanced - can't rebalance; return None (counter will stay >= 5 until next imbalance)
            return None
        
        # === UNIFIED REBALANCING RULE ===
        # When skew >= limit: ALLOW light_side (fewer shares) only; FORBIDDEN to buy heavy_side.
        # Prevents getting stuck in Wait Mode when we should be rebalancing.
        # Bypass in Phase 1 when either side is 0.0 so we can buy the first shares.
        if current_skew >= max_skew_limit and not (current_phase == "INITIAL" and (yes_shares == 0.0 or no_shares == 0.0)):
            # Determine HEAVY (too many shares) vs LIGHT (fewer shares). Only LIGHT buys allowed.
            if yes_shares > no_shares:
                heavy_side = "YES"
                light_side = "NO"
            elif no_shares > yes_shares:
                heavy_side = "NO"
                light_side = "YES"
            else:
                # Sides equal - no light side; safe guard
                return None
        
        # Phase 3: REBALANCE_ONLY - Can only buy under-weighted side (LIGHT side)
        # Absolute Price Flexibility: Buy at any price as long as Projected Total Set Cost < 0.99
        if current_phase == "REBALANCE_ONLY":
            # Determine which side is under-weighted (LIGHT side)
            if yes_shares < no_shares:
                # YES is LIGHT side - can only buy YES
                # Calculate projected total set cost
                chunk_size = HFT_MIN_CHUNK_USD / best_ask_yes
                projected_set_total, _ = self.calculate_projected_set_cost("YES", best_ask_yes, chunk_size, yes_shares, no_shares, yes_avg, no_avg)
                if projected_set_total < 0.99:
                    chunk_usd = Decimal(str(HFT_MIN_CHUNK_USD))
                    return ("YES", float(chunk_usd.quantize(Decimal('0.01'), rounding=ROUND_DOWN)), best_ask_yes, (yes_avg > 0 and best_ask_yes < yes_avg), False)
            elif no_shares < yes_shares:
                chunk_size = HFT_MIN_CHUNK_USD / best_ask_no
                projected_set_total, _ = self.calculate_projected_set_cost("NO", best_ask_no, chunk_size, yes_shares, no_shares, yes_avg, no_avg)
                if projected_set_total < 0.99:
                    chunk_usd = Decimal(str(HFT_MIN_CHUNK_USD))
                    return ("NO", float(chunk_usd.quantize(Decimal('0.01'), rounding=ROUND_DOWN)), best_ask_no, (no_avg > 0 and best_ask_no < no_avg), False)
            # If sides are balanced or trade would increase skew, reject
            return None
        
        # === EXTREME LIQUIDITY SWEEP (0.80/0.15 Rule) - STRICT SKEW LIMIT ENFORCEMENT ===
        # Strict Filter: Replace static 50% check with dynamic max_skew_limit
        # Calculate Projected Skew before proposing any extreme sweep
        # Exception: If trade is on under-weighted side (reducing skew), always allowed
        
        # Check YES extreme sweep opportunity
        if best_ask_yes > 0.80 and best_ask_no < 0.15:
            # Sweep NO (cheap side) to lock in cheap leg
            # Absolute Price Flexibility: Buy at any price as long as Projected Total Set Cost < 0.99
            # Calculate projected total set cost (using max chunk for extreme sweep)
            chunk_usd = HFT_MAX_CHUNK_USD
            shares_to_add = chunk_usd / best_ask_no
            projected_set_total, _ = self.calculate_projected_set_cost("NO", best_ask_no, shares_to_add, yes_shares, no_shares, yes_avg, no_avg)
            if projected_set_total < 0.99:
                # Calculate projected skew after purchase
                projected_skew = self._calculate_projected_skew("NO", shares_to_add, yes_shares, no_shares)
                
                # Strict Skew Enforcement: If current_skew >= max_skew_limit, FORBIDDEN from buying HEAVY side
                # LIGHT side is ALWAYS allowed (reduces skew)
                no_is_light = no_shares < yes_shares
                no_is_heavy = no_shares > yes_shares
                
                # Strict Filter: If skew limit reached, can ONLY buy LIGHT side
                if current_skew >= max_skew_limit and no_is_heavy:
                    logger.debug(
                        f"[HFT-SKEW] Extreme sweep NO blocked: skew {current_skew:.1f}% >= limit {max_skew_limit:.1f}% "
                        f"and NO is HEAVY side (must buy LIGHT side only)"
                    )
                    # Don't return - continue to other opportunities
                elif projected_skew > max_skew_limit and not no_is_light:
                    logger.debug(
                        f"[HFT-SKEW] Extreme sweep NO blocked: projected skew {projected_skew:.1f}% > limit {max_skew_limit:.1f}% "
                        f"(current: {current_skew:.1f}%)"
                    )
                    # Don't return - continue to other opportunities
                else:
                    # Allowed: Either reducing skew OR projected skew within limit
                    return ("NO", float(Decimal(str(chunk_usd)).quantize(Decimal('0.01'), rounding=ROUND_DOWN)), best_ask_no, (no_avg > 0 and best_ask_no < no_avg), False)
        
        # Check NO extreme sweep opportunity
        if best_ask_no > 0.80 and best_ask_yes < 0.15:
            # Sweep YES (cheap side) to lock in cheap leg
            # Absolute Price Flexibility: Buy at any price as long as Projected Total Set Cost < 0.99
            # Calculate projected total set cost (using max chunk for extreme sweep)
            chunk_usd = HFT_MAX_CHUNK_USD
            shares_to_add = chunk_usd / best_ask_yes
            projected_set_total, _ = self.calculate_projected_set_cost("YES", best_ask_yes, shares_to_add, yes_shares, no_shares, yes_avg, no_avg)
            if projected_set_total < 0.99:
                # Calculate projected skew after purchase
                projected_skew = self._calculate_projected_skew("YES", shares_to_add, yes_shares, no_shares)
                
                # Strict Skew Enforcement: If current_skew >= max_skew_limit, FORBIDDEN from buying HEAVY side
                # LIGHT side is ALWAYS allowed (reduces skew)
                yes_is_light = yes_shares < no_shares
                yes_is_heavy = yes_shares > no_shares
                
                # Strict Filter: If skew limit reached, can ONLY buy LIGHT side
                if current_skew >= max_skew_limit and yes_is_heavy:
                    logger.debug(
                        f"[HFT-SKEW] Extreme sweep YES blocked: skew {current_skew:.1f}% >= limit {max_skew_limit:.1f}% "
                        f"and YES is HEAVY side (must buy LIGHT side only)"
                    )
                    # Don't return - continue to other opportunities
                elif projected_skew > max_skew_limit and not yes_is_light:
                    logger.debug(
                        f"[HFT-SKEW] Extreme sweep YES blocked: projected skew {projected_skew:.1f}% > limit {max_skew_limit:.1f}% "
                        f"(current: {current_skew:.1f}%)"
                    )
                    # Don't return - continue to other opportunities
                else:
                    # Allowed: Either reducing skew OR projected skew within limit
                    return ("YES", float(Decimal(str(chunk_usd)).quantize(Decimal('0.01'), rounding=ROUND_DOWN)), best_ask_yes, (yes_avg > 0 and best_ask_yes < yes_avg), False)
        
        # === PHASE 1: INITIAL ENTRY CAP ($20 "First Shot") ===
        # Phase 1: $20 initial entry cap is the ONLY constraint (skew limit is 999.0, effectively no limit)
        if current_phase == "INITIAL":
            # Phase 1: Strict $20 cap on first directional position
            # No skew restrictions in Phase 1 (max_skew_limit = 999.0)
            
            if total_shares == 0:
                # No shares yet - choose cheaper side for initial entry
                cheaper_side = "YES" if best_ask_yes <= best_ask_no else "NO"
                # Track initial side
                self.phase1_initial_side = cheaper_side
                # Calculate size: remaining budget or HFT_INITIAL_ENTRY_USD, whichever is smaller
                remaining_budget = PHASE1_INITIAL_ENTRY_CAP_USD - self.phase1_initial_entry_spent
                chunk_usd = min(HFT_INITIAL_ENTRY_USD, remaining_budget)
                if chunk_usd >= HFT_MIN_CHUNK_USD:
                    cur_ask = best_ask_yes if cheaper_side == "YES" else best_ask_no
                    return (cheaper_side, chunk_usd, cur_ask, False)
            else:
                # Have shares - check if we can continue on initial side
                if self.phase1_initial_side:
                    # Can only buy the initial side until $20 cap is reached
                    if self.phase1_initial_entry_spent < PHASE1_INITIAL_ENTRY_CAP_USD:
                        # Calculate remaining budget
                        remaining_budget = PHASE1_INITIAL_ENTRY_CAP_USD - self.phase1_initial_entry_spent
                        if remaining_budget >= HFT_MIN_CHUNK_USD:
                            # Absolute Price Flexibility: Buy at any price as long as Projected Total Set Cost < 0.99
                            if self.phase1_initial_side == "YES":
                                # Calculate projected total set cost
                                if yes_shares > 0:
                                    # Calculate projected weighted average for YES after purchase
                                    chunk_size = remaining_budget / best_ask_yes
                                    projected_yes_avg = ((yes_shares * yes_avg) + (best_ask_yes * chunk_size)) / (yes_shares + chunk_size)
                                else:
                                    projected_yes_avg = best_ask_yes
                                
                                # Golden Rule: Projected Total Set Cost must be < 0.99
                                if no_avg > 0:
                                    projected_set_total = projected_yes_avg + no_avg
                                else:
                                    projected_set_total = projected_yes_avg
                                
                                if projected_set_total < 0.99:
                                    chunk_usd = min(HFT_INITIAL_ENTRY_USD, remaining_budget)
                                    chunk_usd_q = Decimal(str(chunk_usd)).quantize(Decimal('0.01'), rounding=ROUND_DOWN)
                                    return ("YES", float(chunk_usd_q), best_ask_yes, (yes_avg > 0 and best_ask_yes < yes_avg), False)
                            else:  # NO
                                # Calculate projected total set cost
                                if no_shares > 0:
                                    # Calculate projected weighted average for NO after purchase
                                    chunk_size = remaining_budget / best_ask_no
                                    projected_no_avg = ((no_shares * no_avg) + (best_ask_no * chunk_size)) / (no_shares + chunk_size)
                                else:
                                    projected_no_avg = best_ask_no
                                
                                # Golden Rule: Projected Total Set Cost must be < 0.99
                                if yes_avg > 0:
                                    projected_set_total = yes_avg + projected_no_avg
                                else:
                                    projected_set_total = projected_no_avg
                                
                                if projected_set_total < 0.99:
                                    chunk_usd = min(HFT_INITIAL_ENTRY_USD, remaining_budget)
                                    chunk_usd_q = Decimal(str(chunk_usd)).quantize(Decimal('0.01'), rounding=ROUND_DOWN)
                                    return ("NO", float(chunk_usd_q), best_ask_no, (no_avg > 0 and best_ask_no < no_avg), False)
                    else:
                        # $20 cap reached - transition to Phase 2
                        self.phase1_completed = True
                        logger.info(f"[PHASE] Phase 1 complete: ${self.phase1_initial_entry_spent:.2f} spent. Transitioning to Phase 2 (Dynamic Skew)")
                # If no initial side set or cap reached, transition to Phase 2
                if not self.phase1_initial_side or self.phase1_initial_entry_spent >= PHASE1_INITIAL_ENTRY_CAP_USD:
                    self.phase1_completed = True
                    # Fall through to Phase 2 logic
        
        # === PHASE 2: DYNAMIC TIME-DECAY SKEW ===
        if current_phase == "DYNAMIC_SKEW" or (current_phase == "INITIAL" and self.phase1_completed):
            # max_skew_limit already calculated at start of method (global constraint)
            
            # Check if current skew exceeds dynamic limit (strict enforcement)
            if current_skew >= max_skew_limit:
                # Skew limit reached - can ONLY buy LIGHT side (side with fewer shares)
                # Absolute Price Flexibility: Buy at any price as long as Projected Total Set Cost < 0.99
                if yes_shares < no_shares:
                    # YES is LIGHT side - ALWAYS allowed (reduces skew)
                    # Calculate projected total set cost
                    chunk_size = HFT_MIN_CHUNK_USD / best_ask_yes
                    if yes_shares > 0:
                        projected_yes_avg = ((yes_shares * yes_avg) + (best_ask_yes * chunk_size)) / (yes_shares + chunk_size)
                    else:
                        projected_yes_avg = best_ask_yes
                    
                    # Golden Rule: Projected Total Set Cost must be < 0.99
                    if no_avg > 0:
                        projected_set_total = projected_yes_avg + no_avg
                    else:
                        projected_set_total = projected_yes_avg
                    
                    if projected_set_total < 0.99:
                        set_total = projected_set_total
                        limit = Decimal('0.99')
                        chunk_usd = Decimal(str(HFT_MIN_CHUNK_USD)) + (Decimal(str(HFT_MAX_CHUNK_USD - HFT_MIN_CHUNK_USD)) * (limit - Decimal(str(set_total))) / Decimal('0.015'))
                        return ("YES", float(chunk_usd.quantize(Decimal('0.01'), rounding=ROUND_DOWN)), best_ask_yes, (yes_avg > 0 and best_ask_yes < yes_avg), False)
                    return ("YES", float(HFT_MIN_CHUNK_USD), best_ask_yes, (yes_avg > 0 and best_ask_yes < yes_avg), False)
                elif no_shares < yes_shares:
                    # NO is LIGHT side - ALWAYS allowed (reduces skew)
                    # Calculate projected total set cost
                    chunk_size = HFT_MIN_CHUNK_USD / best_ask_no
                    if no_shares > 0:
                        projected_no_avg = ((no_shares * no_avg) + (best_ask_no * chunk_size)) / (no_shares + chunk_size)
                    else:
                        projected_no_avg = best_ask_no
                    
                    # Golden Rule: Projected Total Set Cost must be < 0.99
                    if yes_avg > 0:
                        projected_set_total = yes_avg + projected_no_avg
                    else:
                        projected_set_total = projected_no_avg
                    
                    if projected_set_total < 0.99:
                        set_total = projected_set_total
                        limit = Decimal('0.99')
                        chunk_usd = Decimal(str(HFT_MIN_CHUNK_USD)) + (Decimal(str(HFT_MAX_CHUNK_USD - HFT_MIN_CHUNK_USD)) * (limit - Decimal(str(set_total))) / Decimal('0.015'))
                        return ("NO", float(chunk_usd.quantize(Decimal('0.01'), rounding=ROUND_DOWN)), best_ask_no, (no_avg > 0 and best_ask_no < no_avg), False)
                    return ("NO", float(HFT_MIN_CHUNK_USD), best_ask_no, (no_avg > 0 and best_ask_no < no_avg), False)
                # Sides equal - reject
                return None
        
        # === CHEAP-FIRST ARBITRAGE (When both sides are profitable) ===
        # Priority: If both opportunities exist, choose cheaper side to lower weighted average faster
        # Must respect skew limit: If current_skew > max_skew_limit, can only buy under-weighted side
        opportunities = []
        
        # Check YES opportunity (if we have NO held)
        # Absolute Price Flexibility: Buy at any price as long as Projected Total Set Cost < 0.99
        if no_shares > 0 and no_avg > 0:
            # Calculate projected total set cost (Golden Rule: must be < 0.99)
            chunk_size = HFT_MIN_CHUNK_USD / best_ask_yes
            if yes_shares > 0:
                projected_yes_avg = ((yes_shares * yes_avg) + (best_ask_yes * chunk_size)) / (yes_shares + chunk_size)
            else:
                projected_yes_avg = best_ask_yes
            
            projected_set_total = projected_yes_avg + no_avg
            
            # Golden Rule: Projected Total Set Cost must be < 0.99 (no price restrictions)
            if projected_set_total < 0.99:
                # Calculate chunk size based on how far we are from 0.99
                limit = Decimal('0.99')
                chunk_usd = Decimal(str(HFT_MIN_CHUNK_USD)) + (Decimal(str(HFT_MAX_CHUNK_USD - HFT_MIN_CHUNK_USD)) * (limit - Decimal(str(projected_set_total))) / Decimal('0.015'))
                chunk_usd_float = float(chunk_usd.quantize(Decimal('0.01'), rounding=ROUND_DOWN))
                
                # Strict Skew Enforcement: If current_skew >= max_skew_limit, FORBIDDEN from buying HEAVY side
                # LIGHT side is ALWAYS allowed (reduces skew)
                yes_is_light = yes_shares < no_shares
                yes_is_heavy = yes_shares > no_shares
                
                # ABSOLUTE 200 SHARES LIMIT: Block heavy side if share diff > 200
                if self.should_disable_average_down("YES", yes_shares, no_shares):
                    # Heavy side with >200 share diff - FORBIDDEN
                    pass
                elif current_skew >= max_skew_limit and yes_is_heavy:
                    # Skew limit reached and YES is HEAVY - FORBIDDEN
                    pass
                else:
                    # Calculate projected skew to ensure it doesn't exceed limit (or is LIGHT side)
                    shares_to_add = chunk_usd_float / best_ask_yes
                    projected_skew = self._calculate_projected_skew("YES", shares_to_add, yes_shares, no_shares)
                    if projected_skew <= max_skew_limit or yes_is_light:
                        opportunities.append(("YES", best_ask_yes, chunk_usd_float))
        
        # Check NO opportunity (if we have YES held)
        # Absolute Price Flexibility: Buy at any price as long as Projected Total Set Cost < 0.99
        if yes_shares > 0 and yes_avg > 0:
            # Calculate projected total set cost (Golden Rule: must be < 0.99)
            chunk_size = HFT_MIN_CHUNK_USD / best_ask_no
            if no_shares > 0:
                projected_no_avg = ((no_shares * no_avg) + (best_ask_no * chunk_size)) / (no_shares + chunk_size)
            else:
                projected_no_avg = best_ask_no
            
            projected_set_total = yes_avg + projected_no_avg
            
            # Golden Rule: Projected Total Set Cost must be < 0.99 (no price restrictions)
            if projected_set_total < 0.99:
                # Calculate chunk size based on how far we are from 0.99
                limit = Decimal('0.99')
                chunk_usd = Decimal(str(HFT_MIN_CHUNK_USD)) + (Decimal(str(HFT_MAX_CHUNK_USD - HFT_MIN_CHUNK_USD)) * (limit - Decimal(str(projected_set_total))) / Decimal('0.015'))
                chunk_usd_float = float(chunk_usd.quantize(Decimal('0.01'), rounding=ROUND_DOWN))
                
                # Strict Skew Enforcement: If current_skew >= max_skew_limit, FORBIDDEN from buying HEAVY side
                # LIGHT side is ALWAYS allowed (reduces skew)
                no_is_light = no_shares < yes_shares
                no_is_heavy = no_shares > yes_shares
                
                # ABSOLUTE 200 SHARES LIMIT: Block heavy side if share diff > 200
                if self.should_disable_average_down("NO", yes_shares, no_shares):
                    # Heavy side with >200 share diff - FORBIDDEN
                    pass
                elif current_skew >= max_skew_limit and no_is_heavy:
                    # Skew limit reached and NO is HEAVY - FORBIDDEN
                    pass
                else:
                    # Calculate projected skew to ensure it doesn't exceed limit (or is LIGHT side)
                    shares_to_add = chunk_usd_float / best_ask_no
                    projected_skew = self._calculate_projected_skew("NO", shares_to_add, yes_shares, no_shares)
                    if projected_skew <= max_skew_limit or no_is_light:
                        opportunities.append(("NO", best_ask_no, chunk_usd_float))
        
        # Cheap-First Priority: If multiple opportunities, choose cheaper side
        if opportunities:
            opportunities.sort(key=lambda x: x[1])
            side, best_ask, chunk_float = opportunities[0][0], opportunities[0][1], opportunities[0][2]
            is_ad = (side == "YES" and yes_avg > 0 and best_ask < yes_avg) or (side == "NO" and no_avg > 0 and best_ask < no_avg)
            return (side, chunk_float, best_ask, is_ad, False)
        
        return None
    
    BURST_VOLUME_LIMIT_USD_PER_SEC = 30.0
    
    def _get_burst_volume_1s(self) -> float:
        """Return total USD executed in the last 1.0 second (rolling window). Thread-safe."""
        now = time.time()
        with self._burst_lock:
            self.burst_volume_tracker = [(t, u) for t, u in self.burst_volume_tracker if t >= now - 1.0]
            return sum(u for _, u in self.burst_volume_tracker)
    
    def _record_burst_volume(self, usd: float) -> None:
        """Record USD executed for burst limit tracking. Thread-safe."""
        with self._burst_lock:
            self.burst_volume_tracker.append((time.time(), float(usd)))
    
    def _log_enhanced_status(self):
        """
        Enhanced Console Logging: Display phase, skew, inventory, and status
        
        Thread-Safe: Protected by inventory_lock to prevent race conditions during inventory reads
        Throttled: Called at most once per STATUS_LOG_INTERVAL seconds to prevent terminal spam
        """
        # Determine current phase
        current_phase = self._determine_current_phase()
        
        # Thread-Safe: Lock inventory reads to prevent race conditions
        with self.inventory_lock:
            working_inventory = self.get_working_inventory()
            working_costs = self.get_working_costs()
            yes_shares = working_inventory.get("YES", 0.0)
            no_shares = working_inventory.get("NO", 0.0)
            yes_avg = working_costs.get("YES", 0.0)
            no_avg = working_costs.get("NO", 0.0)
        
        # Calculate current skew
        current_skew = self._hft_check_skew_tolerance()
        
        # Calculate capital usage (using corrected formula)
        current_inventory_value, total_portfolio_value, usage_pct = self._calculate_capital_used()
        
        # Calculate max skew limit based on phase
        if current_phase == "DYNAMIC_SKEW":
            max_skew_limit = self._calculate_dynamic_max_skew_pct()
        elif current_phase == "INITIAL":
            max_skew_limit = 999.0  # Phase 1: Effectively no skew limit (only $20 cap constraint)
        elif current_phase == "SATURATED":
            max_skew_limit = PHASE3_SATURATION_SKEW_THRESHOLD
        else:  # REBALANCE_ONLY
            max_skew_limit = self._calculate_dynamic_max_skew_pct()
        
        # Calculate max skew limit for status display
        if current_phase == "DYNAMIC_SKEW":
            max_skew_limit_display = self._calculate_dynamic_max_skew_pct()
        elif current_phase == "INITIAL":
            max_skew_limit_display = 999.0  # Phase 1: Effectively no skew limit
        elif current_phase == "SATURATED":
            max_skew_limit_display = PHASE3_SATURATION_SKEW_THRESHOLD
        else:  # REBALANCE_ONLY
            max_skew_limit_display = self._calculate_dynamic_max_skew_pct()
        
        # Priority Zero (Hyper-Buy): (price < side_avg) AND (side == small_side)
        set_total = yes_avg + no_avg
        small_for_status = "YES" if yes_shares < no_shares else ("NO" if no_shares < yes_shares else "BAL")
        live_price_yes = self.market_client.current_ask_yes if self.market_client else None
        live_price_no = self.market_client.current_ask_no if self.market_client else None
        p_yes = live_price_yes if live_price_yes is not None else 0.0
        p_no = live_price_no if live_price_no is not None else 0.0
        hyper_buy_yes = (yes_shares < no_shares and yes_avg > 0 and p_yes < yes_avg)
        hyper_buy_no = (no_shares < yes_shares and no_avg > 0 and p_no < no_avg)
        
        current_set_price = (p_yes + p_no) if (p_yes and p_no) else 0.0
        # Dynamic Liquidity Reserve: Needed_USD and RESERVE_LOCK (Pathfinder blocked on heavy when cash < Threshold)
        light_ask_status = p_yes if yes_shares < no_shares else p_no
        if light_ask_status <= 0:
            light_ask_status = 0.5
        reserve_needed_usd = abs(yes_shares - no_shares) * light_ask_status
        threshold_reserve_status = reserve_needed_usd + 30.0
        if self.simulation_mode:
            with self.inventory_lock:
                cash_status = float(self.virtual_capital)
        else:
            cash_status = self.get_cached_balance()
            cash_status = cash_status if cash_status is not None else 0.0
        reserve_lock_status = cash_status < threshold_reserve_status
        # Total Recovery display: RECOVERY_COST = current cost to rebalance; SURPLUS = cash - Safety_Threshold
        recovery_cost_status = reserve_needed_usd
        safety_limit_status = recovery_cost_status + 30.0
        surplus_status = cash_status - safety_limit_status
        avg_count = getattr(self, "avg_down_counter", 0)
        burst_1s = self._get_burst_volume_1s()
        liquidity_pause = burst_1s >= self.BURST_VOLUME_LIMIT_USD_PER_SEC
        
        # Trend-Navigator MODE: Pathfinding (avg-down) vs Rebalancing (light side)
        pathfinding = (yes_avg > 0 and p_yes < yes_avg) or (no_avg > 0 and p_no < no_avg)
        # Zero-Tolerance: if SURPLUS < 0 -> MODE: Wait, STATUS: LIQUIDITY_DEFICIT (no trade allowed)
        surplus_blocked = surplus_status < 0
        # Check goal met status: volume > $100, set_cost < 0.993, skew < 0.5%
        status_set_cost = yes_avg + no_avg
        goal_met_standby = self._goal_met or (
            hasattr(self, 'current_market_volume') and self.current_market_volume > GOAL_MET_VOLUME_USD
            and current_skew < GOAL_MET_SKEW_MAX
            and 0 < status_set_cost < GOAL_MET_SET_COST_MAX
        )
        heavy_pathfinder_blocked = reserve_lock_status and pathfinding and ((yes_shares > no_shares and p_yes < yes_avg) or (no_shares > yes_shares and p_no < no_avg))
        parity_risk_blocked = pathfinding and surplus_status < 3.5 and ((yes_shares > no_shares and p_yes < yes_avg) or (no_shares > yes_shares and p_no < no_avg))
        if current_phase == "SATURATED":
            status = "Saturated (Wait Mode)"
            mode = "Wait"
        elif surplus_blocked:
            status = "LIQUIDITY_DEFICIT"
            mode = "Wait"
        elif goal_met_standby:
            current_volume = self.current_market_volume if hasattr(self, 'current_market_volume') else 0.0
            status = f"GOAL MET (Vol=${current_volume:.0f}, SetCost=${status_set_cost:.4f}, Skew={current_skew:.2f}%)"
            mode = "Wait"
        elif liquidity_pause:
            status = "LIQUIDITY_PAUSE"
            mode = "Wait"
        elif heavy_pathfinder_blocked or parity_risk_blocked:
            status = "RESERVE_LOCK"
            mode = "Wait"
        elif hyper_buy_yes:
            status = "Hyper-Buy YES"
            mode = "Pathfinding"
        elif hyper_buy_no:
            status = "Hyper-Buy NO"
            mode = "Pathfinding"
        elif pathfinding:
            status = "Avg-Down (Pathfinder)"
            mode = "Pathfinding"
        elif current_skew >= 50.0 or current_skew >= max_skew_limit_display:
            status = f"REBALANCING (Light: {small_for_status})"
            mode = "Rebalancing"
        elif current_phase == "REBALANCE_ONLY":
            status = "Rebalancing"
            mode = "Rebalancing"
        elif current_phase == "INITIAL":
            status = "Initial Entry ($20 Cap)"
            mode = "Active"
        else:
            status = "Active"
            mode = "Active"
        
        market_slug = self.current_slug or self.current_market.get("slug", "N/A") if self.current_market else "N/A"
        mode_label = "[VIRTUAL]" if self.simulation_mode else "[REAL]"
        
        # Use refreshed initial_capital; guard against invalid values (negative % logs)
        cap = float(self.initial_capital)
        if cap < 1.0:
            # Fallback: Use 5000.0 instead of 1000.0 (simulation mode default)
            initial_usd = max(5000.0, getattr(self, "_last_valid_initial_capital", 5000.0))
        else:
            initial_usd = cap
            self._last_valid_initial_capital = cap
        if self.simulation_mode:
            with self.inventory_lock:
                cash = float(self.virtual_capital)
            # New market (Phase INITIAL, no trades yet): used_usd = 0 until first trade
            if current_phase == "INITIAL" and yes_shares == 0.0 and no_shares == 0.0:
                used_usd = 0.0
            else:
                used_usd = initial_usd - cash
            used_pct = (used_usd / initial_usd * 100.0) if initial_usd > 0 else 0.0
        else:
            current_inventory_value, total_portfolio_value, usage_pct = self._calculate_capital_used()
            used_usd = current_inventory_value
            initial_usd = total_portfolio_value
            used_pct = usage_pct
        
        min_side_shares = min(yes_shares, no_shares)
        small_side_label = "YES" if yes_shares < no_shares else ("NO" if no_shares < yes_shares else "BAL")
        
        # AVG_YES | AVG_NO | SET_TOTAL | SKEW | RECOVERY_COST | SURPLUS | BURST_1S | AVG_COUNT | MODE | CAPITAL | STATUS
        logger.info(
            f"[STATUS] {mode_label} MARKET={market_slug} | PHASE={current_phase} | "
            f"AVG_YES: ${yes_avg:.4f} | AVG_NO: ${no_avg:.4f} | SET_TOTAL: ${set_total:.4f} | "
            f"SKEW: {current_skew:.2f}% | RECOVERY_COST: ${recovery_cost_status:.2f} | SURPLUS: ${surplus_status:.2f} | "
            f"BURST_1S: ${burst_1s:.2f}/30 | AVG_COUNT: {avg_count}/2 | TPS: {self.get_current_tps_limit():.1f} | "
            f"CurrentSetPrice: ${current_set_price:.4f} | MODE: {mode} | "
            f"CAPITAL: ${used_usd:.2f} / ${initial_usd:.2f} ({used_pct:.1f}%) | STATUS={status}"
        )
    
    def _hft_execute_liquidity_sweep(self, side: str, chunk_usd: float, current_ask: float, **kwargs) -> bool:
        """
        HFT: Execute market buy for liquidity sweep (micro-chunk $3-$10)
        
        Args:
            side: "YES" or "NO" to buy
            chunk_usd: USD amount for this micro-chunk
            current_ask: Current best ask price
            
        Returns:
            True if order placed successfully, False otherwise
        """
        # is_avg_down / is_priority_zero: bypass transition_phase (Priority Zero = Double-Win)
        is_avg_down = kwargs.get("is_avg_down", False)
        is_priority_zero = kwargs.get("is_priority_zero", False)
        if self._transition_phase and not (is_avg_down or is_priority_zero):
            return False
        
        # Thread-Safe: Lock inventory reads to prevent race conditions with trade updates
        with self.inventory_lock:
            working_inventory = self.get_working_inventory()
            working_costs = self.get_working_costs()
            yes_shares = working_inventory.get("YES", 0.0)
            no_shares = working_inventory.get("NO", 0.0)
            yes_avg = working_costs.get("YES", 0.0)
            no_avg = working_costs.get("NO", 0.0)
        
        # Buffer Bias Correction: Separate Profit Check from Order Price
        # Calculate projected_cost using RAW WebSocket current_ask (no slippage buffer)
        # Only add +0.01 slippage buffer when defining limit_price for the outgoing order
        # Precision Guard: Ensure all price calculations use Decimal for type safety
        try:
            # Type Safety: Convert current_ask to float first, then to Decimal
            current_ask_float = float(current_ask) if not isinstance(current_ask, (int, float)) else float(current_ask)
            raw_current_ask = Decimal(str(current_ask_float))
        except (ValueError, TypeError) as e:
            logger.error(f"[HFT-PRECISION] Error converting current_ask to Decimal: {e} | current_ask: {current_ask}")
            return False
        
        # Type Guard Reinforcement: Ensure current_ask_float is valid before arithmetic
        if not isinstance(current_ask_float, (int, float)) or current_ask_float <= 0:
            logger.error(f"[HFT-PRECISION] Invalid current_ask_float: {current_ask_float}")
            return False
        
        # Glitch protection: block only if price < 0.01 or > 0.99. Allow 0.99 (inclusive) for rebalancing (small_side only)
        small_side = "YES" if yes_shares < no_shares else "NO"
        is_heavy_side = (side == "YES" and yes_shares > no_shares) or (side == "NO" and no_shares > yes_shares)
        min_side_shares = min(yes_shares, no_shares)
        skew_pct = (abs(yes_shares - no_shares) / min_side_shares * 100.0) if min_side_shares > 0 else (100.0 if (yes_shares + no_shares) > 0 else 0.0)
        if current_ask_float < 0.01 or current_ask_float > 0.99:
            return False
        if current_ask_float >= 0.99 and side != small_side:
            return False  # 0.99 allowed only for rebalancing (parity priority)
        
        # Dynamic scaling: Pathfinder $3-$4; Rebalancing (light) = $6; Priority Zero = $1.
        is_avg_down = kwargs.get("is_avg_down", False)
        is_priority_zero = kwargs.get("is_priority_zero", False)
        is_forced_rebalance = kwargs.get("forced_rebalance", False)
        if is_priority_zero:
            chunk_usd = float(HFT_MIN_CHUNK_USD)  # $1.00 every message for Double-Win
        elif kwargs.get("twin_buy", False):
            chunk_usd = 3.0  # Initial set formation
        elif is_avg_down:
            chunk_usd = min(max(float(chunk_usd), 3.0), 4.0) if chunk_usd else 3.5  # Pathfinder: $3-$4 (from arb or 3.5)
        elif side == small_side:
            chunk_usd = float(HFT_MAX_CHUNK_USD)  # Rebalancing: $6.00 (light side always $6 when skew > 30%)
        else:
            chunk_usd = float(HFT_MIN_CHUNK_USD)  # Heavy side: $1.00

        # ASYMMETRIC TRADE SIZING: Cheap side gets more shares, expensive side gets fewer
        # Competitor data shows ~$12 avg for expensive (fewer shares) vs ~$3 for cheap (many shares)
        if not is_priority_zero and not kwargs.get("twin_buy", False):
            if current_ask_float < ASYM_CHEAP_PRICE_THRESHOLD:
                chunk_usd = min(chunk_usd * ASYM_CHEAP_MULTIPLIER, float(HFT_MAX_CHUNK_USD))
                logger.debug(f"[ASYM-SIZE] Cheap side ({current_ask_float:.2f} < {ASYM_CHEAP_PRICE_THRESHOLD}): chunk ${chunk_usd:.2f} (1.5x)")
            elif current_ask_float < ASYM_MID_CHEAP_THRESHOLD:
                chunk_usd = min(chunk_usd * ASYM_MID_CHEAP_MULTIPLIER, float(HFT_MAX_CHUNK_USD))
                logger.debug(f"[ASYM-SIZE] Mid-cheap ({current_ask_float:.2f} < {ASYM_MID_CHEAP_THRESHOLD}): chunk ${chunk_usd:.2f} (1.25x)")
            elif current_ask_float > ASYM_EXPENSIVE_PRICE_THRESHOLD:
                chunk_usd = max(chunk_usd * ASYM_EXPENSIVE_MULTIPLIER, float(HFT_MIN_CHUNK_USD))
                logger.debug(f"[ASYM-SIZE] Expensive ({current_ask_float:.2f} > {ASYM_EXPENSIVE_PRICE_THRESHOLD}): chunk ${chunk_usd:.2f} (0.75x)")
        
        # Profit Check: Use raw current_ask (no buffer bias)
        # CRITICAL FIX: Use Other_Side_Avg_Cost (Entry Cost), NOT market price
        # Calculate projected weighted average for the side being bought
        chunk_size_decimal = Decimal(str(chunk_usd)) / raw_current_ask
        if side == "YES":
            # Buying YES - calculate projected YES average
            if yes_shares > 0:
                projected_yes_avg = ((Decimal(str(yes_shares)) * Decimal(str(yes_avg))) + (raw_current_ask * chunk_size_decimal)) / (Decimal(str(yes_shares)) + chunk_size_decimal)
            else:
                projected_yes_avg = raw_current_ask
            
            # Golden Rule: Projected_Side_Avg + Other_Side_Avg_Cost (Entry Cost, NOT market price)
            other_side_avg_cost = Decimal(str(no_avg)) if no_shares > 0 else Decimal('0.0')
            projected_cost = projected_yes_avg + other_side_avg_cost
            # Store held_avg for later use in limit price calculation
            held_avg = no_avg if no_shares > 0 else 0.0
        else:
            # Buying NO - calculate projected NO average
            if no_shares > 0:
                projected_no_avg = ((Decimal(str(no_shares)) * Decimal(str(no_avg))) + (raw_current_ask * chunk_size_decimal)) / (Decimal(str(no_shares)) + chunk_size_decimal)
            else:
                projected_no_avg = raw_current_ask
            
            # Golden Rule: Projected_Side_Avg + Other_Side_Avg_Cost (Entry Cost, NOT market price)
            other_side_avg_cost = Decimal(str(yes_avg)) if yes_shares > 0 else Decimal('0.0')
            projected_cost = projected_no_avg + other_side_avg_cost
            # Store held_avg for later use in limit price calculation
            held_avg = yes_avg if yes_shares > 0 else 0.0
        
        # "Alsın Amk" Rule: Three scenarios - parity and cost improvement over rigid limits.
        current_total_avg = Decimal(str(yes_avg)) + Decimal(str(no_avg))
        current_side_avg = yes_avg if side == "YES" else no_avg
        is_avg_down = (current_side_avg > 0 and current_ask_float < current_side_avg)
        
        # Scenario A: Standard profit (projected set cost < 0.99)
        is_set_profitable = projected_cost < Decimal(str(HFT_PROJECTED_SET_COST_LIMIT))
        
        # Trend-Navigator Pathfinder: Average-down on ANY side (including heavy) is allowed; ignore skew. Lowers SET_TOTAL to enable rebalancing.
        
        # Scenario B: Average-down - allow if projected_set_cost <= 1.01 (tightened)
        if is_avg_down and float(projected_cost) <= 1.01:
            pass
        elif is_avg_down:
            logger.debug(f"[HFT-GUARD] Average-down blocked: projected cost {float(projected_cost):.4f} > 1.01")
            return False
        
        # Scenario C: Elastic rebalancing - small_side, skew > 10%, allow up to 1.02
        is_elastic_rebal = (side == small_side and skew_pct > 10.0 and float(projected_cost) <= 1.02)
        # Light-Side Elasticity (Scenario C): buying small_side and skew > 20%, allow up to 1.02
        is_light_elastic = (side == small_side and skew_pct > 20.0 and float(projected_cost) <= 1.02)
        # 2:1 Forced Rebalance: tighten to 1.01
        is_forced_rebal_allow = is_forced_rebalance and (side == small_side) and float(projected_cost) <= 1.01
        
        is_improvement = projected_cost < current_total_avg
        
        # Twin-Buy: initial set when total_shares==0 and current_ask + best_ask_other <= 1.01
        twin_buy = kwargs.get("twin_buy", False) and (yes_shares == 0 and no_shares == 0)
        if twin_buy:
            other_ask = float(kwargs.get("best_ask_other", 1.0))
            allow = (current_ask_float + other_ask) <= 1.01
        else:
            allow = kwargs.get("is_priority_zero", False) or is_forced_rebal_allow or is_light_elastic or ((is_set_profitable or is_improvement or is_avg_down or is_elastic_rebal) and (float(projected_cost) <= 1.01))
        if not allow:
            logger.debug(f"[HFT-GUARD] Projected cost {float(projected_cost):.4f} not in A/B/C or > 1.01 - rejecting")
            return False
        
        # Order Price: Add 0.01 slippage buffer for guaranteed fill (only for order placement)
        # Type Guard Reinforcement: Ensure raw_current_ask is valid Decimal before arithmetic
        try:
            aggressive_price = raw_current_ask + Decimal('0.01')
        except (TypeError, ValueError) as e:
            logger.error(f"[HFT-PRECISION] Error in aggressive_price calculation: {e} | raw_current_ask: {raw_current_ask}")
            return False
        
        # Calculate limit price: Use aggressive pricing, but cap at 0.99 if we have held side
        if held_avg > 0:
            # Cap at safe limit: 0.99 - held_avg
            max_price = Decimal(str(HFT_PROJECTED_SET_COST_LIMIT)) - Decimal(str(held_avg))
            limit_price = min(aggressive_price, max_price)
        else:
            # No held side (first leg) - use aggressive pricing freely
            limit_price = aggressive_price
        
        # Calculate share size with high precision (6 decimals) using dual-cap logic
        # Precision Guard: Use type-safe Decimal conversion for all calculations
        try:
            # Calculate initial size from USD amount
            initial_size_shares = Decimal(str(chunk_usd)) / Decimal(str(current_ask_float))
            initial_size_shares_float = float(initial_size_shares.quantize(Decimal('0.000001'), rounding=ROUND_DOWN))
            
            # Apply dual-cap logic: USD cap + Share cap
            size_shares = self.calculate_order_size(current_ask_float, requested_shares=initial_size_shares_float)
            
            # Determine which cap was hit for logging (THROTTLED: max 1/sec)
            max_shares_usd = HFT_MAX_CHUNK_USD / current_ask_float
            if size_shares >= HFT_MAX_SHARES:
                size_reason = f"Share Cap hit (max {HFT_MAX_SHARES} shares)"
                if initial_size_shares_float > HFT_MAX_SHARES:
                    if self.should_log('hft'):  # THROTTLED
                        logger.info(f"[SIZE] Buying {size_shares:.2f} shares ({size_reason}) instead of {initial_size_shares_float:.2f}.")
            elif size_shares >= max_shares_usd * 0.99:  # Within 1% of USD cap
                size_reason = "USD Cap hit"
                if self.should_log('hft'):  # THROTTLED
                    logger.info(f"[SIZE] Buying {size_shares:.2f} shares ({size_reason} at ${size_shares * current_ask_float:.2f}).")
            else:
                size_reason = "Normal sizing"
                logger.debug(f"[SIZE] Buying {size_shares:.2f} shares ({size_reason}).")
        except (ValueError, TypeError, ZeroDivisionError) as e:
            logger.error(f"[HFT-PRECISION] Error calculating size_shares: {e} | chunk_usd: {chunk_usd}, current_ask: {current_ask}")
            return False

        # Enforce $1.00 minimum order value (hard safety guard)
        order_value_usd = float(size_shares) * float(current_ask_float)
        if order_value_usd < 1.0:
            logger.debug(f"[MIN-VALUE] Order value too small (${order_value_usd:.2f} < $1.00), skipping.")
            return False
        
        # Burst volume limit: $30 per second sliding window (all trades including Priority Zero)
        burst_now = self._get_burst_volume_1s()
        if burst_now + order_value_usd > self.BURST_VOLUME_LIMIT_USD_PER_SEC:
            current_time_guard = time.time()
            if current_time_guard - self.last_liquidity_log_time >= 1.0:
                logger.info("[LIQUIDITY-GUARD] Burst limit reached ($30/s). Pausing execution.")
                self.last_liquidity_log_time = current_time_guard
            return False
        
        # Zero-Tolerance Capital Preservation: block ANY trade (Pathfinder, Rebalance, Priority Zero) if Post_Trade_Surplus < 0
        if self.simulation_mode:
            with self.inventory_lock:
                cash_exec = float(self.virtual_capital)
        else:
            cash_exec = self.get_cached_balance()
            cash_exec = cash_exec if cash_exec is not None else 0.0
        trade_shares = order_value_usd / current_ask_float if current_ask_float else 0.0
        projected_cash = cash_exec - order_value_usd
        if side == "YES":
            proj_yes = yes_shares + trade_shares
            proj_no = no_shares
        else:
            proj_yes = yes_shares
            proj_no = no_shares + trade_shares
        projected_gap = abs(proj_yes - proj_no)
        light_ask_after = (self.market_client.current_ask_yes if proj_yes < proj_no else self.market_client.current_ask_no) if self.market_client else 0.5
        light_ask_after = float(light_ask_after) if light_ask_after and light_ask_after > 0 else 0.5
        projected_recovery_cost = projected_gap * light_ask_after
        safety_floor = 30.0
        post_trade_surplus = projected_cash - (projected_recovery_cost + safety_floor)
        if post_trade_surplus < 0:
            t_guard = time.time()
            if t_guard - getattr(self, "last_zero_tolerance_log_time", 0) >= 1.0:
                logger.info(
                    f"[HFT-GUARD] ZERO_TOLERANCE_BLOCK: Trade denied. Post-trade surplus would be ${post_trade_surplus:.2f}. Standing by for better prices or Light Side moves."
                )
                self.last_zero_tolerance_log_time = t_guard
            return False
        
        # Twin-Buy: place both YES and NO for initial set (total_shares==0, sum <= 1.01)
        twin_buy = kwargs.get("twin_buy", False) and (yes_shares == 0 and no_shares == 0)
        if twin_buy:
            other_side = "NO" if side == "YES" else "YES"
            other_ask_float = float(kwargs.get("best_ask_other", 0.5))
            try:
                size_other = self.calculate_order_size(other_ask_float, requested_shares=float(chunk_usd) / other_ask_float)
            except (ValueError, TypeError, ZeroDivisionError):
                size_other = 0.0
            other_leg_usd = float(size_other) * other_ask_float
            if other_leg_usd < 1.0:
                logger.debug("[TWIN-BUY] Other leg order value < $1.00, skipping twin-buy")
                twin_buy = False
            elif burst_now + order_value_usd + other_leg_usd > self.BURST_VOLUME_LIMIT_USD_PER_SEC:
                current_time_guard = time.time()
                if current_time_guard - self.last_liquidity_log_time >= 1.0:
                    logger.info("[LIQUIDITY-GUARD] Burst limit would exceed on twin-buy ($30/s). Pausing execution.")
                    self.last_liquidity_log_time = current_time_guard
                return False
            else:
                # Zero-Tolerance for twin-buy: projected state after both legs
                proj_cash_twin = cash_exec - order_value_usd - other_leg_usd
                if side == "YES":
                    proj_yes_twin = yes_shares + float(size_shares)
                    proj_no_twin = no_shares + float(size_other)
                else:
                    proj_yes_twin = yes_shares + float(size_other)
                    proj_no_twin = no_shares + float(size_shares)
                proj_gap_twin = abs(proj_yes_twin - proj_no_twin)
                light_ask_twin = (self.market_client.current_ask_yes if proj_yes_twin < proj_no_twin else self.market_client.current_ask_no) if self.market_client else 0.5
                light_ask_twin = float(light_ask_twin) if light_ask_twin and light_ask_twin > 0 else 0.5
                proj_recovery_twin = proj_gap_twin * light_ask_twin
                surplus_twin = proj_cash_twin - (proj_recovery_twin + 30.0)
                if surplus_twin < 0:
                    t_guard = time.time()
                    if t_guard - getattr(self, "last_zero_tolerance_log_time", 0) >= 1.0:
                        logger.info(
                            f"[HFT-GUARD] ZERO_TOLERANCE_BLOCK: Trade denied. Post-trade surplus would be ${surplus_twin:.2f}. Standing by for better prices or Light Side moves."
                        )
                        self.last_zero_tolerance_log_time = t_guard
                    return False
                self._virtual_execute_trade(side, current_ask_float, float(size_shares))
                self._virtual_execute_trade(other_side, other_ask_float, float(size_other))
                self._record_burst_volume(order_value_usd)
                self._record_burst_volume(other_leg_usd)
                if self.simulation_mode:
                    # Simulation safety: reset in-flight immediately after virtual state update for 1.0+ trades/sec
                    self.hft_is_order_in_flight = False
                    logger.info(f"[TWIN-BUY] Initial set: YES + NO @ {current_ask_float:.4f} + {other_ask_float:.4f} = {current_ask_float + other_ask_float:.4f}")
                    return True
                token_id = self.yes_token_id if side == "YES" else self.no_token_id
                token_id_other = self.no_token_id if side == "YES" else self.yes_token_id
                if not token_id or not token_id_other:
                    logger.error("[HFT] Token ID not available for twin-buy")
                    return False
                if self.hft_is_order_in_flight:
                    return False
                self.hft_is_order_in_flight = True
                try:
                    limit_other = min(Decimal(str(other_ask_float)) + Decimal('0.01'), Decimal('0.99'))
                    r1 = self.market_client.place_market_order_hft(token_id, "BUY", size_shares, limit_price=float(limit_price))
                    r2 = self.market_client.place_market_order_hft(token_id_other, "BUY", size_other, limit_price=float(limit_other))
                    if r1 and r1.get("filled_size"):
                        self._hft_update_inventory_on_match(side, r1.get("filled_price", current_ask_float), r1.get("filled_size", 0))
                    if r2 and r2.get("filled_size"):
                        self._hft_update_inventory_on_match(other_side, r2.get("filled_price", other_ask_float), r2.get("filled_size", 0))
                    logger.info(f"[TWIN-BUY] Initial set: YES + NO @ {current_ask_float:.4f} + {other_ask_float:.4f}")
                    return bool(r1 or r2)
                except Exception as e:
                    logger.error(f"[HFT] Twin-buy error: {e}", exc_info=True)
                    return False
                finally:
                    self.hft_is_order_in_flight = False
        
        # Simulation integrity: update virtual_inventory and virtual_capital synchronously so the next WebSocket message sees correct state (no ghost orders)
        self._virtual_execute_trade(side, current_ask_float, float(size_shares))
        self._record_burst_volume(order_value_usd)
        
        # Simulation mode: reset in-flight immediately after virtual state update (1.0+ trades/sec)
        if self.simulation_mode:
            self.hft_is_order_in_flight = False
            return True
        
        # Get token ID
        token_id = self.yes_token_id if side == "YES" else self.no_token_id
        if not token_id:
            logger.error(f"[HFT] Token ID not available for {side}")
            return False
        
        # In-Flight Order Tracking: Set flag before firing order
        if self.hft_is_order_in_flight:
            return False  # Already have an order in flight - skip
        
        self.hft_is_order_in_flight = True
        
        try:
            # Place market order with aggressive limit price (current_ask + 0.01, capped at 0.99)
            order_result = self.market_client.place_market_order_hft(token_id, "BUY", size_shares, limit_price=float(limit_price))
            
            if not order_result:
                return False
            
            # Partial Fill Accounting: Update inventory if filled_size > 0, regardless of status
            filled_price = order_result.get("filled_price")
            filled_size = order_result.get("filled_size", 0.0)
            order_status = order_result.get("status", "unknown")
            
            # Thread-Safe Persistence: Update inventory if any fill occurred (even partial)
            if filled_size and filled_size > 0 and filled_price:
                # Update inventory with actual partial fill data (thread-safe)
                self._hft_update_inventory_on_match(side, filled_price, filled_size)
                logger.info(f"[HFT-PARTIAL] Updated inventory with {filled_size:.6f} shares @ {filled_price:.4f} (status: {order_status})")
            
            # Handle order status
            if order_status == "matched":
                # Fully matched - already updated inventory above
                return True
            elif order_status in ["partially_filled", "pending"]:
                # Partially filled or pending - inventory already updated, cancel remaining
                order_id = order_result.get("order_id")
                if order_id:
                    logger.info(f"[HFT-FOK] Order {order_id} partially filled - canceling remaining")
                    try:
                        self.market_client.cancel_order(order_id)
                    except Exception as cancel_error:
                        logger.error(f"[HFT-FOK] Error canceling partial order {order_id}: {cancel_error}")
                return True  # Return True because we got a partial fill
            elif order_status == "not_matched":
                # Fill-or-Kill: Order was canceled (no fill occurred)
                logger.debug(f"[HFT-FOK] Order {order_result.get('order_id')} was not matched and canceled")
                return False
            else:
                # Unknown status - log and return False
                logger.warning(f"[HFT] Unknown order status: {order_status}")
                return False
        except Exception as e:
            logger.error(f"[HFT] Error in liquidity sweep execution: {e}", exc_info=True)
            return False
        finally:
            # Always reset in-flight flag after order response (success, failure, or cancellation)
            self.hft_is_order_in_flight = False
    
    def _hft_on_websocket_price_update(self, price_data, _reset_limits=True):
        """
        HFT: Handle WebSocket price update (best_bid_ask channel)
        
        Reacts to every price change - checks for arbitrage opportunities and executes immediately
        No delays - executes instantly when price updates arrive
        
        Supports both single dictionary and list-based payloads
        """
        # One-shot rule: reset per-side trade limits once per WebSocket message (top-level only)
        if _reset_limits:
            self._hft_traded_yes_this_msg = False
            self._hft_traded_no_this_msg = False
        
        # Handle list payloads recursively (each element is one "message" for limit purposes)
        if isinstance(price_data, list):
            for item in price_data:
                if isinstance(item, dict):
                    self._hft_on_websocket_price_update(item, _reset_limits=False)
            return
        
        # Ensure price_data is a dictionary
        if not isinstance(price_data, dict):
            logger.warning(f"[HFT-WS] Unexpected price_data type: {type(price_data)}")
            return
        
        # Strict token filtering: ignore updates from old/unrelated markets
        asset_id = price_data.get("raw", {}).get("asset_id") or price_data.get("raw", {}).get("assetId")
        if asset_id is not None and self.yes_token_id and self.no_token_id:
            if asset_id not in (self.yes_token_id, self.no_token_id):
                return
        
        current_time = time.time()
        # Safety: This update is for current market tokens. Clear transition phase so next update can trade.
        had_transition = self._transition_phase
        self._transition_phase = False
        self._transition_start_time = 0.0  # RESET: New market WS connected, clear timeout timer
        # End warm-up after 5 seconds from transition start
        if getattr(self, "is_warming_up", False) and (current_time - getattr(self, "_transition_start_time", 0)) >= 5.0:
            self.is_warming_up = False

        # DUAL-SIDE WS PRICE GATE: Track which sides have received fresh prices for current market
        if asset_id is not None and self.yes_token_id and self.no_token_id:
            if asset_id == self.yes_token_id:
                self._ws_price_received["YES"] = True
            elif asset_id == self.no_token_id:
                self._ws_price_received["NO"] = True

        # Block trading until BOTH YES and NO have fresh WS prices (prevents stale price from old market)
        if not (self._ws_price_received.get("YES") and self._ws_price_received.get("NO")):
            received = [s for s, v in self._ws_price_received.items() if v]
            missing = [s for s, v in self._ws_price_received.items() if not v]
            logger.debug(f"[PRICE-GATE] Waiting for fresh prices: received={received}, missing={missing}")
            # Still update last_ws_update_time so transition timeout doesn't trigger
            self.last_ws_update_time = current_time
            return

        # WebSocket Connection: Rely on WebSocket's own connection state
        # The WebSocket connection state will handle actual disconnections

        # Update last WebSocket update time (for status logging purposes only)
        self.last_ws_update_time = current_time
        
        # In-Flight Order Tracking: Skip if order already in flight
        if self.hft_is_order_in_flight:
            return

        # Phase-Based TPS Guard: Enforce minimum interval between trades
        min_interval_s = self.get_min_trade_interval_ms() / 1000.0
        last_trade = max(self.last_order_time.get("YES", 0.0), self.last_order_time.get("NO", 0.0))
        if last_trade > 0 and (current_time - last_trade) < min_interval_s:
            return  # Too fast - skip this update

        try:
            # Enhanced Status Logging (throttled to prevent terminal spam)
            # Only log if enough time has passed since last status log
            # Note: Trade logs (order placements, fills, errors) are NOT throttled
            if current_time - self.last_status_log_time >= STATUS_LOG_INTERVAL:
                self._log_enhanced_status()
                self.last_status_log_time = current_time
            
            # Extract price data from WebSocket message
            # Use market_client's current_ask_yes/current_ask_no (updated instantly in WebSocket handler)
            # These are order book best bid/ask prices, not last trade price (critical for fast markets)
            best_ask_yes = price_data.get("best_ask_yes") or self.market_client.current_ask_yes
            best_ask_no = price_data.get("best_ask_no") or self.market_client.current_ask_no
            
            # DEBUG: Log raw WebSocket price updates to see exactly what Polymarket is sending
            raw_item = price_data.get("raw", {})
            if isinstance(raw_item, dict):
                asset_id = raw_item.get("asset_id") or raw_item.get("assetId") or ""
                price_raw = raw_item.get("price")
                if asset_id and price_raw is not None:
                    try:
                        price_float = float(price_raw)
                        token_name = "YES" if asset_id == self.yes_token_id else ("NO" if asset_id == self.no_token_id else "UNKNOWN")
                        logger.debug(f"[WS-INFLOW] Received update for Token {token_name} ({asset_id[:20]}...) -> New Price: ${price_float:.4f}")
                    except (ValueError, TypeError):
                        pass
            
            # Convert to float and validate
            try:
                best_ask_yes = float(best_ask_yes) if best_ask_yes else 0.0
                best_ask_no = float(best_ask_no) if best_ask_no else 0.0
            except (ValueError, TypeError):
                return
            
            if not best_ask_yes or not best_ask_no or best_ask_yes <= 0.0 or best_ask_no <= 0.0:
                return
            
            # Glitch protection: ONLY check allowed to skip at start - ignore outlier prices
            if best_ask_yes <= 0.01 or best_ask_yes >= 0.99 or best_ask_no <= 0.01 or best_ask_no >= 0.99:
                logger.debug("[GLITCH-GUARD] Ignoring outlier price")
                return
            
            # Continuous pressure: NO price identity check - evaluate every WebSocket message as a fresh opportunity
            self.last_processed_price_yes = best_ask_yes
            self.last_processed_price_no = best_ask_no
            
            # Require valid current_market and token IDs before any trade
            if not self.current_market or not self.yes_token_id or not self.no_token_id:
                return
            
            # Check arbitrage opportunity early; Priority Zero (Double-Win) bypasses transition/30s/throttle
            arb_opp = self._hft_check_arbitrage_opportunity(best_ask_yes, best_ask_no)
            is_avg_down = bool(arb_opp and len(arb_opp) >= 4 and arb_opp[3])
            is_priority_zero = bool(arb_opp and len(arb_opp) >= 5 and arb_opp[4])
            
            # Don't trade on first new-market update unless average-down or Priority Zero
            if had_transition and not (is_avg_down or is_priority_zero):
                return
            
            # 30s rule: stop speculative trades, but allow aggressive light-side rebalancing
            time_remaining = self.get_time_remaining_seconds()
            if time_remaining is not None and time_remaining <= LAST_30S_STOP_TRADING_SECONDS:
                skew_pct = self._hft_check_skew_tolerance()
                if skew_pct < HFT_GOAL_IMBALANCE_PCT and not (is_avg_down or is_priority_zero):
                    return  # Skew is good, no need to trade
                # Skew still needs work — allow ONLY light-side aggressive rebalance
                if skew_pct >= HFT_GOAL_IMBALANCE_PCT:
                    working = self.get_working_inventory()
                    y_s = working.get("YES", 0.0)
                    n_s = working.get("NO", 0.0)
                    light_side = "YES" if y_s < n_s else "NO"
                    light_ask = best_ask_yes if light_side == "YES" else best_ask_no
                    # Aggressive chunk: 2x normal for fast parity push
                    aggressive_chunk = float(HFT_MAX_CHUNK_USD) * LAST_30S_REBALANCE_CHUNK_MULTIPLIER
                    executed = self._hft_execute_liquidity_sweep(
                        light_side, aggressive_chunk, light_ask,
                        is_avg_down=False, is_priority_zero=False, forced_rebalance=True
                    )
                    if executed:
                        logger.info(
                            f"[LAST-30S-REBAL] Aggressive {light_side} @ {light_ask:.4f}, "
                            f"chunk=${aggressive_chunk:.1f}, skew={skew_pct:.1f}%, {time_remaining:.0f}s left"
                        )
                    return  # Don't proceed to normal trade logic
            if self.should_stop_trading(allow_rebalancing=True, best_ask_yes=best_ask_yes, best_ask_no=best_ask_no):
                return
            
            # Atomic set formation (Twin-Buy): when total_shares==0, try to buy BOTH YES and NO in same update if sum <= 1.01
            working = self.get_working_inventory()
            yes_ws = working.get("YES", 0.0)
            no_ws = working.get("NO", 0.0)
            total_shares_ws = yes_ws + no_ws
            if total_shares_ws == 0 and (best_ask_yes + best_ask_no) <= 1.01:
                executed = self._hft_execute_liquidity_sweep("YES", 3.0, best_ask_yes, twin_buy=True, best_ask_other=best_ask_no)
                if executed:
                    logger.info(f"[TWIN-BUY] Initial set placed: YES@{best_ask_yes:.4f} + NO@{best_ask_no:.4f} = {best_ask_yes + best_ask_no:.4f}")
                return
            
            if arb_opp:
                side, chunk_usd, current_ask, _is_ad, _is_p0 = arb_opp
                skew_pct = self._hft_check_skew_tolerance()
                max_skew = self._calculate_dynamic_max_skew_pct()
                working = self.get_working_inventory()
                yes_shares = working.get("YES", 0.0)
                no_shares = working.get("NO", 0.0)
                small_side = "YES" if yes_shares < no_shares else "NO"
                is_rebalance_trade = skew_pct >= max_skew and side == small_side
                phase = self._determine_current_phase()

                # FINAL PARITY LOCK: Last 90s, if skew > 10%, ONLY light-side trades allowed
                if time_remaining is not None and time_remaining <= FINAL_PARITY_LOCK_SECONDS:
                    if skew_pct > FINAL_PARITY_LOCK_SKEW_PCT and side != small_side:
                        logger.debug(
                            f"[PARITY-LOCK] Heavy-side {side} blocked: {time_remaining:.0f}s left, "
                            f"skew {skew_pct:.1f}% > {FINAL_PARITY_LOCK_SKEW_PCT}%, only {small_side} allowed"
                        )
                        return

                # Skew block: skip for average-down or Priority Zero
                if not (is_avg_down or is_priority_zero) and skew_pct > HFT_SKEW_TOLERANCE_PCT and not (phase == "INITIAL" and (yes_shares == 0.0 or no_shares == 0.0)):
                    if (side == "YES" and yes_shares > no_shares * 1.5) or \
                       (side == "NO" and no_shares > yes_shares * 1.5):
                        return
                
                # Average-down throttle: Phase-based interval per side; NO throttle for Priority Zero (Double-Win)
                if is_avg_down and not is_priority_zero:
                    avg_down_interval = self.get_min_trade_interval_ms() / 1000.0  # Phase-based
                    t = current_time
                    if side == "YES" and (t - self._last_avg_down_yes_time) < avg_down_interval:
                        return
                    if side == "NO" and (t - self._last_avg_down_no_time) < avg_down_interval:
                        return
                
                # One-shot rule: max one trade per side per WebSocket message
                if (side == "YES" and self._hft_traded_yes_this_msg) or (side == "NO" and self._hft_traded_no_this_msg):
                    return
                dynamic_rebal_thr = self.get_dynamic_forced_rebalance_threshold()
                forced_rebalance = (self.avg_down_counter >= dynamic_rebal_thr and side == small_side and not is_avg_down)
                executed = self._hft_execute_liquidity_sweep(side, chunk_usd, current_ask, is_avg_down=is_avg_down, is_priority_zero=is_priority_zero, forced_rebalance=forced_rebalance)
                if executed:
                    if is_priority_zero:
                        logger.info(f"[AVERAGE-DOWN] {side} @ {current_ask:.4f} (Hyper-Buy Double-Win)")
                        self.avg_down_counter = getattr(self, "avg_down_counter", 0) + 1
                    elif is_avg_down:
                        # Smooth average-down: update throttle; increment 3:1 counter
                        if side == "YES":
                            self._last_avg_down_yes_time = current_time
                        else:
                            self._last_avg_down_no_time = current_time
                        self.avg_down_counter = getattr(self, "avg_down_counter", 0) + 1
                        logger.info(f"[AVERAGE-DOWN] {side} @ {current_ask:.4f} (Pathfinder, count={self.avg_down_counter})")
                    elif is_rebalance_trade:
                        if self.avg_down_counter >= dynamic_rebal_thr:
                            self.avg_down_counter = 0
                            logger.info(f"[REBALANCE] {side} ({dynamic_rebal_thr}:1 forced rebalance, counter reset)")
                        else:
                            logger.info(f"[REBALANCE] {side} (light side, skew {skew_pct:.1f}%)")
                if side == "YES":
                    self._hft_traded_yes_this_msg = True
                else:
                    self._hft_traded_no_this_msg = True
                if is_rebalance_trade:
                    self.last_skew_rebalance_time = time.time()
                
                # Atomic rebalancing: if we traded one side, check if we can rebalance the other in same message
                if executed and (self._hft_traded_yes_this_msg != self._hft_traded_no_this_msg):
                    arb2 = self._hft_check_arbitrage_opportunity(best_ask_yes, best_ask_no)
                    if arb2:
                        side2, chunk2, ask2, is_ad2, _p02 = arb2
                        other_side_done = (side2 == "YES" and self._hft_traded_yes_this_msg) or (side2 == "NO" and self._hft_traded_no_this_msg)
                        if not other_side_done:
                            w2 = self.get_working_inventory()
                            y2, n2 = w2.get("YES", 0.0), w2.get("NO", 0.0)
                            small2 = "YES" if y2 < n2 else "NO"
                            if side2 == small2 and not is_ad2:  # rebalance on the other side (no throttle for rebalance)
                                exec2 = self._hft_execute_liquidity_sweep(side2, chunk2, ask2, is_avg_down=False, forced_rebalance=(self.avg_down_counter >= dynamic_rebal_thr))
                                if exec2:
                                    if self.avg_down_counter >= dynamic_rebal_thr:
                                        self.avg_down_counter = 0
                                        logger.info(f"[REBALANCE] {side2} ({dynamic_rebal_thr}:1 forced, counter reset)")
                                    else:
                                        logger.info(f"[REBALANCE] {side2} (atomic, light side, skew {self._hft_check_skew_tolerance():.1f}%)")
                                if side2 == "YES":
                                    self._hft_traded_yes_this_msg = True
                                else:
                                    self._hft_traded_no_this_msg = True
                                self.last_skew_rebalance_time = time.time()
            
        except Exception as e:
            logger.error(f"[HFT-WS] Error processing price update: {e}", exc_info=True)
    
    def _hft_on_websocket_disconnect(self):
        """
        HFT Safety Guard: Called when WebSocket disconnects or errors out
        Instead of killing the bot, enter Discovery Mode to find new market.
        During transition warm-up or intentional T-15s closure: silent recovery.
        """
        # Intentional T-15s closure: we close WS for settlement; don't trigger full shutdown
        if getattr(self, "_transition_phase", False):
            logger.info("[TRANSITION] Disconnect during transition (T-15s settlement prep). Main loop continues.")
            self.hft_is_order_in_flight = False
            return
        # Transition warm-up: connection blip during first 5s = silent recovery
        if getattr(self, "is_warming_up", False):
            logger.info("[TRANSITION] Connection blip during warm-up. Attempting silent recovery...")
            self.hft_is_order_in_flight = False
            return

        logger.warning("[HFT-SAFETY] WebSocket disconnected! Entering Discovery Mode (bot continues running)...")

        # CRITICAL: Execute settlement if shares exist before losing price feed
        if self.simulation_mode and not getattr(self, "settlement_executed", False):
            with self.inventory_lock:
                unsettled_yes = self.virtual_inventory.get("YES", 0.0)
                unsettled_no = self.virtual_inventory.get("NO", 0.0)

            if unsettled_yes > 0 or unsettled_no > 0:
                logger.warning(
                    f"[DISCONNECT-SETTLEMENT] Shares found at disconnect! "
                    f"YES={unsettled_yes:.2f}, NO={unsettled_no:.2f}. Executing settlement..."
                )
                try:
                    self._execute_virtual_settlement(use_last_known=True)
                    self.settlement_executed = True
                    logger.info(f"[DISCONNECT-SETTLEMENT] Completed. New Capital: ${self.virtual_capital:.2f}")
                except Exception as e:
                    logger.error(f"[DISCONNECT-SETTLEMENT] Error: {e}", exc_info=True)

        # WebSocket Reconnection Guard: Reset in-flight flag to prevent stuck state
        self.hft_is_order_in_flight = False

        # Enter Discovery Mode instead of killing the bot
        self.current_market = None
        self.last_scan_time = time.time()

        # Cancel all open orders to prevent execution without price feed
        try:
            if self.yes_token_id and self.no_token_id:
                canceled = self.market_client.cancel_all_orders([self.yes_token_id, self.no_token_id])
                logger.warning(f"[HFT-SAFETY] Canceled {canceled} open orders - no price feed available")
        except Exception as e:
            logger.error(f"[HFT-SAFETY] Error canceling orders during disconnect: {e}")

        logger.info("[HFT-SAFETY] Discovery Mode active - will scan for new market in 30s...")
    
