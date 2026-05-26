"""
Market Client Wrapper for py-clob-client
Handles connection, orderbook fetching, and order placement
HFT Support: WebSocket real-time price feeds and async market orders
"""
import os
import logging
import requests
import httpx
import asyncio
import threading
import json
import time
import functools
import websocket
from typing import Dict, Optional, List, Tuple, Callable
from decimal import Decimal, ROUND_DOWN
from dotenv import load_dotenv
from py_clob_client.client import ClobClient
from py_clob_client.clob_types import ApiCreds, OrderArgs
from py_clob_client.constants import POLYGON
from web3 import Web3
from web3.middleware import ExtraDataToPOAMiddleware
from eth_account import Account


# =============================================================================
# ERROR RECOVERY: Retry decorator with rate-limit awareness & circuit breaker
# =============================================================================

class CircuitBreaker:
    """Simple circuit breaker to prevent hammering a failing service."""

    def __init__(self, failure_threshold: int = 5, recovery_timeout: float = 30.0):
        self.failure_threshold = failure_threshold
        self.recovery_timeout = recovery_timeout
        self._failures = 0
        self._last_failure_time = 0.0
        self._state = "CLOSED"  # CLOSED = normal, OPEN = blocking, HALF_OPEN = testing
        self._lock = threading.Lock()

    @property
    def state(self) -> str:
        with self._lock:
            if self._state == "OPEN" and (time.time() - self._last_failure_time) > self.recovery_timeout:
                self._state = "HALF_OPEN"
            return self._state

    def record_success(self):
        with self._lock:
            self._failures = 0
            self._state = "CLOSED"

    def record_failure(self):
        with self._lock:
            self._failures += 1
            self._last_failure_time = time.time()
            if self._failures >= self.failure_threshold:
                self._state = "OPEN"

    def allow_request(self) -> bool:
        s = self.state
        return s in ("CLOSED", "HALF_OPEN")


def retry_with_backoff(max_retries: int = 3, base_delay: float = 1.0, circuit_breaker: CircuitBreaker = None):
    """Decorator: retries on failure with exponential backoff and rate-limit awareness."""
    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            if circuit_breaker and not circuit_breaker.allow_request():
                logging.getLogger(__name__).warning(
                    f"[CIRCUIT-BREAKER] {func.__name__} blocked (circuit OPEN). Waiting {circuit_breaker.recovery_timeout}s..."
                )
                return None

            last_exception = None
            for attempt in range(max_retries + 1):
                try:
                    result = func(*args, **kwargs)
                    if circuit_breaker:
                        circuit_breaker.record_success()
                    return result
                except requests.exceptions.HTTPError as e:
                    last_exception = e
                    status = getattr(e.response, 'status_code', 0) if hasattr(e, 'response') else 0
                    if status == 429:
                        # Rate limited - use Retry-After header or exponential backoff
                        retry_after = float(e.response.headers.get('Retry-After', base_delay * (2 ** attempt)))
                        logging.getLogger(__name__).warning(
                            f"[RATE-LIMIT] {func.__name__} rate limited (429). Waiting {retry_after:.1f}s (attempt {attempt+1}/{max_retries+1})"
                        )
                        time.sleep(retry_after)
                    elif status >= 500:
                        delay = base_delay * (2 ** attempt)
                        logging.getLogger(__name__).warning(
                            f"[RETRY] {func.__name__} server error ({status}). Retrying in {delay:.1f}s (attempt {attempt+1}/{max_retries+1})"
                        )
                        time.sleep(delay)
                    else:
                        if circuit_breaker:
                            circuit_breaker.record_failure()
                        raise
                except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                    last_exception = e
                    delay = base_delay * (2 ** attempt)
                    logging.getLogger(__name__).warning(
                        f"[RETRY] {func.__name__} connection error. Retrying in {delay:.1f}s (attempt {attempt+1}/{max_retries+1})"
                    )
                    time.sleep(delay)
                except Exception as e:
                    last_exception = e
                    if circuit_breaker:
                        circuit_breaker.record_failure()
                    if attempt < max_retries:
                        delay = base_delay * (2 ** attempt)
                        logging.getLogger(__name__).warning(
                            f"[RETRY] {func.__name__} failed: {e}. Retrying in {delay:.1f}s (attempt {attempt+1}/{max_retries+1})"
                        )
                        time.sleep(delay)
                    else:
                        raise

            if circuit_breaker:
                circuit_breaker.record_failure()
            if last_exception:
                raise last_exception
            return None
        return wrapper
    return decorator

# Load environment variables
load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


class MarketClient:
    """Wrapper class for ClobClient to handle Polymarket interactions"""
    
    def __init__(self, funder_address: Optional[str] = None, signature_type: int = 2):
        """
        Initialize the ClobClient with L2 authentication
        
        Args:
            funder_address: Optional proxy wallet address (funder). If None, uses signer address.
            signature_type: Signature type for ClobClient (0 for EOA, 2 for proxy wallet). Defaults to 2.
        """
        # Initialize fields defensively to avoid NoneType races
        self.client = None
        self.private_key = os.getenv("PRIVATE_KEY")
        self._api_key = os.getenv("POLYMARKET_API_KEY")
        self._api_secret = os.getenv("POLYMARKET_SECRET")
        self._api_passphrase = os.getenv("POLYMARKET_PASSPHRASE")
        
        # TASK 1: Store proxy wallet configuration
        self.funder_address = funder_address
        self.signature_type = signature_type
        
        # USDC.e token address on Polygon (use checksum format)
        self.usdc_address = Web3.to_checksum_address("0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174")
        # CTF (Conditional Tokens Framework) Contract Address for ERC1155 token balances (use checksum format)
        self.ctf_contract_address = Web3.to_checksum_address("0x4D97DCd97eC945f40cF65F87097ACe5EA0476045")
        
        # TASK 1: Proxy Factory Constants (Checksum format) - Official Polymarket Polygon addresses
        self.PROXY_FACTORY = Web3.to_checksum_address("0xa62454F4aaC1991C491206f0E40C7F758c616dCA")
        self.NEG_RISK_ADAPTER = Web3.to_checksum_address("0xC5d86282EFe7667a4C49339e8BfB6414790FA4ee")
        self.CTF_ADDRESS = Web3.to_checksum_address("0x4D97DCd97eC945f40cF65F87097ACe5EA0476045")
        self.USDC_ADDRESS = Web3.to_checksum_address("0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174")
        logger.info(f"[PROXY-FACTORY] Constants initialized: NegRiskAdapter={self.NEG_RISK_ADAPTER}, ProxyFactory={self.PROXY_FACTORY}")
        
        # TASK 2: Get Polygon RPC URL from .env with strict logic
        polygon_rpc_url = os.getenv("POLYGON_RPC_URL")
        if polygon_rpc_url and polygon_rpc_url.strip():
            # Private RPC URL found in .env
            polygon_rpc_url = polygon_rpc_url.strip()
            logger.info(f"[RPC-CONFIG] Using private RPC provider: {polygon_rpc_url[:50]}...")
        else:
            # POLYGON_RPC_URL is MISSING or empty
            logger.warning(
                "[RPC-WARNING] Private RPC URL not found in .env! "
                "Falling back to public RPC (slow/unstable). "
                "Add POLYGON_RPC_URL=your_alchemy_url to .env for better performance."
            )
            polygon_rpc_url = "https://polygon-rpc.com"
        
        # Initialize Web3 for balance checking and redemption
        self.w3 = Web3(Web3.HTTPProvider(polygon_rpc_url))
        # CRITICAL: Use Web3 v7 compatible middleware for Polygon
        self.w3.middleware_onion.inject(ExtraDataToPOAMiddleware, layer=0)
        
        # TASK 3: Connectivity Guard
        if not self.w3.is_connected():
            logger.critical(
                f"[RPC-CRITICAL] Web3 connection FAILED to Polygon RPC: {polygon_rpc_url}. "
                f"Balance reading and blockchain operations will fail. "
                f"Please verify your POLYGON_RPC_URL in .env is correct."
            )
        else:
            logger.info(f"[RPC-CONFIG] Web3 connected successfully to: {polygon_rpc_url[:50]}...")
        
        # Derive wallet address (needed for Web3 calls even if CLOB client is down)
        if not self.private_key:
            raise ValueError("PRIVATE_KEY not found in .env file")
        account = Account.from_key(self.private_key)
        wallet_address_raw = account.address  # Signer address (for signing transactions)
        
        # TASK 1: Fix Address Checksums - Convert addresses to checksum format
        self.wallet_address = Web3.to_checksum_address(wallet_address_raw)
        if self.funder_address:
            self.funder_address = Web3.to_checksum_address(self.funder_address)
        logger.info("[RPC-CONFIG] Addresses converted to Checksum format for safety.")
        
        # TASK 3: Use funder_address for balance checks (proxy wallet) or fallback to signer address
        self.balance_check_address = self.funder_address if self.funder_address else self.wallet_address
        if self.funder_address:
            logger.info(f"[PROXY-WALLET] Using funder address for balance checks: {self.balance_check_address}")
            logger.info(f"[PROXY-WALLET] Signer address (for signing): {self.wallet_address}")
        else:
            logger.info(f"[PROXY-WALLET] Using signer address (standard EOA mode): {self.wallet_address}")
        
        # CRITICAL: Initialize ClobClient in separate try-except block
        # Web3 balance reading MUST work even if ClobClient fails
        self.is_ready = False
        try:
            self._reinitialize_client()
            # Test client readiness with a simple API call
            if self.client is not None:
                self.is_ready = self.ensure_client_ready()
            logger.info(f"ClobClient initialized: {self.is_ready}")
        except Exception as e:
            logger.warning(f"ClobClient initialization failed (order placement may not work): {e}")
            logger.info("Web3 balance reading will continue to work independently")
            self.client = None
            self.is_ready = False
        
        # TASK 3: Connectivity Guard - Verify Web3 is ready for balance checks
        if self.w3 and self.w3.is_connected():
            logger.info(f"[RPC-CONFIG] Web3 connected to Polygon - balance reading ready (address: {self.balance_check_address})")
        else:
            logger.critical(
                f"[RPC-CRITICAL] Web3 NOT connected - balance reading will fail! "
                f"RPC URL: {polygon_rpc_url}. Please check your POLYGON_RPC_URL in .env."
            )
        
        logger.info(f"MarketClient initialized: Web3={'✓' if (self.w3 and self.w3.is_connected()) else '✗'}, ClobClient={'✓' if self.is_ready else '✗'}")
        
        # HFT: Real-time price tracking from WebSocket
        self.current_ask_yes = None
        self.current_ask_no = None
        self.websocket_connected = False
        self.websocket_thread = None
        self._ws_app = None  # Reference to WebSocketApp for clean shutdown
        self._ws_stop_requested = False  # Flag to prevent reconnect after stop
        
        # Rate limiting for dry-run logs (max once per 2 seconds per price level)
        self.last_dry_run_log_time = {}  # {price_key: timestamp}

        # Error Recovery: Circuit breaker for API calls
        self._api_circuit_breaker = CircuitBreaker(failure_threshold=5, recovery_timeout=30.0)
        self._rpc_circuit_breaker = CircuitBreaker(failure_threshold=3, recovery_timeout=15.0)
    
    def _reinitialize_client(self) -> bool:
        """
        (Re)initialize the ClobClient with credentials.
        Returns True if initialized, False otherwise.
        """
        try:
            if not all([self._api_key, self._api_secret, self._api_passphrase]):
                raise ValueError("Missing Polymarket API credentials in .env file")
            
            creds = ApiCreds(
                api_key=self._api_key,
                api_secret=self._api_secret,
                api_passphrase=self._api_passphrase
            )
            # TASK 2: Initialize ClobClient with funder and signature_type
            # signature_type: 0 for EOA, 2 for proxy wallet
            client_kwargs = {
                "host": "https://clob.polymarket.com",
                "key": self.private_key,
                "chain_id": 137,
                "creds": creds,
                "signature_type": self.signature_type
            }
            
            # Add funder parameter if provided (proxy wallet mode)
            if self.funder_address:
                client_kwargs["funder"] = self.funder_address
                logger.info(f"[PROXY-WALLET] ClobClient initialized with funder: {self.funder_address}, signature_type: {self.signature_type}")
            else:
                logger.info(f"[PROXY-WALLET] ClobClient initialized in standard EOA mode (signature_type: {self.signature_type})")
            
            self.client = ClobClient(**client_kwargs)
            logger.info("CLOB client initialized/reinitialized successfully")
            return True
        except Exception as e:
            self.client = None
            logger.error(f"Failed to initialize/reinitialize ClobClient: {e}")
            return False
    
    def ensure_client_ready(self) -> bool:
        """
        Ensure ClobClient is fully initialized and ready (has creds and can make API calls).
        Tests with get_server_time to verify the client is actually functional.
        
        Returns:
            True if client is ready, False otherwise
        """
        try:
            # Check if client exists and has creds attribute
            if self.client is None:
                if not self._reinitialize_client():
                    return False
            
            # Verify client has creds attribute (fully initialized)
            if not hasattr(self.client, 'creds') or self.client.creds is None:
                logger.warning("ClobClient missing creds attribute - reinitializing...")
                if not self._reinitialize_client():
                    return False
            
            # Test with a simple API call to verify client is functional
            # If this fails, the client isn't ready
            try:
                # Try to access a simple method to verify client is functional
                # ClobClient may have different methods - try common ones
                test_passed = False
                if hasattr(self.client, 'get_server_time'):
                    self.client.get_server_time()
                    test_passed = True
                elif hasattr(self.client, 'get_time'):
                    self.client.get_time()
                    test_passed = True
                elif hasattr(self.client, 'get_balance_allowance'):
                    # Use get_balance_allowance as a test (it's lightweight)
                    try:
                        self.client.get_balance_allowance()
                        test_passed = True
                    except:
                        pass
                
                # If no test method worked, at least check creds exist
                if not test_passed:
                    return hasattr(self.client, 'creds') and self.client.creds is not None
                
                return True
            except Exception as test_error:
                logger.warning(f"ClobClient test call failed: {test_error} - reinitializing...")
                if not self._reinitialize_client():
                    return False
                # Try test call again after reinit
                try:
                    if hasattr(self.client, 'get_balance_allowance'):
                        self.client.get_balance_allowance()
                        return True
                    return hasattr(self.client, 'creds') and self.client.creds is not None
                except:
                    return False
            
            return True
        except Exception as e:
            logger.error(f"Error ensuring client ready: {e}")
            return False
    
    def _ensure_client(self) -> bool:
        """
        Ensure self.client is initialized and ready. If not, attempt reinitialization.
        Uses ensure_client_ready() to verify full initialization.
        """
        if self.client is None or not self.is_ready:
            self.is_ready = self.ensure_client_ready()
        return self.is_ready
    
    def get_orderbook(self, market_id: str):
        """
        Fetch the orderbook for a given market
        
        Args:
            market_id: The market identifier
            
        Returns:
            OrderBookSummary object with bids and asks attributes, or None if error
        """
        try:
            if not self._ensure_client():
                return None
            # Polymarket CLOB SDK uses get_order_book (with underscore), not get_orderbook
            # Returns OrderBookSummary object (not a dictionary)
            orderbook = self.client.get_order_book(market_id)
            return orderbook
        except Exception as e:
            logger.error(f"Error fetching orderbook for market {market_id}: {e}")
            return None
    
    @retry_with_backoff(max_retries=2, base_delay=0.5)
    def get_best_bid_ask(self, market_id: str) -> Optional[Tuple[float, float, float, float]]:
        """
        Get the best bid and ask prices and sizes

        CRITICAL: Explicitly sort to find the "inner" book (actual trading zone)
        - Bids: Sort by price DESCENDING (highest price first = best bid)
        - Asks: Sort by price ASCENDING (lowest price first = best ask)

        Args:
            market_id: The market identifier
            
        Returns:
            Tuple of (best_bid_price, best_bid_size, best_ask_price, best_ask_size)
            or None if error
        """
        try:
            orderbook = self.get_orderbook(market_id)
            if not orderbook:
                return None
            
            # OrderBookSummary is an object, not a dictionary
            # Use attributes: orderbook.bids and orderbook.asks
            bids = orderbook.bids if orderbook.bids else []
            asks = orderbook.asks if orderbook.asks else []
            
            if not bids or not asks:
                return None
            
            # CRITICAL FIX: Explicitly sort to get the "inner" book
            # Bids: Sort DESCENDING (highest price first = best bid)
            # This ensures we get 0.55 instead of 0.01 (the edge of the book)
            sorted_bids = sorted(bids, key=lambda x: float(x.price), reverse=True)
            
            # Asks: Sort ASCENDING (lowest price first = best ask)
            # This ensures we get 0.45 instead of 0.99 (the edge of the book)
            sorted_asks = sorted(asks, key=lambda x: float(x.price))
            
            # Handle empty books after sorting
            if not sorted_bids or not sorted_asks:
                return None
            
            # Best bid is the highest price (first in sorted DESCENDING list)
            best_bid = sorted_bids[0]
            # Best ask is the lowest price (first in sorted ASCENDING list)
            best_ask = sorted_asks[0]
            
            # OrderSummary objects have .price and .size attributes (not dictionary keys)
            best_bid_price = float(best_bid.price)
            best_bid_size = float(best_bid.size)
            best_ask_price = float(best_ask.price)
            best_ask_size = float(best_ask.size)
            
            return (best_bid_price, best_bid_size, best_ask_price, best_ask_size)
        except Exception as e:
            logger.error(f"Error parsing orderbook for {market_id}: {e}", exc_info=True)
            return None
    
    def log_orderbook_depth(self, token_id: str, depth: int = 5) -> None:
        """
        Detailed audit log: Print top N Bids and top N Asks for a token (sorted correctly)
        
        Format: [BOOK-DEBUG] Token {id} | Bids: [p1:s1, p2:s2...] | Asks: [p1:s1, p2:s2...]
        Also shows: [BOOK-INNER] Best Bid: {price} | Best Ask: {price} | Spread: {spread}
        
        Args:
            token_id: Token identifier
            depth: Number of levels to show (default: 5)
        """
        try:
            orderbook = self.get_orderbook(token_id)
            if not orderbook:
                logger.warning(f"[BOOK-DEBUG] Token {token_id} | No orderbook data")
                return
            
            bids = orderbook.bids if orderbook.bids else []
            asks = orderbook.asks if orderbook.asks else []
            
            # CRITICAL: Sort bids DESCENDING and asks ASCENDING to show inner book
            sorted_bids = sorted(bids, key=lambda x: float(x.price), reverse=True)
            sorted_asks = sorted(asks, key=lambda x: float(x.price))
            
            # Format top N bids (highest prices first)
            bid_strs = []
            for i, bid in enumerate(sorted_bids[:depth]):
                price = float(bid.price)
                size = float(bid.size)
                bid_strs.append(f"{price:.4f}:{size:.2f}")
            bids_str = f"[{', '.join(bid_strs)}]" if bid_strs else "[]"
            
            # Format top N asks (lowest prices first)
            ask_strs = []
            for i, ask in enumerate(sorted_asks[:depth]):
                price = float(ask.price)
                size = float(ask.size)
                ask_strs.append(f"{price:.4f}:{size:.2f}")
            asks_str = f"[{', '.join(ask_strs)}]" if ask_strs else "[]"
            
            logger.info(f"[BOOK-DEBUG] Token {token_id} | Bids: {bids_str} | Asks: {asks_str}")
            
            # Show inner book (best bid/ask and spread)
            if sorted_bids and sorted_asks:
                best_bid_price = float(sorted_bids[0].price)
                best_ask_price = float(sorted_asks[0].price)
                spread = best_ask_price - best_bid_price
                logger.info(
                    f"[BOOK-INNER] Token {token_id} | "
                    f"Best Bid: {best_bid_price:.4f} | Best Ask: {best_ask_price:.4f} | "
                    f"Spread: {spread:.4f}"
                )
            
        except Exception as e:
            logger.error(f"Error logging orderbook depth for {token_id}: {e}", exc_info=True)
    
    @retry_with_backoff(max_retries=1, base_delay=0.5)
    def place_limit_order(
        self,
        token_id: str,
        side: str,
        price: float,
        size: float
    ) -> Optional[Dict]:
        """
        Place a limit order using OrderArgs and create_and_post_order
        
        Args:
            token_id: The token identifier (YES or NO token ID)
            side: "BUY" or "SELL"
            price: Limit price (will be rounded to 2 decimal places for Polymarket)
            size: Order size in shares (will be rounded to 6 decimal places - Polymarket contract specification)
            
        Returns:
            Order response dictionary with order_id, or None if error
        """
        try:
            if not self._ensure_client():
                return None
            
            # Dry-Run Mode: Suppress Balance Tracebacks
            # Check USDC balance via Web3 before sending any order
            # If balance is 0 or insufficient, log informative dry-run message and return immediately
            # This eliminates Red PolyApiException 400 errors and long tracebacks
            try:
                usdc_balance = self.get_usdc_balance()
                if usdc_balance is None:
                    # Web3 error - log and skip (don't crash)
                    logger.warning("[DRY-RUN] Cannot check USDC balance - skipping order")
                    return None
                
                # Calculate required USDC for this order
                required_usdc = float(price) * float(size)
                
                if usdc_balance <= 0 or usdc_balance < required_usdc:
                    # Insufficient balance - log informative dry-run message (rate-limited)
                    # Rate limit: Only log once per 2 seconds for the same price level
                    # Only log if price has actually changed from last processed price
                    price_key = f"{side}_{price:.2f}"
                    last_log_time = self.last_dry_run_log_time.get(price_key, 0.0)
                    last_logged_price = self.last_dry_run_log_time.get(f"{side}_price", None)
                    current_time = time.time()
                    
                    # Check if price changed (tolerance: 0.0001 to account for float precision)
                    price_changed = (last_logged_price is None or abs(price - last_logged_price) > 0.0001)
                    
                    if price_changed and (current_time - last_log_time >= 2.0):
                        # Log dry-run message (only if price changed AND 2 seconds passed)
                        logger.info(f"[DRY-RUN] Target Price: ${price:.2f} | Side: {side} | Size: {size:.6f} | Status: Signal valid, awaiting funds.")
                        self.last_dry_run_log_time[price_key] = current_time
                        self.last_dry_run_log_time[f"{side}_price"] = price
                    
                    return None
            except Exception as balance_error:
                # Balance check failed - log and skip (don't crash)
                logger.warning(f"[DRY-RUN] Balance check failed: {balance_error} - skipping order")
                return None
            
            # CRITICAL: Polymarket ONLY accepts prices with 2 decimal places ($0.XX only)
            # Force round the price to exactly 2 decimals
            final_price = round(float(price), 2)
            # Atomic Precision: Align share precision to 6 decimals (Polymarket contract specification)
            # This ensures $1.00 USD trades have same precision as $1000.00 USD trades
            rounded_size = round(float(size), 6)
            
            # Validate inputs
            if final_price <= 0 or rounded_size <= 0:
                logger.error(f"Invalid order parameters: price={final_price:.2f}, size={rounded_size:.6f}")
                return None
            
            # Create OrderArgs object with strictly 2-decimal price
            # Note: funder address is already set during ClobClient initialization,
            # so we don't need to add it to OrderArgs (which doesn't support 'maker' parameter)
            order_args = OrderArgs(
                token_id=str(token_id),
                price=final_price,
                size=rounded_size,
                side=side.upper()  # 'BUY' or 'SELL'
            )
            
            # Use create_and_post_order (signs and sends in one go)
            # Format price as string with 2 decimals, size with 6 decimals for logging
            logger.info(f"Placing {side} order: {rounded_size:.6f} shares at {final_price:.2f}")
            try:
                response = self.client.create_and_post_order(order_args)
            except Exception as e:
                # Silent balance failures: suppress full traceback for insufficient funds errors
                msg = str(e).lower()
                if "not enough balance" in msg or "insufficient" in msg:
                    logger.info(
                        f"[INSUFFICIENT-FUNDS] {side} {rounded_size:.6f} @ {final_price:.2f} "
                        f"(skipping order placement)"
                    )
                    return None
                raise
            
            if response:
                logger.info(f"✓ Order placed successfully: {side} {rounded_size:.6f} shares at {final_price:.2f}")
                return response
            else:
                logger.error("Order placement returned None response")
                return None
            
        except Exception as e:
            logger.error(f"Error placing order: {e}", exc_info=True)
            return None
    
    def place_market_order(
        self,
        market_id: str,
        side: str,
        size: float
    ) -> Optional[Dict]:
        """
        Place a market order (takes the best available price)
        
        Args:
            market_id: The market identifier
            side: "BUY" or "SELL"
            size: Order size in shares
            
        Returns:
            Order response dictionary or None if error
        """
        try:
            # For market orders, we use the best ask (for buys) or best bid (for sells)
            best_bid_ask = self.get_best_bid_ask(market_id)
            if not best_bid_ask:
                logger.error("Cannot place market order: no orderbook data")
                return None
            
            best_bid_price, _, best_ask_price, _ = best_bid_ask
            
            if side.upper() == "BUY":
                price = best_ask_price  # Take the ask
            else:
                price = best_bid_price  # Hit the bid
            
            # Standardized call: place_limit_order accepts (token_id, side, price, size) - no order_type parameter
            return self.place_limit_order(market_id, side, price, size)
            
        except Exception as e:
            logger.error(f"Error placing market order: {e}")
            return None
    
    def cancel_order(self, order_id: str) -> bool:
        """
        Cancel an existing order
        
        Args:
            order_id: The order identifier
            
        Returns:
            True if successful, False otherwise
        """
        try:
            if not self._ensure_client():
                return False
            result = self.client.cancel_order(order_id)
            logger.info(f"Canceled order: {order_id}")
            return True
        except Exception as e:
            logger.error(f"Error canceling order {order_id}: {e}")
            return False
    
    def get_order(self, order_id: str) -> Optional[Dict]:
        """
        TASK 1: Get order status from CLOB SDK
        
        Args:
            order_id: The order ID to query
            
        Returns:
            Order dictionary with status, or None if error
        """
        try:
            if not self._ensure_client():
                return None
            
            order = self.client.get_order(order_id)
            if order:
                # Convert to dict if needed
                if hasattr(order, '__dict__'):
                    return order.__dict__
                elif isinstance(order, dict):
                    return order
                else:
                    # Try to extract common fields
                    return {
                        "order_id": getattr(order, 'order_id', None) or getattr(order, 'id', None),
                        "status": getattr(order, 'status', None),
                        "price": getattr(order, 'price', None),
                        "size": getattr(order, 'size', None),
                        "filled": getattr(order, 'filled', None),
                    }
            return None
        except Exception as e:
            logger.error(f"Error getting order {order_id}: {e}", exc_info=True)
            return None
    
    def get_trades(self) -> List[Dict]:
        """
        TASK 2: Get recent trades from CLOB SDK for trade reconciliation
        
        Returns:
            List of trade dictionaries
        """
        try:
            if not self._ensure_client():
                return []
            
            trades = self.client.get_trades()
            if not trades:
                return []
            
            # Convert to list of dicts
            trade_list = []
            for trade in trades:
                if isinstance(trade, dict):
                    trade_list.append(trade)
                elif hasattr(trade, '__dict__'):
                    trade_list.append(trade.__dict__)
                else:
                    # Extract common fields
                    trade_dict = {
                        "trade_id": getattr(trade, 'trade_id', None) or getattr(trade, 'id', None),
                        "order_id": getattr(trade, 'order_id', None),
                        "token_id": getattr(trade, 'token_id', None),
                        "price": getattr(trade, 'price', None),
                        "size": getattr(trade, 'size', None),
                        "side": getattr(trade, 'side', None),
                        "timestamp": getattr(trade, 'timestamp', None) or getattr(trade, 'created_at', None),
                    }
                    trade_list.append(trade_dict)
            
            return trade_list
        except Exception as e:
            logger.error(f"Error getting trades: {e}", exc_info=True)
            return []
    
    def cancel_all_orders(self, token_ids: Optional[List[str]] = None) -> int:
        """
        Cancel all open orders, optionally filtered by token IDs
        
        TASK 3: Use SDK's cancel_all() as primary method for faster cancellation
        
        Args:
            token_ids: Optional list of token IDs to filter orders. If None, cancels all orders.
            
        Returns:
            Number of orders successfully canceled
        """
        try:
            if not self._ensure_client():
                return 0
            
            # TASK 3: Try SDK's cancel_all() first (faster)
            try:
                resp = self.client.cancel_all()
                # TASK: Fix return value handling - ensure ALWAYS returns integer
                # cancel_all() returns a list of canceled order IDs
                if isinstance(resp, list):
                    # List of canceled order IDs - return count
                    canceled_count = len(resp)
                    if canceled_count > 0:
                        logger.info(f"[FAST-CANCEL] SDK cancel_all() canceled {canceled_count} order(s)")
                    return canceled_count
                elif resp is None or resp is False:
                    # Empty or None response
                    return 0
                else:
                    # Truthy value (dict, int, string, etc.) - assume success
                    return 1 if resp else 0
            except Exception as e:
                logger.debug(f"SDK cancel_all() not available or failed: {e}, falling back to manual cancellation")
            
            # Fallback to manual cancellation if SDK method fails
            open_orders = self.get_open_orders()
            if not open_orders:
                logger.debug("No open orders to cancel")
                return 0
            
            # Filter by token IDs if provided
            orders_to_cancel = []
            if token_ids:
                for order in open_orders:
                    order_token_id = order.get("token_id") or order.get("tokenId")
                    if order_token_id in token_ids:
                        orders_to_cancel.append(order)
            else:
                orders_to_cancel = open_orders
            
            if not orders_to_cancel:
                logger.debug("No orders matching token filter to cancel")
                return 0
            
            logger.warning(f"PANIC CANCEL: Canceling {len(orders_to_cancel)} open orders...")
            
            canceled_count = 0
            failed_count = 0
            
            for order in orders_to_cancel:
                order_id = order.get("order_id") or order.get("id") or order.get("orderId")
                if order_id:
                    if self.cancel_order(order_id):
                        canceled_count += 1
                    else:
                        failed_count += 1
                else:
                    logger.warning(f"Order missing ID: {order}")
                    failed_count += 1
            
            logger.info(
                f"Cancel operation complete: {canceled_count} canceled, {failed_count} failed"
            )
            
            return canceled_count
            
        except Exception as e:
            logger.error(f"Error in cancel_all_orders: {e}", exc_info=True)
            return 0
    
    def get_open_orders(self, market_id: Optional[str] = None) -> List[Dict]:
        """
        Get all open orders for the specific wallet address, optionally filtered by market
        
        FIXED: Ensures it fetches orders for the specific wallet address using self.client.get_orders().
        Returns a clean list of order dictionaries that can be passed to cancel_order.
        
        Args:
            market_id: Optional market identifier to filter orders
            
        Returns:
            List of open orders (each with order_id, token_id, etc.)
        """
        try:
            if not self._ensure_client():
                logger.warning("[GET-ORDERS] ClobClient not ready - cannot fetch open orders")
                return []
            
            # Polymarket CLOB SDK uses get_orders() which returns open orders for the authenticated wallet
            # This automatically filters by the wallet address associated with self.client
            orders = self.client.get_orders()
            
            # TASK: Ensure we always return a list, never None
            if orders is None:
                return []
            
            if not orders:
                return []
            
            # Ensure we have a clean list of order dictionaries
            clean_orders = []
            for order in orders:
                # Normalize order format - ensure it has order_id
                if isinstance(order, dict):
                    # Verify order has an ID field (required for cancellation)
                    order_id = (
                        order.get("order_id") or 
                        order.get("orderID") or 
                        order.get("id") or 
                        order.get("orderId")
                    )
                    if order_id:
                        clean_orders.append(order)
                    else:
                        logger.warning(f"[GET-ORDERS] Order missing ID field: {order}")
                else:
                    logger.warning(f"[GET-ORDERS] Unexpected order format: {type(order)}")
            
            # Filter by market_id if provided
            if market_id:
                clean_orders = [
                    o for o in clean_orders 
                    if (o.get("token_id") == market_id or o.get("tokenId") == market_id)
                ]
            
            if clean_orders:
                logger.debug(f"[GET-ORDERS] Found {len(clean_orders)} open order(s)")
            
            return clean_orders
        except Exception as e:
            logger.error(f"Error fetching open orders: {e}", exc_info=True)
            return []
    
    def get_balances(self) -> Dict[str, float]:
        """
        Get current token balances (deprecated - use get_token_balance for specific tokens instead)
        
        This method is kept for backward compatibility but should not be used.
        Use get_token_balance(token_id) for specific token balances via Web3.
        
        Returns:
            Empty dictionary (method deprecated)
        """
        logger.warning("get_balances() is deprecated - use get_token_balance(token_id) instead")
        return {}
    
    def get_token_balance(self, token_id: str) -> Optional[float]:
        """
        Get real token balance for a specific token ID directly from Polygon blockchain (Ground Truth)
        
        INDEPENDENT WEB3 CALL: Does NOT use self.client or self.is_ready.
        Only requires self.w3 to be connected to Polygon RPC.
        
        Uses ERC1155 balanceOf function on CTF contract to fetch actual wallet balance.
        
        Args:
            token_id: The token identifier (YES or NO token ID) - very long string that needs to be converted to int
            
        Returns:
            Token balance as float (number of shares), or None if error (CRITICAL: Never return 0.0 on error!)
        """
        try:
            # CRITICAL: Only check Web3 connection - do NOT check self.client or self.is_ready
            if not self.w3 or not self.w3.is_connected():
                logger.error("Web3 not connected - cannot fetch token balance from blockchain")
                return None
            
            # CTF Contract ABI (minimal - just balanceOf for ERC1155)
            CTF_ABI = [
                {
                    "constant": True,
                    "inputs": [
                        {"name": "_owner", "type": "address"},
                        {"name": "_id", "type": "uint256"}
                    ],
                    "name": "balanceOf",
                    "outputs": [{"name": "balance", "type": "uint256"}],
                    "type": "function"
                }
            ]
            
            # Create CTF contract instance
            ctf_contract = self.w3.eth.contract(
                address=Web3.to_checksum_address(self.ctf_contract_address),
                abi=CTF_ABI
            )
            
            # CRITICAL: Convert token_id string to integer for ERC1155 balanceOf call
            # Token IDs in Polymarket are very long strings that represent uint256 values
            try:
                token_id_int = int(token_id)
            except (ValueError, TypeError):
                logger.error(f"Could not convert token_id '{token_id}' to integer")
                return None
            
            # TASK 3: Call balanceOf on funder_address (proxy wallet) or signer_address (EOA)
            balance_raw = ctf_contract.functions.balanceOf(
                Web3.to_checksum_address(self.balance_check_address),
                token_id_int
            ).call()
            
            # Polymarket uses 6 decimals for shares - divide by 1e6 to get float value
            balance = float(balance_raw) / 1e6
            
            logger.debug(f"Token balance for {token_id}: {balance_raw} raw = {balance:.6f} shares")
            return balance
            
        except Exception as e:
            logger.error(f"Error fetching token balance from blockchain for {token_id}: {e}", exc_info=True)
            # CRITICAL: Return None on error, NOT 0.0. Returning 0.0 makes the bot think the wallet is empty!
            return None
    
    def get_collateral_balance(self) -> Optional[float]:
        """
        Get collateral balance (USDC) from blockchain using Web3 (Ground Truth)
        
        BYPASSES SDK: Uses Web3 directly to avoid race conditions and SDK issues.
        This is the ONLY source of truth for USDC balance.
        
        Returns:
            Collateral balance as float, or None if error (CRITICAL: Never return 0.0 on error!)
        """
        # Use Web3-based get_usdc_balance() as the only source of truth
        return self.get_usdc_balance()
    
    def get_market_info(self, market_id: str) -> Optional[Dict]:
        """
        Get market information including end time
        
        Args:
            market_id: The market identifier
            
        Returns:
            Market information dictionary or None if error
        """
        try:
            if not self._ensure_client():
                return None
            market = self.client.get_market(market_id)
            return market
        except Exception as e:
            logger.error(f"Error fetching market info for {market_id}: {e}")
            return None
    
    def get_markets(self, active_only: bool = True, **kwargs) -> List[Dict]:
        """
        Get list of ACTIVE markets from Polymarket (forces active=True to avoid archived markets)
        Uses raw HTTP request if library doesn't support parameters
        
        Args:
            active_only: Force fetch only active markets (default: True)
            **kwargs: Optional filters (e.g., closed, cursor, etc.)
            
        Returns:
            List of market dictionaries or dict with pagination info
        """
        try:
            import inspect
            
            # Build query parameters dictionary
            query_params = {}
            
            # Add kwargs first (e.g., next_cursor)
            query_params.update(kwargs)
            
            # FORCE active markets if active_only is True
            if active_only:
                # Remove any conflicting parameters
                query_params.pop("closed", None)
                query_params.pop("archived", None)
                
                # Add active market filters
                query_params["active"] = True
                query_params["closed"] = False
                query_params["archived"] = False
            
            # Check if get_markets method accepts these parameters
            try:
                sig = inspect.signature(self.client.get_markets)
                accepts_kwargs = any(
                    param.kind == inspect.Parameter.VAR_KEYWORD 
                    for param in sig.parameters.values()
                )
                
                # Check if any of our params are in the signature
                param_names = set(sig.parameters.keys())
                our_params = set(query_params.keys())
                supported_params = our_params.intersection(param_names)
                
                if not accepts_kwargs and not supported_params:
                    # Method doesn't accept our parameters - use raw HTTP
                    logger.warning(
                        f"get_markets() signature doesn't support our params. "
                        f"Signature: {sig}. Using raw HTTP request."
                    )
                    return self._get_markets_raw_http(query_params)
                
                logger.info(f"Requesting markets with params: {query_params}")
                
            except Exception as e:
                logger.debug(f"Could not inspect method signature: {e}, trying direct call")
            
            # Try using the library's get_markets method first
            try:
                result = self.client.get_markets(**query_params)
                logger.info(f"✓ Library get_markets() succeeded with params: {query_params}")
                return result
            except (TypeError, ValueError, AttributeError) as e:
                logger.warning(
                    f"Library get_markets() raised error with params: {e}. "
                    f"Falling back to raw HTTP request."
                )
                
                # FALLBACK: Use raw HTTP request to ensure parameters are passed
                return self._get_markets_raw_http(query_params)
                
        except Exception as e:
            logger.error(f"Error fetching markets: {e}", exc_info=True)
            return []
    
    def _get_markets_raw_http(self, params: Dict) -> List[Dict]:
        """
        Make raw HTTP GET request to /markets endpoint with query parameters
        This ensures parameters are actually sent in the URL
        
        Args:
            params: Query parameters dictionary
            
        Returns:
            List of market dictionaries or dict with pagination info
        """
        try:
            import httpx
            
            # Try to access the underlying HTTP client from ClobClient
            # py-clob-client typically uses httpx
            http_client = None
            
            # Check various possible attributes where the HTTP client might be stored
            if hasattr(self.client, 'session'):
                http_client = self.client.session
            elif hasattr(self.client, '_session'):
                http_client = self.client._session
            elif hasattr(self.client, 'client'):
                http_client = self.client.client
            elif hasattr(self.client, '_client'):
                http_client = self.client._client
            elif hasattr(self.client, 'http_client'):
                http_client = self.client.http_client
            
            # If we found an httpx client, use it
            if http_client and isinstance(http_client, httpx.Client):
                # Build full URL
                base_url = getattr(self.client, 'host', 'https://clob.polymarket.com')
                url = f"{base_url}/markets"
                
                # Make request with params
                logger.info(f"Making raw HTTP GET request: {url} with params: {params}")
                response = http_client.get(url, params=params)
                response.raise_for_status()
                
                result = response.json()
                logger.info(f"✓ Raw HTTP request successful: {url}?{self._params_to_query(params)}")
                return result
            else:
                # Try to create a new httpx client with authentication
                logger.warning("Could not access existing HTTP client, creating new one")
                # This won't have auth, so it's a last resort
                with httpx.Client() as client:
                    url = f"https://clob.polymarket.com/markets"
                    response = client.get(url, params=params)
                    response.raise_for_status()
                    result = response.json()
                    logger.info(f"✓ New HTTP client request successful with params: {params}")
                    return result
                    
        except Exception as e:
            logger.error(f"Error in raw HTTP request: {e}", exc_info=True)
            # Final fallback: try library method without params (better than nothing)
            try:
                logger.warning("Attempting library method without params as last resort")
                return self.client.get_markets()
            except Exception as e2:
                logger.error(f"Final fallback also failed: {e2}")
                return []
    
    def _params_to_query(self, params: Dict) -> str:
        """
        Convert params dict to query string for logging
        
        Args:
            params: Query parameters dictionary
            
        Returns:
            Query string
        """
        from urllib.parse import urlencode
        return urlencode(params)
    
    def get_active_markets_gamma(self, max_markets: int = 1000, tag_slug: Optional[str] = None) -> List[Dict]:
        """
        Fetch ACTIVE markets from Gamma API (gamma-api.polymarket.com)
        This is the correct API for market discovery (CLOB API doesn't support filtering)
        Uses tag-based filtering (tag_slug) to filter by category server-side
        
        Args:
            max_markets: Maximum number of markets to fetch (default: 1000)
            tag_slug: Optional tag slug (e.g., "bitcoin") for server-side category filtering
                     This physically prevents non-matching markets from being returned
            
        Returns:
            List of market dictionaries from Gamma API
        """
        all_markets = []
        offset = 0
        limit = 100  # Gamma API typically returns 100 per page
        page_count = 0
        
        tag_str = f" with tag_slug='{tag_slug}'" if tag_slug else ""
        logger.info(f"Fetching active markets from Gamma API{tag_str} (max {max_markets} markets)...")
        
        # Try different Gamma API endpoints
        endpoints = [
            "https://gamma-api.polymarket.com/markets",
            "https://gamma-api.polymarket.com/events",
            "https://gamma-api.polymarket.com/clob/markets"
        ]
        
        base_url = None
        for endpoint in endpoints:
            try:
                # Test endpoint with a small request
                test_params = {
                    'active': 'true',
                    'closed': 'false',
                    'limit': 1,
                    'offset': 0
                }
                if tag_slug:
                    test_params['tag_slug'] = tag_slug
                
                response = requests.get(endpoint, params=test_params, timeout=10)
                if response.status_code == 200:
                    base_url = endpoint
                    logger.info(f"✓ Gamma API endpoint found: {endpoint}")
                    break
            except Exception as e:
                logger.debug(f"Endpoint {endpoint} failed: {e}")
                continue
        
        if not base_url:
            logger.error("Could not find working Gamma API endpoint")
            return []
        
        while len(all_markets) < max_markets:
            try:
                page_count += 1
                
                # Build query parameters for Gamma API
                params = {
                    'active': 'true',
                    'closed': 'false',
                    'limit': limit,
                    'offset': offset
                }
                
                # CRITICAL: Add tag_slug if provided (server-side filtering by category)
                # This physically prevents the API from sending non-Bitcoin markets
                if tag_slug:
                    params['tag_slug'] = tag_slug
                    logger.info(
                        f"Fetching Gamma API page {page_count} "
                        f"(offset={offset}, limit={limit}, tag_slug='{tag_slug}')..."
                    )
                else:
                    logger.debug(f"Fetching Gamma API page {page_count} (offset={offset}, limit={limit})...")
                
                # Log the actual URL being called to verify parameters are included
                from urllib.parse import urlencode
                query_string = urlencode(params)
                full_url = f"{base_url}?{query_string}"
                logger.info(f"HTTP Request URL: {full_url}")
                
                # Make the request - requests library will automatically add params to query string
                response = requests.get(base_url, params=params, timeout=30)
                response.raise_for_status()
                
                # CRITICAL VERIFICATION: Check that tag_slug is actually in the request URL
                request_url = str(response.request.url)
                if tag_slug:
                    if f"tag_slug={tag_slug}" not in request_url and f"tag_slug={tag_slug.replace('-', '%2D')}" not in request_url:
                        logger.error(
                            f"❌ CRITICAL: tag_slug '{tag_slug}' NOT found in request URL!"
                        )
                        logger.error(f"   Request URL: {request_url}")
                        logger.error(f"   Expected query param: tag_slug={tag_slug}")
                    else:
                        logger.debug(f"✓ Verified tag_slug is in request URL")
                
                data = response.json()
                
                # Handle different response structures
                markets_list = []
                
                if isinstance(data, list):
                    # Response is directly a list of markets
                    markets_list = data
                elif isinstance(data, dict):
                    # Response is wrapped in a dict
                    # Try common keys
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
                        if isinstance(events, list) and events:
                            # Extract markets from events
                            for event in events:
                                if isinstance(event, dict):
                                    event_markets = event.get("markets") or event.get("outcomes") or []
                                    markets_list.extend(event_markets if isinstance(event_markets, list) else [])
                
                if not markets_list:
                    logger.debug(f"Page {page_count} returned no markets - stopping pagination")
                    break
                
                # Normalize market data structure (map Gamma API fields to expected format)
                normalized_markets = []
                for market in markets_list:
                    normalized = self._normalize_gamma_market(market)
                    if normalized:
                        normalized_markets.append(normalized)
                
                all_markets.extend(normalized_markets)
                logger.info(
                    f"Gamma API page {page_count}: Got {len(markets_list)} markets "
                    f"({len(normalized_markets)} normalized), total: {len(all_markets)}"
                )
                
                # Check if we got fewer markets than requested (last page)
                if len(markets_list) < limit:
                    logger.debug("Got fewer markets than limit - reached end")
                    break
                
                # Update offset for next page
                offset += limit
                
                # Safety check
                if len(all_markets) >= max_markets:
                    logger.info(f"Reached max markets limit ({max_markets})")
                    break
                    
            except requests.exceptions.RequestException as e:
                logger.error(f"HTTP error fetching Gamma API page {page_count}: {e}")
                break
            except Exception as e:
                logger.error(f"Error fetching Gamma API page {page_count}: {e}", exc_info=True)
                break
        
        logger.info(f"Fetched {len(all_markets)} total active markets from Gamma API across {page_count} pages")
        return all_markets[:max_markets]  # Trim to max if needed
    
    def _normalize_gamma_market(self, market: Dict) -> Optional[Dict]:
        """
        Normalize Gamma API market structure to match expected format
        
        Args:
            market: Market dictionary from Gamma API
            
        Returns:
            Normalized market dictionary or None if invalid
        """
        try:
            normalized = {}
            
            # Map common fields
            # ID
            normalized["id"] = (
                market.get("id") or 
                market.get("market_id") or 
                market.get("slug") or
                market.get("_id")
            )
            
            # Question/Title (for BTC detection)
            normalized["question"] = (
                market.get("question") or 
                market.get("title") or 
                market.get("name") or
                market.get("slug") or
                ""
            )
            
            normalized["title"] = normalized["question"]
            # Market slug (critical for BTC market detection)
            normalized["slug"] = market.get("slug") or market.get("id", "")
            normalized["market_slug"] = (
                market.get("market_slug") or 
                market.get("slug") or 
                market.get("marketSlug") or
                normalized["slug"]
            )
            
            # End date (critical for time window filtering)
            normalized["end_date_iso"] = (
                market.get("end_date_iso") or 
                market.get("endDateISO") or
                market.get("endDate") or
                market.get("end_date") or
                market.get("expiresAt") or
                market.get("expires_at") or
                market.get("endTime") or
                market.get("end_time")
            )
            
            # Active status
            normalized["active"] = market.get("active", True)
            normalized["closed"] = market.get("closed", False)
            
            # Token IDs (for orderbook/spread checking)
            if "tokens" in market:
                tokens = market["tokens"]
                if isinstance(tokens, list) and len(tokens) >= 2:
                    normalized["yesTokenId"] = tokens[0].get("token_id") if isinstance(tokens[0], dict) else tokens[0]
                    normalized["noTokenId"] = tokens[1].get("token_id") if isinstance(tokens[1], dict) else tokens[1]
            else:
                normalized["yesTokenId"] = market.get("yesTokenId") or market.get("yes_token_id")
                normalized["noTokenId"] = market.get("noTokenId") or market.get("no_token_id")
            
            # Volume
            normalized["volume24h"] = (
                market.get("volume24h") or 
                market.get("volume_24h") or
                market.get("volume") or
                0.0
            )
            
            # Copy any other useful fields
            if "description" in market:
                normalized["description"] = market["description"]
            if "category" in market:
                normalized["category"] = market["category"]
            
            # Ensure we have at least an ID
            if not normalized.get("id"):
                return None
            
            return normalized
            
        except Exception as e:
            logger.debug(f"Error normalizing Gamma market: {e}")
            return None
    
    def get_api_inventory(self, yes_token_id: str = None, no_token_id: str = None) -> Optional[Dict[str, float]]:
        """
        TASK: API-First Inventory Sync - Fetch all balances in one CLOB API call
        
        This method uses the CLOB API to fetch balances, which is much faster than blockchain RPC calls.
        Returns USDC balance and token balances (YES/NO) in a single batch call.
        
        Args:
            yes_token_id: YES token ID (optional, for filtering)
            no_token_id: NO token ID (optional, for filtering)
            
        Returns:
            Dictionary with keys: 'usdc', 'yes', 'no' (all as floats), or None if error
        """
        try:
            if not self._ensure_client():
                logger.debug("[API-INVENTORY] ClobClient not ready - cannot fetch API balances")
                return None
            
            import time as time_module
            start_time = time_module.time()
            
            # TASK: Single API call to get all balances
            balances = self.client.get_balances()
            
            api_latency_ms = (time_module.time() - start_time) * 1000
            logger.debug(f"[PERF] API get_balances() took {api_latency_ms:.1f}ms")
            
            if not balances:
                logger.debug("[API-INVENTORY] get_balances() returned empty/None")
                return None
            
            # TASK: Filter results for USDC, YES, and NO tokens
            result = {
                'usdc': 0.0,
                'yes': 0.0,
                'no': 0.0
            }
            
            # Handle different response formats
            if isinstance(balances, dict):
                # Check for USDC balance
                usdc_key = None
                for key in balances.keys():
                    if 'usdc' in str(key).lower() or key == self.usdc_address or key == self.USDC_ADDRESS:
                        usdc_key = key
                        break
                
                if usdc_key:
                    usdc_value = balances[usdc_key]
                    if isinstance(usdc_value, (int, float)):
                        # USDC has 6 decimals
                        result['usdc'] = float(usdc_value) / 1e6
                    elif isinstance(usdc_value, str):
                        result['usdc'] = float(usdc_value) / 1e6
                
                # Check for YES token balance
                if yes_token_id:
                    yes_key = None
                    for key in balances.keys():
                        if str(key) == str(yes_token_id) or key == yes_token_id:
                            yes_key = key
                            break
                    
                    if yes_key:
                        yes_value = balances[yes_key]
                        if isinstance(yes_value, (int, float)):
                            # Polymarket shares have 6 decimals
                            result['yes'] = float(yes_value) / 1e6
                        elif isinstance(yes_value, str):
                            result['yes'] = float(yes_value) / 1e6
                
                # Check for NO token balance
                if no_token_id:
                    no_key = None
                    for key in balances.keys():
                        if str(key) == str(no_token_id) or key == no_token_id:
                            no_key = key
                            break
                    
                    if no_key:
                        no_value = balances[no_key]
                        if isinstance(no_value, (int, float)):
                            # Polymarket shares have 6 decimals
                            result['no'] = float(no_value) / 1e6
                        elif isinstance(no_value, str):
                            result['no'] = float(no_value) / 1e6
            
            elif isinstance(balances, list):
                # Handle list format (if API returns list of balance objects)
                for balance_item in balances:
                    if isinstance(balance_item, dict):
                        token_id = balance_item.get('token_id') or balance_item.get('tokenId') or balance_item.get('token')
                        balance_value = balance_item.get('balance') or balance_item.get('amount') or balance_item.get('value')
                        
                        if not token_id or balance_value is None:
                            continue
                        
                        # Check if it's USDC
                        if str(token_id).lower() == str(self.usdc_address).lower() or str(token_id).lower() == str(self.USDC_ADDRESS).lower():
                            result['usdc'] = float(balance_value) / 1e6
                        # Check if it's YES token
                        elif yes_token_id and str(token_id) == str(yes_token_id):
                            result['yes'] = float(balance_value) / 1e6
                        # Check if it's NO token
                        elif no_token_id and str(token_id) == str(no_token_id):
                            result['no'] = float(balance_value) / 1e6
            
            total_latency_ms = (time_module.time() - start_time) * 1000
            logger.info(f"[PERF] Inventory sync took {total_latency_ms:.1f}ms via API")
            
            return result
            
        except Exception as e:
            logger.warning(f"[API-INVENTORY] Error fetching API balances: {e}")
            return None
    
    @retry_with_backoff(max_retries=2, base_delay=1.0)
    def get_usdc_balance(self) -> Optional[float]:
        """
        Get USDC balance from wallet using Web3 (Ground Truth)

        INDEPENDENT WEB3 CALL: Does NOT use self.client or self.is_ready.
        Only requires self.w3 to be connected to Polygon RPC.

        Returns:
            USDC balance in USD (with 6 decimals, so divide by 1e6), or None if error
            CRITICAL: Never return 0.0 on error - return None instead!
        """
        try:
            # CRITICAL: Only check Web3 connection - do NOT check self.client or self.is_ready
            if not self.w3 or not self.w3.is_connected():
                logger.error("Web3 not connected - cannot fetch USDC balance from blockchain")
                return None
            
            # USDC ERC20 ABI (minimal - just balanceOf)
            usdc_abi = [
                {
                    "constant": True,
                    "inputs": [{"name": "_owner", "type": "address"}],
                    "name": "balanceOf",
                    "outputs": [{"name": "balance", "type": "uint256"}],
                    "type": "function"
                },
                {
                    "constant": True,
                    "inputs": [],
                    "name": "decimals",
                    "outputs": [{"name": "", "type": "uint8"}],
                    "type": "function"
                }
            ]
            
            usdc_contract = self.w3.eth.contract(
                address=Web3.to_checksum_address(self.usdc_address),
                abi=usdc_abi
            )
            
            # TASK 3: Get balance from funder_address (proxy wallet) or signer_address (EOA)
            balance_raw = usdc_contract.functions.balanceOf(
                Web3.to_checksum_address(self.balance_check_address)
            ).call()
            
            # Get decimals
            decimals = usdc_contract.functions.decimals().call()
            
            # Convert to USD value
            balance_usd = balance_raw / (10 ** decimals)
            
            logger.debug(f"USDC balance: {balance_raw} raw = ${balance_usd:.2f} USD")
            return balance_usd
            
        except Exception as e:
            logger.error(f"Error fetching USDC balance from blockchain: {e}", exc_info=True)
            # CRITICAL: Return None on error, NOT 0.0. Returning 0.0 makes the bot think the wallet is empty!
            return None
    
    def get_onchain_balances(self, yes_token_id: str, no_token_id: str, timeout: float = 2.0) -> Optional[Dict[str, float]]:
        """
        TASK: Get real-time on-chain balances using direct Web3 calls (bypasses indexer lag)
        
        Uses ERC-1155 balanceOf for YES/NO tokens and ERC-20 balanceOf for USDC.
        This is the primary source of truth for inventory sizing decisions.
        
        Args:
            yes_token_id: YES token ID (ERC-1155)
            no_token_id: NO token ID (ERC-1155)
            timeout: RPC timeout in seconds (default 2.0s for reliability)
            
        Returns:
            Dictionary with keys: 'usdc', 'yes', 'no' (all as float), or None if error
        """
        try:
            import time as time_module
            start_time = time_module.time()
            
            # CRITICAL: Only check Web3 connection
            if not self.w3 or not self.w3.is_connected():
                logger.error("[ONCHAIN] Web3 not connected - cannot fetch on-chain balances")
                return None
            
            # TASK: Fetch all three balances with timeout handling
            onchain_yes = None
            onchain_no = None
            onchain_usdc = None
            
            try:
                # Fetch YES token balance (ERC-1155)
                onchain_yes = self.get_token_balance(yes_token_id)
                if onchain_yes is None:
                    logger.warning("[ONCHAIN] Failed to fetch YES token balance")
                    return None
            except Exception as e:
                logger.error(f"[ONCHAIN] Error fetching YES balance: {e}", exc_info=True)
                return None
            
            try:
                # Fetch NO token balance (ERC-1155)
                onchain_no = self.get_token_balance(no_token_id)
                if onchain_no is None:
                    logger.warning("[ONCHAIN] Failed to fetch NO token balance")
                    return None
            except Exception as e:
                logger.error(f"[ONCHAIN] Error fetching NO balance: {e}", exc_info=True)
                return None
            
            try:
                # Fetch USDC balance (ERC-20)
                onchain_usdc = self.get_usdc_balance()
                if onchain_usdc is None:
                    logger.warning("[ONCHAIN] Failed to fetch USDC balance")
                    return None
            except Exception as e:
                logger.error(f"[ONCHAIN] Error fetching USDC balance: {e}", exc_info=True)
                return None
            
            latency_ms = (time_module.time() - start_time) * 1000
            logger.debug(f"[ONCHAIN] Balance fetch took {latency_ms:.1f}ms")
            
            return {
                'usdc': float(onchain_usdc),
                'yes': float(onchain_yes),
                'no': float(onchain_no)
            }
            
        except Exception as e:
            logger.error(f"[ONCHAIN] Error in get_onchain_balances: {e}", exc_info=True)
            return None
            # Fallback: try to get from ClobClient balances
            try:
                # Removed get_balances() fallback - use Web3 for token balances instead
                pass
            except:
                pass
            
            logger.warning("Could not fetch USDC balance, returning None")
            # CRITICAL: Return None on error, NOT 0.0. Returning 0.0 makes the bot think the wallet is empty!
            return None
    
    def verify_market_expiry(self, market_id: str) -> bool:
        """
        Verify if a market's endDate has passed (time-based trigger, bypasses slow UMA API)
        
        Args:
            market_id: The numeric/string market ID to check
            
        Returns:
            True if current_utc_time > endDate, False otherwise
        """
        try:
            from datetime import datetime, timezone
            from dateutil import parser as date_parser
            
            url = f"https://gamma-api.polymarket.com/markets/{market_id}"
            response = requests.get(url, timeout=10)
            response.raise_for_status()
            data = response.json()
            
            # Direct market object expected
            if not isinstance(data, dict):
                logger.warning(f"[AUTO-REDEEM] Unexpected response for market {market_id}: {type(data)}")
                return False
            
            # Extract endDate from various possible fields
            end_date_str = (
                data.get("endDateISO") or
                data.get("end_date_iso") or
                data.get("endDate") or
                data.get("end_date") or
                data.get("expiresAt") or
                data.get("expires_at")
            )
            
            if not end_date_str:
                logger.warning(f"[AUTO-REDEEM] Market {market_id} has no endDate field")
                return False
            
            # Parse endDate to UTC datetime
            try:
                end_date = date_parser.parse(end_date_str)
                # Ensure timezone-aware (assume UTC if naive)
                if end_date.tzinfo is None:
                    end_date = end_date.replace(tzinfo=timezone.utc)
                else:
                    # Convert to UTC if in another timezone
                    end_date = end_date.astimezone(timezone.utc)
            except Exception as parse_error:
                logger.error(f"[AUTO-REDEEM] Could not parse endDate '{end_date_str}' for market {market_id}: {parse_error}")
                return False
            
            # Get current UTC time
            current_utc = datetime.now(timezone.utc)
            
            # Check if endDate has passed
            is_expired = current_utc > end_date
            
            if is_expired:
                time_since_expiry = (current_utc - end_date).total_seconds()
                logger.info(
                    f"[AUTO-REDEEM] Market {market_id} endDate verified: "
                    f"endDate={end_date.isoformat()} UTC, "
                    f"current={current_utc.isoformat()} UTC, "
                    f"expired {time_since_expiry:.1f}s ago"
                )
            else:
                time_until_expiry = (end_date - current_utc).total_seconds()
                logger.debug(
                    f"[AUTO-REDEEM] Market {market_id} endDate not yet reached: "
                    f"endDate={end_date.isoformat()} UTC, "
                    f"current={current_utc.isoformat()} UTC, "
                    f"expires in {time_until_expiry:.1f}s"
                )
            
            return is_expired
            
        except Exception as e:
            logger.error(f"Error verifying market expiry for {market_id}: {e}", exc_info=True)
            return False
    
    def redeem_condition(self, condition_id: str) -> Optional[str]:
        """
        Redeem winning tokens for a resolved condition using CTF contract
        
        TASK: Proxy-Compatible Redemption - Route through Proxy
        - If using proxy wallet (funder_address), tokens are held by proxy, not signer
        - Transaction must be sent TO the proxy address, not directly to CTF
        - Proxy will forward the call to CTF contract, and since proxy owns tokens, it succeeds
        
        Args:
            condition_id: The condition ID to redeem
            
        Returns:
            Transaction hash if successful, None otherwise
        """
        try:
            if not self.w3 or not self.w3.is_connected():
                logger.error("Web3 not connected - cannot redeem condition")
                return None
            
            # Constants from redeem.py
            CTF_CONTRACT = self.CTF_ADDRESS  # Use class constant
            USDC_CONTRACT = self.usdc_address  # Use class constant
            PARENT_COLLECTION_ID = "0x0000000000000000000000000000000000000000000000000000000000000000"  # Bytes32 Zero
            INDEX_SETS = [1, 2]  # Both indices
            
            # TASK 2: Identify Market Type - BTC 15m markets are Negative Risk
            is_neg_risk = True  # Since we trade BTC 15m markets, set to True
            logger.info(f"[PROXY-FACTORY] Market type: {'Negative Risk' if is_neg_risk else 'Standard'}")
            
            # CTF Contract ABI (redeemPositions)
            CTF_ABI = [
                {
                    "constant": False,
                    "inputs": [
                        {"name": "collateralToken", "type": "address"},
                        {"name": "parentCollectionId", "type": "bytes32"},
                        {"name": "conditionId", "type": "bytes32"},
                        {"name": "indexSets", "type": "uint256[]"}
                    ],
                    "name": "redeemPositions",
                    "outputs": [],
                    "payable": False,
                    "stateMutability": "nonpayable",
                    "type": "function"
                }
            ]
            
            # Create CTF contract instance
            ctf_contract = self.w3.eth.contract(
                address=Web3.to_checksum_address(CTF_CONTRACT),
                abi=CTF_ABI
            )
            
            logger.info(f"[AUTO-REDEEM] Triggered for Condition: {condition_id}")
            logger.info(f"  Collateral Token: {USDC_CONTRACT}")
            logger.info(f"  Parent Collection ID: {PARENT_COLLECTION_ID}")
            logger.info(f"  Index Sets: {INDEX_SETS}")
            
            # Get current USDC balance before redemption (check proxy if using proxy)
            balance_check_addr = self.balance_check_address  # Proxy or signer
            try:
                usdc_contract = self.w3.eth.contract(
                    address=Web3.to_checksum_address(USDC_CONTRACT),
                    abi=[{
                        "constant": True,
                        "inputs": [{"name": "_owner", "type": "address"}],
                        "name": "balanceOf",
                        "outputs": [{"name": "balance", "type": "uint256"}],
                        "type": "function"
                    }, {
                        "constant": True,
                        "inputs": [],
                        "name": "decimals",
                        "outputs": [{"name": "", "type": "uint8"}],
                        "type": "function"
                    }]
                )
                balance_before_raw = usdc_contract.functions.balanceOf(balance_check_addr).call()
                decimals = usdc_contract.functions.decimals().call()
                balance_before = balance_before_raw / (10 ** decimals)
                logger.info(f"  Balance Before (address: {balance_check_addr}): ${balance_before:.2f}")
            except Exception as e:
                logger.warning(f"Could not fetch balance before redemption: {e}")
                balance_before = 0.0
                decimals = 6
            
            # Build the transaction
            nonce = self.w3.eth.get_transaction_count(self.wallet_address)
            
            # AGGRESSIVE GAS PRICING (+50% boost as specified)
            current_gas = self.w3.eth.gas_price
            aggressive_gas_price = int(current_gas * 1.5)  # +50% boost
            
            logger.info(f"  ⛽ Current Gas: {current_gas/1e9:.2f} Gwei")
            logger.info(f"  🚀 Boosting to: {aggressive_gas_price/1e9:.2f} Gwei (+50%)")
            
            # TASK 2: Proxy Factory Redemption - Route through Proxy Factory
            if self.funder_address:
                logger.info(f"[PROXY-FACTORY] Routing redemption through Proxy Factory: {self.funder_address}")
                logger.info(f"[PROXY-FACTORY] Signer (msg.sender): {self.wallet_address}")
                
                # Step 1: Encode the correct call based on market type
                if is_neg_risk:
                    # TASK 2: Encode redeem(conditionId, [amount_yes, amount_no]) for NegRiskAdapter
                    # Note: We need to get the actual token amounts from the proxy's balance
                    # For now, we'll use a placeholder - in production, fetch actual balances
                    logger.info(f"[PROXY-FACTORY] Encoding NegRiskAdapter.redeem() call")
                    
                    # NegRiskAdapter ABI for redeem function
                    NEG_RISK_ABI = [
                        {
                            "constant": False,
                            "inputs": [
                                {"name": "conditionId", "type": "bytes32"},
                                {"name": "amounts", "type": "uint256[]"}  # [amount_yes, amount_no]
                            ],
                            "name": "redeem",
                            "outputs": [],
                            "payable": False,
                            "stateMutability": "nonpayable",
                            "type": "function"
                        }
                    ]
                    
                    neg_risk_contract = self.w3.eth.contract(
                        address=self.NEG_RISK_ADAPTER,
                        abi=NEG_RISK_ABI
                    )
                    
                    # Get token balances from proxy (simplified - use max uint256 for full redemption)
                    # In production, you'd fetch actual YES/NO balances from CTF contract
                    try:
                        # Try to get actual balances (placeholder - implement actual balance fetch)
                        amounts = [2**256 - 1, 2**256 - 1]  # Max uint256 for full redemption
                        logger.info(f"[PROXY-FACTORY] Using max amounts for redemption: {amounts}")
                    except:
                        amounts = [2**256 - 1, 2**256 - 1]
                    
                    try:
                        encoded_call_data = neg_risk_contract.functions.redeem(
                            condition_id,
                            amounts
                        ).encode_abi()
                    except AttributeError:
                        encoded_call_data = neg_risk_contract.encode_abi(
                            'redeem',
                            [condition_id, amounts]
                        )
                    
                    target_address = self.NEG_RISK_ADAPTER
                    logger.info(f"[PROXY-FACTORY] Encoded NegRiskAdapter.redeem() call data: {encoded_call_data[:66]}...")
                else:
                    # TASK 2: Encode redeemPositions() for Standard CTF
                    logger.info(f"[PROXY-FACTORY] Encoding CTF.redeemPositions() call")
                    try:
                        encoded_call_data = ctf_contract.functions.redeemPositions(
                            Web3.to_checksum_address(USDC_CONTRACT),
                            PARENT_COLLECTION_ID,
                            condition_id,
                            INDEX_SETS
                        ).encode_abi()
                    except AttributeError:
                        encoded_call_data = ctf_contract.encode_abi(
                            'redeemPositions',
                            [
                                Web3.to_checksum_address(USDC_CONTRACT),
                                PARENT_COLLECTION_ID,
                                condition_id,
                                INDEX_SETS
                            ]
                        )
                    target_address = self.CTF_ADDRESS
                    logger.info(f"[PROXY-FACTORY] Encoded CTF.redeemPositions() call data: {encoded_call_data[:66]}...")
                
                # Step 2: Create ProxyTxn struct
                # TASK 2: The Proxy Wrapper - Create proxyTxn struct
                proxy_txn = {
                    'to': target_address,
                    'typeCode': 1,
                    'data': encoded_call_data,
                    'value': 0
                }
                logger.info(f"[PROXY-FACTORY] ProxyTxn created: to={target_address}, typeCode=1, value=0")
                
                # Step 3: Call Proxy Factory
                # TASK 2: The Final Transaction - Call proxy_factory.proxy([proxyTxn])
                PROXY_FACTORY_ABI = [
                    {
                        "constant": False,
                        "inputs": [
                            {
                                "name": "txns",
                                "type": "tuple[]",
                                "components": [
                                    {"name": "to", "type": "address"},
                                    {"name": "typeCode", "type": "uint8"},
                                    {"name": "data", "type": "bytes"},
                                    {"name": "value", "type": "uint256"}
                                ]
                            }
                        ],
                        "name": "proxy",
                        "outputs": [],
                        "payable": False,
                        "stateMutability": "nonpayable",
                        "type": "function"
                    }
                ]
                
                proxy_factory_contract = self.w3.eth.contract(
                    address=self.PROXY_FACTORY,
                    abi=PROXY_FACTORY_ABI
                )
                
                # Build transaction with high gas limit
                PROXY_FACTORY_GAS_LIMIT = 1500000  # 1.5M gas as specified
                
                try:
                    gas_estimate = proxy_factory_contract.functions.proxy([proxy_txn]).estimate_gas({'from': self.wallet_address})
                    logger.info(f"  Estimated Gas (via Proxy Factory): {gas_estimate}")
                except Exception as e:
                    error_msg = str(e).lower()
                    if "result for condition not received yet" in error_msg:
                        logger.warning(
                            f"[AUTO-REDEEM] Oracle report not yet available for condition {condition_id}. "
                            f"Skipping transaction to save gas."
                        )
                        return None
                    logger.warning(f"  Gas estimation failed: {e}, will use fixed limit {PROXY_FACTORY_GAS_LIMIT}")
                
                # TASK: Fix build_transaction - Remove 'to' field (web3.py sets it automatically)
                redeem_txn = proxy_factory_contract.functions.proxy([proxy_txn]).build_transaction({
                    'from': self.wallet_address,
                    'nonce': nonce,
                    'gas': PROXY_FACTORY_GAS_LIMIT,  # TASK 2: High gas limit (1.5M)
                    'gasPrice': aggressive_gas_price
                })
                logger.info(f"[PROXY-FACTORY] Transaction built: Signer -> ProxyFactory.proxy([proxyTxn]) with {PROXY_FACTORY_GAS_LIMIT} gas")
            else:
                # Standard EOA redemption (no proxy)
                logger.info(f"[AUTO-REDEEM] Standard EOA redemption (no proxy)")
                
                # Estimate gas
                try:
                    gas_estimate = ctf_contract.functions.redeemPositions(
                        Web3.to_checksum_address(USDC_CONTRACT),
                        PARENT_COLLECTION_ID,
                        condition_id,
                        INDEX_SETS
                    ).estimate_gas({'from': self.wallet_address})
                    logger.info(f"  Estimated Gas: {gas_estimate}")
                except Exception as e:
                    error_msg = str(e).lower()
                    if ("result for condition not received yet" in error_msg or 
                        "execution reverted" in error_msg or
                        "revert" in error_msg):
                        logger.warning(
                            f"[AUTO-REDEEM] Oracle report not yet available for condition {condition_id}. "
                            f"Skipping transaction to save gas. Error: {e}"
                        )
                        return None
                    else:
                        logger.warning(f"  Gas estimation failed: {e}, using default 500000")
                        gas_estimate = 500000
                
                # Build transaction: Signer -> CTF directly
                redeem_txn = ctf_contract.functions.redeemPositions(
                    Web3.to_checksum_address(USDC_CONTRACT),
                    PARENT_COLLECTION_ID,
                    condition_id,
                    INDEX_SETS
                ).build_transaction({
                    'from': self.wallet_address,
                    'nonce': nonce,
                    'gas': int(gas_estimate * 1.2),  # Add 20% buffer
                    'gasPrice': aggressive_gas_price
                })
            
            # Sign transaction
            signed_txn = self.w3.eth.account.sign_transaction(redeem_txn, self.private_key)
            
            # Send transaction
            logger.info("  📤 Sending redemption transaction to blockchain...")
            tx_hash = self.w3.eth.send_raw_transaction(signed_txn.raw_transaction)
            tx_hash_hex = tx_hash.hex()
            
            logger.info(f"  ✅ Transaction Hash: {tx_hash_hex}")
            logger.info(f"  🔗 Polygonscan: https://polygonscan.com/tx/{tx_hash_hex}")
            
            # Wait for receipt
            logger.info("  ⏳ Waiting for transaction confirmation...")
            receipt = self.w3.eth.wait_for_transaction_receipt(tx_hash, timeout=300)
            
            if receipt.status != 1:
                logger.error(f"  ❌ Transaction failed (status: {receipt.status})")
                logger.error(f"  Transaction: https://polygonscan.com/tx/{tx_hash_hex}")
                
                # TASK 3: Explicit Revert Logging - Try to get revert reason from receipt
                try:
                    # Check if there's a revert reason in the receipt
                    if hasattr(receipt, 'revertReason') and receipt.revertReason:
                        logger.error(f"  [DEBUG] Revert reason: {receipt.revertReason}")
                    elif hasattr(receipt, 'logs') and len(receipt.logs) == 0:
                        logger.warning(
                            "[DEBUG] Transaction reverted with no logs. This is usually a permission or internal execution error."
                        )
                except Exception as e:
                    logger.debug(f"  Could not extract revert reason: {e}")
                
                return None
            
            logger.info(f"  ✅ Transaction Confirmed!")
            logger.info(f"  Block Number: {receipt.blockNumber}")
            logger.info(f"  Gas Used: {receipt.gasUsed}")
            
            # Check final balance and calculate profit
            try:
                # TASK: Check balance on funder_address (proxy) or wallet_address (EOA)
                balance_check_addr = self.balance_check_address if self.funder_address else self.wallet_address
                balance_after_raw = usdc_contract.functions.balanceOf(balance_check_addr).call()
                balance_after = balance_after_raw / (10 ** decimals)
                profit = balance_after - balance_before
                
                logger.info(f"[FINANCE] Payout Confirmed! Profit from this market: ${profit:.2f}")
                logger.info(f"  Balance Before: ${balance_before:.2f}")
                logger.info(f"  Balance After: ${balance_after:.2f}")
            except Exception as e:
                logger.warning(f"Could not calculate profit: {e}")
            
            return tx_hash_hex
            
        except Exception as e:
            logger.error(f"Error redeeming condition {condition_id}: {e}", exc_info=True)
            return None
    
    def merge_positions(self, yes_token_id: str, no_token_id: str, quantity: float) -> bool:
        """
        Merge YES and NO shares back to USDC by selling complete sets
        
        In Polymarket, YES + NO shares = 1.0 (complete set) = $1.00 USDC
        This method sells complete sets to convert shares back to USDC
        
        Args:
            yes_token_id: YES token identifier
            no_token_id: NO token identifier
            quantity: Number of complete sets to merge (min of YES and NO shares)
            
        Returns:
            True if merge successful, False otherwise
        """
        try:
            if quantity <= 0:
                logger.warning("Cannot merge zero or negative quantity")
                return False
            
            # Get current prices for YES and NO
            yes_bid_ask = self.get_best_bid_ask(yes_token_id)
            no_bid_ask = self.get_best_bid_ask(no_token_id)
            
            if not yes_bid_ask or not no_bid_ask:
                logger.error("Cannot get orderbook prices for merging")
                return False
            
            # For selling, we use the bid price (what buyers are willing to pay)
            yes_bid_price, _, _, _ = yes_bid_ask
            no_bid_price, _, _, _ = no_bid_ask
            
            # Calculate total value we'll receive
            total_value = (yes_bid_price + no_bid_price) * quantity
            
            logger.info(
                f"Merging {quantity:.2f} complete sets: "
                f"YES @ {yes_bid_price:.4f} + NO @ {no_bid_price:.4f} = ${total_value:.2f}"
            )
            
            # Sell YES shares at bid price
            yes_result = self.place_limit_order(
                yes_token_id,
                "SELL",
                yes_bid_price,
                quantity
            )
            
            # Sell NO shares at bid price
            no_result = self.place_limit_order(
                no_token_id,
                "SELL",
                no_bid_price,
                quantity
            )
            
            if yes_result and no_result:
                logger.info(
                    f"Successfully merged {quantity:.2f} complete sets, "
                    f"expected value: ${total_value:.2f}"
                )
                return True
            else:
                logger.warning(
                    f"Partial merge: YES={yes_result is not None}, NO={no_result is not None}"
                )
                return False
                
        except Exception as e:
            logger.error(f"Error merging positions: {e}", exc_info=True)
            return False

    def redeem_safe_direct(self, condition_id: str) -> Optional[str]:
        """
        Redeem winning tokens via direct Gnosis Safe execTransaction
        Uses proven logic from debug_redeem_safe.py
        
        TASK: Direct Safe Execution Redemption
        - Step A: Check payoutDenominator to ensure market is resolved
        - Step B: Encode redeemPositions call with standard USDC and indexSets [1, 2]
        - Step C: Build execTransaction on self.funder_address (the Safe)
        - Step D: Send transaction and log Transaction Hash
        
        Args:
            condition_id: The condition ID to redeem
            
        Returns:
            Transaction hash if successful, None otherwise
        """
        try:
            if not self.w3 or not self.w3.is_connected():
                logger.error("[SAFE-REDEEM] Web3 not connected - cannot redeem condition")
                return None
            
            if not self.funder_address:
                logger.error("[SAFE-REDEEM] FUNDER_ADDRESS (Safe) not configured - cannot execute direct Safe redemption")
                return None
            
            # Constants
            CTF_CONTRACT = self.CTF_ADDRESS
            USDC_ADDRESS = self.USDC_ADDRESS
            PARENT_COLLECTION_ID = "0x0000000000000000000000000000000000000000000000000000000000000000"
            INDEX_SETS = [1, 2]
            ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"
            OPERATION = 0  # Call (not delegatecall)
            SAFE_TX_GAS = 300000  # Explicit gas for internal execution
            BASE_GAS = 0
            GAS_PRICE = 0
            
            logger.info(f"[SAFE-REDEEM] Starting direct Safe redemption for condition {condition_id}")
            
            # Step A: Check Resolution (Safety Switch)
            CTF_CHECK_ABI = [
                {
                    "constant": True,
                    "inputs": [{"name": "conditionId", "type": "bytes32"}],
                    "name": "payoutDenominator",
                    "outputs": [{"name": "", "type": "uint256"}],
                    "type": "function"
                }
            ]
            
            ctf_check_contract = self.w3.eth.contract(address=CTF_CONTRACT, abi=CTF_CHECK_ABI)
            
            try:
                payout_denominator = ctf_check_contract.functions.payoutDenominator(condition_id).call()
                if payout_denominator == 0:
                    logger.warning("[SAFE-REDEEM] Oracle has not reported yet. Market is not resolved. Wait 1-2 minutes.")
                    return None
                logger.info(f"[SAFE-REDEEM] Market is resolved (payoutDenominator: {payout_denominator})")
            except Exception as e:
                logger.error(f"[SAFE-REDEEM] Failed to check market resolution: {e}")
                return None
            
            # Step B: Encode the 'Inner' Call (CTF.redeemPositions with standard USDC)
            CTF_REDEEM_ABI = [
                {
                    "constant": False,
                    "inputs": [
                        {"name": "collateralToken", "type": "address"},
                        {"name": "parentCollectionId", "type": "bytes32"},
                        {"name": "conditionId", "type": "bytes32"},
                        {"name": "indexSets", "type": "uint256[]"}
                    ],
                    "name": "redeemPositions",
                    "outputs": [],
                    "payable": False,
                    "stateMutability": "nonpayable",
                    "type": "function"
                }
            ]
            
            ctf_redeem_contract = self.w3.eth.contract(address=CTF_CONTRACT, abi=CTF_REDEEM_ABI)
            
            try:
                inner_call_data = ctf_redeem_contract.functions.redeemPositions(
                    USDC_ADDRESS,  # Standard USDC for Binary market
                    PARENT_COLLECTION_ID,
                    condition_id,
                    INDEX_SETS
                ).encode_abi()
                logger.debug(f"[SAFE-REDEEM] Inner call data encoded: {inner_call_data[:66]}...")
            except AttributeError:
                # Fallback for older web3.py versions
                inner_call_data = ctf_redeem_contract.encode_abi(
                    'redeemPositions',
                    [USDC_ADDRESS, PARENT_COLLECTION_ID, condition_id, INDEX_SETS]
                )
                logger.debug(f"[SAFE-REDEEM] Inner call data encoded (fallback): {inner_call_data[:66]}...")
            
            logger.debug(f"[SAFE-REDEEM] DEBUG: Internal Data: {inner_call_data}")
            
            # Step C: Build execTransaction on Safe
            SAFE_EXEC_TXN_ABI = [
                {
                    "constant": False,
                    "inputs": [
                        {"name": "to", "type": "address"},
                        {"name": "value", "type": "uint256"},
                        {"name": "data", "type": "bytes"},
                        {"name": "operation", "type": "uint8"},
                        {"name": "safeTxGas", "type": "uint256"},
                        {"name": "baseGas", "type": "uint256"},
                        {"name": "gasPrice", "type": "uint256"},
                        {"name": "gasToken", "type": "address"},
                        {"name": "refundReceiver", "type": "address"},
                        {"name": "signatures", "type": "bytes"}
                    ],
                    "name": "execTransaction",
                    "outputs": [{"name": "success", "type": "bool"}],
                    "payable": False,
                    "stateMutability": "nonpayable",
                    "type": "function"
                }
            ]
            
            safe_contract = self.w3.eth.contract(address=self.funder_address, abi=SAFE_EXEC_TXN_ABI)
            
            # Pre-validated signature format for 1-of-1 safes
            owner_address_clean = self.wallet_address[2:].lower()  # Remove 0x and lowercase
            signatures = f"0x000000000000000000000000{owner_address_clean}000000000000000000000000000000000000000000000000000000000000000001"
            
            # TASK 2: Get current gas price and boost by 20%
            try:
                current_gas_price = self.w3.eth.gas_price
                final_gas_price = int(current_gas_price * 1.20)  # TASK 2: 20% boost
                logger.info(f"[GAS] Using 20% boosted gas price: {final_gas_price / 1e9:.2f} Gwei")
            except Exception as e:
                logger.warning(f"[SAFE-REDEEM] Could not fetch gas price: {e}")
                final_gas_price = self.w3.to_wei(50, 'gwei')  # Fallback
            
            # Build transaction
            nonce = self.w3.eth.get_transaction_count(self.wallet_address)
            
            try:
                exec_txn = safe_contract.functions.execTransaction(
                    CTF_CONTRACT,  # to (CTF Contract - internal target)
                    0,  # value
                    inner_call_data,  # data (the encoded redeemPositions call)
                    OPERATION,  # operation (0 = Call)
                    SAFE_TX_GAS,  # safeTxGas (300k for internal execution)
                    BASE_GAS,  # baseGas
                    GAS_PRICE,  # gasPrice
                    ZERO_ADDRESS,  # gasToken
                    ZERO_ADDRESS,  # refundReceiver
                    signatures  # signatures (pre-validated format)
                ).build_transaction({
                    'from': self.wallet_address,
                    'nonce': nonce,
                    'gas': 500000,  # Outer transaction gas limit
                    'gasPrice': final_gas_price,  # TASK 2: 20% boosted gas price
                    'chainId': self.w3.eth.chain_id
                })
                logger.debug("[SAFE-REDEEM] Transaction built successfully")
            except Exception as e:
                logger.error(f"[SAFE-REDEEM] Failed to build transaction: {e}", exc_info=True)
                return None
            
            # Step D: Sign and send transaction
            account = Account.from_key(self.private_key)
            signed_txn = account.sign_transaction(exec_txn)
            tx_hash = self.w3.eth.send_raw_transaction(signed_txn.raw_transaction)
            tx_hash_hex = tx_hash.hex()
            
            logger.info(f"[SAFE-REDEEM] ✅ Transaction sent: {tx_hash_hex}")
            logger.info(f"[SAFE-REDEEM] View on PolygonScan: https://polygonscan.com/tx/{tx_hash_hex}")
            
            return tx_hash_hex
            
        except Exception as e:
            logger.error(f"[SAFE-REDEEM] Error redeeming condition {condition_id}: {e}", exc_info=True)
            return None

    def get_market_closed_time(self, slug: str) -> Optional[float]:
        """
        TASK 1: Fetch market closedTime from Gamma API using slug
        
        Args:
            slug: Market slug (e.g., "btc-updown-15m-1767446100")
            
        Returns:
            closedTime as Unix timestamp (float), or None if not found/error
        """
        try:
            events_slug_endpoint = f"https://gamma-api.polymarket.com/events/slug/{slug}"
            response = requests.get(events_slug_endpoint, timeout=10)
            
            if response.status_code == 404:
                logger.debug(f"[GAMMA-API] Event not found (404): {slug}")
                return None
            
            response.raise_for_status()
            event_data = response.json()
            
            if not event_data or not isinstance(event_data, dict):
                logger.warning(f"[GAMMA-API] Unexpected response format for slug: {slug}")
                return None
            
            # Access the markets list inside the event
            markets = event_data.get("markets") or event_data.get("outcomes") or []
            
            if not isinstance(markets, list) or len(markets) == 0:
                logger.debug(f"[GAMMA-API] No markets found in event: {slug}")
                return None
            
            # Find the market with matching slug
            target_market = None
            for market in markets:
                if not isinstance(market, dict):
                    continue
                market_slug = market.get("slug") or market.get("market_slug") or ""
                if market_slug == slug or slug in market_slug or market_slug in slug:
                    target_market = market
                    break
            
            if not target_market and len(markets) > 0:
                target_market = markets[0]  # Use first market as fallback
            
            if not target_market:
                logger.warning(f"[GAMMA-API] No valid market found in event: {slug}")
                return None
            
            # Extract closedTime
            closed_time_str = target_market.get("closedTime") or target_market.get("closed_time") or target_market.get("endDateISO")
            
            if not closed_time_str:
                logger.warning(f"[GAMMA-API] No closedTime found for market: {slug}")
                return None
            
            # Parse closedTime to Unix timestamp
            from dateutil import parser as date_parser
            from datetime import timezone
            
            if isinstance(closed_time_str, (int, float)):
                # Already a timestamp
                return float(closed_time_str)
            elif isinstance(closed_time_str, str):
                # Parse ISO format
                try:
                    dt = date_parser.parse(closed_time_str)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    return dt.timestamp()
                except Exception as e:
                    logger.warning(f"[GAMMA-API] Could not parse closedTime '{closed_time_str}': {e}")
                    return None
            
            return None
            
        except Exception as e:
            logger.error(f"[GAMMA-API] Error fetching closedTime for slug {slug}: {e}", exc_info=True)
            return None

    def get_market_end_date(self, market_id: str) -> Optional[float]:
        """
        TASK: Fetch official endDate from Gamma API using market ID
        
        Args:
            market_id: Market ID (numeric/string)
            
        Returns:
            endDate as Unix timestamp (float), or None if not found/error
        """
        try:
            market_endpoint = f"https://gamma-api.polymarket.com/markets/{market_id}"
            response = requests.get(market_endpoint, timeout=10)
            
            if response.status_code == 404:
                logger.debug(f"[GAMMA-SYNC] Market not found (404): {market_id}")
                return None
            
            response.raise_for_status()
            market_data = response.json()
            
            if not market_data or not isinstance(market_data, dict):
                logger.warning(f"[GAMMA-SYNC] Unexpected response format for market: {market_id}")
                return None
            
            # Extract endDate
            end_date_str = market_data.get("endDate") or market_data.get("endDateISO") or market_data.get("end_date")
            
            if not end_date_str:
                logger.warning(f"[GAMMA-SYNC] No endDate found for market: {market_id}")
                return None
            
            # Parse endDate to Unix timestamp
            from dateutil import parser as date_parser
            from datetime import timezone
            
            if isinstance(end_date_str, (int, float)):
                # Already a timestamp (might be in milliseconds)
                if end_date_str > 1e10:
                    return float(end_date_str) / 1000.0  # Convert milliseconds to seconds
                return float(end_date_str)
            elif isinstance(end_date_str, str):
                # Parse ISO format
                try:
                    dt = date_parser.parse(end_date_str)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    return dt.timestamp()
                except Exception as e:
                    logger.warning(f"[GAMMA-SYNC] Could not parse endDate '{end_date_str}': {e}")
                    return None
            
            return None
            
        except Exception as e:
            logger.error(f"[GAMMA-SYNC] Error fetching endDate for market {market_id}: {e}", exc_info=True)
            return None

    def get_data_api_positions(self, wallet_address: str, condition_id: str, timeout: float = 0.5) -> Optional[List[Dict]]:
        """
        TASK: Fetch positions from Polymarket Data API (High-Frequency Sync)
        
        FIX: Instead of using &market={condition_id} query parameter (which returns 0),
        fetch ALL positions and filter locally by conditionId.
        
        Uses the Data API as primary source of truth for current positions.
        Designed for 1s interval sync with low latency.
        
        Args:
            wallet_address: Wallet address (funder or signer) to query
            condition_id: Target condition ID (from market_scanner.py lock) - used for local filtering
            timeout: Request timeout in seconds (default 0.5s for HFT)
            
        Returns:
            List of position dictionaries filtered by conditionId, or None if error
        """
        try:
            import time as time_module
            start_time = time_module.time()
            
            # TASK: Fetch ALL positions (no market filter in query)
            # Fallback to requests if httpx not available
            try:
                with httpx.Client(timeout=timeout) as client:
                    url = f"https://data-api.polymarket.com/positions"
                    params = {
                        "user": wallet_address.lower()  # Only user parameter, no market filter
                    }
                    response = client.get(url, params=params)
                    response.raise_for_status()
                    all_positions = response.json()
            except ImportError:
                # Fallback to requests if httpx not available
                url = f"https://data-api.polymarket.com/positions"
                params = {
                    "user": wallet_address.lower()  # Only user parameter, no market filter
                }
                response = requests.get(url, params=params, timeout=timeout)
                response.raise_for_status()
                all_positions = response.json()
            
            latency_ms = (time_module.time() - start_time) * 1000
            logger.debug(f"[DATA-API] All positions fetch took {latency_ms:.1f}ms")
            
            if not isinstance(all_positions, list):
                logger.warning(f"[DATA-API] Unexpected response format: {type(all_positions)}")
                return None
            
            # TASK: Local Filtering - Filter by conditionId
            target_condition_id_lower = str(condition_id).lower().strip()
            filtered_positions = []
            
            for pos in all_positions:
                pos_condition_id = str(pos.get("conditionId") or pos.get("condition_id") or "").lower().strip()
                if pos_condition_id == target_condition_id_lower:
                    filtered_positions.append(pos)
            
            logger.debug(f"[DATA-API] Filtered {len(filtered_positions)} positions for conditionId {condition_id} from {len(all_positions)} total positions")
            
            return filtered_positions
            
        except httpx.TimeoutException:
            logger.warning(f"[DATA-API] Request timeout ({timeout}s) - indexer may be slow")
            return None
        except requests.Timeout:
            logger.warning(f"[DATA-API] Request timeout ({timeout}s) - indexer may be slow")
            return None
        except Exception as e:
            logger.warning(f"[DATA-API] Error fetching positions: {e}")
            return None
    
    def extract_avg_costs_from_positions(self, positions: List[Dict], condition_id: str) -> Dict[str, float]:
        """
        Extract average costs (avgPrice) from Data API positions for a specific condition.
        
        Args:
            positions: List of position dictionaries from Data API
            condition_id: Target condition ID to match
            
        Returns:
            Dictionary with keys 'yes' and 'no' containing avgPrice (float), or 0.0 if not found
        """
        avg_costs = {'yes': 0.0, 'no': 0.0}
        target_condition_id_lower = str(condition_id).lower().strip()
        
        for pos in positions:
            pos_condition_id = str(pos.get("conditionId") or pos.get("condition_id") or "").lower().strip()
            if pos_condition_id != target_condition_id_lower:
                continue
            
            # Extract outcome (Up/Down, YES/NO, 1/2)
            outcome = str(pos.get("outcome") or pos.get("side") or "").upper().strip()
            avg_price = pos.get("avgPrice") or pos.get("avg_price") or pos.get("averagePrice") or 0.0
            
            try:
                avg_price = float(avg_price)
            except (ValueError, TypeError):
                avg_price = 0.0
            
            # Map outcome to YES/NO
            if outcome in ["UP", "YES", "1"]:
                if avg_price > 0.0:
                    avg_costs['yes'] = avg_price
            elif outcome in ["DOWN", "NO", "2"]:
                if avg_price > 0.0:
                    avg_costs['no'] = avg_price
        
        return avg_costs
    
    def extract_inventory_from_positions(self, positions: List[Dict], condition_id: str) -> Dict[str, float]:
        """
        Extract both sizes (total_YES, total_NO) and average costs (avg_cost_YES, avg_cost_NO) 
        from Data API positions for a specific condition.
        
        Args:
            positions: List of position dictionaries from Data API
            condition_id: Target condition ID to match
            
        Returns:
            Dictionary with keys: 'yes_size', 'no_size', 'yes_cost', 'no_cost' (all as float)
        """
        inventory = {
            'yes_size': 0.0,
            'no_size': 0.0,
            'yes_cost': 0.0,
            'no_cost': 0.0
        }
        target_condition_id_lower = str(condition_id).lower().strip()
        
        for pos in positions:
            pos_condition_id = str(pos.get("conditionId") or pos.get("condition_id") or "").lower().strip()
            if pos_condition_id != target_condition_id_lower:
                continue
            
            # Extract outcome (Up/Down, YES/NO, 1/2)
            outcome = str(pos.get("outcome") or pos.get("side") or "").upper().strip()
            
            # Extract size
            size = pos.get("size") or pos.get("quantity") or 0.0
            try:
                size = float(size)
            except (ValueError, TypeError):
                size = 0.0
            
            # Extract avgPrice
            avg_price = pos.get("avgPrice") or pos.get("avg_price") or pos.get("averagePrice") or 0.0
            try:
                avg_price = float(avg_price)
            except (ValueError, TypeError):
                avg_price = 0.0
            
            # Map outcome to YES/NO
            if outcome in ["UP", "YES", "1"]:
                if size > 0.0:
                    inventory['yes_size'] = size
                if avg_price > 0.0:
                    inventory['yes_cost'] = avg_price
            elif outcome in ["DOWN", "NO", "2"]:
                if size > 0.0:
                    inventory['no_size'] = size
                if avg_price > 0.0:
                    inventory['no_cost'] = avg_price
        
        return inventory
    
    # ============================================================================
    # HFT WebSocket Support - Real-time price feeds (100ms latency)
    # ============================================================================
    
    def stop_websocket_subscription(self) -> None:
        """
        Stop the WebSocket subscription: close the connection and join the thread.
        Call this before starting a new subscription (e.g. on market transition)
        so the old feed is fully shut down and no stale token updates are processed.
        """
        self._ws_stop_requested = True
        if self._ws_app:
            try:
                self._ws_app.close()
            except Exception as e:
                logger.debug(f"[WS] Error closing WebSocket: {e}")
            self._ws_app = None
        self.websocket_connected = False
        if self.websocket_thread and self.websocket_thread.is_alive():
            self.websocket_thread.join(timeout=5.0)
            if self.websocket_thread.is_alive():
                logger.warning("[WS] WebSocket thread did not exit within 5s")
        self.websocket_thread = None
        self._ws_stop_requested = False
    
    def start_websocket_subscription(
        self, 
        token_ids: List[str], 
        callback: Callable[[Dict], None],
        on_disconnect: Optional[Callable[[], None]] = None
    ) -> threading.Thread:
        """
        Start WebSocket subscription for real-time market updates (Production URL)
        
        Official URL: wss://ws-subscriptions-clob.polymarket.com/ws/market
        Subscription: {"assets_ids": [YES_TOKEN, NO_TOKEN], "type": "market"}
        
        Args:
            token_ids: List of token IDs [YES_TOKEN, NO_TOKEN]
            callback: Callback function to handle price updates (receives Dict with event data)
            on_disconnect: Optional callback when WebSocket disconnects (for safety guard)
            
        Returns:
            Thread object running the WebSocket connection
        """
        self.websocket_connected = False
        self._ws_stop_requested = False
        
        def ws_thread():
            """WebSocket thread runner with reconnection logic (infinite retry with exponential backoff)"""
            max_reconnect_attempts = 999  # Effectively infinite - bot should keep trying
            reconnect_delay = 2.0
            max_reconnect_delay = 30.0  # Cap backoff at 30 seconds

            for attempt in range(max_reconnect_attempts):
                if self._ws_stop_requested:
                    break
                try:
                    # Production WebSocket URL (official Polymarket CLOB API)
                    ws_url = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
                    
                    def on_message(ws, message):
                        """
                        Robust WebSocket Payload Handler
                        Supports both single dictionary and list-based payloads
                        Processes each event individually with strict type safety
                        """
                        try:
                            data = json.loads(message)
                            
                            # Robust Payload Handling: Check if data is a list or single item
                            items_to_process = []
                            if isinstance(data, list):
                                # Batch-update format: Process each item individually
                                items_to_process = data
                            elif isinstance(data, dict):
                                # Single item format: Wrap in list for uniform processing
                                items_to_process = [data]
                            else:
                                logger.warning(f"[WS] Unexpected payload type: {type(data)}")
                                return
                            
                            # Process each item individually (ensures no price update is missed)
                            for item in items_to_process:
                                if not isinstance(item, dict):
                                    continue
                                
                                # Type Safety: Parse timestamp from item (handle both seconds and milliseconds)
                                api_timestamp = item.get("timestamp")
                                if api_timestamp is not None:
                                    try:
                                        # Handle milliseconds timestamp (if > 1e10, it's likely milliseconds)
                                        if isinstance(api_timestamp, (int, float)) and api_timestamp > 1e10:
                                            ws_timestamp = float(api_timestamp) / 1000.0
                                        else:
                                            ws_timestamp = float(api_timestamp)
                                    except (ValueError, TypeError):
                                        # Fallback to current time if timestamp parsing fails
                                        ws_timestamp = time.time()
                                else:
                                    ws_timestamp = time.time()
                                
                                # Payload Normalization: Detect flat structure format
                                # Format: {"market": "...", "asset_id": "...", "price": "...", "timestamp": "..."}
                                if "price" in item and "asset_id" in item:
                                    # Flat structure format - map directly
                                    try:
                                        # Type Safety: Cast price to float immediately
                                        price_float = float(item.get("price", 0.0))
                                        asset_id = str(item.get("asset_id") or item.get("assetId") or "")
                                        
                                        # Match asset_id to YES/NO token IDs and FORCE STATE UPDATE
                                        if asset_id == token_ids[0] if len(token_ids) > 0 else "":
                                            old_price = self.current_ask_yes
                                            self.current_ask_yes = price_float
                                            # DEBUG: Direct print/log to verify state updates
                                            old_price_str = f"{old_price:.4f}" if old_price is not None else "None"
                                            print(f"DEBUG: Received WebSocket Update - Token: YES ({asset_id[:20]}...), Price: ${price_float:.4f} (was: {old_price_str})")
                                            logger.debug(f"[WS-STATE] YES token price updated: {old_price_str} -> {price_float:.4f}")
                                        elif asset_id == token_ids[1] if len(token_ids) > 1 else "":
                                            old_price = self.current_ask_no
                                            self.current_ask_no = price_float
                                            # DEBUG: Direct print/log to verify state updates
                                            old_price_str = f"{old_price:.4f}" if old_price is not None else "None"
                                            print(f"DEBUG: Received WebSocket Update - Token: NO ({asset_id[:20]}...), Price: ${price_float:.4f} (was: {old_price_str})")
                                            logger.debug(f"[WS-STATE] NO token price updated: {old_price_str} -> {price_float:.4f}")
                                        
                                        # Call callback with normalized data
                                        callback_data = {
                                            "type": "best_bid_ask",
                                            "best_ask_yes": self.current_ask_yes,
                                            "best_ask_no": self.current_ask_no,
                                            "raw": item,
                                            "timestamp": ws_timestamp  # Type-safe timestamp (always float)
                                        }
                                        callback(callback_data)
                                        continue  # Processed flat structure, move to next item
                                    except (ValueError, TypeError) as e:
                                        logger.debug(f"[WS] Error parsing flat structure item: {e}")
                                        continue
                                
                                # Handle best_bid_ask event type (nested structure)
                                event_type = item.get("type") or item.get("event")
                                
                                if event_type == "best_bid_ask" or "best_bid_ask" in item:
                                    # Update current ask prices instantly
                                    best_bid_ask_data = item.get("best_bid_ask") or item
                                    
                                    # Payload Correction: Handle price_changes array format
                                    if "price_changes" in best_bid_ask_data and isinstance(best_bid_ask_data.get("price_changes"), list):
                                        # Iterate through price_changes array and cast prices to float
                                        for price_change in best_bid_ask_data["price_changes"]:
                                            if isinstance(price_change, dict):
                                                asset_id = str(price_change.get("asset_id") or price_change.get("assetId") or "")
                                                price_str = price_change.get("price")
                                                
                                                # Type Safety: Cast price from string to float immediately
                                                try:
                                                    price_float = float(price_str) if price_str is not None else 0.0
                                                except (ValueError, TypeError):
                                                    continue
                                                
                                                # Match asset_id to YES/NO token IDs and FORCE STATE UPDATE
                                                if asset_id == token_ids[0] if len(token_ids) > 0 else "":
                                                    old_price = self.current_ask_yes
                                                    self.current_ask_yes = price_float
                                                    # DEBUG: Direct print/log to verify state updates
                                                    old_price_str = f"{old_price:.4f}" if old_price is not None else "None"
                                                    print(f"DEBUG: Received WebSocket Update (price_changes) - Token: YES ({asset_id[:20]}...), Price: ${price_float:.4f} (was: {old_price_str})")
                                                    logger.debug(f"[WS-STATE] YES token price updated (price_changes): {old_price_str} -> {price_float:.4f}")
                                                elif asset_id == token_ids[1] if len(token_ids) > 1 else "":
                                                    old_price = self.current_ask_no
                                                    self.current_ask_no = price_float
                                                    # DEBUG: Direct print/log to verify state updates
                                                    old_price_str = f"{old_price:.4f}" if old_price is not None else "None"
                                                    print(f"DEBUG: Received WebSocket Update (price_changes) - Token: NO ({asset_id[:20]}...), Price: ${price_float:.4f} (was: {old_price_str})")
                                                    logger.debug(f"[WS-STATE] NO token price updated (price_changes): {old_price_str} -> {price_float:.4f}")
                                    
                                    # Parse ask prices for YES and NO tokens (legacy format support)
                                    # Format may vary - try multiple field names
                                    if "ask" in best_bid_ask_data:
                                        try:
                                            ask_price = float(best_bid_ask_data.get("ask", 0.0))
                                            asset_id = str(best_bid_ask_data.get("asset_id") or best_bid_ask_data.get("assetId") or "")
                                            
                                            # Match asset_id to YES/NO token IDs and FORCE STATE UPDATE
                                            if asset_id == token_ids[0] if len(token_ids) > 0 else "":
                                                old_price = self.current_ask_yes
                                                self.current_ask_yes = ask_price
                                                # DEBUG: Direct print/log to verify state updates
                                                old_price_str = f"{old_price:.4f}" if old_price is not None else "None"
                                                print(f"DEBUG: Received WebSocket Update (ask field) - Token: YES ({asset_id[:20]}...), Price: ${ask_price:.4f} (was: {old_price_str})")
                                                logger.debug(f"[WS-STATE] YES token price updated (ask field): {old_price_str} -> {ask_price:.4f}")
                                            elif asset_id == token_ids[1] if len(token_ids) > 1 else "":
                                                old_price = self.current_ask_no
                                                self.current_ask_no = ask_price
                                                # DEBUG: Direct print/log to verify state updates
                                                old_price_str = f"{old_price:.4f}" if old_price is not None else "None"
                                                print(f"DEBUG: Received WebSocket Update (ask field) - Token: NO ({asset_id[:20]}...), Price: ${ask_price:.4f} (was: {old_price_str})")
                                                logger.debug(f"[WS-STATE] NO token price updated (ask field): {old_price_str} -> {ask_price:.4f}")
                                        except (ValueError, TypeError):
                                            pass  # Skip malformed price data
                                    
                                    # Also check for direct price fields and FORCE STATE UPDATE
                                    if "ask_yes" in best_bid_ask_data:
                                        try:
                                            old_price = self.current_ask_yes
                                            self.current_ask_yes = float(best_bid_ask_data.get("ask_yes", 0.0))
                                            # DEBUG: Direct print/log to verify state updates
                                            old_price_str = f"{old_price:.4f}" if old_price is not None else "None"
                                            print(f"DEBUG: Received WebSocket Update (ask_yes field) - Token: YES, Price: ${self.current_ask_yes:.4f} (was: {old_price_str})")
                                            logger.debug(f"[WS-STATE] YES token price updated (ask_yes field): {old_price_str} -> {self.current_ask_yes:.4f}")
                                        except (ValueError, TypeError):
                                            pass
                                    if "ask_no" in best_bid_ask_data:
                                        try:
                                            old_price = self.current_ask_no
                                            self.current_ask_no = float(best_bid_ask_data.get("ask_no", 0.0))
                                            # DEBUG: Direct print/log to verify state updates
                                            old_price_str = f"{old_price:.4f}" if old_price is not None else "None"
                                            print(f"DEBUG: Received WebSocket Update (ask_no field) - Token: NO, Price: ${self.current_ask_no:.4f} (was: {old_price_str})")
                                            logger.debug(f"[WS-STATE] NO token price updated (ask_no field): {old_price_str} -> {self.current_ask_no:.4f}")
                                        except (ValueError, TypeError):
                                            pass
                                    
                                    # Call callback with parsed data (type-safe timestamp)
                                    callback_data = {
                                        "type": "best_bid_ask",
                                        "best_ask_yes": self.current_ask_yes,
                                        "best_ask_no": self.current_ask_no,
                                        "raw": best_bid_ask_data,
                                        "timestamp": ws_timestamp  # Type-safe timestamp (always float)
                                    }
                                    callback(callback_data)
                                
                                elif event_type == "market" or "market" in item:
                                    # General market update - pass through with type-safe timestamp
                                    if isinstance(item, dict):
                                        item["timestamp"] = ws_timestamp
                                    callback(item)
                                
                        except Exception as e:
                            logger.error(f"[WS] Error parsing message: {e} | Raw: {message[:200]}")
                    
                    def on_error(ws, error):
                        logger.error(f"[WS] WebSocket error: {error}")
                        self.websocket_connected = False
                    
                    def on_close(ws, close_status_code, close_msg):
                        self.websocket_connected = False
                        logger.warning(f"[WS] WebSocket closed: {close_status_code} - {close_msg}")

                        # Safety guard: Cancel all execution on disconnect
                        if on_disconnect:
                            try:
                                on_disconnect()
                            except Exception as e:
                                logger.error(f"[WS] Error in disconnect callback: {e}")

                        # Reconnection handled by outer loop - no sleep here to avoid double delay
                    
                    def on_open(ws):
                        self.websocket_connected = True
                        logger.info("[WS] WebSocket connected")
                        
                        # Switch to Orderbook Feed (Best Bid/Ask): Subscribe to best_bid_ask channel
                        # This ensures we see every $0.01 movement even if no trade occurs
                        subscribe_msg = {
                            "assets_ids": token_ids,
                            "type": "best_bid_ask"  # Changed from "market" to "best_bid_ask" for granular orderbook updates
                        }
                        ws.send(json.dumps(subscribe_msg))
                        logger.info(f"[WS] Subscribed to best_bid_ask updates for {len(token_ids)} assets: {token_ids}")
                    
                    ws = websocket.WebSocketApp(
                        ws_url,
                        on_message=on_message,
                        on_error=on_error,
                        on_close=on_close,
                        on_open=on_open
                    )
                    self._ws_app = ws
                    
                    logger.info(f"[WS] Connecting to {ws_url}...")
                    ws.run_forever()
                    self._ws_app = None
                    
                    if self._ws_stop_requested:
                        break
                    
                except Exception as e:
                    self.websocket_connected = False
                    logger.error(f"[WS] WebSocket thread error: {e}", exc_info=True)

                # Exponential backoff: 2s, 4s, 8s, 16s, 30s (capped)
                current_delay = min(reconnect_delay * (2 ** min(attempt, 4)), max_reconnect_delay)
                if not self._ws_stop_requested and attempt < max_reconnect_attempts - 1:
                    logger.info(f"[WS] Reconnecting in {current_delay:.0f}s... (Attempt {attempt + 1})")
                    time.sleep(current_delay)
                    # Reset delay after successful connection period (>60s means it was stable)
                elif self._ws_stop_requested:
                    break
            
            # If we exit the loop, connection failed permanently
            self.websocket_connected = False
            if on_disconnect:
                try:
                    on_disconnect()
                except Exception as e:
                    logger.error(f"[WS] Error in final disconnect callback: {e}")
        
        thread = threading.Thread(target=ws_thread, daemon=True)
        thread.start()
        self.websocket_thread = thread
        return thread
    
    def place_market_order_hft(
        self,
        token_id: str,
        side: str,
        size: float,
        limit_price: float  # REQUIRED: HFT mode is WebSocket-only, no REST fallback
    ) -> Optional[Dict]:
        """
        HFT Market Order: Place market order with immediate response parsing for inventory updates
        
        Zero-REST Latency: This method requires limit_price from WebSocket to eliminate REST calls.
        HFT mode must be "WebSocket-only" for pricing - no fallback to REST orderbook queries.
        
        Args:
            token_id: Token identifier
            side: "BUY" or "SELL"
            size: Order size in shares (Decimal precision)
            limit_price: REQUIRED - Limit price from WebSocket (current_ask + 0.01 for aggressive taker pricing)
                        Must be provided - no REST fallback in HFT mode
            
        Returns:
            Order response dict with status, filled_price, filled_size, or None if error
            If status == "matched", immediately update inventory using filled_price and filled_size
        """
        try:
            # HFT "Matched" Logic Refinement: limit_price is REQUIRED (no REST fallback)
            if limit_price is None:
                logger.error(f"[HFT] limit_price is REQUIRED in HFT mode (WebSocket-only). Cannot place order for {token_id}")
                return None
            
            # Use limit_price directly from WebSocket (zero-REST latency)
            market_price = float(limit_price)
            
            # Place order via existing method
            # HFT Mode: Market order behavior achieved by using aggressive limit_price from WebSocket
            # No order_type parameter needed - place_limit_order accepts (token_id, side, price, size)
            result = self.place_limit_order(token_id, side, market_price, size)
            
            if not result:
                return None
            
            # Parse response for HFT inventory updates
            # Response format varies by SDK - extract status, filled_price, filled_size
            order_response = {
                "order_id": result.get("order_id") or result.get("id") or str(result),
                "status": result.get("status", "pending"),
                "side": side,
                "token_id": token_id,
                "size": float(size),
                "price": market_price
            }
            
            # Partial Fill Accounting: Extract fill details regardless of status
            # Check for any filled amount (even if status is not "matched")
            filled_price_raw = result.get("price") or result.get("fill_price") or result.get("filled_price")
            filled_size_raw = result.get("filled") or result.get("filledSize") or result.get("filled_size") or 0.0
            
            # Parse filled_size to float
            try:
                filled_size_float = float(filled_size_raw) if filled_size_raw else 0.0
            except (ValueError, TypeError):
                filled_size_float = 0.0
            
            # Parse filled_price to float
            try:
                filled_price_float = float(filled_price_raw) if filled_price_raw else float(market_price)
            except (ValueError, TypeError):
                filled_price_float = float(market_price)
            
            # Determine order status
            result_status = result.get("status", "pending")
            if result_status in ["matched", "filled", "FILLED", "MATCHED"]:
                order_response["status"] = "matched"
                # If no filled_size in response, assume full fill
                if filled_size_float == 0.0:
                    filled_size_float = float(size)
            elif result_status in ["partially_filled", "PARTIALLY_FILLED"]:
                order_response["status"] = "partially_filled"
            else:
                # Fill-or-Kill (FOK) Logic: Cancel non-matched orders immediately
                # Prevents orders from sitting as "Maker" on the book
                order_id = order_response.get("order_id")
                if order_id:
                    logger.warning(f"[HFT-FOK] Order {order_id} not matched immediately - canceling to prevent maker status")
                    try:
                        cancel_success = self.cancel_order(order_id)
                        if cancel_success:
                            logger.info(f"[HFT-FOK] ✓ Order {order_id} canceled successfully")
                        else:
                            logger.error(f"[HFT-FOK] ✗ Failed to cancel order {order_id}")
                    except Exception as cancel_error:
                        logger.error(f"[HFT-FOK] Error canceling order {order_id}: {cancel_error}")
                
                order_response["status"] = "not_matched"
            
            # Atomic Inventory Update Flow: Always capture filled_size and filled_price from immediate API result
            # Zero-Wait State: Bot relies on these returned values to update local variables immediately
            # No external balance checks during execution loop - State-Only mode
            order_response["filled_price"] = filled_price_float if filled_size_float > 0 else None
            order_response["filled_size"] = filled_size_float if filled_size_float > 0 else None
            
            # Atomic Precision: Log with 6-decimal precision for filled_size
            if order_response["status"] == "matched":
                logger.info(f"[HFT-MATCHED] {side} {filled_size_float:.6f} @ {filled_price_float:.4f}")
            elif filled_size_float > 0:
                logger.info(f"[HFT-PARTIAL] {side} {filled_size_float:.6f} @ {filled_price_float:.4f} (status: {order_response['status']})")
            
            return order_response
            
        except Exception as e:
            logger.error(f"[HFT] Error placing market order: {e}", exc_info=True)
            return None

