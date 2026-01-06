"""
BTC 15-Minute Market Scanner
Smart scanner that scrolls through timeline to find current live 15-minute BTC market
Uses requests directly to avoid ClobClient argument errors
"""
import logging
import json
import requests
from typing import Dict, List, Optional, Tuple
from datetime import datetime, timezone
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
    
    def find_live_btc_market(self, max_pages: int = 50) -> Optional[Dict]:
        """
        Smart scan loop: Scroll through timeline to find current live 15-minute BTC market
        
        Args:
            max_pages: Maximum number of pages to scan (default: 50 = 5000 markets)
            
        Returns:
            Normalized market dictionary if found, None otherwise
        """
        logger.info("=" * 80)
        logger.info("STARTING SMART SCAN: Looking for live BTC 15-minute market")
        logger.info("=" * 80)
        
        offset = 0
        limit = 100
        page_count = 0
        total_checked = 0
        expired_count = 0
        future_count = 0
        slug_mismatch_count = 0
        
        while page_count < max_pages:
            try:
                page_count += 1
                
                # Build request parameters
                params = {
                    "limit": limit,
                    "active": "true",
                    "tag_slug": "bitcoin",
                    "order": "endDate",
                    "ascending": "true",
                    "offset": offset
                }
                
                logger.info(f"Page {page_count}: Fetching markets (offset={offset}, limit={limit})...")
                
                # Make request with timeout
                response = requests.get(self.api_endpoint, params=params, timeout=10)
                response.raise_for_status()
                
                data = response.json()
                
                # Handle different response structures
                markets_list = []
                if isinstance(data, list):
                    markets_list = data
                elif isinstance(data, dict):
                    markets_list = (
                        data.get("markets") or 
                        data.get("data") or 
                        data.get("results") or 
                        data.get("events") or
                        []
                    )
                    # If markets are nested inside events
                    if not markets_list and "events" in data:
                        events = data["events"]
                        if isinstance(events, list):
                            for event in events:
                                if isinstance(event, dict):
                                    event_markets = event.get("markets") or event.get("outcomes") or []
                                    if isinstance(event_markets, list):
                                        markets_list.extend(event_markets)
                
                if not markets_list:
                    logger.info(f"Page {page_count}: No more markets found - stopping scan")
                    break
                
                logger.info(f"Page {page_count}: Received {len(markets_list)} markets")
                
                # Process each market in this page
                for market in markets_list:
                    total_checked += 1
                    
                    # Normalize market data
                    normalized = self._normalize_market_data(market)
                    if not normalized:
                        continue
                    
                    slug = normalized["slug"]
                    end_time = normalized["end_time"]
                    
                    # STRICT SLUG FILTER: Must contain "btc-updown-15m"
                    if "btc-updown-15m" not in slug.lower():
                        slug_mismatch_count += 1
                        if total_checked <= 10:  # Log first 10 for debugging
                            logger.debug(f"  [{total_checked}] Skipped (slug mismatch): '{slug}'")
                        continue
                    
                    # Calculate time remaining
                    time_remaining = self._calculate_time_remaining(end_time)
                    if time_remaining is None:
                        continue
                    
                    # DECISION MATRIX
                    if time_remaining < 0:
                        # Zombie/Expired market
                        expired_count += 1
                        if total_checked <= 10:
                            logger.debug(f"  [{total_checked}] Skipped (expired): '{slug}' | Time: {time_remaining:.1f} mins")
                        continue
                    
                    elif 0 <= time_remaining <= 15.0:
                        # MATCH! This is our live market
                        logger.info("=" * 80)
                        logger.info(f"✓✓✓ FOUND LIVE MARKET! ✓✓✓")
                        logger.info(f"  Market ID: {normalized['id']}")
                        logger.info(f"  Slug: {slug}")
                        logger.info(f"  Question: {normalized['question']}")
                        logger.info(f"  Time Remaining: {time_remaining:.1f} minutes")
                        logger.info(f"  YES Token ID: {normalized['yes_token_id']}")
                        logger.info(f"  NO Token ID: {normalized['no_token_id']}")
                        logger.info(f"  End Time: {end_time.isoformat()}")
                        logger.info("=" * 80)
                        logger.info(f"Scan Summary: Checked {total_checked} markets | "
                                  f"Expired: {expired_count} | "
                                  f"Future: {future_count} | "
                                  f"Slug Mismatch: {slug_mismatch_count}")
                        logger.info("=" * 80)
                        
                        self.last_scan_time = self.get_utc_now()
                        return normalized
                    
                    else:  # time_remaining > 15.0
                        # Future market - stop scanning
                        future_count += 1
                        logger.info(f"  [{total_checked}] Reached future markets (time_remaining={time_remaining:.1f} mins > 15.0)")
                        logger.info(f"  Stopping scan - no live market found in current window")
                        logger.info("=" * 80)
                        logger.info(f"Scan Summary: Checked {total_checked} markets | "
                                  f"Expired: {expired_count} | "
                                  f"Future: {future_count} | "
                                  f"Slug Mismatch: {slug_mismatch_count}")
                        logger.info("=" * 80)
                        return None
                
                # Update offset for next page
                offset += limit
                
                # Log progress
                logger.info(f"Page {page_count}: Checked {total_checked} markets so far | "
                          f"Expired: {expired_count} | "
                          f"Slug Mismatch: {slug_mismatch_count}")
                
            except requests.exceptions.RequestException as e:
                logger.error(f"HTTP error on page {page_count}: {e}")
                break
            except Exception as e:
                logger.error(f"Error processing page {page_count}: {e}", exc_info=True)
                break
        
        # Reached max pages without finding a match
        logger.warning("=" * 80)
        logger.warning(f"Scan completed: Checked {total_checked} markets across {page_count} pages")
        logger.warning(f"  Expired: {expired_count} | Future: {future_count} | Slug Mismatch: {slug_mismatch_count}")
        logger.warning("No live BTC 15-minute market found")
        logger.warning("=" * 80)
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
