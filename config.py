"""
Configuration constants for the Inventory-Aware Market Maker Bot
BTC 5-Minute Markets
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

# Trading Parameters (HFT-Optimized)
MIN_SHARES = 5.0  # Polymarket minimum shares per order
MIN_PRICE = 0.02  # Minimum price for either side (expanded range for average-down opportunities)
MAX_PRICE = 0.98  # Maximum price for either side (expanded range for average-down opportunities)

# Risk Management
MAX_PORTFOLIO_USAGE_PCT = 0.80  # Maximum 80% of wallet balance can be used for positions (20% reserved for rebalancing)

# HFT Parameters (Liquidity Sweeper Mode - Competitor-Aligned)
HFT_MIN_CHUNK_USD = 1.0  # Minimum micro-chunk size in USD (Competitor-aligned: $1.00-$6.00)
HFT_MAX_CHUNK_USD = 6.0  # Maximum micro-chunk size in USD (Competitor-aligned: $1.00-$6.00)
HFT_MAX_SHARES = 50  # Maximum share count per order (prevents excessive shares at low prices)
HFT_SKEW_TOLERANCE_PCT = 30.0  # Allow up to 30% inventory imbalance before heavy-side block (was 50%)
HFT_GOAL_IMBALANCE_PCT = 0.5  # Final goal: <0.5% imbalance at expiry
HFT_PROJECTED_SET_COST_LIMIT = 0.99  # Never execute if projected set cost > 0.99
# HFT_DATA_API_RECONCILE_INTERVAL removed - bot uses local inventory, not Data API reconciliation
HFT_INITIAL_ENTRY_USD = 3.0  # Initial entry chunk size when inventory is 0 (Competitor-aligned)

# Unified Set Cost Limits (Tiered Approach)
LIMIT_CHEAP_LEG = 0.99  # Limit for cheap leg (price < 0.20)
LIMIT_DEFAULT = 0.985  # Default limit (0.20 <= price <= 0.70)
LIMIT_EXPENSIVE_LEG = 0.98  # Limit for expensive leg (price > 0.70)

# Last 30s Rebalancing Parameters
LAST_30S_STOP_TRADING_SECONDS = 30  # Stop new speculative positions 30s before expiry

# Phase-Based Risk Management Parameters
PHASE1_INITIAL_ENTRY_CAP_USD = 10.0  # Phase 1: Initial entry cap
PHASE2_MAX_SKEW_START_PCT = 50.0  # Phase 2: Starting max skew (50% at market start)
PHASE2_MAX_SKEW_END_PCT = 0.5  # Phase 2: Ending max skew (0.5% at market expiry)
PHASE3_CAPITAL_SATURATION_PCT = 80.0  # Phase 3: Capital saturation threshold (80% Doyum Point)
PHASE3_SATURATION_SKEW_THRESHOLD = 0.5  # Phase 3: Stop trading if skew <= 0.5% at saturation

# Market Scanner Parameters (BTC 5-Minute Markets)
MIN_MINUTES_TO_EXPIRY = 0.25  # Minimum minutes to expiry for scanner (15 seconds)

# Logging
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
STATUS_LOG_INTERVAL = 1.0  # Log status once per second (prevents terminal spam during high-frequency price updates)

# =============================================================================
# ADVANCED HFT STRATEGY PARAMETERS
# =============================================================================

# ELASTIC SET COST STRATEGY
ELASTIC_SET_COST_LIMIT = 1.02  # Allow temporary excursion to 1.02
SET_COST_PULLBACK_TARGET = 0.98  # Pullback target: aggressive recovery to 0.98

# PACING CONTROL (Phase-Based Tempo Management)
# Phase 1 (Initial Entry, first ~30s): Fast twin-buy closure, small chunks ($1-3)
# Phase 2 (Dynamic Skew, 30s-240s): Active avg-down and rebalancing
# Phase 3 (Last 60s before stop): Aggressive parity push
TPS_PHASE1_INITIAL = 2.0           # Phase 1: 2 TPS - fast initial position building
TPS_PHASE2_DYNAMIC = 1.5           # Phase 2: 1.5 TPS - active but controlled
TPS_PHASE3_FINAL_PUSH = 2.0        # Last 60s: 2 TPS - aggressive parity alignment
TPS_DEFAULT = 1.5                   # Default fallback TPS
MAX_TRADES_PER_SECOND = 1.5        # Legacy: global ceiling (overridden by phase logic)
MIN_TRADE_INTERVAL_MS = 667        # 1.5 TPS default (1000/1.5 ≈ 667ms)

# SKEW MANAGEMENT (Inventory Balance - Tightened for 5-min markets)
SKEW_CRITICAL_THRESHOLD = 50   # Critical skew - aggressive rebalancing (was 80)
SKEW_WARNING_THRESHOLD = 30    # Warning skew - moderate rebalancing (was 50)
SKEW_MAX_THRESHOLD = 80        # Extreme skew - absolute hard stop (was 150)
SKEW_TARGET_MIN = 45           # Target skew minimum
SKEW_TARGET_MAX = 55           # Target skew maximum
SKEW_BALANCING_MULTIPLIER_CRITICAL = 2.0  # Critical skew: 2.0x position size (was 1.8)
SKEW_BALANCING_MULTIPLIER_WARNING = 1.5   # Warning skew: 1.5x position size (was 1.4)
SKEW_SET_COST_RELAXED = 1.02  # Allow up to 1.02 during critical skew
SKEW_DISABLE_AVG_DOWN_THRESHOLD = 50  # Block heavy-side avg-down when skew > 50% (was 999=disabled)

# HYBRID SKEW LIMIT (Absolute Shares + Percentage - Tightened)
SKEW_ABSOLUTE_SHARES_MIN = 80   # Max 80 shares difference before heavy-side block (was 200)
SKEW_PERCENTAGE_MAX = 60.0      # Maximum 60% skew allowed (1.6:1 ratio, was 100%=2:1)

# FINAL PARITY LOCK: Last 90s before expiry, only light-side trades allowed if skew > threshold
FINAL_PARITY_LOCK_SECONDS = 90       # Activate lock 90s before expiry
FINAL_PARITY_LOCK_SKEW_PCT = 10.0    # Lock triggers when skew > 10%

# ASYMMETRIC TRADE SIZING (Cheap side gets more shares, expensive side gets fewer)
ASYM_CHEAP_PRICE_THRESHOLD = 0.20    # Price below this = "cheap side"
ASYM_CHEAP_MULTIPLIER = 1.5          # Cheap side: 1.5x chunk USD (more shares)
ASYM_MID_CHEAP_THRESHOLD = 0.35      # Price below this = "mid-cheap"
ASYM_MID_CHEAP_MULTIPLIER = 1.25     # Mid-cheap: 1.25x chunk USD
ASYM_EXPENSIVE_PRICE_THRESHOLD = 0.70  # Price above this = "expensive side"
ASYM_EXPENSIVE_MULTIPLIER = 0.75     # Expensive side: 0.75x chunk USD (fewer shares)

# DYNAMIC FORCED REBALANCE RATIO (skew-dependent)
FORCED_REBAL_LOW_SKEW_PCT = 15.0     # Below this: relaxed ratio (4:1)
FORCED_REBAL_LOW_THRESHOLD = 4       # 4 avg-downs before forced rebalance
FORCED_REBAL_MID_SKEW_PCT = 30.0     # Below this: moderate ratio (2:1)
FORCED_REBAL_MID_THRESHOLD = 2       # 2 avg-downs before forced rebalance
# Above 30%: only light-side trades allowed (heavy-side avg-down blocked entirely)

# LAST 30S AGGRESSIVE LIGHT-SIDE REBALANCE
LAST_30S_REBALANCE_CHUNK_MULTIPLIER = 2.0  # 2x normal chunk for aggressive rebalance in last 30s

# SHORT PATIENCE MODE (pause when temporarily at target)
PATIENCE_MODE_MAX_SECONDS = 8.0      # Maximum pause duration (seconds)
PATIENCE_MODE_SET_COST_MAX = 0.99    # Set cost threshold for patience mode
PATIENCE_MODE_SKEW_MAX_PCT = 10.0    # Skew threshold for patience mode
PATIENCE_MODE_MIN_SHARES = 20.0      # Minimum total shares before patience can activate

# SPIKE RECOVERY MODE (Fast Correction for Extreme Skew)
SPIKE_RECOVERY_THRESHOLD = 300.0  # Enter spike recovery mode at 300% skew
SPIKE_RECOVERY_EXIT = 100.0       # Exit spike recovery mode at 100% skew
SPIKE_RECOVERY_TPS = 3.0          # Increase TPS to 3.0 during spike recovery (5m market needs fast correction)

# GOAL MET MODE (Stop Trading When Target Achieved)
GOAL_MET_VOLUME_USD = 100.0    # Minimum market volume to consider goal met (was 1000)
GOAL_MET_SKEW_MAX = 0.5       # Maximum skew % to consider goal met
GOAL_MET_SET_COST_MAX = 0.993 # Maximum set cost to consider goal met

# OPPORTUNISTIC PATIENCE (Volatility-Based Timing)
OPPORTUNISTIC_DISCOUNT_HIGH_CAPITAL = 3.0   # High capital (>$2500): Wait for 3% discount (0.03)
OPPORTUNISTIC_DISCOUNT_MEDIUM_CAPITAL = 2.5  # Medium capital ($500-2500): Wait for 2.5% discount
OPPORTUNISTIC_DISCOUNT_LOW_CAPITAL = 2.0     # Low capital (<$500): Accept 2% discount (0.02)
EXPENSIVE_PRICE_SKIP_THRESHOLD = 1.03        # Skip trade if price > avg * 1.03

# POSITION SIZING (Hybrid: Share-Based + USD-Based Mix)
INITIAL_POSITION_MIN_SHARES = 30    # Min shares for initial entries
INITIAL_POSITION_MAX_SHARES = 50    # Max shares for initial entries
DYNAMIC_POSITION_MIN_USD = 8.0      # Dynamic phase min position
DYNAMIC_POSITION_MAX_USD = 15.0     # Dynamic phase max position
BALANCING_POSITION_MIN_USD = 12.0   # Balancing phase min position
BALANCING_POSITION_MAX_USD = 20.0   # Balancing phase max position

# CAPITAL DEPLOYMENT (Pacing Strategy)
PHASE1_CAPITAL_TARGET_PCT = 15.0    # Phase 1: Use 15% of capital
PHASE2_CAPITAL_TARGET_PCT = 70.0    # Phase 2: Use up to 70% of capital
PHASE1_TRADE_COUNT = 5              # Phase 1: Target 5 trades
MARKET_DURATION_SECONDS = 300       # 5-minute market duration
