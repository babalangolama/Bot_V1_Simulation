"""
Main execution loop for the Inventory-Aware Market Maker Bot
"""
import logging
import time
import sys
from typing import Optional, Dict
from market_client import MarketClient
from strategy import Strategy
from market_scanner import MarketScanner
from config import (
    STRATEGY_LOOP_INTERVAL_SECONDS,
    SCANNER_INTERVAL_SECONDS,
    MARKET_EXPIRY_WARNING_MINUTES,
    LOG_LEVEL
)

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL.upper()),
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


class TradingBot:
    """Main bot class that orchestrates the trading strategy"""
    
    def __init__(self):
        """Initialize the trading bot without requiring a market_id"""
        self.market_client = None
        self.scanner = None
        self.strategy = None
        self.running = False
        self.current_market = None
        self.current_market_id = None  # Base market ID
        self.yes_token_id = None
        self.no_token_id = None
        self.last_scanner_check = 0
        
        try:
            logger.info("Initializing TradingBot...")
            self.market_client = MarketClient()
            self.scanner = MarketScanner(self.market_client)
            logger.info("TradingBot initialized (market will be selected automatically)")
        except Exception as e:
            logger.error(f"Failed to initialize TradingBot: {e}")
            raise
    
    def has_active_position(self) -> bool:
        """
        Check if bot has an active position (any shares)
        
        Returns:
            True if holding any shares, False otherwise
        """
        if not self.strategy:
            return False
        
        total_shares = self.strategy.inventory["YES"] + self.strategy.inventory["NO"]
        return total_shares > 0.01  # Small threshold to account for rounding
    
    def switch_market(self, market: Dict) -> bool:
        """
        Switch to a new market
        
        Args:
            market: Market dictionary from scanner
            
        Returns:
            True if switch successful, False otherwise
        """
        try:
            # Get token IDs from market
            yes_token_id, no_token_id = self.scanner.get_market_token_ids(market)
            
            if not yes_token_id or not no_token_id:
                logger.error("Could not extract token IDs from market")
                return False
            
            market_id = market.get("id") or market.get("market_id") or yes_token_id
            
            logger.info(f"Switching to market: {market_id}")
            logger.info(f"YES token: {yes_token_id}, NO token: {no_token_id}")
            
            # Initialize strategy with YES token ID (we'll handle both sides)
            # Note: Strategy currently uses a single market_id, but we track both sides
            # For now, we'll use the YES token ID as the primary identifier
            self.strategy = Strategy(self.market_client, yes_token_id)
            
            # Set token IDs for portfolio calculations
            self.strategy.set_token_ids(yes_token_id, no_token_id)
            
            # Store market info
            self.current_market = market
            self.current_market_id = market_id
            self.yes_token_id = yes_token_id
            self.no_token_id = no_token_id
            
            logger.info("Market switch successful")
            return True
            
        except Exception as e:
            logger.error(f"Error switching market: {e}", exc_info=True)
            return False
    
    def get_entry_price(self, side: str, urgent_rebalance: bool) -> Optional[float]:
        """
        Determine entry price based on strategy logic
        
        Args:
            side: "YES" or "NO"
            urgent_rebalance: Whether urgent rebalancing is needed
            
        Returns:
            Entry price or None if no valid price
        """
        # Use appropriate token ID based on side
        token_id = self.yes_token_id if side.upper() == "YES" else self.no_token_id
        
        if not token_id:
            logger.error(f"No token ID available for side: {side}")
            return None
        
        best_bid_ask = self.market_client.get_best_bid_ask(token_id)
        if not best_bid_ask:
            logger.warning(f"Could not fetch orderbook for {side}")
            return None
        
        best_bid_price, best_bid_size, best_ask_price, best_ask_size = best_bid_ask
        
        # Strategy: Join the Best Bid (unless urgent rebalance)
        if urgent_rebalance:
            # Cross the spread and take the Best Ask
            entry_price = best_ask_price
            logger.info(f"Urgent rebalance: crossing spread to {entry_price:.4f}")
        else:
            # Join the Best Bid
            entry_price = best_bid_price
            logger.info(f"Normal entry: joining bid at {entry_price:.4f}")
        
        return entry_price
    
    def check_market_expiry(self) -> bool:
        """
        Check if current market is expiring soon and switch if inventory is clear
        
        Returns:
            True if market was switched, False otherwise
        """
        if not self.current_market:
            return False
        
        # Check if market is expiring soon (< 2 minutes)
        if self.scanner.is_market_expiring_soon(self.current_market, MARKET_EXPIRY_WARNING_MINUTES):
            logger.warning(
                f"Current market expiring in < {MARKET_EXPIRY_WARNING_MINUTES} minutes - "
                f"checking if we can switch..."
            )
            
            # Only switch if inventory is clear
            if not self.has_active_position():
                logger.info("Inventory clear - switching to next BTC 15-min market")
                best_market = self.scanner.get_best_btc_market()
                if best_market:
                    new_market_id = best_market.get("id") or best_market.get("market_id")
                    if new_market_id != self.current_market_id:
                        return self.switch_market(best_market)
                    else:
                        logger.info("Next market is the same - staying put")
                else:
                    logger.warning("No next BTC market found")
            else:
                logger.warning(
                    f"Cannot switch - active position detected: "
                    f"YES={self.strategy.inventory['YES']:.2f}, "
                    f"NO={self.strategy.inventory['NO']:.2f}"
                )
        
        return False
    
    def check_and_update_market(self) -> bool:
        """
        Check if we should update the market (every 1 minute for BTC 15-min markets)
        Also checks for market expiry and switches immediately if inventory is clear
        
        Returns:
            True if market was updated, False otherwise
        """
        now = time.time()
        time_since_last_check = now - self.last_scanner_check
        
        # First, check if current market is expiring soon (priority check)
        if self.current_market:
            if self.check_market_expiry():
                self.last_scanner_check = now
                return True
        
        # Check every SCANNER_INTERVAL_SECONDS (1 minute)
        if time_since_last_check < SCANNER_INTERVAL_SECONDS:
            return False
        
        # Don't switch if we have an active position (unless market is expiring)
        if self.has_active_position():
            logger.debug(
                f"Skipping market switch - active position detected: "
                f"YES={self.strategy.inventory['YES']:.2f}, "
                f"NO={self.strategy.inventory['NO']:.2f}"
            )
            self.last_scanner_check = now  # Update timestamp to avoid constant checks
            return False
        
        logger.info("Scanning for new BTC 15-minute markets...")
        best_market = self.scanner.get_best_btc_market()
        
        if not best_market:
            logger.warning("No suitable BTC 15-minute markets found")
            self.last_scanner_check = now
            return False
        
        # Check if it's a different market
        new_market_id = best_market.get("id") or best_market.get("market_id")
        if new_market_id == self.current_market_id:
            logger.debug("Best market is the same as current market")
            self.last_scanner_check = now
            return False
        
        # Switch to new market
        logger.info(f"Found new BTC 15-min market: {new_market_id}")
        success = self.switch_market(best_market)
        self.last_scanner_check = now
        return success
    
    def execute_trading_cycle(self):
        """Execute one cycle of the trading strategy"""
        try:
            # Ensure we have a market selected
            if not self.strategy or not self.current_market:
                logger.warning("No market selected - attempting to find BTC 15-min market...")
                best_market = self.scanner.get_best_btc_market()
                if best_market:
                    self.switch_market(best_market)
                    self.last_scanner_check = time.time()
                else:
                    logger.error("No BTC 15-minute markets available")
                    return
            
            # Check if market is too close to end
            if self.strategy.is_market_too_close_to_end():
                logger.warning("Market too close to end - entering close-only mode")
                # In close-only mode, we could implement logic to merge shares
                # For now, we'll skip new positions
                return
            
            # Check for leg risk
            if self.strategy.check_legging_risk():
                logger.error("Leg risk detected - liquidating position")
                # TODO: Implement stop-loss liquidation
                # For now, we'll skip trading
                return
            
            # Determine which side to trade
            side = self.strategy.determine_trade_side()
            if side is None:
                # Balanced inventory - could trade either side
                # For simplicity, we'll skip when perfectly balanced
                logger.debug("Inventory balanced - skipping trade")
                return
            
            # Check inventory imbalance
            urgent_rebalance = self.strategy.should_urgent_rebalance()
            
            # Get entry price
            entry_price = self.get_entry_price(side, urgent_rebalance)
            if entry_price is None:
                logger.warning("Could not determine entry price")
                return
            
            # Calculate order size
            order_size_shares = self.strategy.get_order_size_shares(entry_price)
            
            if order_size_shares < 0.0001:
                logger.warning(f"Order size too small: {order_size_shares}")
                return
            
            # Check if we should execute based on pricing model
            if not self.strategy.should_execute_trade(side, entry_price, order_size_shares):
                logger.info(f"Trade rejected by pricing model: {side} at {entry_price:.4f}")
                return
            
            # Get appropriate token ID for the side
            token_id = self.yes_token_id if side.upper() == "YES" else self.no_token_id
            
            # Place order
            logger.info(
                f"Placing order: {side} {order_size_shares:.2f} shares at {entry_price:.4f}"
            )
            
            result = self.market_client.place_limit_order(
                token_id,
                "BUY",
                entry_price,
                order_size_shares
            )
            
            if result:
                # Update inventory
                self.strategy.update_inventory(side, order_size_shares, entry_price)
                logger.info(
                    f"Order executed successfully. "
                    f"Inventory: YES={self.strategy.inventory['YES']:.2f}, "
                    f"NO={self.strategy.inventory['NO']:.2f}"
                )
            else:
                logger.error("Order execution failed")
        
        except Exception as e:
            logger.error(f"Error in trading cycle: {e}", exc_info=True)
    
    def run(self):
        """Main execution loop"""
        self.running = True
        logger.info("Starting trading bot...")
        
        # Initial market selection
        logger.info("Selecting initial BTC 15-minute market...")
        best_market = self.scanner.get_best_btc_market()
        if not best_market:
            logger.error("No suitable BTC 15-minute markets found. Exiting.")
            return
        
        self.switch_market(best_market)
        self.last_scanner_check = time.time()
        
        try:
            while self.running:
                try:
                    # Check if we should update market (every 30 minutes)
                    self.check_and_update_market()
                    
                    # Execute trading cycle
                    self.execute_trading_cycle()
                    
                    # Log current state
                    if self.strategy:
                        imbalance = self.strategy.get_inventory_imbalance()
                        logger.info(
                            f"Current state - Market: {self.current_market_id}, "
                            f"YES: {self.strategy.inventory['YES']:.2f}, "
                            f"NO: {self.strategy.inventory['NO']:.2f}, "
                            f"Imbalance: {imbalance*100:.2f}%"
                        )
                    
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
    # Bot now automatically finds markets - no market_id needed
    logger.info("Starting Inventory-Aware Market Maker Bot")
    logger.info("Bot will automatically find and trade the best markets")
    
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
