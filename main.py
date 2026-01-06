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
        - Between $1 and $6 USD
        - At least 5 shares (Polymarket minimum)
        
        Returns:
            Order size in shares
        """
        import random
        
        # Random order size in USD
        order_size_usd = random.uniform(MIN_ORDER_SIZE_USD, MAX_ORDER_SIZE_USD)
        order_size_shares = order_size_usd / price
        
        # Ensure minimum 5 shares
        if order_size_shares < MIN_SHARES:
            order_size_shares = MIN_SHARES
            # Recalculate USD value
            order_size_usd = order_size_shares * price
            logger.debug(f"Adjusted order size to meet minimum: {order_size_shares:.2f} shares (${order_size_usd:.2f})")
        
        return order_size_shares
    
    
    def calculate_limit_prices(self, best_ask_YES: float, best_ask_NO: float) -> Tuple[float, float]:
        """
        Calculate limit prices using the Golden Rule (based on Best Ask prices)
        
        The Shift: Calculate using Best Ask prices (actual cost to buy)
        Target Sum: 0.99 (1% profit margin)
        - If Best_Ask_YES + Best_Ask_NO < 0.99, we can instantly market buy and lock profit
        - limit_price_YES = best_ask_YES (or slightly below for limit order)
        - limit_price_NO = 0.99 - best_ask_YES (or slightly below for limit order)
        
        Args:
            best_ask_YES: Best ask price for YES token (lowest seller)
            best_ask_NO: Best ask price for NO token (lowest seller)
            
        Returns:
            Tuple of (limit_price_YES, limit_price_NO)
        """
        # Use Best Ask prices (actual cost to buy)
        limit_price_YES = best_ask_YES
        limit_price_NO = 0.99 - best_ask_YES
        
        return (limit_price_YES, limit_price_NO)
    
    def _place_single_order(self, side: str, token_id: str, price: float) -> bool:
        """
        Place a single order for a specific side (internal helper)
        Respects order locking - only places if no active order exists
        
        Args:
            side: "YES" or "NO"
            token_id: Token ID for the order
            price: Limit price
            
        Returns:
            True if order placed, False otherwise
        """
        # Check order lock
        if self.has_active_order_for_side(side):
            logger.debug(f"Order lock active for {side} - skipping new order")
            return False
        
        # Calculate order size
        order_size_shares = self.calculate_order_size(price)
        
        logger.info(f"Placing {side} order: {order_size_shares:.2f} shares at {price:.4f}")
        
        result = self.market_client.place_limit_order(
            token_id,
            "BUY",
            price,
            order_size_shares
        )
        
        if result:
            order_id = result.get("order_id") or result.get("id") or result.get("orderId") or "Unknown"
            
            # Update inventory and entry cost
            self.inventory[side] += order_size_shares
            self.entry_costs[side] = price
            
            # Track active order
            self.active_orders[side] = {
                "order_id": order_id,
                "timestamp": time.time(),
                "token_id": token_id
            }
            
            logger.info(f"✓ Order placed: {side} {order_size_shares:.2f} shares at {price:.4f} | Order ID: {order_id}")
            return True
        else:
            logger.error(f"✗ Order failed: {side}")
            return False
    
    def place_balanced_entry(self, limit_price_YES: float, limit_price_NO: float) -> bool:
        """
        Place balanced entry when inventory is 0-0
        Aim to place limit orders on BOTH sides, prioritizing higher-priced side first
        
        Args:
            limit_price_YES: Limit price for YES token
            limit_price_NO: Limit price for NO token
            
        Returns:
            True if at least one order placed, False otherwise
        """
        # Determine which side is higher priced (prioritize this one)
        if limit_price_YES >= limit_price_NO:
            first_side = "YES"
            first_token_id = self.yes_token_id
            first_price = limit_price_YES
            second_side = "NO"
            second_token_id = self.no_token_id
            second_price = limit_price_NO
        else:
            first_side = "NO"
            first_token_id = self.no_token_id
            first_price = limit_price_NO
            second_side = "YES"
            second_token_id = self.yes_token_id
            second_price = limit_price_YES
        
        # Place first order (higher-priced side)
        first_order_size = self.calculate_order_size(first_price)
        logger.info(f"Balanced Entry: Placing limit buy for {first_side} at {first_price:.4f} ({first_order_size:.2f} shares)")
        
        result1 = self.market_client.place_limit_order(
            first_token_id,
            "BUY",
            first_price,
            first_order_size
        )
        
        success = False
        if result1:
            order_id = result1.get("order_id") or result1.get("id") or result1.get("orderId") or "Unknown"
            self.inventory[first_side] += first_order_size
            self.entry_costs[first_side] = first_price
            logger.info(f"✓ Order placed: {first_side} {first_order_size:.2f} shares at {first_price:.4f} | Order ID: {order_id}")
            success = True
        
        # Try to place second order (lower-priced side) for better balance
        # Small delay to avoid order stacking
        time.sleep(1)
        
        second_order_size = self.calculate_order_size(second_price)
        logger.info(f"Balanced Entry: Placing limit buy for {second_side} at {second_price:.4f} ({second_order_size:.2f} shares)")
        
        result2 = self.market_client.place_limit_order(
            second_token_id,
            "BUY",
            second_price,
            second_order_size
        )
        
        if result2:
            order_id = result2.get("order_id") or result2.get("id") or result2.get("orderId") or "Unknown"
            self.inventory[second_side] += second_order_size
            self.entry_costs[second_side] = second_price
            logger.info(f"✓ Order placed: {second_side} {second_order_size:.2f} shares at {second_price:.4f} | Order ID: {order_id}")
            success = True
        
        return success
    
    def place_rebalancing_order(self, limit_price_YES: float, limit_price_NO: float) -> bool:
        """
        Place rebalancing order to maintain inventory balance
        Priority: If imbalance > 0.5 shares, focus on bringing inventory back to balance
        
        Args:
            limit_price_YES: Limit price for YES token
            limit_price_NO: Limit price for NO token
            
        Returns:
            True if order placed, False otherwise
        """
        yes_shares = self.inventory["YES"]
        no_shares = self.inventory["NO"]
        imbalance = self.get_inventory_imbalance()
        
        # Determine which side needs rebalancing
        if yes_shares > no_shares + MAX_IMBALANCE_SHARES:
            # We have too many YES - need to buy NO to balance
            entry_cost_YES = self.entry_costs["YES"] if self.entry_costs["YES"] > 0 else limit_price_YES
            max_price_NO = 0.99 - entry_cost_YES
            limit_price_NO = min(limit_price_NO, max_price_NO)
            
            # Safety check: Never buy if sum exceeds 1.00
            if entry_cost_YES + limit_price_NO >= 1.00:
                logger.warning(f"Rebalancing blocked: YES cost {entry_cost_YES:.4f} + NO price {limit_price_NO:.4f} >= 1.00")
                return False
            
            # Calculate order size to bring closer to balance
            target_shares = yes_shares  # Aim to match YES shares
            needed_shares = target_shares - no_shares
            order_size_shares = min(needed_shares, self.calculate_order_size(limit_price_NO))
            
            logger.info(
                f"Rebalancing: {yes_shares:.2f} YES vs {no_shares:.2f} NO (imbalance: {imbalance:.2f}) | "
                f"Buying NO at {limit_price_NO:.4f} ({order_size_shares:.2f} shares)"
            )
            
            result = self.market_client.place_limit_order(
                self.no_token_id,
                "BUY",
                limit_price_NO,
                order_size_shares
            )
            
            if result:
                order_id = result.get("order_id") or result.get("id") or result.get("orderId") or "Unknown"
                self.inventory["NO"] += order_size_shares
                self.entry_costs["NO"] = limit_price_NO
                
                # Track active order
                self.active_orders["NO"] = {
                    "order_id": order_id,
                    "timestamp": time.time(),
                    "token_id": self.no_token_id
                }
                
                logger.info(f"✓ Rebalancing order placed: NO {order_size_shares:.2f} shares at {limit_price_NO:.4f} | Order ID: {order_id}")
                return True
            else:
                logger.error("✗ Rebalancing order failed: NO")
                return False
        
        elif no_shares > yes_shares + MAX_IMBALANCE_SHARES:
            # We have too many NO - need to buy YES to balance
            entry_cost_NO = self.entry_costs["NO"] if self.entry_costs["NO"] > 0 else limit_price_NO
            max_price_YES = 0.99 - entry_cost_NO
            limit_price_YES = min(limit_price_YES, max_price_YES)
            
            # Safety check: Never buy if sum exceeds 1.00
            if entry_cost_NO + limit_price_YES >= 1.00:
                logger.warning(f"Rebalancing blocked: NO cost {entry_cost_NO:.4f} + YES price {limit_price_YES:.4f} >= 1.00")
                return False
            
            # Calculate order size to bring closer to balance
            target_shares = no_shares  # Aim to match NO shares
            needed_shares = target_shares - yes_shares
            order_size_shares = min(needed_shares, self.calculate_order_size(limit_price_YES))
            
            logger.info(
                f"Rebalancing: {yes_shares:.2f} YES vs {no_shares:.2f} NO (imbalance: {imbalance:.2f}) | "
                f"Buying YES at {limit_price_YES:.4f} ({order_size_shares:.2f} shares)"
            )
            
            result = self.market_client.place_limit_order(
                self.yes_token_id,
                "BUY",
                limit_price_YES,
                order_size_shares
            )
            
            if result:
                order_id = result.get("order_id") or result.get("id") or result.get("orderId") or "Unknown"
                self.inventory["YES"] += order_size_shares
                self.entry_costs["YES"] = limit_price_YES
                
                # Track active order
                self.active_orders["YES"] = {
                    "order_id": order_id,
                    "timestamp": time.time(),
                    "token_id": self.yes_token_id
                }
                
                logger.info(f"✓ Rebalancing order placed: YES {order_size_shares:.2f} shares at {limit_price_YES:.4f} | Order ID: {order_id}")
                return True
            else:
                logger.error("✗ Rebalancing order failed: YES")
                return False
        
        # Inventory is balanced (imbalance <= 0.5 shares)
        logger.debug(f"Inventory balanced: YES={yes_shares:.2f}, NO={no_shares:.2f}, imbalance={imbalance:.2f}")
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
    
    def check_and_refresh_stale_orders(self, limit_price_YES: float, limit_price_NO: float) -> bool:
        """
        Check for stale orders (> 10 seconds old) and refresh them
        Uses our own order tracking (self.active_orders) for accurate timing
        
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
                    logger.warning(f"YES order {order_id} is stale (>10s) - canceling and refreshing...")
                    self.market_client.cancel_order(order_id)
                    self.active_orders["YES"] = None  # Clear tracking
                    refreshed = True
        
        # Also check actual YES orders from API (in case tracking is out of sync)
        for order in orders_by_side["YES"]:
            order_id = order.get("order_id") or order.get("id") or order.get("orderId")
            if order_id and self.active_orders["YES"] and self.active_orders["YES"].get("order_id") != order_id:
                # Found an order we're not tracking - cancel it (orphaned order)
                logger.warning(f"Found untracked YES order {order_id} - canceling...")
                self.market_client.cancel_order(order_id)
                refreshed = True
        
        # Check NO orders using our tracking
        if self.active_orders["NO"]:
            tracked_time = self.active_orders["NO"].get("timestamp", 0)
            if (current_time - tracked_time) > self.order_timeout_seconds:
                order_id = self.active_orders["NO"].get("order_id")
                if order_id:
                    logger.warning(f"NO order {order_id} is stale (>10s) - canceling and refreshing...")
                    self.market_client.cancel_order(order_id)
                    self.active_orders["NO"] = None  # Clear tracking
                    refreshed = True
        
        # Also check actual NO orders from API (in case tracking is out of sync)
        for order in orders_by_side["NO"]:
            order_id = order.get("order_id") or order.get("id") or order.get("orderId")
            if order_id and self.active_orders["NO"] and self.active_orders["NO"].get("order_id") != order_id:
                # Found an order we're not tracking - cancel it (orphaned order)
                logger.warning(f"Found untracked NO order {order_id} - canceling...")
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
        try:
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
            
            # Step B: The Arbitrage Math - Calculate limit prices using Best Ask (actual cost)
            limit_price_YES, limit_price_NO = self.calculate_limit_prices(best_ask_YES, best_ask_NO)
            
            # Check and refresh stale orders (> 10 seconds)
            if self.check_and_refresh_stale_orders(limit_price_YES, limit_price_NO):
                # Re-fetch prices after canceling stale orders
                time.sleep(1)
                prices = self.get_market_prices()
                if prices:
                    best_bid_YES, best_ask_YES, best_bid_NO, best_ask_NO = prices
                    limit_price_YES, limit_price_NO = self.calculate_limit_prices(best_ask_YES, best_ask_NO)
                    
                    # Re-verify Golden Rule after refresh (using Best Ask prices)
                    if not self.check_golden_rule(best_ask_YES, best_ask_NO):
                        logger.warning("Golden Rule violated after order refresh - skipping trade")
                        return
            
            # FILTER 1: Extreme Price Filter (0.10 - 0.90 range)
            if not self.check_price_extreme_filter(limit_price_YES, limit_price_NO):
                return  # Skip this cycle
            
            # FILTER 2: Golden Rule Hard Stop (Sum < 1.00)
            # Use Best Ask prices for Golden Rule (actual cost to buy)
            if not self.check_golden_rule(best_ask_YES, best_ask_NO):
                return  # Skip this cycle
            
            # Calculate metrics for logging
            # Golden Rule Sum: Best_Ask_YES + Best_Ask_NO (actual cost to buy)
            price_sum = best_ask_YES + best_ask_NO
            yes_shares = self.inventory["YES"]
            no_shares = self.inventory["NO"]
            imbalance = self.get_inventory_imbalance()
            capital_util = self.get_capital_utilization()
            
            # Calculate spreads for liquidity check
            yes_spread = best_ask_YES - best_bid_YES
            no_spread = best_ask_NO - best_bid_NO
            max_spread = max(yes_spread, no_spread)
            
            # Enhanced logging every cycle - show both sides of the book
            logger.info(
                f"[Inventory] YES: {yes_shares:.2f} | NO: {no_shares:.2f} | Imbalance: {imbalance:.2f}"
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
            
            # Step C & D: Balanced Entry or Rebalancing (with order locking)
            if yes_shares < 0.01 and no_shares < 0.01:
                # Step C: Balanced Entry (inventory is 0-0)
                # Prioritize higher-priced side, but respect order locks
                if limit_price_YES >= limit_price_NO:
                    # YES is higher - try YES first if no active order
                    if not has_yes_order:
                        self._place_single_order("YES", self.yes_token_id, limit_price_YES)
                    # Then try NO if no active order
                    if not has_no_order:
                        time.sleep(1)  # Small delay between orders
                        self._place_single_order("NO", self.no_token_id, limit_price_NO)
                else:
                    # NO is higher - try NO first if no active order
                    if not has_no_order:
                        self._place_single_order("NO", self.no_token_id, limit_price_NO)
                    # Then try YES if no active order
                    if not has_yes_order:
                        time.sleep(1)  # Small delay between orders
                        self._place_single_order("YES", self.yes_token_id, limit_price_YES)
            else:
                # Step D: Rebalancing (Legging-In)
                # Only rebalance if imbalance > 0.5 shares
                if imbalance > MAX_IMBALANCE_SHARES:
                    # Determine which side needs rebalancing
                    if yes_shares > no_shares + MAX_IMBALANCE_SHARES:
                        # Need to buy NO - check order lock
                        if not has_no_order:
                            self.place_rebalancing_order(limit_price_YES, limit_price_NO)
                    elif no_shares > yes_shares + MAX_IMBALANCE_SHARES:
                        # Need to buy YES - check order lock
                        if not has_yes_order:
                            self.place_rebalancing_order(limit_price_YES, limit_price_NO)
                else:
                    logger.debug(f"Inventory balanced (imbalance: {imbalance:.2f} <= {MAX_IMBALANCE_SHARES})")
        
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
