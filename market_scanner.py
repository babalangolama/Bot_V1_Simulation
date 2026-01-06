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
        Predictive Slug Method: Directly fetch market by predicted slug pattern
        Checks multiple intervals to avoid zombie markets
        Only accepts markets with 0 < time_remaining < 20 minutes
        
        Returns:
            Normalized market dictionary if found, None otherwise
        """
        logger.info("=" * 80)
        logger.info("PREDICTIVE SLUG METHOD: Direct market fetch by slug pattern")
        logger.info("Searching up to 8 hours ahead (ET time alignment)")
        logger.info("=" * 80)
        
        # Step 1: Get STRICT UTC time
        now_utc = self.get_utc_now()
        current_unix_utc = int(now_utc.timestamp())
        
        # Step 2: Calculate base timestamp (current 15-minute interval start)
        # Math: (current_unix_utc // 900) * 900
        base_ts = (current_unix_utc // 900) * 900
        
        logger.info(f"Current UTC time: {now_utc.isoformat()}")
        logger.info(f"Current Unix UTC: {current_unix_utc}")
        logger.info(f"Base timestamp (15m interval): {base_ts}")
        
        # Step 3: Loop through next 32 intervals (8 hours = 32 * 15 minutes)
        # This accounts for ET time alignment (markets scheduled in ET, not UTC)
        # Example: UTC 15:11 might need to find market at 19:00 UTC (4-hour ET offset)
        valid_markets = []  # Store all valid markets found
        
        for i in range(32):
            target_ts = base_ts + (i * 900)  # 0, 900, 1800, ... up to 8 hours
            predicted_slug = f"btc-updown-15m-{target_ts}"
            
            logger.debug(f"Checking interval {i+1}/32: {predicted_slug} (timestamp: {target_ts})")
            
            # Step 4: Fetch event by slug
            market = self._fetch_event_by_slug(predicted_slug)
            
            if market:
                # Step 5: The Filter - Only accept if 2 < time_remaining < 480 minutes
                time_remaining = market.get('time_remaining')
                
                if time_remaining is None:
                    logger.debug(f"  Market found but time_remaining is None - skipping")
                    continue
                
                # Filter: Market is "Live" if 0 < time_remaining < 20 minutes
                if time_remaining <= 0:
                    logger.debug(f"  Market found but expired (time_remaining: {time_remaining:.1f} mins <= 0) - skipping zombie")
                    continue
                
                if time_remaining >= 20.0:
                    logger.debug(f"  Market found but too far in future (time_remaining: {time_remaining:.1f} mins >= 20) - skipping")
                    continue
                
                # Valid market found - store it
                valid_markets.append((time_remaining, market))
                logger.info(
                    f"  ✓ Valid market found: {market['slug']} | "
                    f"Ends at: {market.get('end_time', 'N/A')} UTC | "
                    f"Remaining: {time_remaining:.1f} mins"
                )
        
        # Step 6: If multiple markets found, pick the one with SMALLEST time_remaining > 2
        if valid_markets:
            # Sort by time_remaining (ascending) - smallest first
            valid_markets.sort(key=lambda x: x[0])
            time_remaining, best_market = valid_markets[0]
            
            logger.info("=" * 80)
            logger.info(f"✓✓✓ TARGET LOCKED! ✓✓✓")
            logger.info(f"  Market ID: {best_market['id']}")
            logger.info(f"  Slug: {best_market['slug']}")
            logger.info(f"  Time Remaining: {time_remaining:.1f} minutes")
            logger.info(f"  End Time: {best_market.get('end_time', 'N/A')}")
            logger.info(f"  Found {len(valid_markets)} valid markets, selected closest one")
            logger.info("=" * 80)
            self.last_scan_time = self.get_utc_now()
            return best_market
        
        # Step 7: Fallback to limited search only if all slugs fail
        logger.warning("No valid markets found in 32 intervals - falling back to limited search")
        return self._fallback_limited_search()
    
    def _fetch_event_by_slug(self, slug: str) -> Optional[Dict]:
        """
        Directly fetch event by slug from Gamma API
        
        Args:
            slug: Event slug (e.g., "btc-updown-15m-1767446100")
            
        Returns:
            Normalized market dictionary if found, None otherwise
        """
        events_slug_endpoint = f"https://gamma-api.polymarket.com/events/slug/{slug}"
        
        logger.info(f"Fetching: {events_slug_endpoint}")
        
        try:
            response = requests.get(events_slug_endpoint, timeout=10)
            
            # Handle 404 (event not found)
            if response.status_code == 404:
                logger.debug(f"Event not found (404): {slug}")
                return None
            
            response.raise_for_status()
            event_data = response.json()
            
            # Handle empty response
            if not event_data:
                logger.debug(f"Empty response for slug: {slug}")
                return None
            
            # The endpoint returns a single Event object
            if not isinstance(event_data, dict):
                logger.warning(f"Unexpected response format for slug: {slug}")
                return None
            
            # Access the markets list inside the event
            markets = event_data.get("markets") or event_data.get("outcomes") or []
            
            if not isinstance(markets, list) or len(markets) == 0:
                logger.debug(f"No markets found in event: {slug}")
                return None
            
            logger.info(f"Found event with {len(markets)} markets")
            
            # CRITICAL: Find the market where slug matches our predicted slug
            # We MUST use the market's endDateISO, NOT the event's endDateISO
            target_market = None
            for market in markets:
                if not isinstance(market, dict):
                    continue
                
                market_slug = market.get("slug") or market.get("market_slug") or ""
                # Exact match is preferred
                if market_slug == slug:
                    target_market = market
                    logger.debug(f"Found exact slug match: {market_slug}")
                    break
                # Also check if slug is contained (for variations)
                elif slug in market_slug or market_slug in slug:
                    target_market = market
                    logger.debug(f"Found partial slug match: {market_slug}")
                    break
            
            # If exact match not found, use first market (should be the right one)
            if not target_market and len(markets) > 0:
                target_market = markets[0]
                logger.warning(f"Using first market (slug match not found, using: {target_market.get('slug', 'unknown')})")
            
            if not target_market:
                logger.warning(f"No valid market found in event: {slug}")
                return None
            
            # Extract data from the market
            market_id = target_market.get("id") or target_market.get("market_id") or target_market.get("conditionId")
            condition_id = target_market.get("conditionId") or target_market.get("condition_id") or market_id
            
            # CRITICAL FIX: Extract endDateISO from the MARKET object, NOT the event
            # The event's endDateISO is set to midnight (00:00) and is WRONG
            # The market's endDateISO is the true resolution time (e.g., 15:30 UTC)
            # DO NOT use event_data.get("endDateISO") - ALWAYS use target_market.get("endDateISO")
            end_date_iso = (
                target_market.get("endDateISO") or 
                target_market.get("endDateIso") or 
                target_market.get("end_date_iso") or
                target_market.get("endDate") or
                target_market.get("end_date")
            )
            
            if not end_date_iso:
                logger.warning(f"Market missing endDateISO: {slug}")
                # Log what fields are available for debugging
                logger.debug(f"Available market fields: {list(target_market.keys())}")
                return None
            
            # Parse end time (UTC)
            end_time = self._parse_datetime(end_date_iso)
            if not end_time:
                logger.warning(f"Could not parse endDateISO: {end_date_iso}")
                return None
            
            # Calculate time remaining
            time_remaining = self._calculate_time_remaining(end_time)
            if time_remaining is None:
                logger.warning(f"Could not calculate time remaining")
                return None
            
            # DEBUGGING: Log the true market expiry vs event expiry
            event_end_date = event_data.get("endDateISO") or event_data.get("endDateIso") or "N/A"
            logger.info(
                f"[SCANNER] Found true market expiry: {end_time.isoformat()} | "
                f"Real time left: {time_remaining:.1f} mins | "
                f"(Event expiry was: {event_end_date})"
            )
            
            # Log clearly: "Checking Market: {slug} | Ends at: {market_end_time} UTC | Remaining: {time_remaining} mins"
            logger.info(
                f"Checking Market: {slug} | "
                f"Ends at: {end_time.isoformat()} UTC | "
                f"Remaining: {time_remaining:.1f} mins"
            )
            
            # Extract clobTokenIds (can be JSON string or list)
            clob_token_ids = target_market.get("clobTokenIds") or target_market.get("clob_token_ids")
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
                yes_token_id, no_token_id = self._extract_token_ids(target_market)
            
            if not yes_token_id or not no_token_id:
                logger.warning(f"Market missing token IDs: {slug}")
                return None
            
            # Build normalized market (Golden Rule compatibility)
            normalized = {
                "id": market_id,
                "condition_id": condition_id,
                "slug": target_market.get("slug") or slug,
                "end_time": end_time,
                "end_date_iso": end_time.isoformat(),
                "yes_token_id": yes_token_id,
                "no_token_id": no_token_id,
                "question": target_market.get("question") or target_market.get("title") or target_market.get("name") or event_data.get("title", ""),
                "title": target_market.get("title") or target_market.get("question") or target_market.get("name") or event_data.get("title", ""),
                "active": target_market.get("active", True),
                "closed": target_market.get("closed", False),
                "time_remaining": time_remaining,  # Include for bot compatibility
                "_raw": target_market
            }
            
            return normalized
            
        except requests.exceptions.HTTPError as e:
            if e.response.status_code == 404:
                logger.debug(f"Event not found (404): {slug}")
                return None
            logger.error(f"HTTP error fetching event by slug {slug}: {e}")
            return None
        except Exception as e:
            logger.error(f"Error fetching event by slug {slug}: {e}", exc_info=True)
            return None
    
    def _fallback_limited_search(self) -> Optional[Dict]:
        """
        Limited fallback search: Only used if both predicted slugs fail
        Uses minimal search to find current market
        
        Returns:
            Normalized market dictionary if found, None otherwise
        """
        logger.info("=" * 80)
        logger.info("FALLBACK: Limited search (predicted slugs failed)")
        logger.info("=" * 80)
        
        now_utc = self.get_utc_now()
        target_window_end = now_utc + timedelta(minutes=15)
        
        # Very limited search - only check recent markets
        markets_endpoint = "https://gamma-api.polymarket.com/markets"
        params = {
            "query": "btc-updown-15m",
            "active": "true",
            "closed": "false",
            "order": "endDate",
            "ascending": "true",
            "limit": 10  # Very limited - only check 10 most recent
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
            
            logger.info(f"Fallback: Checking {len(markets_list)} markets")
            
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
                
                # TIME CHECK
                if end_time < now_utc:
                    continue  # Skip zombies
                
                # Check if within live trading window
                if now_utc <= end_time <= target_window_end:
                    time_remaining = self._calculate_time_remaining(end_time)
                    normalized["time_remaining"] = time_remaining
                    
                    logger.info("=" * 80)
                    logger.info(f"✓✓✓ LIVE MARKET FOUND (Fallback)! ✓✓✓")
                    logger.info(f"  Market ID: {normalized['id']}")
                    logger.info(f"  Slug: {slug}")
                    logger.info(f"  Time Remaining: {time_remaining:.1f} minutes")
                    logger.info("=" * 80)
                    
                    self.last_scan_time = self.get_utc_now()
                    return normalized
            
            logger.warning("No live market found in fallback search")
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
