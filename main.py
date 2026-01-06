"""
Main execution loop for the Inventory-Aware Market Maker Bot
Implements "Legging-In" Golden Rule Strategy
"""
import logging
import time
import sys
from typing import Optional, Dict, Tuple
from market_client import MarketClient
from market_scanner import MarketScanner
from config import (
    STRATEGY_LOOP_INTERVAL_SECONDS,
    LOG_LEVEL,
    MIN_ORDER_SIZE_USD,
    MAX_ORDER_SIZE_USD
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
        
        try:
            logger.info("Initializing TradingBot...")
            self.market_client = MarketClient()
            self.scanner = MarketScanner(self.market_client)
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
    
    def get_market_prices(self) -> Optional[Tuple[float, float]]:
        """
        Get best bid prices for both YES and NO tokens
        
        Returns:
            Tuple of (best_bid_YES, best_bid_NO) or None if error
        """
        if not self.yes_token_id or not self.no_token_id:
            return None
        
        try:
            yes_bid_ask = self.market_client.get_best_bid_ask(self.yes_token_id)
            no_bid_ask = self.market_client.get_best_bid_ask(self.no_token_id)
            
            if not yes_bid_ask or not no_bid_ask:
                return None
            
            best_bid_YES = yes_bid_ask[0]  # best_bid_price
            best_bid_NO = no_bid_ask[0]    # best_bid_price
            
            return (best_bid_YES, best_bid_NO)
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
    
    def should_stop_trading(self) -> bool:
        """
        Check if we should stop placing new orders (60 seconds before market ends)
        
        Returns:
            True if should stop, False otherwise
        """
        time_remaining = self.get_time_remaining_seconds()
        if time_remaining is None:
            return False
        
        return time_remaining <= 60.0  # Stop 60 seconds before end
    
    def calculate_limit_prices(self, best_bid_YES: float, best_bid_NO: float) -> Tuple[float, float]:
        """
        Calculate limit prices using the Golden Rule
        
        Target Sum: 0.99 (1% profit margin)
        - limit_price_YES = best_bid_YES
        - limit_price_NO = 0.99 - limit_price_YES
        
        Args:
            best_bid_YES: Best bid price for YES token
            best_bid_NO: Best bid price for NO token
            
        Returns:
            Tuple of (limit_price_YES, limit_price_NO)
        """
        limit_price_YES = best_bid_YES
        limit_price_NO = 0.99 - limit_price_YES
        
        return (limit_price_YES, limit_price_NO)
    
    def place_balanced_entry(self, limit_price_YES: float, limit_price_NO: float) -> bool:
        """
        Place balanced entry when inventory is 0-0
        Place limit buy for the higher-priced side first
        
        Args:
            limit_price_YES: Limit price for YES token
            limit_price_NO: Limit price for NO token
            
        Returns:
            True if order placed, False otherwise
        """
        # Determine which side is higher priced
        if limit_price_YES >= limit_price_NO:
            # YES is higher or equal - buy YES first
            side = "YES"
            token_id = self.yes_token_id
            price = limit_price_YES
        else:
            # NO is higher - buy NO first
            side = "NO"
            token_id = self.no_token_id
            price = limit_price_NO
        
        # Calculate order size (random between MIN and MAX USD)
        import random
        order_size_usd = random.uniform(MIN_ORDER_SIZE_USD, MAX_ORDER_SIZE_USD)
        order_size_shares = order_size_usd / price
        
        logger.info(f"Balanced Entry: Placing limit buy for {side} at {price:.4f} ({order_size_shares:.2f} shares)")
        
        result = self.market_client.place_limit_order(
            token_id,
            "BUY",
            price,
            order_size_shares
        )
        
        if result:
            # Extract order ID from response
            order_id = result.get("order_id") or result.get("id") or result.get("orderId") or "Unknown"
            
            # Update inventory and entry cost
            self.inventory[side] += order_size_shares
            self.entry_costs[side] = price
            logger.info(f"✓ Order placed: {side} {order_size_shares:.2f} shares at {price:.4f} | Order ID: {order_id}")
            return True
        else:
            logger.error(f"✗ Order failed: {side}")
            return False
    
    def place_rebalancing_order(self, limit_price_YES: float, limit_price_NO: float) -> bool:
        """
        Place rebalancing order when we hold one side (Legging-In)
        
        If we hold YES:
        - Calculate Max_Price_NO = 0.99 - Entry_Cost_YES
        - Place Limit Buy for NO at min(best_bid_NO, Max_Price_NO)
        
        If we hold NO:
        - Calculate Max_Price_YES = 0.99 - Entry_Cost_NO
        - Place Limit Buy for YES at min(best_bid_YES, Max_Price_YES)
        
        NEVER buy if sum of prices exceeds 1.00
        
        Args:
            limit_price_YES: Limit price for YES token
            limit_price_NO: Limit price for NO token
            
        Returns:
            True if order placed, False otherwise
        """
        yes_shares = self.inventory["YES"]
        no_shares = self.inventory["NO"]
        
        if yes_shares > 0.01 and no_shares < 0.01:
            # We hold YES - need to buy NO
            entry_cost_YES = self.entry_costs["YES"]
            max_price_NO = 0.99 - entry_cost_YES
            
            # Use the minimum of best_bid_NO and max_price_NO
            limit_price_NO = min(limit_price_NO, max_price_NO)
            
            # Safety check: Never buy if sum exceeds 1.00
            if entry_cost_YES + limit_price_NO > 1.00:
                logger.warning(
                    f"Rebalancing blocked: YES cost {entry_cost_YES:.4f} + NO price {limit_price_NO:.4f} = "
                    f"{entry_cost_YES + limit_price_NO:.4f} > 1.00"
                )
                return False
            
            # Calculate order size
            import random
            order_size_usd = random.uniform(MIN_ORDER_SIZE_USD, MAX_ORDER_SIZE_USD)
            order_size_shares = order_size_usd / limit_price_NO
            
            logger.info(
                f"Rebalancing (Legging-In): We hold {yes_shares:.2f} YES at {entry_cost_YES:.4f}, "
                f"buying NO at {limit_price_NO:.4f} ({order_size_shares:.2f} shares)"
            )
            
            result = self.market_client.place_limit_order(
                self.no_token_id,
                "BUY",
                limit_price_NO,
                order_size_shares
            )
            
            if result:
                # Extract order ID from response
                order_id = result.get("order_id") or result.get("id") or result.get("orderId") or "Unknown"
                
                self.inventory["NO"] += order_size_shares
                self.entry_costs["NO"] = limit_price_NO
                logger.info(f"✓ Rebalancing order placed: NO {order_size_shares:.2f} shares at {limit_price_NO:.4f} | Order ID: {order_id}")
                return True
            else:
                logger.error("✗ Rebalancing order failed")
                return False
        
        elif no_shares > 0.01 and yes_shares < 0.01:
            # We hold NO - need to buy YES
            entry_cost_NO = self.entry_costs["NO"]
            max_price_YES = 0.99 - entry_cost_NO
            
            # Use the minimum of best_bid_YES and max_price_YES
            limit_price_YES = min(limit_price_YES, max_price_YES)
            
            # Safety check: Never buy if sum exceeds 1.00
            if entry_cost_NO + limit_price_YES > 1.00:
                logger.warning(
                    f"Rebalancing blocked: NO cost {entry_cost_NO:.4f} + YES price {limit_price_YES:.4f} = "
                    f"{entry_cost_NO + limit_price_YES:.4f} > 1.00"
                )
                return False
            
            # Calculate order size
            import random
            order_size_usd = random.uniform(MIN_ORDER_SIZE_USD, MAX_ORDER_SIZE_USD)
            order_size_shares = order_size_usd / limit_price_YES
            
            logger.info(
                f"Rebalancing (Legging-In): We hold {no_shares:.2f} NO at {entry_cost_NO:.4f}, "
                f"buying YES at {limit_price_YES:.4f} ({order_size_shares:.2f} shares)"
            )
            
            result = self.market_client.place_limit_order(
                self.yes_token_id,
                "BUY",
                limit_price_YES,
                order_size_shares
            )
            
            if result:
                # Extract order ID from response
                order_id = result.get("order_id") or result.get("id") or result.get("orderId") or "Unknown"
                
                self.inventory["YES"] += order_size_shares
                self.entry_costs["YES"] = limit_price_YES
                logger.info(f"✓ Rebalancing order placed: YES {order_size_shares:.2f} shares at {limit_price_YES:.4f} | Order ID: {order_id}")
                return True
            else:
                logger.error("✗ Rebalancing order failed")
                return False
        
        # Already balanced or no inventory
        return False
    
    def execute_trading_cycle(self):
        """Execute one cycle of the Golden Rule strategy"""
        try:
            # Check for open orders - if any exist, wait and skip
            open_orders = self.market_client.get_open_orders()
            if open_orders:
                logger.info(f"Open orders detected ({len(open_orders)} orders) - waiting 5 seconds...")
                time.sleep(5)
                return  # No order stacking
            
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
            
            # Check if we should stop trading (60 seconds before end)
            if time_remaining_seconds is not None and time_remaining_seconds <= 60.0:
                logger.warning(f"Market ending in {time_remaining_seconds:.1f} seconds - stopping new orders")
                return
            
            # Step A: Market Pulse - Get best bids for both sides
            prices = self.get_market_prices()
            if not prices:
                logger.info("Waiting for liquidity...")
                return  # Continue to next iteration
            
            best_bid_YES, best_bid_NO = prices
            
            # Step B: The Arbitrage Math - Calculate limit prices
            limit_price_YES, limit_price_NO = self.calculate_limit_prices(best_bid_YES, best_bid_NO)
            
            # Calculate sum for logging
            price_sum = limit_price_YES + limit_price_NO
            safe_to_trade = price_sum <= 1.00
            
            # Log status line
            logger.info(
                f"[YES: {limit_price_YES:.2f} | NO: {limit_price_NO:.2f} | Sum: {price_sum:.2f}] "
                f"{'✅ Safe to Trade' if safe_to_trade else '❌ Sum > 1.00'}"
            )
            
            # Safety check: Never trade if sum > 1.00
            if not safe_to_trade:
                logger.warning(f"Price sum {price_sum:.2f} > 1.00 - skipping trade")
                return
            
            # Step C & D: Balanced Entry or Rebalancing
            yes_shares = self.inventory["YES"]
            no_shares = self.inventory["NO"]
            
            if yes_shares < 0.01 and no_shares < 0.01:
                # Step C: Balanced Entry (inventory is 0-0)
                self.place_balanced_entry(limit_price_YES, limit_price_NO)
            else:
                # Step D: Rebalancing (Legging-In)
                self.place_rebalancing_order(limit_price_YES, limit_price_NO)
        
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
                    
                    # Log sum of Best Bid YES + Best Bid NO every 2 seconds
                    current_time = time.time()
                    if current_time - last_sum_log_time >= sum_log_interval:
                        prices = self.get_market_prices()
                        if prices:
                            best_bid_YES, best_bid_NO = prices
                            limit_price_YES, limit_price_NO = self.calculate_limit_prices(best_bid_YES, best_bid_NO)
                            price_sum = limit_price_YES + limit_price_NO
                            safe_to_trade = price_sum < 0.99
                            
                            logger.info(
                                f"[Market Pulse] YES Bid: {best_bid_YES:.4f} | NO Bid: {best_bid_NO:.4f} | "
                                f"Sum: {price_sum:.4f} | "
                                f"{'✅ Safe to Trade (Sum < 0.99)' if safe_to_trade else '❌ Sum >= 0.99'}"
                            )
                            
                            # Log inventory status
                            logger.info(
                                f"[Inventory] YES: {self.inventory['YES']:.2f} @ {self.entry_costs['YES']:.4f}, "
                                f"NO: {self.inventory['NO']:.2f} @ {self.entry_costs['NO']:.4f}"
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
