"""
Main execution loop for the Inventory-Aware Market Maker Bot
"""
import logging
import time
import sys
from typing import Optional
from market_client import MarketClient
from strategy import Strategy
from config import STRATEGY_LOOP_INTERVAL_SECONDS, LOG_LEVEL

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL.upper()),
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


class TradingBot:
    """Main bot class that orchestrates the trading strategy"""
    
    def __init__(self, market_id: str):
        """
        Initialize the trading bot
        
        Args:
            market_id: The Polymarket market identifier to trade
        """
        self.market_id = market_id
        self.market_client = None
        self.strategy = None
        self.running = False
        
        try:
            logger.info("Initializing TradingBot...")
            self.market_client = MarketClient()
            self.strategy = Strategy(self.market_client, market_id)
            logger.info(f"TradingBot initialized for market: {market_id}")
        except Exception as e:
            logger.error(f"Failed to initialize TradingBot: {e}")
            raise
    
    def get_entry_price(self, side: str, urgent_rebalance: bool) -> Optional[float]:
        """
        Determine entry price based on strategy logic
        
        Args:
            side: "YES" or "NO"
            urgent_rebalance: Whether urgent rebalancing is needed
            
        Returns:
            Entry price or None if no valid price
        """
        best_bid_ask = self.market_client.get_best_bid_ask(self.market_id)
        if not best_bid_ask:
            logger.warning("Could not fetch orderbook")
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
    
    def execute_trading_cycle(self):
        """Execute one cycle of the trading strategy"""
        try:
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
            
            # Place order
            logger.info(
                f"Placing order: {side} {order_size_shares:.2f} shares at {entry_price:.4f}"
            )
            
            result = self.market_client.place_limit_order(
                self.market_id,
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
        
        try:
            while self.running:
                try:
                    self.execute_trading_cycle()
                    
                    # Log current state
                    imbalance = self.strategy.get_inventory_imbalance()
                    logger.info(
                        f"Current state - YES: {self.strategy.inventory['YES']:.2f}, "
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
    # Note: Polymarket uses separate token IDs for YES and NO shares
    # You may need to provide both token IDs or modify the code to handle both
    # For now, provide a single token_id (typically the YES token ID)
    if len(sys.argv) > 1:
        market_id = sys.argv[1]
    else:
        logger.error("Usage: python main.py <token_id>")
        logger.error("Example: python main.py 0x1234...")
        logger.error("Note: Provide the token ID for the side you want to trade")
        sys.exit(1)
    
    try:
        bot = TradingBot(market_id)
        bot.run()
    except KeyboardInterrupt:
        logger.info("Bot interrupted by user")
    except Exception as e:
        logger.error(f"Fatal error: {e}", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()

