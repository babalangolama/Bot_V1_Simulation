"""
Configuration constants for the Inventory-Aware Market Maker Bot
"""
import os
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

# Wallet Configuration
PRIVATE_KEY = os.getenv("PRIVATE_KEY")
if not PRIVATE_KEY:
    raise ValueError("PRIVATE_KEY not found in .env file")

# Polymarket API Configuration
POLYMARKET_API_KEY = os.getenv("POLYMARKET_API_KEY")
POLYMARKET_SECRET = os.getenv("POLYMARKET_SECRET")
POLYMARKET_PASSPHRASE = os.getenv("POLYMARKET_PASSPHRASE")

if not all([POLYMARKET_API_KEY, POLYMARKET_SECRET, POLYMARKET_PASSPHRASE]):
    raise ValueError("Missing Polymarket API credentials in .env file")

# Network Configuration
POLYGON_RPC_URL = os.getenv("POLYGON_RPC_URL", "https://polygon-rpc.com")
CHAIN_ID = 137  # Polygon Mainnet

# Trading Parameters
MIN_ORDER_SIZE_USD = 1.0  # Minimum order size in USD
MAX_ORDER_SIZE_USD = 6.0  # Maximum order size in USD
MIN_SHARES = 5.0  # Polymarket minimum shares per order
MAX_PRICE = 0.90  # Maximum price for either side (extreme price filter)
TARGET_MARGIN = 0.01  # Safety margin (0.99 threshold = 1 - TARGET_MARGIN)
MAX_IMBALANCE_SHARES = 0.5  # Maximum allowed difference between YES and NO shares

# Order Execution Parameters
MIN_SLEEP_SECONDS = 2  # Minimum sleep between orders
MAX_SLEEP_SECONDS = 5  # Maximum sleep between orders

# Risk Management
LEGGING_RISK_TIMEOUT_SECONDS = 15 * 60  # 15 minutes
MARKET_CLOSE_BUFFER_SECONDS = 30 * 60  # 30 minutes before market close
MAX_PORTFOLIO_USAGE_PCT = 0.85  # Maximum 85% of wallet balance can be used for positions

# Strategy Parameters
STRATEGY_LOOP_INTERVAL_SECONDS = 5  # How often to check and execute strategy

# Market Scanner Parameters (BTC 15-Minute Markets)
SCANNER_INTERVAL_SECONDS = 30  # 30 seconds - scan very frequently for short-term markets
MAX_SPREAD_USD = 0.05  # Maximum spread between bid and ask
MIN_MINUTES_TO_EXPIRY = 3.0  # Minimum minutes until expiry (enter "Close Only" mode if < 3 mins)

# Logging
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")

