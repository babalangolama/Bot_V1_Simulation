"""
Market Scanner Module
Automatically finds the best active markets for trading based on filtering criteria
"""
import logging
import time
from typing import Dict, List, Optional, Tuple
from datetime import datetime, timezone, timedelta
from market_client import MarketClient
from config import (
    MIN_MARKET_VOLUME_USD,
    MAX_SPREAD_USD,
    MIN_TIME_TO_EXPIRY_HOURS,
    PREFERRED_CATEGORIES
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


class MarketScanner:
    """Scans and filters Polymarket markets to find the best trading opportunities"""
    
    def __init__(self, market_client: MarketClient):
        """
        Initialize the market scanner
        
        Args:
            market_client: MarketClient instance for API calls
        """
        self.market_client = market_client
        self.last_scan_time = None
        self.market_cache = []
    
    def get_market_volume(self, market: Dict) -> float:
        """
        Extract 24h volume from market data
        
        Args:
            market: Market dictionary from API
            
        Returns:
            Volume in USD, or 0 if not available
        """
        # Try different possible field names for volume
        volume_fields = [
            "volume24h",
            "volume_24h",
            "volume",
            "volumeUSD",
            "volume_usd",
            "volume24hUSD",
            "volume_24h_usd"
        ]
        
        for field in volume_fields:
            if field in market:
                try:
                    return float(market[field])
                except (ValueError, TypeError):
                    continue
        
        # If no volume field found, try to calculate from other metrics
        # Some APIs provide volume in different formats
        return 0.0
    
    def get_market_category(self, market: Dict) -> Optional[str]:
        """
        Extract category from market data
        
        Args:
            market: Market dictionary from API
            
        Returns:
            Category name or None
        """
        category_fields = ["category", "group", "marketType", "market_type"]
        
        for field in category_fields:
            if field in market:
                return str(market[field])
        
        return None
    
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
            "expiryDate"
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
    
    def get_market_spread(self, market: Dict) -> Optional[float]:
        """
        Get the current spread for a market by fetching orderbook
        
        Args:
            market: Market dictionary from API
            
        Returns:
            Spread (ask - bid) in USD, or None if unavailable
        """
        # Get token IDs for YES and NO shares
        # Polymarket markets have separate tokens for YES and NO
        # We need to find the token IDs from the market data
        token_ids = []
        
        # Try to find token IDs in market data
        if "tokens" in market:
            for token in market["tokens"]:
                if isinstance(token, dict) and "token_id" in token:
                    token_ids.append(token["token_id"])
                elif isinstance(token, str):
                    token_ids.append(token)
        
        # Alternative: market might have yesTokenId and noTokenId
        if "yesTokenId" in market:
            token_ids.append(market["yesTokenId"])
        if "noTokenId" in market:
            token_ids.append(market["noTokenId"])
        
        # Alternative: market_id might be the base market ID
        if "market_id" in market:
            market_id = market["market_id"]
        elif "id" in market:
            market_id = market["id"]
        else:
            return None
        
        # Try to get orderbook for YES token (usually first token)
        if token_ids:
            best_bid_ask = self.market_client.get_best_bid_ask(token_ids[0])
        else:
            # Fallback: try using market_id directly
            best_bid_ask = self.market_client.get_best_bid_ask(market_id)
        
        if not best_bid_ask:
            return None
        
        best_bid_price, _, best_ask_price, _ = best_bid_ask
        spread = best_ask_price - best_bid_price
        
        return spread
    
    def filter_markets(self, markets: List[Dict]) -> List[Dict]:
        """
        Filter markets based on criteria
        
        Args:
            markets: List of market dictionaries
            
        Returns:
            Filtered list of markets that meet all criteria
        """
        filtered = []
        now = datetime.now(timezone.utc)
        min_expiry = now + timedelta(hours=MIN_TIME_TO_EXPIRY_HOURS)
        
        logger.info(f"Filtering {len(markets)} markets...")
        
        for market in markets:
            try:
                # Volume check
                volume = self.get_market_volume(market)
                if volume < MIN_MARKET_VOLUME_USD:
                    logger.debug(f"Market {market.get('id', 'unknown')} rejected: volume ${volume:.2f} < ${MIN_MARKET_VOLUME_USD}")
                    continue
                
                # End date check
                end_time = self.get_market_end_time(market)
                if not end_time:
                    logger.debug(f"Market {market.get('id', 'unknown')} rejected: no end time")
                    continue
                
                if end_time < min_expiry:
                    logger.debug(f"Market {market.get('id', 'unknown')} rejected: expires too soon ({end_time})")
                    continue
                
                # Spread check (fetch orderbook)
                spread = self.get_market_spread(market)
                if spread is None:
                    logger.debug(f"Market {market.get('id', 'unknown')} rejected: no orderbook data")
                    continue
                
                if spread > MAX_SPREAD_USD:
                    logger.debug(f"Market {market.get('id', 'unknown')} rejected: spread ${spread:.4f} > ${MAX_SPREAD_USD}")
                    continue
                
                # All checks passed
                filtered.append(market)
                logger.debug(
                    f"Market {market.get('id', 'unknown')} passed filters: "
                    f"volume=${volume:.2f}, spread=${spread:.4f}, "
                    f"expires={end_time}"
                )
                
            except Exception as e:
                logger.warning(f"Error filtering market {market.get('id', 'unknown')}: {e}")
                continue
        
        logger.info(f"Filtered to {len(filtered)} markets")
        return filtered
    
    def score_market(self, market: Dict) -> float:
        """
        Score a market based on desirability (higher is better)
        
        Args:
            market: Market dictionary
            
        Returns:
            Score (higher is better)
        """
        score = 0.0
        
        # Volume score (higher volume = higher score)
        volume = self.get_market_volume(market)
        score += min(volume / 100000.0, 10.0)  # Cap at 10 points for $100k+ volume
        
        # Spread score (tighter spread = higher score)
        spread = self.get_market_spread(market)
        if spread is not None:
            # Invert spread: smaller spread = higher score
            score += max(0, 10.0 - (spread * 200))  # $0.05 spread = 0 points, $0 spread = 10 points
        
        # Category preference
        category = self.get_market_category(market)
        if category and category in PREFERRED_CATEGORIES:
            score += 5.0
        
        # Time to expiry (more time = higher score, but not too much)
        end_time = self.get_market_end_time(market)
        if end_time:
            now = datetime.now(timezone.utc)
            hours_to_expiry = (end_time - now).total_seconds() / 3600
            # Prefer markets with 24-168 hours (1-7 days) to expiry
            if 24 <= hours_to_expiry <= 168:
                score += 5.0
            elif hours_to_expiry > 168:
                score += 2.0  # Still good, but less preferred
        
        return score
    
    def get_best_market(self) -> Optional[Dict]:
        """
        Scan markets and return the best one based on filtering and scoring
        
        Returns:
            Best market dictionary or None if no suitable markets found
        """
        try:
            logger.info("Scanning for markets...")
            
            # Fetch active markets
            # Try different API methods
            markets = []
            try:
                markets = self.market_client.get_markets(closed=False, active_only=True)
            except Exception as e:
                logger.warning(f"Error with active_only filter: {e}")
                try:
                    markets = self.market_client.get_markets()
                    # Filter out closed markets manually
                    markets = [m for m in markets if m.get("closed") != True and m.get("active") != False]
                except Exception as e2:
                    logger.error(f"Error fetching markets: {e2}")
                    return None
            
            if not markets:
                logger.warning("No markets returned from API")
                return None
            
            logger.info(f"Fetched {len(markets)} markets from API")
            
            # Filter markets
            filtered = self.filter_markets(markets)
            
            if not filtered:
                logger.warning("No markets passed the filters")
                return None
            
            # Score and sort markets
            scored_markets = []
            for market in filtered:
                score = self.score_market(market)
                scored_markets.append((score, market))
            
            # Sort by score (highest first)
            scored_markets.sort(key=lambda x: x[0], reverse=True)
            
            best_market = scored_markets[0][1]
            best_score = scored_markets[0][0]
            
            logger.info(
                f"Best market found: {best_market.get('id', 'unknown')} "
                f"(score: {best_score:.2f}, volume: ${self.get_market_volume(best_market):.2f})"
            )
            
            self.last_scan_time = time.time()
            self.market_cache = [m[1] for m in scored_markets[:10]]  # Cache top 10
            
            return best_market
            
        except Exception as e:
            logger.error(f"Error in get_best_market: {e}", exc_info=True)
            return None
    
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
            # Assume first token is YES, second is NO
            tokens = market["tokens"]
            if len(tokens) >= 1:
                yes_token_id = tokens[0].get("token_id") if isinstance(tokens[0], dict) else tokens[0]
            if len(tokens) >= 2:
                no_token_id = tokens[1].get("token_id") if isinstance(tokens[1], dict) else tokens[1]
        
        if "noTokenId" in market:
            no_token_id = market["noTokenId"]
        elif "no_token_id" in market:
            no_token_id = market["no_token_id"]
        
        return (yes_token_id, no_token_id)

