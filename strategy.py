"""
Strategy Logic for Inventory-Aware Market Making
Implements weighted average cost calculation and decision making
"""
import logging
import time
import random
from typing import Dict, Optional, Tuple
from datetime import datetime, timezone
from market_client import MarketClient
from config import (
    MIN_ORDER_SIZE_USD,
    MAX_ORDER_SIZE_USD,
    TARGET_MARGIN,
    INVENTORY_IMBALANCE_THRESHOLD,
    MIN_SLEEP_SECONDS,
    MAX_SLEEP_SECONDS,
    LEGGING_RISK_TIMEOUT_SECONDS,
    MARKET_CLOSE_BUFFER_SECONDS
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


class Strategy:
    """Core strategy implementation for delta-neutral market making"""
    
    def __init__(self, market_client: MarketClient, market_id: str):
        """
        Initialize strategy for a specific market
        
        Args:
            market_client: MarketClient instance
            market_id: The market identifier to trade
        """
        self.market_client = market_client
        self.market_id = market_id
        
        # Inventory tracking
        self.inventory = {
            "YES": 0.0,  # Number of YES shares
            "NO": 0.0    # Number of NO shares
        }
        
        # Average cost tracking
        self.avg_cost = {
            "YES": 0.0,  # Average cost per YES share
            "NO": 0.0    # Average cost per NO share
        }
        
        # Timestamp tracking for leg risk
        self.last_trade_time = {
            "YES": None,
            "NO": None
        }
        
        # Market info cache
        self.market_info = None
        self._update_market_info()
    
    def _update_market_info(self):
        """Update cached market information"""
        try:
            self.market_info = self.market_client.get_market_info(self.market_id)
        except Exception as e:
            logger.warning(f"Could not update market info: {e}")
    
    def get_market_end_time(self) -> Optional[datetime]:
        """Get the market end time"""
        if not self.market_info:
            return None
        
        try:
            # Parse end time from market info (format may vary)
            end_time_str = self.market_info.get("endDate") or self.market_info.get("end_time")
            if end_time_str:
                # Handle different timestamp formats
                if isinstance(end_time_str, (int, float)):
                    return datetime.fromtimestamp(end_time_str / 1000, tz=timezone.utc)
                elif isinstance(end_time_str, str):
                    # Try parsing ISO format or other formats
                    from dateutil import parser
                    return parser.parse(end_time_str)
        except Exception as e:
            logger.warning(f"Could not parse market end time: {e}")
        
        return None
    
    def is_market_too_close_to_end(self) -> bool:
        """
        Check if market is within the close buffer time
        
        Returns:
            True if market closes within buffer time, False otherwise
        """
        end_time = self.get_market_end_time()
        if not end_time:
            return False
        
        now = datetime.now(timezone.utc)
        time_until_close = (end_time - now).total_seconds()
        
        return time_until_close < MARKET_CLOSE_BUFFER_SECONDS
    
    def calculate_projected_package_cost(
        self,
        side: str,
        price: float,
        quantity: float
    ) -> float:
        """
        Calculate the projected package cost using weighted average
        
        Formula: ((Current_Yes_Shares * Avg_Cost_Yes) + (New_Order_Qty * Price_P)) / Total_New_Yes_Shares + Avg_Cost_No
        
        Args:
            side: "YES" or "NO"
            price: Price per share for the new order
            quantity: Number of shares to buy
            
        Returns:
            Projected package cost (YES avg + NO avg after this trade)
        """
        if side.upper() not in ["YES", "NO"]:
            raise ValueError("Side must be 'YES' or 'NO'")
        
        side_upper = side.upper()
        other_side = "NO" if side_upper == "YES" else "YES"
        
        # Current inventory
        current_shares = self.inventory[side_upper]
        current_avg_cost = self.avg_cost[side_upper]
        
        # Calculate new weighted average for this side
        if current_shares + quantity > 0:
            new_avg_cost = (
                (current_shares * current_avg_cost) + (quantity * price)
            ) / (current_shares + quantity)
        else:
            new_avg_cost = price
        
        # Projected package cost = new avg cost of this side + avg cost of other side
        projected_package_cost = new_avg_cost + self.avg_cost[other_side]
        
        logger.debug(
            f"Projected package cost for {side_upper}: "
            f"New avg {side_upper}={new_avg_cost:.4f}, "
            f"Other side avg={self.avg_cost[other_side]:.4f}, "
            f"Total={projected_package_cost:.4f}"
        )
        
        return projected_package_cost
    
    def should_execute_trade(
        self,
        side: str,
        price: float,
        quantity: float
    ) -> bool:
        """
        Determine if a trade should be executed based on pricing model
        
        Args:
            side: "YES" or "NO"
            price: Price per share
            quantity: Number of shares
            
        Returns:
            True if trade should be executed (projected cost < 0.99), False otherwise
        """
        threshold = 1.0 - TARGET_MARGIN  # 0.99
        
        projected_cost = self.calculate_projected_package_cost(side, price, quantity)
        
        should_execute = projected_cost < threshold
        
        logger.info(
            f"Trade decision for {side}: price={price:.4f}, "
            f"projected_cost={projected_cost:.4f}, threshold={threshold:.4f}, "
            f"execute={should_execute}"
        )
        
        return should_execute
    
    def get_inventory_imbalance(self) -> float:
        """
        Calculate inventory imbalance as a percentage
        
        Returns:
            Imbalance ratio (0.0 to 1.0)
        """
        total_shares = self.inventory["YES"] + self.inventory["NO"]
        if total_shares == 0:
            return 0.0
        
        imbalance = abs(self.inventory["YES"] - self.inventory["NO"]) / total_shares
        return imbalance
    
    def should_urgent_rebalance(self) -> bool:
        """
        Check if urgent rebalancing is needed (>10% imbalance)
        
        Returns:
            True if imbalance exceeds threshold
        """
        return self.get_inventory_imbalance() > INVENTORY_IMBALANCE_THRESHOLD
    
    def determine_trade_side(self) -> Optional[str]:
        """
        Determine which side to trade based on inventory management
        
        Returns:
            "YES", "NO", or None (if balanced)
        """
        yes_shares = self.inventory["YES"]
        no_shares = self.inventory["NO"]
        
        if yes_shares > no_shares:
            # Too many YES shares, buy NO
            return "NO"
        elif no_shares > yes_shares:
            # Too many NO shares, buy YES
            return "YES"
        else:
            # Balanced, can trade either side
            return None
    
    def update_inventory(self, side: str, quantity: float, price: float):
        """
        Update inventory and average cost after a successful trade
        
        Args:
            side: "YES" or "NO"
            quantity: Number of shares bought
            price: Price per share
        """
        side_upper = side.upper()
        
        # Update average cost using weighted average
        current_shares = self.inventory[side_upper]
        current_avg = self.avg_cost[side_upper]
        
        if current_shares + quantity > 0:
            new_avg = (
                (current_shares * current_avg) + (quantity * price)
            ) / (current_shares + quantity)
        else:
            new_avg = price
        
        # Update inventory
        self.inventory[side_upper] += quantity
        self.avg_cost[side_upper] = new_avg
        
        # Update last trade time
        self.last_trade_time[side_upper] = time.time()
        
        logger.info(
            f"Updated inventory: {side_upper} shares={self.inventory[side_upper]:.2f}, "
            f"avg_cost={self.avg_cost[side_upper]:.4f}"
        )
    
    def check_legging_risk(self) -> bool:
        """
        Check if we have unpaired positions (leg risk)
        
        Returns:
            True if leg risk detected (one side bought >15 min ago without pairing)
        """
        now = time.time()
        
        for side in ["YES", "NO"]:
            last_trade = self.last_trade_time.get(side)
            if last_trade is None:
                continue
            
            time_since_trade = now - last_trade
            
            # Check if we have inventory on this side but not the other
            other_side = "NO" if side == "YES" else "YES"
            
            if (self.inventory[side] > 0 and 
                self.inventory[other_side] == 0 and
                time_since_trade > LEGGING_RISK_TIMEOUT_SECONDS):
                logger.warning(
                    f"Leg risk detected: {side} shares={self.inventory[side]:.2f} "
                    f"unpaired for {time_since_trade/60:.1f} minutes"
                )
                return True
        
        return False
    
    def get_order_size_usd(self) -> float:
        """
        Generate a random order size in USD within the specified range
        
        Returns:
            Order size in USD
        """
        return random.uniform(MIN_ORDER_SIZE_USD, MAX_ORDER_SIZE_USD)
    
    def get_order_size_shares(self, price: float) -> float:
        """
        Convert USD order size to number of shares
        
        Args:
            price: Price per share
            
        Returns:
            Number of shares
        """
        if price <= 0:
            return 0.0
        
        usd_size = self.get_order_size_usd()
        shares = usd_size / price
        
        # Round to reasonable precision (Polymarket typically uses 4-6 decimals)
        return round(shares, 6)
    
    def get_sleep_interval(self) -> float:
        """
        Get a random sleep interval between orders
        
        Returns:
            Sleep time in seconds
        """
        return random.uniform(MIN_SLEEP_SECONDS, MAX_SLEEP_SECONDS)
    
    def execute_iceberg_order(
        self,
        side: str,
        total_usd: float,
        price: float
    ) -> bool:
        """
        Execute a large order in small chunks (iceberg)
        
        Args:
            side: "YES" or "NO"
            total_usd: Total USD value to trade
            price: Price per share
            
        Returns:
            True if all chunks executed successfully
        """
        total_shares = total_usd / price if price > 0 else 0
        chunk_size_usd = self.get_order_size_usd()
        chunks_executed = 0
        
        logger.info(
            f"Executing iceberg order: {side}, total=${total_usd:.2f}, "
            f"total_shares={total_shares:.2f}, chunk_size=${chunk_size_usd:.2f}"
        )
        
        remaining_shares = total_shares
        
        while remaining_shares > 0:
            # Calculate chunk size
            chunk_shares = min(
                self.get_order_size_shares(price),
                remaining_shares
            )
            
            if chunk_shares < 0.0001:  # Minimum viable order size
                break
            
            # Check if we should execute this chunk
            if not self.should_execute_trade(side, price, chunk_shares):
                logger.warning(f"Chunk rejected by pricing model: {side} at {price}")
                break
            
            # Place order
            result = self.market_client.place_limit_order(
                self.market_id,
                "BUY",
                price,
                chunk_shares
            )
            
            if result:
                self.update_inventory(side, chunk_shares, price)
                chunks_executed += 1
                remaining_shares -= chunk_shares
                logger.info(
                    f"Iceberg chunk {chunks_executed}: {chunk_shares:.2f} shares executed, "
                    f"remaining={remaining_shares:.2f}"
                )
            else:
                logger.error(f"Failed to execute iceberg chunk {chunks_executed + 1}")
                break
            
            # Sleep between chunks
            if remaining_shares > 0:
                sleep_time = self.get_sleep_interval()
                time.sleep(sleep_time)
        
        logger.info(f"Iceberg order complete: {chunks_executed} chunks executed")
        return chunks_executed > 0

