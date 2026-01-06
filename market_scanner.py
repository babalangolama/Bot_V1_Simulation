"""
BTC 15-Minute Market Scanner
Specialized scanner for Bitcoin 15-minute price prediction markets
"""
import logging
import time
from typing import Dict, List, Optional, Tuple
from datetime import datetime, timezone, timedelta
from market_client import MarketClient
from config import MAX_SPREAD_USD, MIN_MINUTES_TO_EXPIRY

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


class MarketScanner:
    """Specialized scanner for BTC 15-minute price prediction markets"""
    
    def __init__(self, market_client: MarketClient):
        """
        Initialize the BTC market scanner
        
        Args:
            market_client: MarketClient instance for API calls
        """
        self.market_client = market_client
        self.last_scan_time = None
    
    def is_btc_market(self, market: Dict) -> bool:
        """
        Check if market is a Bitcoin/BTC market
        
        Args:
            market: Market dictionary from API
            
        Returns:
            True if market contains "Bitcoin" or "BTC" in name/description
        """
        # Check various fields for Bitcoin/BTC keywords
        search_fields = [
            "question",
            "title",
            "name",
            "description",
            "market_question",
            "market_title"
        ]
        
        search_text = ""
        for field in search_fields:
            if field in market:
                search_text += " " + str(market[field]).lower()
        
        # Check for Bitcoin or BTC keywords
        keywords = ["bitcoin", "btc"]
        return any(keyword in search_text for keyword in keywords)
    
    def get_market_end_time(self, market: Dict) -> Optional[datetime]:
        """
        Extract end time from market data
        
        Args:
            market: Market dictionary from API
            
        Returns:
            End datetime or None
        """
        end_time_fields = [
            "endDate",
            "end_date",
            "endTime",
            "end_time",
            "expiresAt",
            "expires_at",
            "expiry",
            "expiryDate",
            "end_date_iso",
            "endDateISO"
        ]
        
        for field in end_time_fields:
            if field in market:
                try:
                    value = market[field]
                    # Handle different timestamp formats
                    if isinstance(value, (int, float)):
                        # Assume milliseconds if > 1e10, seconds otherwise
                        if value > 1e10:
                            return datetime.fromtimestamp(value / 1000, tz=timezone.utc)
                        else:
                            return datetime.fromtimestamp(value, tz=timezone.utc)
                    elif isinstance(value, str):
                        from dateutil import parser
                        return parser.parse(value)
                except Exception as e:
                    logger.debug(f"Could not parse end time from field {field}: {e}")
                    continue
        
        return None
    
    def is_market_in_time_window(self, market: Dict) -> bool:
        """
        Check if market is in the "sweet spot" time window
        
        Time Window Logic:
        - Condition 1 (Not Too Far): Time_Remaining < 20 Minutes (catch current active 15m market)
        - Condition 2 (Not Too Late): Time_Remaining > 3 Minutes (avoid expiry chaos)
        
        Args:
            market: Market dictionary from API
            
        Returns:
            True if market is in the 3-20 minute window
        """
        end_time = self.get_market_end_time(market)
        if not end_time:
            return False
        
        now = datetime.now(timezone.utc)
        time_remaining_seconds = (end_time - now).total_seconds()
        time_remaining_minutes = time_remaining_seconds / 60
        
        # Condition 1: Not too far (< 20 minutes) - catch current active 15m market
        # Condition 2: Not too late (> 3 minutes) - avoid expiry chaos
        return MIN_MINUTES_TO_EXPIRY < time_remaining_minutes <= 20.0
    
    def get_time_remaining_minutes(self, market: Dict) -> Optional[float]:
        """
        Get time remaining until market expiry in minutes
        
        Args:
            market: Market dictionary from API
            
        Returns:
            Time remaining in minutes, or None if cannot determine
        """
        end_time = self.get_market_end_time(market)
        if not end_time:
            return None
        
        now = datetime.now(timezone.utc)
        time_remaining_seconds = (end_time - now).total_seconds()
        return time_remaining_seconds / 60
    
    def is_market_active(self, market: Dict) -> bool:
        """
        Check if market is active and accepting orders
        
        Args:
            market: Market dictionary from API
            
        Returns:
            True if market is active and accepting orders
        """
        # Check active status
        active_fields = ["active", "isActive", "is_active", "status"]
        for field in active_fields:
            if field in market:
                value = market[field]
                if isinstance(value, bool):
                    if not value:
                        return False
                elif isinstance(value, str):
                    if value.lower() in ["closed", "inactive", "ended", "resolved"]:
                        return False
        
        # Check if accepting orders
        order_fields = ["accepting_orders", "acceptingOrders", "canTrade", "can_trade"]
        for field in order_fields:
            if field in market:
                value = market[field]
                if isinstance(value, bool) and not value:
                    return False
                elif isinstance(value, str) and value.lower() == "false":
                    return False
        
        # Default to True if no explicit false flags found
        return True
    
    def get_market_volume(self, market: Dict) -> float:
        """
        Extract volume from market data (for ranking)
        
        Args:
            market: Market dictionary from API
            
        Returns:
            Volume in USD, or 0 if not available
        """
        volume_fields = [
            "volume24h",
            "volume_24h",
            "volume",
            "volumeUSD",
            "volume_usd",
            "volume24hUSD",
            "volume_24h_usd",
            "totalVolume",
            "total_volume"
        ]
        
        for field in volume_fields:
            if field in market:
                try:
                    return float(market[field])
                except (ValueError, TypeError):
                    continue
        
        return 0.0
    
    def get_market_spread(self, market: Dict) -> Optional[float]:
        """
        Get the current spread for a market by fetching orderbook
        
        Args:
            market: Market dictionary from API
            
        Returns:
            Spread (ask - bid) in USD, or None if unavailable
        """
        # Get token IDs from market
        yes_token_id, no_token_id = self.get_market_token_ids(market)
        
        if not yes_token_id:
            return None
        
        # Try to get orderbook for YES token
        best_bid_ask = self.market_client.get_best_bid_ask(yes_token_id)
        
        if not best_bid_ask:
            return None
        
        best_bid_price, _, best_ask_price, _ = best_bid_ask
        spread = best_ask_price - best_bid_price
        
        return spread
    
    def get_market_token_ids(self, market: Dict) -> Tuple[Optional[str], Optional[str]]:
        """
        Extract YES and NO token IDs from market data
        
        Args:
            market: Market dictionary
            
        Returns:
            Tuple of (yes_token_id, no_token_id) or (None, None) if not found
        """
        yes_token_id = None
        no_token_id = None
        
        # Try different field names
        if "yesTokenId" in market:
            yes_token_id = market["yesTokenId"]
        elif "yes_token_id" in market:
            yes_token_id = market["yes_token_id"]
        elif "tokens" in market:
            tokens = market["tokens"]
            if isinstance(tokens, list) and len(tokens) >= 1:
                if isinstance(tokens[0], dict):
                    yes_token_id = tokens[0].get("token_id") or tokens[0].get("id")
                elif isinstance(tokens[0], str):
                    yes_token_id = tokens[0]
            if isinstance(tokens, list) and len(tokens) >= 2:
                if isinstance(tokens[1], dict):
                    no_token_id = tokens[1].get("token_id") or tokens[1].get("id")
                elif isinstance(tokens[1], str):
                    no_token_id = tokens[1]
        
        if "noTokenId" in market:
            no_token_id = market["noTokenId"]
        elif "no_token_id" in market:
            no_token_id = market["no_token_id"]
        
        return (yes_token_id, no_token_id)
    
    def filter_btc_markets(self, markets: List[Dict]) -> List[Dict]:
        """
        Filter markets to only BTC 15-minute markets
        
        Args:
            markets: List of market dictionaries
            
        Returns:
            Filtered list of BTC markets in the time window
        """
        filtered = []
        
        logger.debug(f"Filtering {len(markets)} markets for BTC 15-minute markets...")
        
        for market in markets:
            try:
                # Check if BTC market
                if not self.is_btc_market(market):
                    continue
                
                # Check if in time window (ends within 20 minutes)
                if not self.is_market_in_time_window(market):
                    continue
                
                # Check if active and accepting orders
                if not self.is_market_active(market):
                    continue
                
                # Check spread (must be <= MAX_SPREAD_USD)
                spread = self.get_market_spread(market)
                if spread is None:
                    logger.debug(f"Market {market.get('id', 'unknown')} rejected: no orderbook data")
                    continue
                
                if spread > MAX_SPREAD_USD:
                    logger.debug(
                        f"Market {market.get('id', 'unknown')} rejected: "
                        f"spread ${spread:.4f} > ${MAX_SPREAD_USD}"
                    )
                    continue
                
                # All checks passed
                filtered.append(market)
                logger.info(
                    f"Found BTC 15-min market: {market.get('id', 'unknown')}, "
                    f"spread=${spread:.4f}, volume=${self.get_market_volume(market):.2f}"
                )
                
            except Exception as e:
                logger.warning(f"Error filtering market {market.get('id', 'unknown')}: {e}")
                continue
        
        logger.info(f"Filtered to {len(filtered)} BTC 15-minute markets")
        return filtered
    
    def get_best_btc_market(self) -> Optional[Dict]:
        """
        Scan for the best BTC 15-minute market
        
        Returns:
            Best market dictionary (highest volume) or None if no suitable markets found
        """
        try:
            logger.info("Scanning for BTC 15-minute markets...")
            
            # Fetch all active markets
            markets = []
            try:
                markets = self.market_client.get_markets(closed=False, active_only=True)
            except Exception as e:
                logger.warning(f"Error with active_only filter: {e}")
                try:
                    markets = self.market_client.get_markets()
                    # Filter out closed markets manually
                    markets = [
                        m for m in markets 
                        if m.get("closed") != True and m.get("active") != False
                    ]
                except Exception as e2:
                    logger.error(f"Error fetching markets: {e2}")
                    return None
            
            if not markets:
                logger.warning("No markets returned from API")
                return None
            
            logger.debug(f"Fetched {len(markets)} markets from API")
            
            # Filter to BTC 15-minute markets
            btc_markets = self.filter_btc_markets(markets)
            
            if not btc_markets:
                logger.warning("No BTC 15-minute markets found in time window")
                return None
            
            # If multiple matches, pick the one with highest volume
            if len(btc_markets) > 1:
                # Sort by volume (descending)
                btc_markets.sort(
                    key=lambda m: self.get_market_volume(m),
                    reverse=True
                )
                logger.info(
                    f"Multiple BTC markets found, selecting highest volume: "
                    f"{self.get_market_volume(btc_markets[0]):.2f} USD"
                )
            
            best_market = btc_markets[0]
            end_time = self.get_market_end_time(best_market)
            time_until_end = (end_time - datetime.now(timezone.utc)).total_seconds() / 60 if end_time else 0
            
            logger.info(
                f"Best BTC 15-min market found: {best_market.get('id', 'unknown')}, "
                f"expires in {time_until_end:.1f} minutes, "
                f"volume=${self.get_market_volume(best_market):.2f}"
            )
            
            self.last_scan_time = time.time()
            return best_market
            
        except Exception as e:
            logger.error(f"Error in get_best_btc_market: {e}", exc_info=True)
            return None
    
    def is_market_expiring_soon(self, market: Dict) -> bool:
        """
        Check if market is expiring soon (less than MIN_MINUTES_TO_EXPIRY)
        This triggers "Close Only" mode
        
        Args:
            market: Market dictionary
            
        Returns:
            True if market expires within MIN_MINUTES_TO_EXPIRY minutes
        """
        time_remaining = self.get_time_remaining_minutes(market)
        if time_remaining is None:
            return False
        
        return 0 < time_remaining <= MIN_MINUTES_TO_EXPIRY
