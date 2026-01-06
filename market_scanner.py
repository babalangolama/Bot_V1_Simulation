"""
BTC 15-Minute Market Scanner
Smart scanner that scrolls through timeline to find current live 15-minute BTC market
Uses requests directly to avoid ClobClient argument errors
"""
import logging
import json
import requests
from typing import Dict, List, Optional, Tuple
from datetime import datetime, timezone, timedelta
from dateutil import parser as date_parser
from config import MIN_MINUTES_TO_EXPIRY

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


class MarketScanner:
    """Smart scanner for BTC 15-minute price prediction markets"""
    
    def __init__(self, market_client=None):
        """
        Initialize the BTC market scanner
        
        Args:
            market_client: MarketClient instance (kept for compatibility, but not used for fetching)
        """
        self.market_client = market_client
        self.last_scan_time = None
        self.api_endpoint = "https://gamma-api.polymarket.com/markets"
    
    def get_utc_now(self) -> datetime:
        """
        Get current UTC time (explicitly force UTC to avoid timezone issues)
        
        Returns:
            Current datetime in UTC timezone
        """
        return datetime.now(timezone.utc)
    
    def _parse_datetime(self, value) -> Optional[datetime]:
        """
        Parse various datetime formats into UTC datetime object
        
        Args:
            value: Datetime value (string, timestamp, or datetime object)
            
        Returns:
            Datetime object in UTC timezone, or None if parsing fails
        """
        if value is None:
            return None
        
        try:
            if isinstance(value, datetime):
                dt_obj = value
                if dt_obj.tzinfo is None:
                    dt_obj = dt_obj.replace(tzinfo=timezone.utc)
                else:
                    dt_obj = dt_obj.astimezone(timezone.utc)
                return dt_obj
            elif isinstance(value, (int, float)):
                # Timestamp (milliseconds or seconds)
                if value > 1e10:  # Milliseconds
                    dt_obj = datetime.fromtimestamp(value / 1000, tz=timezone.utc)
                else:
                    dt_obj = datetime.fromtimestamp(value, tz=timezone.utc)
                return dt_obj
            elif isinstance(value, str):
                # Use dateutil parser
                dt_obj = date_parser.parse(value)
                # Ensure UTC timezone
                if dt_obj.tzinfo is None:
                    dt_obj = dt_obj.replace(tzinfo=timezone.utc)
                else:
                    dt_obj = dt_obj.astimezone(timezone.utc)
                return dt_obj
        except Exception as e:
            logger.debug(f"Could not parse datetime value {value}: {e}")
        
        return None
    
    def _extract_token_ids(self, market: Dict) -> Tuple[Optional[str], Optional[str]]:
        """
        Extract YES and NO token IDs from market data
        Handles clobTokenIds as JSON string or nested structures
        
        Args:
            market: Market dictionary from API
            
        Returns:
            Tuple of (yes_token_id, no_token_id) or (None, None) if not found
        """
        yes_token_id = None
        no_token_id = None
        
        # Try direct fields first
        if "yesTokenId" in market:
            yes_token_id = market["yesTokenId"]
        elif "yes_token_id" in market:
            yes_token_id = market["yes_token_id"]
        
        if "noTokenId" in market:
            no_token_id = market["noTokenId"]
        elif "no_token_id" in market:
            no_token_id = market["no_token_id"]
        
        # Try clobTokenIds (can be string or list)
        clob_token_ids = None
        if "clobTokenIds" in market:
            clob_token_ids = market["clobTokenIds"]
        elif "clob_token_ids" in market:
            clob_token_ids = market["clob_token_ids"]
        
        if clob_token_ids:
            try:
                # If it's a JSON string, parse it
                if isinstance(clob_token_ids, str):
                    clob_token_ids = json.loads(clob_token_ids)
                
                # If it's a list, extract YES (index 0) and NO (index 1)
                if isinstance(clob_token_ids, list):
                    if len(clob_token_ids) >= 1:
                        yes_token_id = clob_token_ids[0]
                    if len(clob_token_ids) >= 2:
                        no_token_id = clob_token_ids[1]
            except (json.JSONDecodeError, TypeError, IndexError) as e:
                logger.debug(f"Could not parse clobTokenIds: {e}")
        
        # Try nested structure: market['markets'][0]['clobTokenIds']
        if not yes_token_id or not no_token_id:
            if "markets" in market and isinstance(market["markets"], list) and len(market["markets"]) > 0:
                nested_market = market["markets"][0]
                nested_clob_ids = nested_market.get("clobTokenIds") or nested_market.get("clob_token_ids")
                if nested_clob_ids:
                    try:
                        if isinstance(nested_clob_ids, str):
                            nested_clob_ids = json.loads(nested_clob_ids)
                        if isinstance(nested_clob_ids, list):
                            if len(nested_clob_ids) >= 1 and not yes_token_id:
                                yes_token_id = nested_clob_ids[0]
                            if len(nested_clob_ids) >= 2 and not no_token_id:
                                no_token_id = nested_clob_ids[1]
                    except (json.JSONDecodeError, TypeError, IndexError) as e:
                        logger.debug(f"Could not parse nested clobTokenIds: {e}")
        
        # Try tokens array
        if not yes_token_id or not no_token_id:
            if "tokens" in market and isinstance(market["tokens"], list):
                tokens = market["tokens"]
                if len(tokens) >= 1:
                    if isinstance(tokens[0], dict):
                        yes_token_id = tokens[0].get("token_id") or tokens[0].get("id") or tokens[0].get("clobTokenId")
                    elif isinstance(tokens[0], str):
                        yes_token_id = tokens[0]
                if len(tokens) >= 2:
                    if isinstance(tokens[1], dict):
                        no_token_id = tokens[1].get("token_id") or tokens[1].get("id") or tokens[1].get("clobTokenId")
                    elif isinstance(tokens[1], str):
                        no_token_id = tokens[1]
        
        return (yes_token_id, no_token_id)
    
    def _normalize_market_data(self, market: Dict) -> Optional[Dict]:
        """
        Extract and normalize market data
        
        Args:
            market: Raw market dictionary from API
            
        Returns:
            Normalized market dictionary or None if invalid
        """
        try:
            # Extract basic fields
            market_id = market.get("id") or market.get("market_id") or market.get("conditionId")
            condition_id = market.get("conditionId") or market.get("condition_id") or market_id
            slug = market.get("slug") or market.get("market_slug") or ""
            
            # Extract end time
            end_time = None
            end_time_fields = [
                "endDateIso",
                "end_date_iso",
                "endDateISO",
                "endDate",
                "end_date",
                "endTime",
                "end_time",
                "expiresAt",
                "expires_at"
            ]
            
            for field in end_time_fields:
                if field in market:
                    end_time = self._parse_datetime(market[field])
                    if end_time:
                        break
            
            if not end_time:
                logger.debug(f"Market {market_id} has no valid end time")
                return None
            
            # Extract token IDs
            yes_token_id, no_token_id = self._extract_token_ids(market)
            
            # Build normalized market
            normalized = {
                "id": market_id,
                "condition_id": condition_id,
                "slug": slug,
                "end_time": end_time,
                "end_date_iso": end_time.isoformat() if end_time else None,
                "yes_token_id": yes_token_id,
                "no_token_id": no_token_id,
                "question": market.get("question") or market.get("title") or market.get("name") or "",
                "title": market.get("title") or market.get("question") or market.get("name") or "",
                "active": market.get("active", True),
                "closed": market.get("closed", False),
                "_raw": market  # Keep raw data for debugging
            }
            
            return normalized
            
        except Exception as e:
            logger.error(f"Error normalizing market data: {e}", exc_info=True)
            return None
    
    def _calculate_time_remaining(self, end_time: datetime) -> Optional[float]:
        """
        Calculate time remaining until market expiry in minutes
        
        Args:
            end_time: Market end time (UTC)
            
        Returns:
            Time remaining in minutes, or None if calculation fails
        """
        try:
            now_utc = self.get_utc_now()
            time_remaining_seconds = (end_time - now_utc).total_seconds()
            time_remaining_minutes = time_remaining_seconds / 60.0
            return time_remaining_minutes
        except Exception as e:
            logger.debug(f"Error calculating time remaining: {e}")
            return None
    
    def find_live_btc_market(self) -> Optional[Dict]:
        """
        Optimized discovery: Find active BTC 15-minute market ending in next 0-15 minutes
        Sorts by endDate (ascending) to find soonest ending markets first
        
        Returns:
            Normalized market dictionary if found, None otherwise
        """
        logger.info("=" * 80)
        logger.info("OPTIMIZED DISCOVERY: Looking for live BTC 15-minute market")
        logger.info("Sorting by endDate (ascending) - soonest ending first")
        logger.info("Target window: 0-15 minutes remaining")
        logger.info("=" * 80)
        
        now_utc = self.get_utc_now()
        target_window_end = now_utc + timedelta(minutes=15)
        
        # PRIMARY: Try /events endpoint with full title query
        events_endpoint = "https://gamma-api.polymarket.com/events"
        params = {
            "query": "Bitcoin Up or Down",  # Full title for better filtering
            "active": "true",
            "closed": "false",
            "order": "endDate",      # Sort by when they end
            "ascending": "true",     # Soonest ending first
            "limit": 50              # Fetch enough to skip potential zombies
        }
        
        # Log the URL being called
        from urllib.parse import urlencode
        query_string = urlencode(params)
        full_url = f"{events_endpoint}?{query_string}"
        logger.info(f"HTTP Request URL: {full_url}")
        
        try:
            response = requests.get(events_endpoint, params=params, timeout=10)
            response.raise_for_status()
            data = response.json()
            
            # Handle response structure
            events_list = []
            if isinstance(data, list):
                events_list = data
            elif isinstance(data, dict):
                events_list = data.get("events") or data.get("data") or data.get("results") or []
            
            if not events_list:
                logger.warning("No events returned from /events endpoint - trying fallback")
                return self._fallback_markets_search()
            
            logger.info(f"Received {len(events_list)} events from /events endpoint")
            
            zombie_count = 0
            future_count = 0
            slug_mismatch_count = 0
            
            # Iterate through events and their markets
            for event in events_list:
                if not isinstance(event, dict):
                    continue
                
                event_title = event.get("title") or event.get("name") or event.get("question") or "Unknown"
                markets = event.get("markets") or event.get("outcomes") or []
                
                if not isinstance(markets, list):
                    continue
                
                logger.info(f"Found Event: '{event_title}'. Checking {len(markets)} sub-markets...")
                
                # Process each market in the event
                for market in markets:
                    if not isinstance(market, dict):
                        continue
                    
                    # Extract slug
                    slug = market.get("slug") or market.get("market_slug") or ""
                    
                    # STRICT SLUG FILTER: Must contain "btc-updown-15m"
                    if "btc-updown-15m" not in slug.lower():
                        slug_mismatch_count += 1
                        logger.debug(f"  Skipped (slug mismatch): '{slug}'")
                        continue
                    
                    # Extract endDateISO
                    end_date_iso = (
                        market.get("endDateISO") or 
                        market.get("endDateIso") or 
                        market.get("end_date_iso") or
                        market.get("endDate") or
                        market.get("end_date")
                    )
                    
                    if not end_date_iso:
                        logger.debug(f"  Skipped (no endDateISO): '{slug}'")
                        continue
                    
                    # Parse end time (UTC)
                    end_time = self._parse_datetime(end_date_iso)
                    if not end_time:
                        logger.debug(f"  Skipped (invalid endDateISO): '{slug}'")
                        continue
                    
                    # TIME CHECK (The Zombie Killer)
                    # Use current UTC time for comparison
                    if end_time < now_utc:
                        # Zombie market - expired but still marked active
                        zombie_count += 1
                        time_past = (now_utc - end_time).total_seconds() / 60.0
                        logger.info(f"  ⚠️  Skipping zombie ending at {end_time.isoformat()} ({time_past:.1f} mins ago)")
                        continue
                    
                    # Check if within live trading window: now <= endDate <= (now + 15 minutes)
                    if now_utc <= end_time <= target_window_end:
                        # MATCH FOUND! This is our live trading window
                        time_remaining = self._calculate_time_remaining(end_time)
                        
                        # Extract data from nested structure
                        market_id = market.get("id") or market.get("market_id") or market.get("conditionId")
                        condition_id = market.get("conditionId") or market.get("condition_id") or market_id
                        
                        # Extract clobTokenIds (can be JSON string or list)
                        clob_token_ids = market.get("clobTokenIds") or market.get("clob_token_ids")
                        yes_token_id = None
                        no_token_id = None
                        
                        if clob_token_ids:
                            try:
                                # If it's a JSON string, parse it
                                if isinstance(clob_token_ids, str):
                                    clob_token_ids = json.loads(clob_token_ids)
                                
                                # Extract YES (index 0) and NO (index 1)
                                if isinstance(clob_token_ids, list):
                                    if len(clob_token_ids) >= 1:
                                        yes_token_id = clob_token_ids[0]
                                    if len(clob_token_ids) >= 2:
                                        no_token_id = clob_token_ids[1]
                            except (json.JSONDecodeError, TypeError, IndexError) as e:
                                logger.debug(f"Could not parse clobTokenIds: {e}")
                        
                        # If token IDs not found in clobTokenIds, try other fields
                        if not yes_token_id or not no_token_id:
                            yes_token_id, no_token_id = self._extract_token_ids(market)
                        
                        if not yes_token_id or not no_token_id:
                            logger.warning(f"  Skipped (missing token IDs): '{slug}'")
                            continue
                        
                        # Build normalized market
                        normalized = {
                            "id": market_id,
                            "condition_id": condition_id,
                            "slug": slug,
                            "end_time": end_time,
                            "end_date_iso": end_time.isoformat(),
                            "yes_token_id": yes_token_id,
                            "no_token_id": no_token_id,
                            "question": market.get("question") or market.get("title") or market.get("name") or event_title,
                            "title": market.get("title") or market.get("question") or market.get("name") or event_title,
                            "active": market.get("active", True),
                            "closed": market.get("closed", False),
                            "_raw": market
                        }
                        
                        logger.info("=" * 80)
                        logger.info(f"✓✓✓ LIVE MARKET FOUND! ✓✓✓")
                        logger.info(f"  Market ID: {market_id}")
                        logger.info(f"  Condition ID: {condition_id}")
                        logger.info(f"  Slug: {slug}")
                        logger.info(f"  Question: {normalized['question']}")
                        logger.info(f"  Time Remaining: {time_remaining:.1f} minutes")
                        logger.info(f"  End Time: {end_time.isoformat()}")
                        logger.info(f"  YES Token ID: {yes_token_id}")
                        logger.info(f"  NO Token ID: {no_token_id}")
                        logger.info("=" * 80)
                        logger.info(f"Scan Summary: Zombies: {zombie_count} | Future: {future_count} | Slug Mismatch: {slug_mismatch_count}")
                        logger.info("=" * 80)
                        
                        self.last_scan_time = self.get_utc_now()
                        return normalized
                    
                    elif end_time > target_window_end:
                        # Future market - ending in more than 15 minutes
                        future_count += 1
                        time_remaining = self._calculate_time_remaining(end_time)
                        logger.info(f"  ⏭️  Skipping future ending in {time_remaining:.1f} mins (at {end_time.isoformat()})")
                        # Continue searching - might find one in our window
                        continue
            
            # No match found in events
            logger.warning("=" * 80)
            logger.warning(f"No live market found in 0-15 minute window")
            logger.warning(f"Scan Summary: Zombies: {zombie_count} | Future: {future_count} | Slug Mismatch: {slug_mismatch_count}")
            logger.warning("Trying fallback to /markets endpoint...")
            logger.warning("=" * 80)
            return self._fallback_markets_search()
            
        except requests.exceptions.RequestException as e:
            logger.error(f"HTTP error on /events endpoint: {e}")
            logger.info("Falling back to /markets endpoint...")
            return self._fallback_markets_search()
        except Exception as e:
            logger.error(f"Error processing /events endpoint: {e}", exc_info=True)
            logger.info("Falling back to /markets endpoint...")
            return self._fallback_markets_search()
    
    def _fallback_markets_search(self) -> Optional[Dict]:
        """
        Fallback: Try /markets endpoint with same query and endDate sorting if /events fails
        
        Returns:
            Normalized market dictionary if found, None otherwise
        """
        logger.info("=" * 80)
        logger.info("FALLBACK: Trying /markets endpoint with query='btc-updown-15m'")
        logger.info("Sorting by endDate (ascending) - soonest ending first")
        logger.info("=" * 80)
        
        now_utc = self.get_utc_now()
        target_window_end = now_utc + timedelta(minutes=15)
        
        markets_endpoint = "https://gamma-api.polymarket.com/markets"
        params = {
            "query": "btc-updown-15m",
            "active": "true",
            "closed": "false",
            "order": "endDate",      # Sort by when they end
            "ascending": "true",     # Soonest ending first
            "limit": 50              # Fetch enough to skip potential zombies
        }
        
        # Log the URL being called
        from urllib.parse import urlencode
        query_string = urlencode(params)
        full_url = f"{markets_endpoint}?{query_string}"
        logger.info(f"HTTP Request URL: {full_url}")
        
        try:
            response = requests.get(markets_endpoint, params=params, timeout=10)
            response.raise_for_status()
            data = response.json()
            
            # Handle response structure
            markets_list = []
            if isinstance(data, list):
                markets_list = data
            elif isinstance(data, dict):
                markets_list = data.get("markets") or data.get("data") or data.get("results") or []
            
            if not markets_list:
                logger.warning("No markets returned from /markets endpoint")
                return None
            
            logger.info(f"Received {len(markets_list)} markets from /markets endpoint")
            
            zombie_count = 0
            future_count = 0
            
            # Process each market
            for market in markets_list:
                if not isinstance(market, dict):
                    continue
                
                # Normalize market data
                normalized = self._normalize_market_data(market)
                if not normalized:
                    continue
                
                slug = normalized["slug"]
                end_time = normalized["end_time"]
                
                # STRICT SLUG FILTER: Must contain "btc-updown-15m"
                if "btc-updown-15m" not in slug.lower():
                    continue
                
                # TIME CHECK (The Zombie Killer)
                if end_time < now_utc:
                    # Zombie market
                    zombie_count += 1
                    time_past = (now_utc - end_time).total_seconds() / 60.0
                    logger.info(f"  ⚠️  Skipping zombie ending at {end_time.isoformat()} ({time_past:.1f} mins ago)")
                    continue
                
                # Check if within live trading window: now <= endDate <= (now + 15 minutes)
                if now_utc <= end_time <= target_window_end:
                    # MATCH!
                    time_remaining = self._calculate_time_remaining(end_time)
                    
                    logger.info("=" * 80)
                    logger.info(f"✓✓✓ LIVE MARKET FOUND (Fallback)! ✓✓✓")
                    logger.info(f"  Market ID: {normalized['id']}")
                    logger.info(f"  Slug: {slug}")
                    logger.info(f"  Time Remaining: {time_remaining:.1f} minutes")
                    logger.info(f"  End Time: {end_time.isoformat()}")
                    logger.info(f"  YES Token ID: {normalized['yes_token_id']}")
                    logger.info(f"  NO Token ID: {normalized['no_token_id']}")
                    logger.info("=" * 80)
                    logger.info(f"Scan Summary: Zombies: {zombie_count} | Future: {future_count}")
                    logger.info("=" * 80)
                    
                    self.last_scan_time = self.get_utc_now()
                    return normalized
                
                elif end_time > target_window_end:
                    # Future market
                    future_count += 1
                    time_remaining = self._calculate_time_remaining(end_time)
                    logger.info(f"  ⏭️  Skipping future ending in {time_remaining:.1f} mins (at {end_time.isoformat()})")
                    continue
            
            logger.warning("=" * 80)
            logger.warning(f"No live market found in 0-15 minute window (Fallback)")
            logger.warning(f"Scan Summary: Zombies: {zombie_count} | Future: {future_count}")
            logger.warning("=" * 80)
            return None
            
        except Exception as e:
            logger.error(f"Error in fallback search: {e}", exc_info=True)
            return None
    
    def get_best_market(self) -> Optional[Dict]:
        """
        Get the best available BTC 15-minute market
        Alias for find_live_btc_market for compatibility
        
        Returns:
            Market dictionary or None
        """
        return self.find_live_btc_market()
    
    def get_market_token_ids(self, market: Dict) -> Tuple[Optional[str], Optional[str]]:
        """
        Extract YES and NO token IDs from market data
        Compatibility method for existing code
        
        Args:
            market: Market dictionary (normalized or raw)
            
        Returns:
            Tuple of (yes_token_id, no_token_id) or (None, None) if not found
        """
        # If market is already normalized, use stored token IDs
        if "yes_token_id" in market and "no_token_id" in market:
            return (market.get("yes_token_id"), market.get("no_token_id"))
        
        # Otherwise, extract from raw data
        return self._extract_token_ids(market)
    
    def get_time_remaining_minutes(self, market: Dict) -> Optional[float]:
        """
        Get time remaining until market expiry in minutes
        
        Args:
            market: Market dictionary (normalized or raw)
            
        Returns:
            Time remaining in minutes, or None if cannot determine
        """
        # If market is normalized, use stored end_time
        if "end_time" in market and isinstance(market["end_time"], datetime):
            return self._calculate_time_remaining(market["end_time"])
        
        # Otherwise, parse from raw data
        end_time = None
        end_time_fields = [
            "endDateIso",
            "end_date_iso",
            "endDateISO",
            "endDate",
            "end_date",
            "endTime",
            "end_time",
            "expiresAt",
            "expires_at"
        ]
        
        for field in end_time_fields:
            if field in market:
                end_time = self._parse_datetime(market[field])
                if end_time:
                    break
        
        if end_time:
            return self._calculate_time_remaining(end_time)
        
        return None
    
    def is_market_expiring_soon(self, market: Dict) -> bool:
        """
        Check if market is expiring soon (within MIN_MINUTES_TO_EXPIRY)
        
        Args:
            market: Market dictionary
            
        Returns:
            True if expiring soon, False otherwise
        """
        time_remaining = self.get_time_remaining_minutes(market)
        if time_remaining is None:
            return False
        return time_remaining <= MIN_MINUTES_TO_EXPIRY
