"""
Main execution loop for the Inventory-Aware Market Maker Bot
Implements "Legging-In" Golden Rule Strategy
"""
import logging
import time
import sys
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
        
        # Average entry costs
        self.entry_costs = {
            "YES": 0.0,
            "NO": 0.0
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
        
        if not self.yes_token_id or not self.no_token_id:
            logger.error("Market missing token IDs")
            return False
        
        logger.info(f"Market setup complete:")
        logger.info(f"  Market ID: {self.market_id}")
        logger.info(f"  Condition ID: {self.condition_id}")
        logger.info(f"  YES Token: {self.yes_token_id}")
        logger.info(f"  NO Token: {self.no_token_id}")
        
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
        Hard stop: Verify Price_YES + Price_NO < 1.00
        
        Returns:
            True if safe to trade, False otherwise
        """
        price_sum = price_YES + price_NO
        if price_sum >= 1.00:
            logger.warning(f"Golden Rule violation: Sum {price_sum:.4f} >= 1.00")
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
        
        # Final verification: Ensure sum <= 0.99 (with 2-decimal precision)
        price_sum = round(limit_price_YES + limit_price_NO, 2)
        if price_sum > 0.99:
            logger.warning(
                f"[MAKER] Price sum exceeds 0.99: {limit_price_YES:.2f} + {limit_price_NO:.2f} = {price_sum:.2f}"
            )
            return None
        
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
        
        logger.info(f"Placing {side} order: {size:.2f} shares at {final_price:.2f}")
        
        result = self.market_client.place_limit_order(
            token_id,
            "BUY",
            final_price,
            size
        )
        
        if result:
            # CRITICAL: Extract order ID from response (py-clob-client format)
            # Try multiple possible keys and formats
            order_id = None
            if isinstance(result, dict):
                order_id = (
                    result.get("orderID") or 
                    result.get("order_id") or 
                    result.get("id") or 
                    result.get("hash") or
                    result.get("orderHash")
                )
            elif isinstance(result, str):
                order_id = result
            else:
                # If response is not dict/str, try to convert or use string representation
                order_id = str(result) if result else None
            
            if not order_id:
                order_id = "Unknown"
                logger.warning(f"Could not extract order ID from response: {result}")
            
            # CRITICAL: DO NOT manually update inventory (removed: self.inventory[side] += size)
            # Inventory will be synced from real API data in next cycle via sync_real_inventory()
            # Only update entry cost if we don't have one yet (for rebalancing calculations)
            if self.entry_costs[side] <= 0:
                self.entry_costs[side] = final_price
            
            # Track active order
            self.active_orders[side] = {
                "order_id": order_id,
                "timestamp": time.time(),
                "token_id": token_id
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
        
        Args:
            target_bid_YES: Target bid price for YES token (2-decimal precision)
            target_bid_NO: Target bid price for NO token (2-decimal precision)
            expensive_side: "YES" or "NO" (the higher-priced side)
            
        Returns:
            True if at least one order placed, False otherwise
        """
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
        The next order's price must be calculated using Actual Entry Cost of already held shares
        to ensure final set cost is < 1.00
        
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
        # CRITICAL: Use real inventory (already synced from API in execute_trading_cycle)
        yes_shares = self.inventory["YES"]
        no_shares = self.inventory["NO"]
        
        # Calculate real imbalance with 2-decimal precision
        real_imbalance = round(abs(yes_shares - no_shares), 2)
        
        # Check if rebalancing is needed (2-decimal check)
        if real_imbalance <= MAX_IMBALANCE_SHARES:
            logger.debug(f"[INVENTORY] Balanced (imbalance: {real_imbalance:.2f} <= {MAX_IMBALANCE_SHARES})")
            return False
        
        imbalance = real_imbalance
        
        # Calculate weighted average entry cost for held shares
        yes_entry_cost = self.entry_costs["YES"] if self.entry_costs["YES"] > 0 and yes_shares > 0 else 0.0
        no_entry_cost = self.entry_costs["NO"] if self.entry_costs["NO"] > 0 and no_shares > 0 else 0.0
        
        # Determine which side needs rebalancing
        if yes_shares > no_shares + MAX_IMBALANCE_SHARES:
            # We have too many YES - need to buy NO to balance
            # Calculate max price for NO using actual entry cost of YES (with 2-decimal precision)
            if yes_entry_cost > 0:
                max_price_NO = round(0.99 - yes_entry_cost, 2)
            else:
                # No YES entry cost yet, use limit price
                max_price_NO = limit_price_NO
            
            # Use the lower of limit price or max price (safety), rounded to 2 decimals
            limit_price_NO = round(min(limit_price_NO, max_price_NO), 2)
            
            # Safety check: Never buy if sum exceeds 1.00 (with 2-decimal precision)
            if yes_entry_cost > 0:
                total_cost = round(yes_entry_cost + limit_price_NO, 2)
                if total_cost >= 1.00:
                    logger.warning(
                        f"[INVENTORY] Rebalancing blocked: YES cost {yes_entry_cost:.2f} + "
                        f"NO price {limit_price_NO:.2f} = {total_cost:.2f} >= 1.00"
                    )
                    return False
            
            # Calculate order size to bring closer to balance
            target_shares = yes_shares  # Aim to match YES shares
            needed_shares = target_shares - no_shares
            
            # CRITICAL: Use calculate_rebalancing_size to ensure platform minimums
            # This may overshoot needed_shares, but that's acceptable (ping-pong effect handled in next cycle)
            order_size_shares = self.calculate_rebalancing_size(needed_shares, limit_price_NO)
            
            # Check for active orders (order locking)
            if self.has_active_order_for_side("NO"):
                logger.info("[INVENTORY] Active order exists for NO - skipping to avoid stacking")
                return False
            
            logger.info(
                f"[INVENTORY] Balancing shares... Need {needed_shares:.2f} more of NO | "
                f"Current: {yes_shares:.2f} YES @ {yes_entry_cost:.2f} vs {no_shares:.2f} NO | "
                f"Buying NO at {limit_price_NO:.2f} ({order_size_shares:.2f} shares)"
            )
            
            result = self._place_single_order(
                self.no_token_id,
                "NO",
                limit_price_NO,
                order_size_shares
            )
            
            if result:
                total_cost = round(yes_entry_cost + limit_price_NO, 2)
                logger.info(
                    f"[INVENTORY] Rebalancing: {yes_shares:.2f} YES @ {yes_entry_cost:.2f} vs "
                    f"{no_shares + order_size_shares:.2f} NO @ {limit_price_NO:.2f} | "
                    f"Total Cost: {total_cost:.2f}"
                )
                return True
            return False
            
        elif no_shares > yes_shares + MAX_IMBALANCE_SHARES:
            # We have too many NO - need to buy YES to balance
            # Calculate max price for YES using actual entry cost of NO (with 2-decimal precision)
            if no_entry_cost > 0:
                max_price_YES = round(0.99 - no_entry_cost, 2)
            else:
                # No NO entry cost yet, use limit price
                max_price_YES = limit_price_YES
            
            # Use the lower of limit price or max price (safety), rounded to 2 decimals
            limit_price_YES = round(min(limit_price_YES, max_price_YES), 2)
            
            # Safety check: Never buy if sum exceeds 1.00 (with 2-decimal precision)
            if no_entry_cost > 0:
                total_cost = round(no_entry_cost + limit_price_YES, 2)
                if total_cost >= 1.00:
                    logger.warning(
                        f"[INVENTORY] Rebalancing blocked: NO cost {no_entry_cost:.2f} + "
                        f"YES price {limit_price_YES:.2f} = {total_cost:.2f} >= 1.00"
                    )
                    return False
            
            # Calculate order size to bring closer to balance
            target_shares = no_shares  # Aim to match NO shares
            needed_shares = target_shares - yes_shares
            
            # CRITICAL: Use calculate_rebalancing_size to ensure platform minimums
            # This may overshoot needed_shares, but that's acceptable (ping-pong effect handled in next cycle)
            order_size_shares = self.calculate_rebalancing_size(needed_shares, limit_price_YES)
            
            # Check for active orders (order locking)
            if self.has_active_order_for_side("YES"):
                logger.info("[INVENTORY] Active order exists for YES - skipping to avoid stacking")
                return False
            
            logger.info(
                f"[INVENTORY] Balancing shares... Need {needed_shares:.2f} more of YES | "
                f"Current: {yes_shares:.2f} YES vs {no_shares:.2f} NO @ {no_entry_cost:.2f} | "
                f"Buying YES at {limit_price_YES:.2f} ({order_size_shares:.2f} shares)"
            )
            
            result = self._place_single_order(
                self.yes_token_id,
                "YES",
                limit_price_YES,
                order_size_shares
            )
            
            if result:
                # Note: Inventory will be synced from API in next cycle (not manually updated)
                total_cost = round(no_entry_cost + limit_price_YES, 2)
                logger.info(
                    f"[INVENTORY] Rebalancing order placed: Buying {order_size_shares:.2f} YES @ {limit_price_YES:.2f} | "
                    f"Current: {yes_shares:.2f} YES vs {no_shares:.2f} NO @ {no_entry_cost:.2f} | "
                    f"Total Cost: {total_cost:.2f}"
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
            
            # Log sync status
            if abs(old_yes - real_yes_inventory) > 0.01 or abs(old_no - real_no_inventory) > 0.01:
                logger.info(
                    f"[SYNC] Real Wallet Status -> YES: {real_yes_balance:.2f} (+{pending_yes:.2f} pending) = {real_yes_inventory:.2f} | "
                    f"NO: {real_no_balance:.2f} (+{pending_no:.2f} pending) = {real_no_inventory:.2f} | "
                    f"Imbalance: {real_imbalance:.2f}"
                )
                if abs(old_yes - real_yes_inventory) > 0.01:
                    logger.warning(
                        f"[SYNC] YES inventory mismatch: Was {old_yes:.2f}, Now {real_yes_inventory:.2f} "
                        f"(Diff: {real_yes_inventory - old_yes:.2f})"
                    )
                if abs(old_no - real_no_inventory) > 0.01:
                    logger.warning(
                        f"[SYNC] NO inventory mismatch: Was {old_no:.2f}, Now {real_no_inventory:.2f} "
                        f"(Diff: {real_no_inventory - old_no:.2f})"
                    )
            else:
                logger.debug(
                    f"[SYNC] Real Wallet Status -> YES: {real_yes_inventory:.2f} | NO: {real_no_inventory:.2f} | "
                    f"Imbalance: {real_imbalance:.2f}"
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
            logger.info(
                f"[Pulse] YES Bid: {best_bid_YES:.4f} Ask: {best_ask_YES:.4f} | "
                f"NO Bid: {best_bid_NO:.4f} Ask: {best_ask_NO:.4f} | "
                f"Spread: YES={yes_spread:.4f} NO={no_spread:.4f}"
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
                            f"(Current Sum: {price_sum:.2f} >= 1.00)..."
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
                            logger.info(
                                f"[Pulse] YES Bid: {best_bid_YES:.4f} Ask: {best_ask_YES:.4f} | "
                                f"NO Bid: {best_bid_NO:.4f} Ask: {best_ask_NO:.4f} | "
                                f"Sum (Ask): {price_sum:.4f} | Status: {'Safe' if price_sum < 0.99 else 'Unsafe'}"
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
