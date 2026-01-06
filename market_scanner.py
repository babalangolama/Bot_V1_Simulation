"""
BTC 15-Minute Market Scanner
Specialized scanner for Bitcoin 15-minute price prediction markets
FIXED: Robust field checking, detailed logging, and comprehensive string matching
"""
import logging
import time
from typing import Dict, List, Optional, Tuple
from datetime import datetime, timezone, timedelta
from dateutil import parser as date_parser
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
        self.first_market_logged = False  # Flag to log first market structure only once
    
    def get_utc_now(self) -> datetime:
        """
        Get current UTC time (explicitly force UTC to avoid timezone issues)
        
        Returns:
            Current datetime in UTC timezone
        """
        return datetime.now(timezone.utc)
    
    def is_btc_market(self, market: Dict) -> Tuple[bool, str]:
        """
        Check if market is a Bitcoin/BTC 15-minute market
        Primary: Check market_slug for "btc-updown" pattern (URL slug)
        Secondary: Check question/title for "Bitcoin Up or Down" phrase
        
        Args:
            market: Market dictionary from API
            
        Returns:
            Tuple of (is_btc, reason_string)
        """
        # Log first market structure for debugging
        if not self.first_market_logged:
            logger.info("=" * 80)
            logger.info("SAMPLE MARKET DATA STRUCTURE (First Market):")
            logger.info("=" * 80)
            logger.info(f"Market keys: {list(market.keys())}")
            logger.info(f"Full market data: {market}")
            
            # CRITICAL: Log market_slug to verify we can match the pattern
            market_slug = market.get("market_slug") or market.get("slug") or market.get("marketSlug")
            if market_slug:
                logger.info(f"FIRST MARKET market_slug: '{market_slug}'")
            else:
                logger.warning("First market has no market_slug field")
            
            # CRITICAL: Log end_date_iso to verify we're getting current markets
            end_date = market.get("end_date_iso") or market.get("endDate") or market.get("endDateISO")
            if end_date:
                logger.info(f"FIRST MARKET end_date_iso: {end_date}")
                # Parse and check year
                try:
                    parsed_date = date_parser.parse(str(end_date))
                    year = parsed_date.year
                    if year < 2024:
                        logger.error(f"⚠️  WARNING: First market is from {year} (ARCHIVED)! API is returning old markets!")
                    else:
                        logger.info(f"✓ First market is from {year} (CURRENT)")
                except Exception as e:
                    logger.debug(f"Could not parse end_date for year check: {e}")
                    pass
            else:
                logger.warning("First market has no end_date_iso field")
            
            logger.info("=" * 80)
            self.first_market_logged = True
        
        # PRIMARY CHECK: Look for "btc-updown" in market_slug (URL slug pattern)
        # This is the most reliable identifier (matches URL: btc-updown-15m-...)
        market_slug = (
            market.get("market_slug") or 
            market.get("slug") or 
            market.get("marketSlug") or
            ""
        )
        market_slug_lower = str(market_slug).lower()
        
        if "btc-updown" in market_slug_lower:
            # Log market_slug for debugging (as requested)
            logger.info(f"✓ BTC market found by slug: market_slug='{market_slug}'")
            return (True, f"Slug contains 'btc-updown': {market_slug}")
        
        # SECONDARY CHECK: Look for "Bitcoin Up or Down" in question/title
        # Check multiple fields that might contain the market title/question
        search_fields = [
            "question",
            "title",
            "name",
            "description",
            "market_question",
            "market_title"
        ]
        
        # Build search text from available fields
        text_to_search = ""
        found_fields = []
        
        for field in search_fields:
            if field in market:
                value = str(market[field])
                text_to_search += " " + value.lower()
                found_fields.append(f"{field}='{value}'")
        
        # Also check nested structures
        if "market" in market and isinstance(market["market"], dict):
            for field in search_fields:
                if field in market["market"]:
                    value = str(market["market"][field])
                    text_to_search += " " + value.lower()
                    found_fields.append(f"market.{field}='{value}'")
        
        text_lower = text_to_search.lower()
        
        # Check for "Bitcoin Up or Down" phrase (case insensitive)
        if "bitcoin up or down" in text_lower or "btc up or down" in text_lower:
            market_display = market.get("question") or market.get("title") or market.get("slug") or "unknown"
            logger.debug(f"✓ BTC market found by text: '{market_display}'")
            return (True, f"'Bitcoin Up or Down' found in: {', '.join(found_fields[:2])}")
        
        # No match found
        market_id = market.get("id") or market.get("market_id") or "unknown"
        return (False, f"No 'btc-updown' slug or 'Bitcoin Up or Down' text found (market_id: {market_id})")
    
    def get_market_end_time(self, market: Dict) -> Optional[datetime]:
        """
        Extract end time from market data (ensuring UTC timezone)
        Prioritizes end_date_iso as specified
        
        Args:
            market: Market dictionary from API
            
        Returns:
            End datetime in UTC timezone or None
        """
        # Priority order: end_date_iso first, then other fields
        end_time_fields = [
            "end_date_iso",  # Explicitly check this first
            "endDateISO",
            "endDate",
            "end_date",
            "endTime",
            "end_time",
            "expiresAt",
            "expires_at",
            "expiry",
            "expiryDate",
            "expiry_date_iso"
        ]
        
        # Also check nested market object
        market_obj = market.get("market", {}) if isinstance(market.get("market"), dict) else {}
        
        for field in end_time_fields:
            # Check top level
            if field in market:
                value = market[field]
                dt = self._parse_datetime(value)
                if dt:
                    return dt
            
            # Check nested market object
            if field in market_obj:
                value = market_obj[field]
                dt = self._parse_datetime(value)
                if dt:
                    return dt
        
        return None
    
    def _parse_datetime(self, value) -> Optional[datetime]:
        """
        Parse datetime value into UTC datetime
        
        Args:
            value: Datetime value (int, float, or string)
            
        Returns:
            Datetime in UTC or None
        """
        try:
            if isinstance(value, (int, float)):
                # Assume milliseconds if > 1e10, seconds otherwise
                if value > 1e10:
                    dt_obj = datetime.fromtimestamp(value / 1000, tz=timezone.utc)
                else:
                    dt_obj = datetime.fromtimestamp(value, tz=timezone.utc)
                return dt_obj
            elif isinstance(value, str):
                # Use the imported date_parser instead of importing inside function
                dt_obj = date_parser.parse(value)
                # Ensure UTC timezone
                if dt_obj.tzinfo is None:
                    # If no timezone info, assume UTC
                    dt_obj = dt_obj.replace(tzinfo=timezone.utc)
                else:
                    # Convert to UTC if not already
                    dt_obj = dt_obj.astimezone(timezone.utc)
                return dt_obj
        except Exception as e:
            logger.debug(f"Could not parse datetime value {value}: {e}")
        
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
        
        market_question = (
            market.get("question") or 
            market.get("title") or 
            market.get("slug") or 
            market.get("id", "unknown")
        )
        
        # Check if market has already ended
        if time_remaining <= 0:
            return (False, f"Time remaining {time_remaining:.1f} mins (already ended)")
        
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
    
    def _get_date_string(self, days_offset: int = 0) -> str:
        """
        Get date string in Polymarket format (e.g., "Jan 3")
        Polymarket uses format: "Bitcoin Up or Down [Month] [Day]"
        CRITICAL: Day must be single digit (no leading zero) when < 10
        
        Args:
            days_offset: Days to add to today (0 = today, 1 = tomorrow)
            
        Returns:
            Date string in format "Mon D" (e.g., "Jan 3", "Feb 15")
        """
        now = self.get_utc_now()
        target_time = now + timedelta(days=days_offset)
        
        # CRITICAL FORMATTING: Use simple format that works on all platforms
        # Format: Month abbreviation + Day (no leading zero)
        # Example: "Jan 3" (not "Jan 03")
        # Logic: f"{now.strftime('%b')} {now.day}" - this ensures no leading zero
        date_str = f"{target_time.strftime('%b')} {target_time.day}"
        
        return date_str
    
    def fetch_all_markets_with_pagination(self, max_markets: int = 1000) -> List[Dict]:
        """
        Fetch ACTIVE "Bitcoin Up or Down" 15-minute markets using Gamma API
        Uses URL slug pattern ("btc-updown") for reliable matching
        Relies on time window (3-20 mins) to filter correct markets
        
        Args:
            max_markets: Maximum number of markets to check (default: 1000)
            
        Returns:
            List of active "Bitcoin Up or Down" market dictionaries
        """
        all_markets = []
        existing_ids = set()
        
        # Strategy: Search by URL slug pattern (safer than date strings)
        # Primary: Search for "btc-updown" (matches URL slug: btc-updown-15m-...)
        # Secondary: Search for "Bitcoin Up or Down" (general phrase)
        # DO NOT include dates in search query (format mismatch: "Jan" vs "January")
        
        search_queries = [
            "btc-updown",           # Primary: URL slug pattern
            "Bitcoin Up or Down"    # Secondary: General phrase
        ]
        
        for search_query in search_queries:
            logger.info(f"Searching Gamma API for: '{search_query}'")
            markets = self.market_client.get_active_markets_gamma(
                max_markets=max_markets,
                search_query=search_query
            )
            
            if markets:
                logger.info(f"✓ Found {len(markets)} markets with search query '{search_query}'")
                # Merge results, avoiding duplicates
                for market in markets:
                    market_id = market.get("id")
                    if market_id and market_id not in existing_ids:
                        all_markets.append(market)
                        existing_ids.add(market_id)
            else:
                logger.warning(f"⚠️  No markets found with search query '{search_query}'")
        
        logger.info(
            f"Fetched {len(all_markets)} total 'Up or Down' BTC markets "
            f"from Gamma API (slug-based search, time window filtering)"
        )
        return all_markets
    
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
        
        logger.info("=" * 80)
        logger.info(f"FILTERING {len(markets)} MARKETS FOR BTC 15-MINUTE MARKETS")
        logger.info("=" * 80)
        
        for idx, market in enumerate(markets):
            try:
                # Get market identifier for logging
                market_id = market.get("id") or market.get("market_id") or f"market_{idx}"
                market_display = (
                    market.get("question") or 
                    market.get("title") or 
                    market.get("slug") or 
                    market_id
                )
                
                # Check if BTC market (returns tuple with reason)
                is_btc, btc_reason = self.is_btc_market(market)
                if not is_btc:
                    if idx < 10:  # Log first 10 non-BTC markets for debugging
                        logger.debug(f"[{idx}] Skipping '{market_display}': {btc_reason}")
                    continue
                
                btc_count += 1
                # Log market_slug for debugging (as requested)
                market_slug = market.get("market_slug") or market.get("slug") or "N/A"
                logger.info(f"[{idx}] ✓ BTC market found: '{market_display}' | market_slug='{market_slug}' | {btc_reason}")
                
                # Check if in time window
                in_window, time_reason = self.is_market_in_time_window(market)
                if not in_window:
                    logger.info(f"[{idx}] Skipping BTC market '{market_display}': {time_reason}")
                    continue
                
                time_window_count += 1
                logger.info(f"[{idx}] ✓ Time window check passed: '{market_display}' - {time_reason}")
                
                # Check if active and accepting orders
                if not self.is_market_active(market):
                    logger.info(f"[{idx}] Skipping BTC market '{market_display}': Market not active or not accepting orders")
                    continue
                
                active_count += 1
                logger.debug(f"[{idx}] ✓ Active check passed: '{market_display}'")
                
                # Check spread (must be <= MAX_SPREAD_USD)
                spread = self.get_market_spread(market)
                if spread is None:
                    logger.info(f"[{idx}] Skipping BTC market '{market_display}': No orderbook data available")
                    continue
                
                if spread > MAX_SPREAD_USD:
                    logger.info(
                        f"[{idx}] Skipping BTC market '{market_display}': "
                        f"Spread ${spread:.4f} > ${MAX_SPREAD_USD} (too wide)"
                    )
                    continue
                
                spread_count += 1
                
                # All checks passed
                volume = self.get_market_volume(market)
                time_remaining = self.get_time_remaining_minutes(market)
                filtered.append(market)
                logger.info(
                    f"[{idx}] ✓✓✓ VALID BTC 15-min market: '{market_display}' | "
                    f"Time: {time_remaining:.1f} mins | Spread: ${spread:.4f} | Volume: ${volume:.2f}"
                )
                
            except Exception as e:
                logger.warning(f"Error filtering market {idx} ({market.get('id', 'unknown')}): {e}")
                continue
        
        logger.info("=" * 80)
        logger.info("FILTER SUMMARY:")
        logger.info(f"  Total markets checked: {len(markets)}")
        logger.info(f"  BTC markets found: {btc_count}")
        logger.info(f"  In time window (3-20 mins): {time_window_count}")
        logger.info(f"  Active and accepting orders: {active_count}")
        logger.info(f"  Valid spread (<= ${MAX_SPREAD_USD}): {spread_count}")
        logger.info(f"  ✓ VALID markets: {len(filtered)}")
        logger.info("=" * 80)
        
        return filtered
    
    def get_best_btc_market(self) -> Optional[Dict]:
        """
        Scan for the best BTC 15-minute market with pagination
        
        Returns:
            Best market dictionary (highest volume) or None if no suitable markets found
        """
        try:
            logger.info("=" * 80)
            logger.info("SCANNING FOR BTC 15-MINUTE MARKETS")
            logger.info("=" * 80)
            
            # Log current UTC time for debugging
            now_utc = self.get_utc_now()
            logger.info(f"Current UTC time: {now_utc.isoformat()}")
            
            # Reset first market logging flag
            self.first_market_logged = False
            
            # Fetch all markets with pagination (no limit on return)
            all_markets = self.fetch_all_markets_with_pagination(max_markets=1000)
            
            if not all_markets:
                logger.warning("No markets returned from API")
                return None
            
            logger.info(f"Total markets fetched: {len(all_markets)}")
            
            # Filter to BTC 15-minute markets (processes ALL markets, no slicing)
            btc_markets = self.filter_btc_markets(all_markets)
            
            if not btc_markets:
                logger.warning("=" * 80)
                logger.warning("NO VALID BTC 15-MINUTE MARKETS FOUND")
                logger.warning("=" * 80)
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
            market_question = (
                best_market.get("question") or 
                best_market.get("title") or 
                best_market.get("slug") or 
                best_market.get("id", "unknown")
            )
            
            logger.info("=" * 80)
            logger.info(f"✓ BEST BTC 15-MIN MARKET SELECTED:")
            logger.info(f"  Question: {market_question}")
            logger.info(f"  Market ID: {best_market.get('id', 'unknown')}")
            logger.info(f"  Time Remaining: {time_remaining:.1f} minutes")
            logger.info(f"  Volume: ${self.get_market_volume(best_market):.2f}")
            logger.info("=" * 80)
            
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
