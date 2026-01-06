"""
BTC 15-Minute Market Scanner
Specialized scanner for Bitcoin 15-minute price prediction markets
FIXED: UTC timezone, pagination, and detailed debug logging
"""
import logging
import time
from typing import Dict, List, Optional, Tuple
from datetime import datetime, timezone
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
    
    def get_utc_now(self) -> datetime:
        """
        Get current UTC time (explicitly force UTC to avoid timezone issues)
        
        Returns:
            Current datetime in UTC timezone
        """
        return datetime.now(timezone.utc)
    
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
        market_question = "unknown"
        for field in search_fields:
            if field in market:
                value = str(market[field])
                search_text += " " + value.lower()
                if field in ["question", "market_question", "title"]:
                    market_question = value
        
        # Check for Bitcoin or BTC keywords
        keywords = ["bitcoin", "btc"]
        is_btc = any(keyword in search_text for keyword in keywords)
        
        if not is_btc:
            logger.debug(f"Skipping '{market_question}': Not a Bitcoin/BTC market")
        
        return is_btc
    
    def get_market_end_time(self, market: Dict) -> Optional[datetime]:
        """
        Extract end time from market data (ensuring UTC timezone)
        
        Args:
            market: Market dictionary from API
            
        Returns:
            End datetime in UTC timezone or None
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
                            dt = datetime.fromtimestamp(value / 1000, tz=timezone.utc)
                        else:
                            dt = datetime.fromtimestamp(value, tz=timezone.utc)
                        return dt
                    elif isinstance(value, str):
                        from dateutil import parser
                        dt = parser.parse(value)
                        # Ensure UTC timezone
                        if dt.tzinfo is None:
                            # If no timezone info, assume UTC
                            dt = dt.replace(tzinfo=timezone.utc)
                        else:
                            # Convert to UTC if not already
                            dt = dt.astimezone(timezone.utc)
                        return dt
                except Exception as e:
                    logger.debug(f"Could not parse end time from field {field}: {e}")
                    continue
        
        return None
    
    def get_time_remaining_minutes(self, market: Dict) -> Optional[float]:
        """
        Get time remaining until market expiry in minutes (UTC-based calculation)
        
        Args:
            market: Market dictionary from API
            
        Returns:
            Time remaining in minutes, or None if cannot determine
        """
        end_time = self.get_market_end_time(market)
        if not end_time:
            return None
        
        # Force UTC for current time
        now_utc = self.get_utc_now()
        time_remaining_seconds = (end_time - now_utc).total_seconds()
        time_remaining_minutes = time_remaining_seconds / 60
        
        return time_remaining_minutes
    
    def is_market_in_time_window(self, market: Dict) -> Tuple[bool, Optional[str]]:
        """
        Check if market is in the "sweet spot" time window with detailed logging
        
        Time Window Logic:
        - Condition 1 (Not Too Far): Time_Remaining < 20 Minutes
        - Condition 2 (Not Too Late): Time_Remaining > 3 Minutes
        
        Args:
            market: Market dictionary from API
            
        Returns:
            Tuple of (is_in_window, reason_string)
        """
        time_remaining = self.get_time_remaining_minutes(market)
        
        if time_remaining is None:
            return (False, "Cannot determine end time")
        
        market_question = market.get("question") or market.get("title") or market.get("id", "unknown")
        
        # Check if market has already ended
        if time_remaining <= 0:
            return (False, f"Market already ended ({time_remaining:.1f} mins ago)")
        
        # Condition 1: Not too far (< 20 minutes)
        if time_remaining > 20.0:
            return (False, f"Time remaining {time_remaining:.1f} mins is > 20 mins (too far)")
        
        # Condition 2: Not too late (> 3 minutes)
        if time_remaining <= MIN_MINUTES_TO_EXPIRY:
            return (False, f"Time remaining {time_remaining:.1f} mins is <= {MIN_MINUTES_TO_EXPIRY} mins (too late)")
        
        # Both conditions passed
        return (True, f"Time remaining {time_remaining:.1f} mins is in window ({MIN_MINUTES_TO_EXPIRY}-20 mins)")
    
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
    
    def fetch_all_markets_with_pagination(self, max_markets: int = 500) -> List[Dict]:
        """
        Fetch all markets with pagination support
        
        Args:
            max_markets: Maximum number of markets to check (default: 500)
            
        Returns:
            List of all market dictionaries
        """
        all_markets = []
        cursor = None
        page_count = 0
        
        logger.info(f"Fetching markets with pagination (max {max_markets} markets)...")
        
        while len(all_markets) < max_markets:
            try:
                page_count += 1
                logger.debug(f"Fetching page {page_count} (cursor: {cursor})...")
                
                # Try to fetch with cursor if available
                if cursor:
                    try:
                        # Try different pagination parameter names
                        page_markets = self.market_client.get_markets(cursor=cursor)
                    except TypeError:
                        try:
                            page_markets = self.market_client.get_markets(next=cursor)
                        except TypeError:
                            # If cursor doesn't work, try without it
                            page_markets = self.market_client.get_markets()
                else:
                    # First page - try with active filter
                    try:
                        page_markets = self.market_client.get_markets(closed=False, active_only=True)
                    except Exception:
                        # Fallback to basic call
                        page_markets = self.market_client.get_markets()
                
                # Handle different response formats
                if isinstance(page_markets, dict):
                    # Response might be wrapped in a dict with 'data' or 'markets' key
                    markets_list = page_markets.get("data") or page_markets.get("markets") or page_markets.get("results", [])
                    # Check for next cursor
                    cursor = page_markets.get("next") or page_markets.get("next_cursor") or page_markets.get("cursor")
                elif isinstance(page_markets, list):
                    markets_list = page_markets
                    cursor = None  # No cursor info in list response
                else:
                    logger.warning(f"Unexpected response format: {type(page_markets)}")
                    break
                
                if not markets_list:
                    logger.debug(f"Page {page_count} returned no markets - stopping pagination")
                    break
                
                all_markets.extend(markets_list)
                logger.debug(f"Page {page_count}: Got {len(markets_list)} markets (total: {len(all_markets)})")
                
                # If no cursor, we've reached the end
                if not cursor:
                    logger.debug("No cursor returned - reached end of pages")
                    break
                
                # Safety check: if we got the same number of markets, might be stuck
                if len(all_markets) >= max_markets:
                    logger.info(f"Reached max markets limit ({max_markets})")
                    break
                    
            except Exception as e:
                logger.error(f"Error fetching page {page_count}: {e}")
                break
        
        logger.info(f"Fetched {len(all_markets)} total markets across {page_count} pages")
        return all_markets[:max_markets]  # Trim to max if needed
    
    def filter_btc_markets(self, markets: List[Dict]) -> List[Dict]:
        """
        Filter markets to only BTC 15-minute markets with detailed debug logging
        
        Args:
            markets: List of market dictionaries
            
        Returns:
            Filtered list of BTC markets in the time window
        """
        filtered = []
        btc_count = 0
        time_window_count = 0
        active_count = 0
        spread_count = 0
        
        logger.info(f"Filtering {len(markets)} markets for BTC 15-minute markets...")
        
        for market in markets:
            try:
                market_question = market.get("question") or market.get("title") or market.get("id", "unknown")
                
                # Check if BTC market
                if not self.is_btc_market(market):
                    continue
                
                btc_count += 1
                logger.debug(f"Found BTC market: '{market_question}'")
                
                # Check if in time window
                in_window, reason = self.is_market_in_time_window(market)
                if not in_window:
                    logger.info(f"Skipping '{market_question}': {reason}")
                    continue
                
                time_window_count += 1
                logger.debug(f"Market '{market_question}' passed time window check: {reason}")
                
                # Check if active and accepting orders
                if not self.is_market_active(market):
                    logger.info(f"Skipping '{market_question}': Market not active or not accepting orders")
                    continue
                
                active_count += 1
                
                # Check spread (must be <= MAX_SPREAD_USD)
                spread = self.get_market_spread(market)
                if spread is None:
                    logger.info(f"Skipping '{market_question}': No orderbook data available")
                    continue
                
                if spread > MAX_SPREAD_USD:
                    logger.info(
                        f"Skipping '{market_question}': Spread ${spread:.4f} > ${MAX_SPREAD_USD} (too wide)"
                    )
                    continue
                
                spread_count += 1
                
                # All checks passed
                volume = self.get_market_volume(market)
                time_remaining = self.get_time_remaining_minutes(market)
                filtered.append(market)
                logger.info(
                    f"✓ VALID BTC 15-min market: '{market_question}' | "
                    f"Time: {time_remaining:.1f} mins | Spread: ${spread:.4f} | Volume: ${volume:.2f}"
                )
                
            except Exception as e:
                logger.warning(f"Error filtering market {market.get('id', 'unknown')}: {e}")
                continue
        
        logger.info(
            f"Filter summary: {btc_count} BTC markets found, "
            f"{time_window_count} in time window, "
            f"{active_count} active, "
            f"{spread_count} with valid spread, "
            f"{len(filtered)} VALID markets"
        )
        
        return filtered
    
    def get_best_btc_market(self) -> Optional[Dict]:
        """
        Scan for the best BTC 15-minute market with pagination
        
        Returns:
            Best market dictionary (highest volume) or None if no suitable markets found
        """
        try:
            logger.info("=" * 60)
            logger.info("SCANNING FOR BTC 15-MINUTE MARKETS")
            logger.info("=" * 60)
            
            # Log current UTC time for debugging
            now_utc = self.get_utc_now()
            logger.info(f"Current UTC time: {now_utc.isoformat()}")
            
            # Fetch all markets with pagination
            all_markets = self.fetch_all_markets_with_pagination(max_markets=500)
            
            if not all_markets:
                logger.warning("No markets returned from API")
                return None
            
            logger.info(f"Total markets fetched: {len(all_markets)}")
            
            # Filter to BTC 15-minute markets
            btc_markets = self.filter_btc_markets(all_markets)
            
            if not btc_markets:
                logger.warning("=" * 60)
                logger.warning("NO VALID BTC 15-MINUTE MARKETS FOUND")
                logger.warning("=" * 60)
                return None
            
            # If multiple matches, pick the one with highest volume
            if len(btc_markets) > 1:
                # Sort by volume (descending)
                btc_markets.sort(
                    key=lambda m: self.get_market_volume(m),
                    reverse=True
                )
                logger.info(
                    f"Multiple BTC markets found ({len(btc_markets)}), "
                    f"selecting highest volume: ${self.get_market_volume(btc_markets[0]):.2f} USD"
                )
            
            best_market = btc_markets[0]
            end_time = self.get_market_end_time(best_market)
            time_remaining = self.get_time_remaining_minutes(best_market)
            market_question = best_market.get("question") or best_market.get("title") or best_market.get("id", "unknown")
            
            logger.info("=" * 60)
            logger.info(f"✓ BEST BTC 15-MIN MARKET SELECTED:")
            logger.info(f"  Question: {market_question}")
            logger.info(f"  Market ID: {best_market.get('id', 'unknown')}")
            logger.info(f"  Time Remaining: {time_remaining:.1f} minutes")
            logger.info(f"  Volume: ${self.get_market_volume(best_market):.2f}")
            logger.info("=" * 60)
            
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
