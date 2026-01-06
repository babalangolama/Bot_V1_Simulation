"""
Market Client Wrapper for py-clob-client
Handles connection, orderbook fetching, and order placement
"""
import os
import logging
import requests
from typing import Dict, Optional, List, Tuple
from dotenv import load_dotenv
from py_clob_client.client import ClobClient
from py_clob_client.clob_types import ApiCreds, OrderArgs
from py_clob_client.constants import POLYGON
from web3 import Web3
from web3.middleware import ExtraDataToPOAMiddleware
from eth_account import Account

# Load environment variables
load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


class MarketClient:
    """Wrapper class for ClobClient to handle Polymarket interactions"""
    
    def __init__(self):
        """Initialize the ClobClient with L2 authentication"""
        try:
            # Read credentials directly from .env using os.getenv()
            self.private_key = os.getenv("PRIVATE_KEY")
            if not self.private_key:
                raise ValueError("PRIVATE_KEY not found in .env file")
            
            api_key = os.getenv("POLYMARKET_API_KEY")
            api_secret = os.getenv("POLYMARKET_SECRET")
            api_passphrase = os.getenv("POLYMARKET_PASSPHRASE")
            
            if not all([api_key, api_secret, api_passphrase]):
                raise ValueError("Missing Polymarket API credentials in .env file")
            
            # Create ApiCreds object from environment variables
            # Note: The library uses ApiCreds (not ApiCredentials)
            creds = ApiCreds(
                api_key=api_key,
                api_secret=api_secret,
                api_passphrase=api_passphrase
            )
            
            # Initialize ClobClient with credentials
            # Chain ID 137 = Polygon Mainnet
            # CRITICAL: signature_type=0 for standard EOA wallets (prevents 'invalid signature' error)
            self.client = ClobClient(
                host="https://clob.polymarket.com",
                key=self.private_key,
                chain_id=137,
                creds=creds,
                signature_type=0
            )
            
            logger.info("API credentials set from environment variables")
            
            # Get Polygon RPC URL from .env (fallback to default)
            polygon_rpc_url = os.getenv("POLYGON_RPC_URL", "https://polygon-rpc.com")
            
            # Initialize Web3 for balance checking and redemption
            self.w3 = Web3(Web3.HTTPProvider(polygon_rpc_url))
            # CRITICAL: Use Web3 v7 compatible middleware for Polygon
            self.w3.middleware_onion.inject(ExtraDataToPOAMiddleware, layer=0)
            if not self.w3.is_connected():
                logger.warning(f"Could not connect to Polygon RPC: {polygon_rpc_url}")
            
            # USDC.e token address on Polygon
            self.usdc_address = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
            
            # CTF (Conditional Tokens Framework) Contract Address for ERC1155 token balances
            self.ctf_contract_address = "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045"
            
            # Get wallet address from private key
            account = Account.from_key(self.private_key)
            self.wallet_address = account.address
            
            logger.info("MarketClient initialized successfully")
            
        except Exception as e:
            logger.error(f"Failed to initialize MarketClient: {e}")
            raise
    
    def get_orderbook(self, market_id: str):
        """
        Fetch the orderbook for a given market
        
        Args:
            market_id: The market identifier
            
        Returns:
            OrderBookSummary object with bids and asks attributes, or None if error
        """
        try:
            # Polymarket CLOB SDK uses get_order_book (with underscore), not get_orderbook
            # Returns OrderBookSummary object (not a dictionary)
            orderbook = self.client.get_order_book(market_id)
            return orderbook
        except Exception as e:
            logger.error(f"Error fetching orderbook for market {market_id}: {e}")
            return None
    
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
            price: Limit price (will be rounded to 4 decimal places)
            size: Order size in shares (will be rounded to 4 decimal places)
            
        Returns:
            Order response dictionary with order_id, or None if error
        """
        try:
            # CRITICAL: Polymarket ONLY accepts prices with 2 decimal places ($0.XX only)
            # Force round the price to exactly 2 decimals
            final_price = round(float(price), 2)
            rounded_size = round(float(size), 4)
            
            # Validate inputs
            if final_price <= 0 or rounded_size <= 0:
                logger.error(f"Invalid order parameters: price={final_price:.2f}, size={rounded_size:.4f}")
                return None
            
            # Create OrderArgs object with strictly 2-decimal price
            order_args = OrderArgs(
                token_id=str(token_id),
                price=final_price,
                size=rounded_size,
                side=side.upper()  # 'BUY' or 'SELL'
            )
            
            # Use create_and_post_order (signs and sends in one go)
            # Format price as string with 2 decimals for logging
            logger.info(f"Placing {side} order: {rounded_size:.4f} shares at {final_price:.2f}")
            response = self.client.create_and_post_order(order_args)
            
            if response:
                logger.info(f"✓ Order placed successfully: {side} {rounded_size:.4f} shares at {final_price:.2f}")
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
            
            return self.place_limit_order(market_id, side, price, size, order_type="MARKET")
            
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
            result = self.client.cancel_order(order_id)
            logger.info(f"Canceled order: {order_id}")
            return True
        except Exception as e:
            logger.error(f"Error canceling order {order_id}: {e}")
            return False
    
    def cancel_all_orders(self, token_ids: Optional[List[str]] = None) -> int:
        """
        Cancel all open orders, optionally filtered by token IDs
        
        Args:
            token_ids: Optional list of token IDs to filter orders. If None, cancels all orders.
            
        Returns:
            Number of orders successfully canceled
        """
        try:
            # Get all open orders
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
        Get all open orders, optionally filtered by market
        
        Args:
            market_id: Optional market identifier to filter orders
            
        Returns:
            List of open orders
        """
        try:
            # Polymarket CLOB SDK uses get_orders() which returns open orders
            orders = self.client.get_orders()
            if market_id:
                orders = [o for o in orders if o.get("token_id") == market_id]
            return orders
        except Exception as e:
            logger.error(f"Error fetching open orders: {e}")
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
    
    def get_token_balance(self, token_id: str) -> float:
        """
        Get real token balance for a specific token ID directly from Polygon blockchain (Ground Truth)
        
        Uses ERC1155 balanceOf function on CTF contract to fetch actual wallet balance.
        
        Args:
            token_id: The token identifier (YES or NO token ID) - very long string that needs to be converted to int
            
        Returns:
            Token balance as float (number of shares), or 0.0 if error
        """
        try:
            if not self.w3 or not self.w3.is_connected():
                logger.error("Web3 not connected - cannot fetch token balance from blockchain")
                return 0.0
            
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
                return 0.0
            
            # Call balanceOf(wallet_address, token_id) on ERC1155 contract
            balance_raw = ctf_contract.functions.balanceOf(
                Web3.to_checksum_address(self.wallet_address),
                token_id_int
            ).call()
            
            # Polymarket uses 6 decimals for shares - divide by 1e6 to get float value
            balance = float(balance_raw) / 1e6
            
            logger.debug(f"Token balance for {token_id}: {balance_raw} raw = {balance:.6f} shares")
            return balance
            
        except Exception as e:
            logger.error(f"Error fetching token balance from blockchain for {token_id}: {e}", exc_info=True)
            return 0.0
    
    def get_collateral_balance(self) -> float:
        """
        Get collateral balance (USDC) from Polymarket
        
        Returns:
            Collateral balance as float, or 0.0 if error
        """
        try:
            # CRITICAL: Ensure client is initialized before calling
            if not hasattr(self, 'client') or self.client is None:
                logger.error("ClobClient not initialized - cannot fetch collateral balance")
                return 0.0
            
            # Polymarket CLOB SDK uses get_balance_allowance for collateral
            # This returns the available collateral balance
            balance_info = self.client.get_balance_allowance()
            if balance_info and isinstance(balance_info, dict):
                # Extract balance from response (format may vary)
                balance = balance_info.get("balance") or balance_info.get("available") or balance_info.get("amount", 0.0)
                return float(balance)
            return 0.0
        except AttributeError as e:
            # Handle signature_type or other attribute errors
            if 'signature_type' in str(e) or 'NoneType' in str(e):
                logger.error(f"ClobClient not properly initialized: {e}")
            else:
                logger.error(f"Error fetching collateral balance (AttributeError): {e}")
            return 0.0
        except Exception as e:
            logger.error(f"Error fetching collateral balance: {e}")
            return 0.0
    
    def get_market_info(self, market_id: str) -> Optional[Dict]:
        """
        Get market information including end time
        
        Args:
            market_id: The market identifier
            
        Returns:
            Market information dictionary or None if error
        """
        try:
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
    
    def get_usdc_balance(self) -> float:
        """
        Get USDC balance from wallet
        
        Returns:
            USDC balance in USD (with 6 decimals, so divide by 1e6)
        """
        try:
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
            
            # Get balance (returns in smallest unit, USDC has 6 decimals)
            balance_raw = usdc_contract.functions.balanceOf(
                Web3.to_checksum_address(self.wallet_address)
            ).call()
            
            # Get decimals
            decimals = usdc_contract.functions.decimals().call()
            
            # Convert to USD value
            balance_usd = balance_raw / (10 ** decimals)
            
            logger.debug(f"USDC balance: ${balance_usd:.2f}")
            return balance_usd
            
        except Exception as e:
            logger.error(f"Error fetching USDC balance: {e}")
            # Fallback: try to get from ClobClient balances
            try:
                # Removed get_balances() fallback - use Web3 for token balances instead
                pass
            except:
                pass
            
            logger.warning("Could not fetch USDC balance, returning 0")
            return 0.0
    
    def check_market_resolution(self, condition_id: str) -> bool:
        """
        Check if a market is resolved using Gamma API
        
        Args:
            condition_id: The condition ID to check
            
        Returns:
            True if market is resolved, False otherwise
        """
        try:
            url = "https://gamma-api.polymarket.com/markets"
            params = {"condition_id": condition_id}
            
            response = requests.get(url, params=params, timeout=10)
            response.raise_for_status()
            data = response.json()
            
            # Handle both list and single object responses
            markets = data if isinstance(data, list) else [data] if data else []
            
            for market in markets:
                # Check for resolution status
                uma_resolution_status = market.get("umaResolutionStatus") or market.get("uma_resolution_status")
                resolved = market.get("resolved") or market.get("isResolved", False)
                
                # Market is resolved if umaResolutionStatus == "resolved" OR resolved == True
                if uma_resolution_status == "resolved" or resolved is True:
                    logger.info(f"[AUTO-REDEEM] Market {condition_id} is resolved (umaResolutionStatus: {uma_resolution_status}, resolved: {resolved})")
                    return True
            
            logger.debug(f"[AUTO-REDEEM] Market {condition_id} not yet resolved")
            return False
            
        except Exception as e:
            logger.error(f"Error checking market resolution for {condition_id}: {e}")
            return False
    
    def redeem_condition(self, condition_id: str) -> Optional[str]:
        """
        Redeem winning tokens for a resolved condition using CTF contract
        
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
            CTF_CONTRACT = "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045"
            USDC_CONTRACT = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
            PARENT_COLLECTION_ID = "0x0000000000000000000000000000000000000000000000000000000000000000"  # Bytes32 Zero
            INDEX_SETS = [1, 2]  # Both indices
            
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
            
            # Get current USDC balance before redemption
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
                balance_before_raw = usdc_contract.functions.balanceOf(self.wallet_address).call()
                decimals = usdc_contract.functions.decimals().call()
                balance_before = balance_before_raw / (10 ** decimals)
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
                logger.warning(f"  Gas estimation failed: {e}, using default 500000")
                gas_estimate = 500000
            
            # Build transaction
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
                return None
            
            logger.info(f"  ✅ Transaction Confirmed!")
            logger.info(f"  Block Number: {receipt.blockNumber}")
            logger.info(f"  Gas Used: {receipt.gasUsed}")
            
            # Check final balance and calculate profit
            try:
                balance_after_raw = usdc_contract.functions.balanceOf(self.wallet_address).call()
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

