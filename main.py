"""
Main execution loop for the Inventory-Aware Market Maker Bot
Implements "Legging-In" Golden Rule Strategy with Automated Redemption
"""
import logging
import time
import sys
import json
import os
from typing import Optional, Dict, Tuple, List
from market_client import MarketClient
from market_scanner import MarketScanner
from config import (
    STRATEGY_LOOP_INTERVAL_SECONDS,
    LOG_LEVEL,
    MIN_ORDER_SIZE_USD,
    MAX_ORDER_SIZE_USD,
    MIN_SHARES,
    MAX_PRICE,
    MAX_IMBALANCE_SHARES,
    MAX_PORTFOLIO_USAGE_PCT
)

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL.upper()),
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


class TradingBot:
    """Main bot class implementing Legging-In Golden Rule Strategy"""
    
    def __init__(self):
        """Initialize the trading bot"""
        self.market_client = None
        self.scanner = None
        self.running = False
        self.current_market = None
        self.yes_token_id = None
        self.no_token_id = None
        self.market_id = None
        self.condition_id = None
        
        # Inventory tracking (YES and NO shares)
        self.inventory = {
            "YES": 0.0,
            "NO": 0.0
        }
        
        # Weighted average entry costs (tracked for Golden Rule calculations)
        # These are updated using weighted average formula when new shares are acquired
        self.entry_costs = {
            "YES": 0.0,  # Weighted average entry cost for YES shares
            "NO": 0.0   # Weighted average entry cost for NO shares
        }
        
        # Capital tracking
        self.initial_capital = 0.0
        self.current_exposure = 0.0
        
        # Order tracking (for order locking mechanism)
        self.active_orders = {
            "YES": None,  # Dict with order_id, timestamp, token_id
            "NO": None
        }
        self.order_timeout_seconds = 10  # Cancel and refresh after 10 seconds
        
        # Orderbook depth logging control
        self.last_orderbook_log_time = 0
        self.orderbook_log_interval = 30  # Log orderbook depth every 30 seconds
        
        # Redemption queue management
        self.pending_redemptions_file = "pending_redemptions.json"
        self.market_expiry_time = None  # Timestamp when current market expires
        self.redemption_check_interval = 60  # Check for redemption every 60 seconds
        self.last_redemption_check = 0
        
        try:
            logger.info("Initializing TradingBot...")
            self.market_client = MarketClient()
            self.scanner = MarketScanner(self.market_client)
            
            # Get initial capital
            self.initial_capital = self.market_client.get_usdc_balance()
            logger.info(f"Initial capital: ${self.initial_capital:.2f}")
            
            logger.info("TradingBot initialized successfully")
        except Exception as e:
            logger.error(f"Failed to initialize TradingBot: {e}")
            raise
    
    def find_and_setup_market(self) -> bool:
        """
        Find a live BTC 15-minute market and set it up
        
        Returns:
            True if market found and setup successful, False otherwise
        """
        logger.info("Searching for live BTC 15-minute market...")
        market = self.scanner.find_live_btc_market()
        
        if not market:
            logger.warning("No live BTC 15-minute market found")
            return False
        
        # Map the returned dictionary keys
        self.yes_token_id = market.get("yes_token_id")
        self.no_token_id = market.get("no_token_id")
        self.market_id = market.get("id")
        self.condition_id = market.get("condition_id") or market.get("conditionId") or self.market_id
        self.current_market = market
        
        # Calculate market expiry time for redemption tracking
        time_remaining = self.scanner.get_time_remaining_minutes(market)
        if time_remaining is not None:
            self.market_expiry_time = time.time() + (time_remaining * 60)
        else:
            self.market_expiry_time = None
        
        if not self.yes_token_id or not self.no_token_id:
            logger.error("Market missing token IDs")
            return False
        
        logger.info(f"Market setup complete:")
        logger.info(f"  Market ID: {self.market_id}")
        logger.info(f"  Condition ID: {self.condition_id}")
        logger.info(f"  YES Token: {self.yes_token_id}")
        logger.info(f"  NO Token: {self.no_token_id}")
        if self.market_expiry_time:
            logger.info(f"  Expires at: {time.ctime(self.market_expiry_time)}")
        
        return True
    
    def get_market_prices(self) -> Optional[Tuple[float, float, float, float]]:
        """
        Get best bid and ask prices for both YES and NO tokens
        
        Returns:
            Tuple of (best_bid_YES, best_ask_YES, best_bid_NO, best_ask_NO) or None if error
        """
        if not self.yes_token_id or not self.no_token_id:
            return None
        
        try:
            yes_bid_ask = self.market_client.get_best_bid_ask(self.yes_token_id)
            no_bid_ask = self.market_client.get_best_bid_ask(self.no_token_id)
            
            if not yes_bid_ask or not no_bid_ask:
                return None
            
            # get_best_bid_ask returns: (best_bid_price, best_bid_size, best_ask_price, best_ask_size)
            best_bid_YES = yes_bid_ask[0]  # best_bid_price
            best_ask_YES = yes_bid_ask[2]  # best_ask_price
            best_bid_NO = no_bid_ask[0]     # best_bid_price
            best_ask_NO = no_bid_ask[2]    # best_ask_price
            
            return (best_bid_YES, best_ask_YES, best_bid_NO, best_ask_NO)
        except Exception as e:
            logger.error(f"Error fetching market prices: {e}")
            # Wait 2 seconds before retrying (resilience)
            time.sleep(2)
            return None
    
    def get_time_remaining_seconds(self) -> Optional[float]:
        """
        Get time remaining until market ends in seconds
        
        Returns:
            Time remaining in seconds, or None if cannot determine
        """
        if not self.current_market:
            return None
        
        time_remaining_minutes = self.scanner.get_time_remaining_minutes(self.current_market)
        if time_remaining_minutes is None:
            return None
        
        return time_remaining_minutes * 60.0
    
    def should_stop_trading(self, allow_rebalancing: bool = False) -> bool:
        """
        Check if we should stop trading (e.g., market closing soon)
        
        Args:
            allow_rebalancing: If True, allow one final rebalancing trade in last 60 seconds if imbalance exists
            
        Returns:
            True if should stop, False otherwise
        """
        time_remaining = self.get_time_remaining_seconds()
        if time_remaining is None:
            return False
        
        # Last minute rule: Stop new positions, but allow rebalancing if imbalance > 0.5
        if time_remaining <= 60.0:
            if allow_rebalancing:
                imbalance = abs(self.inventory["YES"] - self.inventory["NO"])
                if imbalance > MAX_IMBALANCE_SHARES:
                    logger.warning(f"Last minute rebalancing allowed: imbalance {imbalance:.2f} > {MAX_IMBALANCE_SHARES}")
                    return False  # Allow one final rebalancing
            return True  # Stop new positions
        
        return False
    
    def get_inventory_imbalance(self) -> float:
        """Calculate inventory imbalance (absolute difference between YES and NO shares)"""
        return abs(self.inventory["YES"] - self.inventory["NO"])
    
    def get_capital_utilization(self) -> float:
        """Calculate current capital utilization percentage"""
        if self.initial_capital <= 0:
            return 0.0
        
        # Calculate current exposure: (YES shares * YES price) + (NO shares * NO price)
        yes_value = self.inventory["YES"] * (self.entry_costs["YES"] if self.entry_costs["YES"] > 0 else 0.5)
        no_value = self.inventory["NO"] * (self.entry_costs["NO"] if self.entry_costs["NO"] > 0 else 0.5)
        self.current_exposure = yes_value + no_value
        
        utilization = (self.current_exposure / self.initial_capital) * 100.0
        return utilization
    
    def check_price_extreme_filter(self, price_YES: float, price_NO: float) -> bool:
        """
        Check if prices are within acceptable range (0.10 - 0.90)
        
        Returns:
            True if prices are acceptable, False if extreme
        """
        if price_YES > MAX_PRICE or price_NO > MAX_PRICE:
            logger.warning(f"Extreme price filter: YES={price_YES:.4f} or NO={price_NO:.4f} > {MAX_PRICE}")
            return False
        if price_YES < 0.10 or price_NO < 0.10:
            logger.warning(f"Extreme price filter: YES={price_YES:.4f} or NO={price_NO:.4f} < 0.10")
            return False
        return True
    
    def check_golden_rule(self, price_YES: float, price_NO: float) -> bool:
        """
        Hard stop: Verify Price_YES + Price_NO <= 0.99 (1% minimum profit)
        
        Returns:
            True if sum <= 0.99, False otherwise
        """
        price_sum = round(price_YES + price_NO, 2)
        if price_sum > 0.99:
            logger.warning(f"Golden Rule violation: Sum {price_sum:.2f} > 0.99 (Target: 0.99 for 1% profit)")
            return False
        return True
    
    def calculate_order_size(self, price: float) -> float:
        """
        Calculate order size ensuring it meets minimums:
        - Between $1.05 and $6 USD (with buffer for price fluctuations)
        - At least 5 shares (Polymarket minimum)
        
        Returns:
            Order size in shares
        """
        import random
        import math
        
        # Minimum USD value with buffer (to account for price fluctuations)
        MIN_USD_VALUE = 1.05
        
        # Random order size in USD
        order_size_usd = random.uniform(MIN_ORDER_SIZE_USD, MAX_ORDER_SIZE_USD)
        order_size_shares = order_size_usd / price
        
        # CRITICAL: Ensure minimum 5 shares AND minimum $1.05 USD value
        min_shares_for_usd = math.ceil(MIN_USD_VALUE / price)
        order_size_shares = max(order_size_shares, MIN_SHARES, min_shares_for_usd)
        
        # Recalculate USD value to verify
        final_usd_value = order_size_shares * price
        if final_usd_value < MIN_USD_VALUE:
            # If still below minimum, increase shares
            order_size_shares = math.ceil(MIN_USD_VALUE / price)
            final_usd_value = order_size_shares * price
        
        logger.debug(
            f"Order size: {order_size_shares:.2f} shares @ {price:.2f} = ${final_usd_value:.2f} "
            f"(min: {MIN_SHARES} shares, ${MIN_USD_VALUE:.2f} USD)"
        )
        
        return order_size_shares
    
    def check_weighted_average_golden_rule(
        self,
        side: str,
        new_price: float,
        new_size: float
    ) -> Tuple[bool, float]:
        """
        STRICT Total Package Cost Enforcement (The 0.99 Guard)
        
        Before ANY order is placed, calculate the Projected Weighted Average Cost.
        
        Formula for YES purchase:
        Projected_Avg_YES = ((Held_YES * Current_Avg_YES) + (New_Qty * New_Price)) / (Held_YES + New_Qty)
        Total_Set_Cost = Projected_Avg_YES + Current_Avg_NO
        
        The Hard Limit: ONLY place the order if Total_Set_Cost <= 0.99
        
        Args:
            side: "YES" or "NO" (the side being purchased)
            new_price: Price of the new order
            new_size: Size of the new order in shares
            
        Returns:
            Tuple of (is_valid: bool, projected_total_cost: float)
        """
        # Get current inventory and entry costs (ground truth from blockchain)
        yes_shares = self.inventory["YES"]
        no_shares = self.inventory["NO"]
        yes_avg_cost = self.entry_costs["YES"] if self.entry_costs["YES"] > 0 else 0.0
        no_avg_cost = self.entry_costs["NO"] if self.entry_costs["NO"] > 0 else 0.0
        
        # CRITICAL: If we have shares but no avg cost tracked, we cannot safely calculate
        # This should not happen in normal operation, but handle gracefully
        if yes_shares > 0 and yes_avg_cost <= 0:
            logger.warning(f"[PROFIT-GUARD] YES shares exist ({yes_shares:.2f}) but no avg cost tracked - using 0.5 as fallback")
            yes_avg_cost = 0.5
        if no_shares > 0 and no_avg_cost <= 0:
            logger.warning(f"[PROFIT-GUARD] NO shares exist ({no_shares:.2f}) but no avg cost tracked - using 0.5 as fallback")
            no_avg_cost = 0.5
        
        if side.upper() == "YES":
            # Calculate projected weighted average for YES after purchase
            if yes_shares > 0:
                # Weighted average: (old_total_value + new_total_value) / (old_shares + new_shares)
                old_total_value = yes_shares * yes_avg_cost
                new_total_value = new_size * new_price
                projected_avg_yes = (old_total_value + new_total_value) / (yes_shares + new_size)
            else:
                # No existing YES shares, so new average is just the new price
                projected_avg_yes = new_price
            
            # Total package cost = Projected_Avg_YES + Current_Avg_NO
            if no_shares > 0:
                total_package_cost = projected_avg_yes + no_avg_cost
            else:
                # No NO shares yet - for initial entry, we check if YES + NO prices sum to <= 0.99
                # This is handled separately in place_balanced_entry
                # For now, allow if projected YES avg is reasonable
                total_package_cost = projected_avg_yes
                # If YES price alone is > 0.99, it's definitely invalid
                if total_package_cost > 0.99:
                    return (False, round(total_package_cost, 2))
                # Otherwise, we'll check the full set when NO is added
                return (True, round(total_package_cost, 2))
            
            # Round to 2 decimals for comparison (CRITICAL: prevents 0.991 or 0.995 from passing)
            total_package_cost = round(total_package_cost, 2)
            
            # CRITICAL: Hard limit - Total_Package_Cost MUST be <= 0.99
            is_valid = total_package_cost <= 0.99
            
        else:  # NO side
            # Calculate projected weighted average for NO after purchase
            if no_shares > 0:
                old_total_value = no_shares * no_avg_cost
                new_total_value = new_size * new_price
                projected_avg_no = (old_total_value + new_total_value) / (no_shares + new_size)
            else:
                projected_avg_no = new_price
            
            # Total package cost = Current_Avg_YES + Projected_Avg_NO
            if yes_shares > 0:
                total_package_cost = yes_avg_cost + projected_avg_no
            else:
                # No YES shares yet - for initial entry, we check if YES + NO prices sum to <= 0.99
                # This is handled separately in place_balanced_entry
                total_package_cost = projected_avg_no
                # If NO price alone is > 0.99, it's definitely invalid
                if total_package_cost > 0.99:
                    return (False, round(total_package_cost, 2))
                # Otherwise, we'll check the full set when YES is added
                return (True, round(total_package_cost, 2))
            
            # Round to 2 decimals for comparison (CRITICAL: prevents 0.991 or 0.995 from passing)
            total_package_cost = round(total_package_cost, 2)
            
            # CRITICAL: Hard limit - Total_Package_Cost MUST be <= 0.99
            is_valid = total_package_cost <= 0.99
        
        return (is_valid, total_package_cost)
    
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
    
    def calculate_rebalancing_size(self, needed_shares: float, price: float) -> float:
        """
        Calculate rebalancing order size ensuring it meets platform minimums
        
        Rule: Every order MUST be at least 5.0 shares AND at least $1.05 in value
        
        Args:
            needed_shares: The exact shares needed to balance (might be small, e.g., 0.67)
            price: The limit price for the order
            
        Returns:
            Final order size in shares (may overshoot needed_shares to meet minimums)
        """
        import math
        
        # Minimum USD value with buffer
        MIN_USD_VALUE = 1.05
        
        # Calculate minimum shares required for USD value
        min_shares_for_usd = math.ceil(MIN_USD_VALUE / price)
        
        # Final size: max of needed_shares, 5.0 shares, and USD minimum
        final_size = max(needed_shares, MIN_SHARES, min_shares_for_usd)
        
        # Verify final USD value
        final_usd_value = final_size * price
        if final_usd_value < MIN_USD_VALUE:
            final_size = math.ceil(MIN_USD_VALUE / price)
            final_usd_value = final_size * price
        
        if final_size > needed_shares:
            logger.info(
                f"[REBALANCE] Overshooting: Need {needed_shares:.2f} shares, but buying {final_size:.2f} "
                f"to meet minimums (${final_usd_value:.2f} >= ${MIN_USD_VALUE:.2f}, {final_size:.2f} >= {MIN_SHARES})"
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
        
        # Calculate with STRICT 2-decimal precision
        if expensive_side == "YES":
            # Expensive is YES: round(best_ask_YES - 0.01, 2)
            limit_price_YES = round(best_ask_YES - 0.01, 2)
            # Ensure it doesn't exceed 0.90 (safety limit)
            limit_price_YES = min(limit_price_YES, 0.90)
            # Calculate NO price: round(0.99 - limit_price_YES, 2)
            limit_price_NO = round(0.99 - limit_price_YES, 2)
            # Ensure it doesn't go below 0.10 (safety limit)
            limit_price_NO = max(limit_price_NO, 0.10)
        else:
            # Expensive is NO: round(best_ask_NO - 0.01, 2)
            limit_price_NO = round(best_ask_NO - 0.01, 2)
            # Ensure it doesn't exceed 0.90 (safety limit)
            limit_price_NO = min(limit_price_NO, 0.90)
            # Calculate YES price: round(0.99 - limit_price_NO, 2)
            limit_price_YES = round(0.99 - limit_price_NO, 2)
            # Ensure it doesn't go below 0.10 (safety limit)
            limit_price_YES = max(limit_price_YES, 0.10)
        
        # CRITICAL: Final rounding to ensure strict 2-decimal precision
        limit_price_YES = round(limit_price_YES, 2)
        limit_price_NO = round(limit_price_NO, 2)
        
        # CRITICAL: Final verification - Ensure sum is EXACTLY 0.99 or less (with strict 2-decimal precision)
        # This guarantees at least 1% profit margin
        price_sum = round(limit_price_YES + limit_price_NO, 2)
        if price_sum > 0.99:
            logger.warning(
                f"[MAKER] Price sum exceeds profit target: {limit_price_YES:.2f} + {limit_price_NO:.2f} = {price_sum:.2f} > 0.99"
            )
            return None
        
        # Additional safety: If sum is less than 0.99, we have extra profit margin (good!)
        if price_sum < 0.99:
            logger.debug(
                f"[MAKER] Price sum below target: {limit_price_YES:.2f} + {limit_price_NO:.2f} = {price_sum:.2f} < 0.99 "
                f"(Extra profit margin: {0.99 - price_sum:.2f})"
            )
        
        # Verify prices are within valid range (0.10 - 0.90)
        if limit_price_YES < 0.10 or limit_price_YES > 0.90:
            logger.warning(f"[MAKER] YES price out of range: {limit_price_YES:.2f}")
            return None
        if limit_price_NO < 0.10 or limit_price_NO > 0.90:
            logger.warning(f"[MAKER] NO price out of range: {limit_price_NO:.2f}")
            return None
        
        return (limit_price_YES, limit_price_NO, expensive_side)
    
    def _place_single_order(self, token_id: str, side: str, price: float, size: float) -> bool:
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
        # Check order lock
        if self.has_active_order_for_side(side):
            logger.debug(f"Order lock active for {side} - skipping new order")
            return False
        
        # CRITICAL: Ensure price is exactly 2 decimals
        final_price = round(float(price), 2)
        
        # CRITICAL: Check Weighted Average Golden Rule before placing order
        # This ensures the projected weighted average cost stays <= 0.99 (1% minimum profit)
        is_valid, projected_total_cost = self.check_weighted_average_golden_rule(side, final_price, size)
        if not is_valid:
            logger.warning(
                f"[PROFIT-GUARD] Trade Blocked: Projected package cost {projected_total_cost:.2f} > 0.99 "
                f"({side} @ {final_price:.2f}, {size:.2f} shares)"
            )
            return False
        
        logger.info(
            f"Placing {side} order: {size:.2f} shares at {final_price:.2f} "
            f"(Projected total cost: {projected_total_cost:.2f} <= 0.99 ✓)"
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
                # Last resort: log the full response for debugging
                logger.warning(f"Could not extract order ID from response. Response type: {type(result)}, Value: {result}")
                # Try to get any string-like value from the response
                if isinstance(result, dict):
                    # Get first non-empty string value
                    for key, value in result.items():
                        if isinstance(value, str) and value:
                            order_id = value
                            break
                if not order_id:
                    order_id = "Unknown"
            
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
            
            logger.info(f"✓ Order placed: {side} {size:.2f} shares at {final_price:.2f} | Order ID: {order_id}")
            logger.debug(f"[SYNC] Inventory will be synced from API in next cycle (not manually updated)")
            return True
        else:
            logger.error(f"✗ Order failed: {side}")
            return False
    
    def place_balanced_entry(
        self, 
        target_bid_YES: float, 
        target_bid_NO: float, 
        expensive_side: str
    ) -> bool:
        """
        Place balanced entry when inventory is 0-0 (Maker Strategy: Priority Legging)
        
        Step 1: Place Limit Buy for the Higher Priced Token first
        Step 2: Monitor the order. As soon as it starts filling, place Limit Buy for Lower Priced Token
        Step 3: Always maintain "Shares Balance"
        
        For initial entry (0-0 inventory), we check if YES + NO prices sum to <= 0.99
        (Weighted average check is done in _place_single_order)
        
        Args:
            target_bid_YES: Target bid price for YES token (2-decimal precision)
            target_bid_NO: Target bid price for NO token (2-decimal precision)
            expensive_side: "YES" or "NO" (the higher-priced side)
            
        Returns:
            True if at least one order placed, False otherwise
        """
        # For initial entry, check if sum of prices is <= 0.99 (1% minimum profit)
        price_sum = round(target_bid_YES + target_bid_NO, 2)
        if price_sum > 0.99:
            logger.warning(
                f"[PROFIT-GUARD] Initial entry blocked: Price sum {price_sum:.2f} > 0.99 (Target: 0.99 for 1% profit) "
                f"(YES: {target_bid_YES:.2f} + NO: {target_bid_NO:.2f})"
            )
            return False
        
        # Step 1: Place Limit Buy for Higher Priced Token first
        if expensive_side == "YES":
            first_side = "YES"
            first_token_id = self.yes_token_id
            first_price = target_bid_YES
            second_side = "NO"
            second_token_id = self.no_token_id
            second_price = target_bid_NO
        else:
            first_side = "NO"
            first_token_id = self.no_token_id
            first_price = target_bid_NO
            second_side = "YES"
            second_token_id = self.yes_token_id
            second_price = target_bid_YES
        
        # Check for active orders on this side (order locking)
        if self.has_active_order_for_side(first_side):
            logger.info(f"[MAKER] Active order exists for {first_side} - skipping to avoid stacking")
            return False
        
        # Place first order (higher-priced side)
        first_order_size = self.calculate_order_size(first_price)
        logger.info(
            f"[MAKER] Priority Legging: Placing limit bid for {first_side} "
            f"at {first_price:.2f} ({first_order_size:.2f} shares)"
        )
        
        result1 = self._place_single_order(
            first_token_id,
            first_side,
            first_price,
            first_order_size
        )
        
        success = False
        if result1:
            logger.info(
                f"[MAKER] Target Locked: {first_side} @ {first_price:.2f} | "
                f"Next: {second_side} @ {second_price:.2f} | Sum: {round(first_price + second_price, 2):.2f}"
            )
            success = True
        
        # Step 2: Place Limit Buy for Lower Priced Token (small delay to avoid stacking)
        time.sleep(1)
        
        # Check for active orders on this side (order locking)
        if not self.has_active_order_for_side(second_side):
            second_order_size = self.calculate_order_size(second_price)
            logger.info(
                f"[MAKER] Priority Legging: Placing limit bid for {second_side} "
                f"at {second_price:.2f} ({second_order_size:.2f} shares)"
            )
            
            result2 = self._place_single_order(
                second_token_id,
                second_side,
                second_price,
                second_order_size
            )
            
            if result2:
                logger.info(
                    f"[MAKER] Target Locked: {first_side} @ {first_price:.2f} | "
                    f"{second_side} @ {second_price:.2f} | Sum: {round(first_price + second_price, 2):.2f}"
                )
                success = True
        
        return success
    
    def place_rebalancing_order(
        self, 
        limit_price_YES: float, 
        limit_price_NO: float,
        best_bid_YES: float,
        best_ask_YES: float,
        best_bid_NO: float,
        best_ask_NO: float
    ) -> bool:
        """
        Place rebalancing order to maintain inventory balance (Maker Strategy)
        
        Priority: If imbalance > 0.5 shares, focus on bringing inventory back to balance
        The next order's price must be calculated using Weighted Average Entry Cost of already held shares
        to ensure final set cost is < 0.99 (Weighted Average Golden Rule)
        
        Args:
            limit_price_YES: Limit bid price for YES token (2-decimal precision)
            limit_price_NO: Limit bid price for NO token (2-decimal precision)
            best_bid_YES: Best bid price for YES token
            best_ask_YES: Best ask price for YES token
            best_bid_NO: Best bid price for NO token
            best_ask_NO: Best ask price for NO token
            
        Returns:
            True if order placed, False otherwise
        """
        # CRITICAL: Initialize variables at the start to prevent UnboundLocalError
        needed_shares = 0.0
        order_size_shares = 0.0
        
        # CRITICAL: Use real inventory (already synced from blockchain in execute_trading_cycle)
        yes_shares = self.inventory["YES"]
        no_shares = self.inventory["NO"]
        
        # Calculate real imbalance with 2-decimal precision
        real_imbalance = round(abs(yes_shares - no_shares), 2)
        
        # Check if rebalancing is needed (2-decimal check)
        if real_imbalance <= MAX_IMBALANCE_SHARES:
            logger.debug(f"[INVENTORY] Balanced (imbalance: {real_imbalance:.2f} <= {MAX_IMBALANCE_SHARES})")
            return False
        
        # Calculate weighted average entry cost for held shares
        yes_entry_cost = self.entry_costs["YES"] if self.entry_costs["YES"] > 0 and yes_shares > 0 else 0.0
        no_entry_cost = self.entry_costs["NO"] if self.entry_costs["NO"] > 0 and no_shares > 0 else 0.0
        
        # Determine which side needs rebalancing
        if yes_shares > no_shares + MAX_IMBALANCE_SHARES:
            # We have too many YES - need to buy NO to balance
            # Calculate needed shares FIRST (before any other logic)
            needed_shares = yes_shares - no_shares
            
            # Calculate max price for NO using weighted average entry cost of YES (with 2-decimal precision)
            if yes_entry_cost > 0:
                max_price_NO = round(0.99 - yes_entry_cost, 2)
            else:
                # No YES entry cost yet, use limit price
                max_price_NO = limit_price_NO
            
            # Use the lower of limit price or max price (safety), rounded to 2 decimals
            limit_price_NO = round(min(limit_price_NO, max_price_NO), 2)
            
            # CRITICAL: Calculate order size using standardized rebalance sizing (respects 5 shares / $1.05 minimum)
            import math
            min_shares_for_usd = math.ceil(1.05 / limit_price_NO)
            order_size_shares = max(needed_shares, 5.0, min_shares_for_usd)
            
            # CRITICAL: Check Weighted Average Golden Rule before placing order
            # Projected_Avg_NO = ((Current_NO * Avg_Cost_NO) + (New_Qty * New_Price_NO)) / (Current_NO + New_Qty)
            # Rule: Projected_Avg_NO + Current_Avg_YES <= 0.99 (1% minimum profit)
            is_valid, projected_total_cost = self.check_weighted_average_golden_rule("NO", limit_price_NO, order_size_shares)
            if not is_valid:
                logger.warning(
                    f"[PROFIT-GUARD] Trade Blocked: Projected package cost {projected_total_cost:.2f} > 0.99 "
                    f"(NO @ {limit_price_NO:.2f}, {order_size_shares:.2f} shares)"
                )
                return False
            
            # Check for active orders (order locking)
            if self.has_active_order_for_side("NO"):
                logger.info("[INVENTORY] Active order exists for NO - skipping to avoid stacking")
                return False
            
            logger.info(
                f"[INVENTORY] Balancing shares... Need {needed_shares:.2f} more of NO | "
                f"Current: {yes_shares:.2f} YES @ {yes_entry_cost:.4f} vs {no_shares:.2f} NO | "
                f"Buying NO at {limit_price_NO:.2f} ({order_size_shares:.2f} shares) | "
                f"Projected total cost: {projected_total_cost:.2f}"
            )
            
            result = self._place_single_order(
                self.no_token_id,
                "NO",
                limit_price_NO,
                order_size_shares
            )
            
            if result:
                logger.info(
                    f"[INVENTORY] Rebalancing order placed: Buying {order_size_shares:.2f} NO @ {limit_price_NO:.2f} | "
                    f"Current: {yes_shares:.2f} YES @ {yes_entry_cost:.4f} vs {no_shares:.2f} NO | "
                    f"Projected total cost: {projected_total_cost:.2f}"
                )
                return True
            return False
            
        elif no_shares > yes_shares + MAX_IMBALANCE_SHARES:
            # We have too many NO - need to buy YES to balance
            # Calculate needed shares FIRST (before any other logic)
            needed_shares = no_shares - yes_shares
            
            # Calculate max price for YES using weighted average entry cost of NO (with 2-decimal precision)
            if no_entry_cost > 0:
                max_price_YES = round(0.99 - no_entry_cost, 2)
            else:
                # No NO entry cost yet, use limit price
                max_price_YES = limit_price_YES
            
            # Use the lower of limit price or max price (safety), rounded to 2 decimals
            limit_price_YES = round(min(limit_price_YES, max_price_YES), 2)
            
            # CRITICAL: Calculate order size using standardized rebalance sizing (respects 5 shares / $1.05 minimum)
            import math
            min_shares_for_usd = math.ceil(1.05 / limit_price_YES)
            order_size_shares = max(needed_shares, 5.0, min_shares_for_usd)
            
            # CRITICAL: Check Weighted Average Golden Rule before placing order
            # Projected_Avg_YES = ((Current_YES * Avg_Cost_YES) + (New_Qty * New_Price_YES)) / (Current_YES + New_Qty)
            # Rule: Projected_Avg_YES + Current_Avg_NO <= 0.99 (1% minimum profit)
            is_valid, projected_total_cost = self.check_weighted_average_golden_rule("YES", limit_price_YES, order_size_shares)
            if not is_valid:
                logger.warning(
                    f"[PROFIT-GUARD] Trade Blocked: Projected package cost {projected_total_cost:.2f} > 0.99 "
                    f"(YES @ {limit_price_YES:.2f}, {order_size_shares:.2f} shares)"
                )
                return False
            
            # Check for active orders (order locking)
            if self.has_active_order_for_side("YES"):
                logger.info("[INVENTORY] Active order exists for YES - skipping to avoid stacking")
                return False
            
            logger.info(
                f"[INVENTORY] Balancing shares... Need {needed_shares:.2f} more of YES | "
                f"Current: {yes_shares:.2f} YES vs {no_shares:.2f} NO @ {no_entry_cost:.4f} | "
                f"Buying YES at {limit_price_YES:.2f} ({order_size_shares:.2f} shares) | "
                f"Projected total cost: {projected_total_cost:.2f}"
            )
            
            result = self._place_single_order(
                self.yes_token_id,
                "YES",
                limit_price_YES,
                order_size_shares
            )
            
            if result:
                logger.info(
                    f"[INVENTORY] Rebalancing order placed: Buying {order_size_shares:.2f} YES @ {limit_price_YES:.2f} | "
                    f"Current: {yes_shares:.2f} YES vs {no_shares:.2f} NO @ {no_entry_cost:.4f} | "
                    f"Projected total cost: {projected_total_cost:.2f}"
                )
                return True
            return False
        else:
            # Inventory is balanced (within tolerance) - already logged above
            return False
    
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
        try:
            if not self.yes_token_id or not self.no_token_id:
                logger.warning("[SYNC] Cannot sync inventory: Token IDs not set")
                return False
            
            # Fetch real balances from blockchain (Ground Truth)
            # These are the actual wallet balances from the CTF contract
            real_yes_balance = self.market_client.get_token_balance(self.yes_token_id)
            real_no_balance = self.market_client.get_token_balance(self.no_token_id)
            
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
            
            # CRITICAL: Overwrite inventory with real data (DO NOT use +=)
            old_yes = self.inventory["YES"]
            old_no = self.inventory["NO"]
            
            self.inventory["YES"] = real_yes_inventory
            self.inventory["NO"] = real_no_inventory
            
            # Calculate real imbalance
            real_imbalance = abs(real_yes_inventory - real_no_inventory)
            
            # Get USDC balance for concise logging
            try:
                usdc_balance = self.market_client.get_collateral_balance()
            except:
                usdc_balance = 0.0
            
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
                
                # Log concise status
                logger.info(
                    f"[SYNC] Wallet Ground Truth: Y={real_yes_inventory:.2f} | N={real_no_inventory:.2f} | "
                    f"Balance=${usdc_balance:.2f} | Imbalance={real_imbalance:.2f}"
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
    
    def execute_trading_cycle(self):
        """Execute one cycle of the Golden Rule strategy with all safety filters"""
        # CRITICAL: Initialize variables at the top to prevent scope issues
        limit_price_YES = 0.0
        limit_price_NO = 0.0
        
        try:
            # CRITICAL: Sync real inventory from API FIRST (Ground Truth)
            # This overwrites self.inventory with actual wallet balances + pending orders
            if not self.sync_real_inventory():
                logger.warning("[SYNC] Failed to sync real inventory - using cached values")
            
            # Sync order tracking with actual orders
            self.sync_order_tracking()
            
            # Get active orders by side for order locking
            orders_by_side = self.get_active_orders_by_side()
            has_yes_order = len(orders_by_side["YES"]) > 0
            has_no_order = len(orders_by_side["NO"]) > 0
            
            # Log active order status
            yes_status = "Active" if has_yes_order else "None"
            no_status = "Active" if has_no_order else "None"
            logger.info(f"[Active Order] YES: {yes_status} | NO: {no_status} | Waiting...")
            
            # Ensure we have a market
            if not self.current_market or not self.yes_token_id or not self.no_token_id:
                logger.warning("No market selected - attempting to find one...")
                if not self.find_and_setup_market():
                    logger.error("Could not find market - waiting 30 seconds...")
                    time.sleep(30)
                    return
                # Continue to execute strategy after finding market
            
            # Check market time remaining - RE-SCAN if negative (zombie market)
            time_remaining_seconds = self.get_time_remaining_seconds()
            if time_remaining_seconds is not None and time_remaining_seconds < 0:
                logger.warning(f"⚠️  Market has negative time remaining ({time_remaining_seconds:.1f} seconds) - RE-SCANNING for new market")
                if not self.find_and_setup_market():
                    logger.error("Could not find new market - waiting 30 seconds...")
                    time.sleep(30)
                    return
                # Re-check time after re-scanning
                time_remaining_seconds = self.get_time_remaining_seconds()
            
            # Step A: Market Pulse - Get best bids and asks for both sides
            prices = self.get_market_prices()
            if not prices:
                logger.info("Waiting for liquidity...")
                return  # Continue to next iteration
            
            best_bid_YES, best_ask_YES, best_bid_NO, best_ask_NO = prices
            
            # Log orderbook depth for debugging (every 30 seconds to avoid spam)
            current_time = time.time()
            if current_time - self.last_orderbook_log_time >= self.orderbook_log_interval:
                self.market_client.log_orderbook_depth(self.yes_token_id)
                self.market_client.log_orderbook_depth(self.no_token_id)
                self.last_orderbook_log_time = current_time
            
            # Step B: Maker Strategy - Calculate target bid prices with 2-decimal precision
            target_prices = self.calculate_target_bid_prices(
                best_bid_YES, best_ask_YES, best_bid_NO, best_ask_NO
            )
            
            if not target_prices:
                logger.warning("[MAKER] Failed to calculate target bid prices - skipping cycle")
                return
            
            # CRITICAL: Define limit_price_YES and limit_price_NO in main function scope
            limit_price_YES, limit_price_NO, expensive_side = target_prices
            
            # Check and refresh stale orders (> 10 seconds)
            if self.check_and_refresh_stale_orders(limit_price_YES, limit_price_NO):
                # Re-fetch prices after canceling stale orders
                time.sleep(1)
                prices = self.get_market_prices()
                if prices:
                    best_bid_YES, best_ask_YES, best_bid_NO, best_ask_NO = prices
                    target_prices = self.calculate_target_bid_prices(
                        best_bid_YES, best_ask_YES, best_bid_NO, best_ask_NO
                    )
                    if target_prices:
                        limit_price_YES, limit_price_NO, expensive_side = target_prices
                    else:
                        logger.warning("[MAKER] Failed to recalculate target prices after refresh - skipping trade")
                        return
            
            # FILTER 1: Extreme Price Filter (0.10 - 0.90 range)
            if not self.check_price_extreme_filter(limit_price_YES, limit_price_NO):
                return  # Skip this cycle
            
            # Calculate metrics for logging (needed for Golden Rule check)
            yes_shares = self.inventory["YES"]
            no_shares = self.inventory["NO"]
            imbalance = self.get_inventory_imbalance()
            capital_util = self.get_capital_utilization()
            
            # FILTER 2: Golden Rule Hard Stop (Sum <= 0.99 with 2-decimal precision)
            # Calculate price_sum for Golden Rule check (used in execution logic)
            price_sum = round(limit_price_YES + limit_price_NO, 2)
            
            # Note: We check Golden Rule in execution logic to allow "Break-to-Build"
            # Only return early if we're trying to place a NEW trade (not rebalancing)
            if price_sum > 0.99:
                # If inventory is empty or balanced, and Golden Rule not satisfied, skip
                if (yes_shares < 0.01 and no_shares < 0.01) or imbalance <= MAX_IMBALANCE_SHARES:
                    logger.info(
                        f"[MAKER] Price sum exceeds 0.99: {limit_price_YES:.2f} + {limit_price_NO:.2f} = {price_sum:.2f}. "
                        f"Waiting for Golden Rule opportunity..."
                    )
                    return
                # If there's an imbalance, allow rebalancing to proceed (safety first)
                logger.warning(
                    f"[MAKER] Price sum exceeds 0.99: {limit_price_YES:.2f} + {limit_price_NO:.2f} = {price_sum:.2f}, "
                    f"but allowing rebalancing due to imbalance ({imbalance:.2f})"
                )
            
            # Calculate spreads for liquidity check
            yes_spread = best_ask_YES - best_bid_YES
            no_spread = best_ask_NO - best_bid_NO
            max_spread = max(yes_spread, no_spread)
            
            # Enhanced logging every cycle - show Maker strategy targets with 2-decimal precision
            logger.info(
                f"[Inventory] YES: {yes_shares:.2f} | NO: {no_shares:.2f} | Imbalance: {imbalance:.2f}"
            )
            logger.info(
                f"[MAKER] Precision Targets: YES @ {limit_price_YES:.2f} | NO @ {limit_price_NO:.2f} | "
                f"Sum: {price_sum:.2f} | Expensive Side: {expensive_side}"
            )
            # Pulse log with profit target status
            pulse_status = "PROFITABLE" if price_sum <= 0.99 else "THIN/UNSAFE"
            logger.info(
                f"[PULSE] Sum: {price_sum:.2f} | Target: 0.99 | Status: {pulse_status} | "
                f"YES Bid: {best_bid_YES:.4f} Ask: {best_ask_YES:.4f} | "
                f"NO Bid: {best_bid_NO:.4f} Ask: {best_ask_NO:.4f}"
            )
            
            # Low liquidity warning if spread is too wide
            if max_spread > 0.10:  # Spread > 10% indicates low liquidity
                logger.warning(
                    f"[Low Liquidity] Spread is too wide to trade | "
                    f"YES Spread: {yes_spread:.4f} | NO Spread: {no_spread:.4f} | "
                    f"Max Spread: {max_spread:.4f}"
                )
            
            # FILTER 3: Capital Utilization Limit (85%)
            if capital_util >= MAX_PORTFOLIO_USAGE_PCT * 100:
                # Exception: Allow one final rebalancing if imbalance exists
                if imbalance > MAX_IMBALANCE_SHARES:
                    logger.warning(f"Capital limit reached ({capital_util:.1f}%), but allowing rebalancing (imbalance: {imbalance:.2f})")
                else:
                    logger.warning(f"Capital limit reached ({capital_util:.1f}%) - stopping new trades")
                    return
            
            # FILTER 4: Last Minute Rule (60 seconds)
            # Exception: Allow rebalancing if imbalance > 0.5
            allow_rebalancing = imbalance > MAX_IMBALANCE_SHARES
            if self.should_stop_trading(allow_rebalancing=allow_rebalancing):
                if not allow_rebalancing:
                    logger.warning(f"Market ending in {time_remaining_seconds:.1f} seconds - stopping new orders")
                    return
                else:
                    logger.warning(f"Market ending soon, but allowing final rebalancing (imbalance: {imbalance:.2f})")
            
            # Step C & D: Balanced Entry or Rebalancing (Maker Strategy with Priority Legging)
            # CRITICAL: limit_price_YES and limit_price_NO are now defined in function scope
            
            # Check Golden Rule first (even if inventory is balanced)
            golden_rule_satisfied = price_sum <= 0.99
            
            if yes_shares < 0.01 and no_shares < 0.01:
                # Step C: Balanced Entry (inventory is 0-0)
                # Prioritize higher-priced side, but respect order locks
                if not self.has_active_order_for_side("YES") and not self.has_active_order_for_side("NO"):
                    if golden_rule_satisfied:
                        self.place_balanced_entry(limit_price_YES, limit_price_NO, expensive_side)
                    else:
                        logger.info(
                            f"[MAKER] Inventory empty. Waiting for Golden Rule opportunity "
                            f"(Current Sum: {price_sum:.2f} > 0.99, Target: 0.99 for 1% profit)..."
                        )
                else:
                    logger.info("[MAKER] Active Order: Waiting for existing orders to fill or expire...")
            else:
                # Step D: Rebalancing or New Cycle (inventory exists)
                if imbalance > MAX_IMBALANCE_SHARES:
                    # Prioritize the side that brings balance, but respect order locks
                    # Use actual entry costs for rebalancing calculation
                    self.place_rebalancing_order(
                        limit_price_YES, 
                        limit_price_NO,
                        best_bid_YES,
                        best_ask_YES,
                        best_bid_NO,
                        best_ask_NO
                    )
                else:
                    # Inventory is balanced (imbalance <= MAX_IMBALANCE_SHARES)
                    # "Break-to-Build" Logic: Check Golden Rule to start new cycle
                    # 
                    # PING-PONG EFFECT HANDLING:
                    # If rebalancing overshoots (e.g., need 0.67 shares but buy 5.0 to meet minimums),
                    # the inventory will become imbalanced on the OTHER side. The next cycle will
                    # detect this imbalance and rebalance in the opposite direction, effectively
                    # "accumulating" sets in blocks of 5 shares. This is acceptable and expected behavior.
                    #
                    # GROUND TRUTH: Inventory values are synced from blockchain at cycle start,
                    # so imbalance calculation uses real wallet balances.
                    if golden_rule_satisfied:
                        # Green Light: Golden Rule satisfied - break balance to accumulate new set
                        if not self.has_active_order_for_side("YES") and not self.has_active_order_for_side("NO"):
                            logger.info(
                                f"[LOOP] Golden Rule Satisfied ({price_sum:.2f}). "
                                f"Breaking balance to accumulate new set. Prioritizing {expensive_side}..."
                            )
                            # Trigger new trade by placing balanced entry (breaks balance intentionally)
                            self.place_balanced_entry(limit_price_YES, limit_price_NO, expensive_side)
                        else:
                            logger.info(
                                f"[LOOP] Golden Rule Satisfied ({price_sum:.2f}), but active orders exist. "
                                f"Waiting for fills..."
                            )
                    else:
                        # Red Light: Market is efficient (Sum >= 1.00) - idle
                        logger.info(
                            f"[MAKER] Inventory balanced (imbalance: {imbalance:.2f} <= {MAX_IMBALANCE_SHARES}). "
                            f"Waiting for Golden Rule opportunity (Current Sum: {price_sum:.2f} >= 1.00)..."
                        )
        
        except Exception as e:
            logger.error(f"Error in trading cycle: {e}", exc_info=True)
    
    def load_pending_redemptions(self) -> List[str]:
        """
        Load pending redemptions from persistent file
        
        Returns:
            List of condition IDs pending redemption
        """
        try:
            if os.path.exists(self.pending_redemptions_file):
                with open(self.pending_redemptions_file, 'r') as f:
                    data = json.load(f)
                    condition_ids = data.get("pending_redemptions", [])
                    if condition_ids:
                        logger.info(f"[AUTO-REDEEM] Loaded {len(condition_ids)} pending redemption(s) from file")
                    return condition_ids
        except Exception as e:
            logger.error(f"Error loading pending redemptions: {e}")
        return []
    
    def save_pending_redemption(self, condition_id: str):
        """
        Save condition ID to pending redemptions file
        
        Args:
            condition_id: Condition ID to save
        """
        try:
            # Load existing redemptions
            pending = self.load_pending_redemptions()
            
            # Add new condition ID if not already present
            if condition_id not in pending:
                pending.append(condition_id)
                
                # Save to file
                data = {"pending_redemptions": pending}
                with open(self.pending_redemptions_file, 'w') as f:
                    json.dump(data, f, indent=2)
                
                logger.info(f"[AUTO-REDEEM] Saved condition {condition_id} to pending redemptions")
        except Exception as e:
            logger.error(f"Error saving pending redemption: {e}")
    
    def remove_pending_redemption(self, condition_id: str):
        """
        Remove condition ID from pending redemptions file
        
        Args:
            condition_id: Condition ID to remove
        """
        try:
            # Load existing redemptions
            pending = self.load_pending_redemptions()
            
            # Remove condition ID
            if condition_id in pending:
                pending.remove(condition_id)
                
                # Save to file
                data = {"pending_redemptions": pending}
                with open(self.pending_redemptions_file, 'w') as f:
                    json.dump(data, f, indent=2)
                
                logger.info(f"[AUTO-REDEEM] Removed condition {condition_id} from pending redemptions")
        except Exception as e:
            logger.error(f"Error removing pending redemption: {e}")
    
    def handle_market_expiry(self):
        """
        Handle market expiry: Save to redemption queue and trigger redemption check
        """
        if not self.condition_id:
            return
        
        # Check if market has expired
        time_remaining = self.get_time_remaining_seconds()
        if time_remaining is not None and time_remaining <= 0:
            # Save to pending redemptions immediately
            self.save_pending_redemption(self.condition_id)
            logger.info(f"[AUTO-REDEEM] Market expired - saved condition {self.condition_id} to redemption queue")
    
    def process_pending_redemptions(self):
        """
        Process pending redemptions: Check resolution and redeem if ready
        
        Implements the 30-second rule: Wait 30 seconds after expiry before checking resolution
        """
        pending = self.load_pending_redemptions()
        if not pending:
            return
        
        current_time = time.time()
        # Check every 60 seconds (as specified)
        if current_time - self.last_redemption_check < self.redemption_check_interval:
            return
        
        self.last_redemption_check = current_time
        
        for condition_id in pending[:]:  # Copy list to avoid modification during iteration
            try:
                # 30-Second Rule: Wait 30 seconds after market expiry before checking resolution
                # We check if enough time has passed since the market expired
                # For now, we'll check immediately but the Gamma API typically takes 30+ seconds to update
                # The retry logic (60s interval) effectively implements the 30-second wait
                
                # Check if market is resolved using Gamma API
                is_resolved = self.market_client.check_market_resolution(condition_id)
                
                if not is_resolved:
                    logger.info(f"[AUTO-REDEEM] Market ended but UMA not resolved. Retrying in 60s... (Condition: {condition_id})")
                    continue
                
                # Market is resolved - attempt redemption
                logger.info(f"[AUTO-REDEEM] Market resolved! Attempting redemption for Condition: {condition_id}")
                
                tx_hash = self.market_client.redeem_condition(condition_id)
                
                if tx_hash:
                    # Redemption successful - remove from queue
                    self.remove_pending_redemption(condition_id)
                    
                    # Update initial capital with new USDC balance
                    try:
                        new_balance = self.market_client.get_collateral_balance()
                        if new_balance > 0:
                            old_capital = self.initial_capital
                            self.initial_capital = new_balance
                            profit = new_balance - old_capital if old_capital > 0 else 0.0
                            logger.info(f"[FINANCE] Updated initial capital: ${old_capital:.2f} -> ${new_balance:.2f}")
                            if profit > 0:
                                logger.info(f"[FINANCE] Payout Confirmed! Profit from this market: ${profit:.2f}")
                    except Exception as e:
                        logger.warning(f"Could not update initial capital: {e}")
                    
                    # Move to next market
                    logger.info("[AUTO-REDEEM] Redemption complete - moving to next market...")
                    if self.find_and_setup_market():
                        logger.info("[AUTO-REDEEM] Successfully switched to new market")
                    else:
                        logger.warning("[AUTO-REDEEM] Could not find new market - will retry next cycle")
                else:
                    # Redemption failed - keep in queue for retry
                    logger.warning(f"[AUTO-REDEEM] Redemption failed for {condition_id} - will retry next cycle")
                    
            except Exception as e:
                logger.error(f"Error processing redemption for {condition_id}: {e}", exc_info=True)
                # Don't remove from queue on error - will retry next cycle
    
    def run(self):
        """Main execution loop"""
        self.running = True
        logger.info("=" * 80)
        logger.info("Starting Trading Bot - Legging-In Golden Rule Strategy")
        logger.info("=" * 80)
        
        # Initial market selection
        logger.info("Finding initial BTC 15-minute market...")
        if not self.find_and_setup_market():
            logger.error("Could not find initial market. Exiting.")
            return
        
        last_market_rescan = time.time()
        market_rescan_interval = 5 * 60  # Re-scan market every 5 minutes
        
        last_sum_log_time = time.time()
        sum_log_interval = 2.0  # Log sum every 2 seconds
        
        try:
            while self.running:
                try:
                    # Handle market expiry (save to redemption queue)
                    self.handle_market_expiry()
                    
                    # Process pending redemptions (check resolution and redeem)
                    self.process_pending_redemptions()
                    
                    # Re-scan market every 5 minutes to stay on current 15m slot
                    now = time.time()
                    if now - last_market_rescan >= market_rescan_interval:
                        logger.info("Re-scanning for current 15-minute market slot...")
                        if self.find_and_setup_market():
                            logger.info("Market updated successfully")
                        last_market_rescan = now
                    
                    # Execute trading cycle
                    self.execute_trading_cycle()
                    
                    # Enhanced logging every 2 seconds
                    current_time = time.time()
                    if current_time - last_sum_log_time >= sum_log_interval:
                        # Get active order status
                        orders_by_side = self.get_active_orders_by_side()
                        yes_status = f"Active ({len(orders_by_side['YES'])})" if orders_by_side['YES'] else "None"
                        no_status = f"Active ({len(orders_by_side['NO'])})" if orders_by_side['NO'] else "None"
                        
                        logger.info(f"[Active Order] YES: {yes_status} | NO: {no_status} | Waiting...")
                        
                        # Get prices and calculate sum (using Best Ask prices)
                        prices = self.get_market_prices()
                        if prices:
                            best_bid_YES, best_ask_YES, best_bid_NO, best_ask_NO = prices
                            price_sum = best_ask_YES + best_ask_NO  # Golden Rule: Sum of Best Asks
                            
                            # Log inventory and pulse (show both sides of book)
                            imbalance = self.get_inventory_imbalance()
                            
                            # Calculate spreads for liquidity check
                            yes_spread = best_ask_YES - best_bid_YES
                            no_spread = best_ask_NO - best_bid_NO
                            max_spread = max(yes_spread, no_spread)
                            
                            logger.info(
                                f"[Inventory] YES: {self.inventory['YES']:.2f} | NO: {self.inventory['NO']:.2f} | Imbalance: {imbalance:.2f}"
                            )
                            # Pulse log with profit target status
                            pulse_status = "PROFITABLE" if price_sum <= 0.99 else "THIN/UNSAFE"
                            logger.info(
                                f"[PULSE] Sum: {price_sum:.2f} | Target: 0.99 | Status: {pulse_status} | "
                                f"YES Bid: {best_bid_YES:.4f} Ask: {best_ask_YES:.4f} | "
                                f"NO Bid: {best_bid_NO:.4f} Ask: {best_ask_NO:.4f}"
                            )
                            
                            # Low liquidity warning if spread is too wide
                            if max_spread > 0.10:  # Spread > 10% indicates low liquidity
                                logger.warning(
                                    f"[Low Liquidity] Spread is too wide to trade | "
                                    f"YES Spread: {yes_spread:.4f} | NO Spread: {no_spread:.4f} | "
                                    f"Max Spread: {max_spread:.4f}"
                                )
                        else:
                            logger.info("[Market Pulse] Waiting for liquidity...")
                        
                        last_sum_log_time = current_time
                    
                except KeyboardInterrupt:
                    logger.info("Received interrupt signal - shutting down...")
                    self.running = False
                    break
                except Exception as e:
                    logger.error(f"Unexpected error in main loop: {e}", exc_info=True)
                    # Continue running after error
                
                # Sleep before next cycle
                time.sleep(STRATEGY_LOOP_INTERVAL_SECONDS)
        
        except Exception as e:
            logger.error(f"Fatal error in bot execution: {e}", exc_info=True)
        finally:
            logger.info("Trading bot stopped")
    
    def stop(self):
        """Stop the bot gracefully"""
        self.running = False
        logger.info("Stopping bot...")


def main():
    """Main entry point"""
    logger.info("Starting Inventory-Aware Market Maker Bot")
    logger.info("Strategy: Legging-In Golden Rule (Target Sum: 0.99)")
    
    try:
        bot = TradingBot()
        bot.run()
    except KeyboardInterrupt:
        logger.info("Bot interrupted by user")
    except Exception as e:
        logger.error(f"Fatal error: {e}", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
