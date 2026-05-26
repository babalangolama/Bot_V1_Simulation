"""
Main execution loop for the Inventory-Aware Market Maker Bot
Implements "Legging-In" Golden Rule Strategy with Automated Redemption
HFT Mode: Liquidity Sweeper with WebSocket-driven real-time execution
"""
import logging
import time
import sys
import json
import os
import asyncio
import threading
from typing import Optional, Dict, Tuple, List, Callable
from decimal import Decimal, getcontext, ROUND_DOWN
from market_client import MarketClient
from market_scanner import MarketScanner
from config import (
    LOG_LEVEL,
    MIN_SHARES,
    MIN_PRICE,
    MAX_PRICE,
    MAX_PORTFOLIO_USAGE_PCT,
    HFT_MIN_CHUNK_USD,
    HFT_MAX_CHUNK_USD,
    HFT_MAX_SHARES,
    HFT_SKEW_TOLERANCE_PCT,
    HFT_GOAL_IMBALANCE_PCT,
    HFT_PROJECTED_SET_COST_LIMIT,
    HFT_INITIAL_ENTRY_USD,
    LIMIT_CHEAP_LEG,
    LIMIT_DEFAULT,
    LIMIT_EXPENSIVE_LEG,
    LAST_30S_STOP_TRADING_SECONDS,
    PHASE1_INITIAL_ENTRY_CAP_USD,
    PHASE2_MAX_SKEW_START_PCT,
    PHASE2_MAX_SKEW_END_PCT,
    PHASE3_CAPITAL_SATURATION_PCT,
    PHASE3_SATURATION_SKEW_THRESHOLD,
    STATUS_LOG_INTERVAL,
    # Advanced HFT Strategy Parameters
    MAX_TRADES_PER_SECOND,
    MIN_TRADE_INTERVAL_MS,
    SKEW_CRITICAL_THRESHOLD,
    SKEW_WARNING_THRESHOLD,
    SKEW_MAX_THRESHOLD,
    SKEW_TARGET_MIN,
    SKEW_TARGET_MAX,
    SKEW_BALANCING_MULTIPLIER_CRITICAL,
    SKEW_BALANCING_MULTIPLIER_WARNING,
    SKEW_SET_COST_RELAXED,
    SKEW_DISABLE_AVG_DOWN_THRESHOLD,
    SKEW_ABSOLUTE_SHARES_MIN,
    SKEW_PERCENTAGE_MAX,
    SPIKE_RECOVERY_THRESHOLD,
    SPIKE_RECOVERY_EXIT,
    SPIKE_RECOVERY_TPS,
    GOAL_MET_VOLUME_USD,
    GOAL_MET_SKEW_MAX,
    OPPORTUNISTIC_DISCOUNT_HIGH_CAPITAL,
    OPPORTUNISTIC_DISCOUNT_MEDIUM_CAPITAL,
    OPPORTUNISTIC_DISCOUNT_LOW_CAPITAL,
    EXPENSIVE_PRICE_SKIP_THRESHOLD,
    INITIAL_POSITION_MIN_SHARES,
    INITIAL_POSITION_MAX_SHARES,
    DYNAMIC_POSITION_MIN_USD,
    DYNAMIC_POSITION_MAX_USD,
    BALANCING_POSITION_MIN_USD,
    BALANCING_POSITION_MAX_USD,
    PHASE1_CAPITAL_TARGET_PCT,
    PHASE2_CAPITAL_TARGET_PCT,
    PHASE1_TRADE_COUNT,
    MARKET_DURATION_SECONDS,
)

# Set Decimal precision for HFT calculations
getcontext().prec = 18

# Logging: console at LOG_LEVEL, file captures DEBUG–CRITICAL; file overwritten on each bot restart
class _FlushingFileHandler(logging.FileHandler):
    """FileHandler that flushes after each emit so bot_console_logs.log is updated in real-time."""
    def emit(self, record):
        super().emit(record)
        self.flush()

_LOG_FMT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
_root = logging.getLogger()
_root.setLevel(logging.DEBUG)
_root.handlers.clear()
_console = logging.StreamHandler(sys.stderr)
_console.setLevel(getattr(logging, LOG_LEVEL.upper()))
_console.setFormatter(logging.Formatter(_LOG_FMT))
_root.addHandler(_console)
_file_handler = _FlushingFileHandler("bot_console_logs.log", mode="w", encoding="utf-8")
_file_handler.setLevel(logging.DEBUG)
_file_handler.setFormatter(logging.Formatter(_LOG_FMT))
_root.addHandler(_file_handler)


from risk_manager import RiskManagerMixin
from inventory_manager import InventoryManagerMixin
from settlement import SettlementMixin
from trade_executor import TradeExecutorMixin

logger = logging.getLogger(__name__)


class TradingBot(RiskManagerMixin, InventoryManagerMixin, SettlementMixin, TradeExecutorMixin):
    """Main bot class implementing Legging-In Golden Rule Strategy"""
    
    def __init__(self):
        """Initialize the trading bot"""
        # TASK 1: Load proxy wallet configuration from environment
        self.funder_address = os.getenv("FUNDER_ADDRESS")
        self.signature_type = int(os.getenv("SIGNATURE_TYPE", "2"))  # Default to 2 for proxy wallets
        
        if not self.funder_address:
            logger.warning(
                "[PROXY-WALLET] FUNDER_ADDRESS not found in .env. "
                "Bot will use signer address (standard EOA mode). "
                "For proxy wallet, set FUNDER_ADDRESS=your_proxy_address"
            )
        
        self.market_client = None
        self.scanner = None
        self.running = False
        self.current_market = None
        self.yes_token_id = None
        self.no_token_id = None
        self.market_id = None
        self.condition_id = None
        
        # Inventory tracking (YES and NO shares)
        self.inventory = {
            "YES": 0.0,
            "NO": 0.0
        }
        
        # Weighted average entry costs (tracked for Golden Rule calculations)
        # These are updated using weighted average formula when new shares are acquired
        self.entry_costs = {
            "YES": 0.0,  # Weighted average entry cost for YES shares
            "NO": 0.0   # Weighted average entry cost for NO shares
        }
        
        # Capital tracking
        self.initial_capital = 0.0
        self.current_exposure = 0.0
        
        # Order tracking (for order locking mechanism)
        self.active_orders = {
            "YES": None,  # Dict with order_id, timestamp, token_id
            "NO": None
        }
        self.order_timeout_seconds = 5  # Cancel and refresh after 5 seconds (TASK 1: Accelerated for Alchemy)
        # Per-side order cooldown to avoid double-buying due to chain lag
        self.order_cooldown_seconds = 5  # 5-second cooldown - Fast enough with Alchemy private RPC
        self.last_order_time = {"YES": 0.0, "NO": 0.0}
        
        # Orderbook depth logging control
        self.last_orderbook_log_time = 0
        self.orderbook_log_interval = 30  # Log orderbook depth every 30 seconds
        
        # Redemption queue management
        self.pending_redemptions_file = "pending_redemptions.json"
        self.market_expiry_time = None  # Timestamp when current market expires
        self.redemption_check_interval = 5  # Check for redemption every 5 seconds (faster response for time-based trigger)
        self.last_redemption_check = 0
        # TASK 2: Track last redemption attempt per condition_id to enforce 30-second retry delay
        self.last_redeem_attempt = {}  # condition_id -> timestamp
        
        # HFT: In-flight order tracking (safety flag to prevent multiple simultaneous orders)
        self.hft_is_order_in_flight = False
        
        # HFT: Thread-safe inventory lock (protects self.inventory and self.entry_costs)
        # Prevents race conditions when WebSocket price updates read inventory while trade response updates it
        self.inventory_lock = threading.Lock()
        
        # HFT: WebSocket stale feed protection
        # Tracks last WebSocket price update time to prevent trading on stale data
        self.last_ws_update_time = 0.0
        
        # Price change tracking for dry-run logging
        self.last_processed_price_yes = None
        self.last_processed_price_no = None
        self.last_dry_run_log_time = {}  # Track last dry-run log time per price level: {price: timestamp}
        
        # TASK 3: Slug tracking for state management
        self.last_active_slug = None  # Track last active market slug
        self.current_slug = None  # Current market slug
        
        # TASK: Precision redemption timing
        self.redemption_target_time = None  # Target time for redemption (endDate + 20s)
        self.expiry_process_started = False  # Flag to track if expiry process has started
        
        # Discovery Mode: Resilient market discovery tracking
        self.last_scan_time = 0.0  # Timestamp of last market scan (for 30-second interval)

        # Local balance cache: avoid RPC call on every trade
        self._cached_usdc_balance = None  # Set once from RPC, then deducted locally
        self._balance_cache_time = 0.0  # When balance was last fetched from RPC
        self._balance_cache_ttl = 60.0  # Refresh from RPC every 60 seconds
        
        # Persistent position memory
        self.position_state_file = "position_state.json"
        
        # Phase-Based Risk Management: Initial Entry Cap & Dynamic Decay Skew
        self.phase1_initial_entry_spent = 0.0  # Track spending in Phase 1 ($20 cap)
        self.phase1_initial_side = None  # Track which side (YES/NO) was bought first in Phase 1
        self.phase1_completed = False  # Flag: True when $20 initial entry is complete
        self.market_start_time = None  # Timestamp when market session started (for Phase 2 decay calculation)
        self.market_total_duration = None  # Total market duration in seconds (for Phase 2 decay calculation)
        self.current_phase = "INITIAL"  # Current phase: "INITIAL", "DYNAMIC_SKEW", "REBALANCE_ONLY", "SATURATED"
        
        # Status Logging Throttling: Prevent terminal spam during high-frequency price updates
        self.last_status_log_time = 0.0  # Timestamp of last status log (throttled to STATUS_LOG_INTERVAL)
        
        # Rebalancing bypass: when price unchanged and SKEW_LIMIT_REACHED, allow one small_side trade every 5s
        self.last_skew_rebalance_time = 0.0
        # One-shot rule: max one trade per side per WebSocket message (reset each message)
        self._hft_traded_yes_this_msg = False
        self._hft_traded_no_this_msg = False
        # Average-down throttle: max 1 per side per 1.0 second (trend-following: slide with price)
        self._last_avg_down_yes_time = 0.0
        self._last_avg_down_no_time = 0.0
        # Interleaved rebalancing (3:1 rule): force rebalance after 3 avg-down trades
        self.avg_down_counter = 0
        # Burst volume limit: max $30 in any sliding 1.0s window (list of (timestamp, usd_amount))
        self.burst_volume_tracker = []
        self._burst_lock = threading.Lock()
        # Log rate-limiting for guards (max once per second)
        self.last_liquidity_log_time = 0.0
        self.last_parity_log_time = 0.0
        self.last_liquidity_risk_log_time = 0.0
        self.last_zero_tolerance_log_time = 0.0
        
        # WS reconnect grace period tracker
        self._ws_lost_time = 0

        # Market transition: no trades until first WS update for new market (WS synced with new token IDs)
        self._transition_phase = False
        self._transition_start_time = 0.0  # When transition began; used for 10s timeout to Discovery
        self.is_warming_up = False  # True for first 5s after transition; disconnect during warm-up = silent reconnect

        # Dual-Side WS Price Gate: Block trading until BOTH YES and NO have fresh WS prices for current market
        self._ws_price_received = {"YES": False, "NO": False}  # Reset on market transition
        # Virtual settlement at 3s before endDate (run once per market; reset when new slug found)
        self.settlement_executed = False
        self._settlement_prep_done = False  # Stage 1 (T-15s) done once per market
        self.last_known_yes_price = None
        self.last_known_no_price = None
        
        # Virtual Ledger Simulator: Track virtual trading performance
        # Simulation Mode: Use virtual inventory for all decision logic
        self.simulation_mode = os.getenv("SIMULATION_MODE", "true").lower() == "true"  # Default to simulation mode
        self.virtual_capital = 5000.0  # Starting with $5000 virtual USD (increased for better capital management)
        self.virtual_inventory = {"YES": 0.0, "NO": 0.0}
        self.virtual_entry_costs = {"YES": 0.0, "NO": 0.0}
        self.virtual_total_volume = 0.0  # Global cumulative volume (all markets)
        self.current_market_volume = 0.0  # Current market's volume only (reset on market switch)

        # Session P&L tracking (cumulative across all markets in this session)
        self._session_start_capital = 5000.0  # Will be updated from virtual_capital after ledger load
        self._markets_settled = 0
        
        # SPIKE RECOVERY MODE: Fast correction for extreme skew (>300%)
        self._spike_recovery_mode = False  # True when skew > 300%

        # PATIENCE MODE: Short pause when temporarily at target
        self._patience_mode_start = 0
        
        # GOAL MET MODE: Stop trading when volume > $1000 and skew < 0.5%
        self._goal_met = False  # True when goal achieved
        self.virtual_trades_count = 0
        self.virtual_ledger_file = "virtual_ledger.json"
        self.virtual_trades_analysis_file = "virtual_trades_analysis.csv"
        self.virtual_report_interval = 15 * 60  # 15 minutes in seconds
        self.virtual_start_time = time.time()  # Track when virtual ledger started
        self.last_virtual_report_time = time.time()  # Initialize to current time (first report in 15 minutes)
        
        # Virtual capital continuity: do NOT hard reset - load_virtual_ledger() will restore from file
        try:
            logger.info("Initializing TradingBot...")
            # TASK 1: Pass funder_address and signature_type to MarketClient
            self.market_client = MarketClient(
                funder_address=self.funder_address,
                signature_type=self.signature_type
            )
            self.scanner = MarketScanner(self.market_client)
            
            # Get initial capital
            if not self.simulation_mode:
                # Real mode: use actual wallet balance
                initial_balance = self.market_client.get_usdc_balance()
                if initial_balance is None:
                    logger.critical("Failed to fetch initial USDC balance - cannot start bot")
                    raise ValueError("USDC balance fetch failed during initialization")
                self.initial_capital = initial_balance
                logger.info(f"Initial capital: ${self.initial_capital:.2f}")
            
            # Load persistent position memory (avg costs and totals) - only if not in simulation mode
            if not self.simulation_mode:
                self.load_position_state()
            else:
                logger.info("[SIMULATION] Skipping real position state load - using virtual ledger only")
            
            # Load virtual ledger state (always load, but hard reset may have cleared it)
            # In simulation mode, this will set initial_capital = virtual_capital
            self.load_virtual_ledger()

            # Set session start capital after ledger is loaded
            self._session_start_capital = float(self.virtual_capital)

            logger.info("TradingBot initialized successfully")
        except Exception as e:
            logger.error(f"Failed to initialize TradingBot: {e}")
            raise
    

    def find_and_setup_market(self) -> bool:
        """
        Find a live BTC 5-minute market and set it up
        
        Persistent API Discovery (5-Second Rule): Retry up to 5 times with 1s delay
        if critical data (endDate, token IDs, time_remaining) is missing.
        
        Returns:
            True if market found and setup successful, False otherwise
        """
        logger.info("Searching for live BTC 5-minute market...")
        market = None
        for attempt in range(1, 6):
            market = self.scanner.find_live_btc_market()
            if not market:
                if attempt < 5:
                    logger.info(f"[TRANSITION] No market yet. Retrying... ({attempt}/5)")
                    time.sleep(1.0)
                else:
                    logger.warning("No live BTC 5-minute market found after 5 attempts")
                    return False
                continue
            # Validate critical data
            slug = market.get("slug") or market.get("market_slug") or "unknown"
            has_tokens = bool(market.get("yes_token_id") and market.get("no_token_id"))
            time_rem = self.scanner.get_time_remaining_minutes(market)
            has_end = time_rem is not None or market.get("endDate") or market.get("endDateISO") or market.get("closedTime") or market.get("end_time")
            if not has_tokens or not has_end:
                if attempt < 5:
                    logger.info(f"[TRANSITION] API data incomplete for {slug}. Retrying... ({attempt}/5)")
                    time.sleep(1.0)
                else:
                    logger.warning(f"Market data incomplete for {slug} after 5 attempts. Entering Discovery Mode.")
                    return False
                continue
            break
        if not market:
            return False
        
        # Map the returned dictionary keys
        self.yes_token_id = market.get("yes_token_id")
        self.no_token_id = market.get("no_token_id")
        self.market_id = market.get("id")
        self.condition_id = market.get("condition_id") or market.get("conditionId") or self.market_id
        self.current_market = market
        
        # TASK 3: Slug tracking and auto-reset
        current_slug = market.get("slug") or market.get("market_slug") or ""
        if current_slug:
            self.current_slug = current_slug
            if self.last_active_slug is not None and self.last_active_slug != current_slug:
                # CRITICAL: Execute settlement if shares still exist (market transition safety)
                if self.simulation_mode and not getattr(self, "settlement_executed", False):
                    with self.inventory_lock:
                        unsettled_yes = self.virtual_inventory.get("YES", 0.0)
                        unsettled_no = self.virtual_inventory.get("NO", 0.0)
                    
                    if unsettled_yes > 0 or unsettled_no > 0:
                        logger.warning(
                            f"[TRANSITION-SETTLEMENT] Unsettled shares at market change! "
                            f"YES={unsettled_yes:.2f}, NO={unsettled_no:.2f}. Executing settlement..."
                        )
                        try:
                            self._execute_virtual_settlement(use_last_known=True)
                            logger.info(f"[TRANSITION-SETTLEMENT] Completed. New Capital: ${self.virtual_capital:.2f}")
                        except Exception as e:
                            logger.error(f"[TRANSITION-SETTLEMENT] Error: {e}", exc_info=True)
                
                # HARD RESET SHARES on market change: do not carry shares into new market; keep capital
                logger.info(f"[STATE-RESET] Slug changed from '{self.last_active_slug}' to '{current_slug}'. Resetting position state.")
                self.inventory["YES"] = 0.0
                self.inventory["NO"] = 0.0
                self.entry_costs["YES"] = 0.0
                self.entry_costs["NO"] = 0.0
                with self.inventory_lock:
                    self.virtual_inventory = {"YES": 0.0, "NO": 0.0}
                    self.virtual_entry_costs = {"YES": 0.0, "NO": 0.0}
                self.settlement_executed = False  # Stage 4: reset only on new slug
                self._settlement_prep_done = False

                # DUAL-SIDE WS PRICE GATE: Reset on market transition - no trading until both sides have fresh prices
                self._ws_price_received = {"YES": False, "NO": False}
                # Clear stale prices from market_client to prevent old-market price leakage
                if self.market_client:
                    self.market_client.current_ask_yes = None
                    self.market_client.current_ask_no = None
                logger.info("[PRICE-GATE] Dual-side WS price gate activated - waiting for fresh YES + NO prices")

                # RESET MARKET-SPECIFIC METRICS: volume, goal met flag, spike recovery
                self.current_market_volume = 0.0  # Reset current market's volume counter
                self._goal_met = False  # Reset goal met flag for new market
                self._spike_recovery_mode = False  # Reset spike recovery mode
                logger.info(f"[MARKET-RESET] Current market volume reset. Starting fresh for '{current_slug}'")
                
                # Settlement & persistence: virtual_capital is PRESERVED (never reset to 0 or $1000 here).
                with self.inventory_lock:
                    cap = float(self.virtual_capital)
                if cap < 50.0:
                    logger.warning(f"[CAPITAL-CARRYOVER] Low virtual_capital ${cap:.2f} - baseline reset applied. ROI% will start at 0.0%.")
                # Force baseline reset so ROI% starts at 0.0% for new market
                self.initial_capital = float(self.virtual_capital)
                logger.info(f"[CAPITAL-CARRYOVER] Preserved virtual_capital ${cap:.2f} for new market")
                self._reset_position_state()  # Persist real position state to file
                self.save_virtual_ledger()  # JSON: zero shares, keep virtual_capital
            self.last_active_slug = current_slug
        else:
            self.current_slug = None
        
        # TASK: Reset redemption timing flags when switching markets
        self.redemption_target_time = None
        self.expiry_process_started = False
        
        # Reset price memory so Price Identity check does not use dead market prices
        self.last_processed_price_yes = None
        self.last_processed_price_no = None

        # Dual-Side WS Price Gate: Always activate on market setup (covers both first market and transitions)
        self._ws_price_received = {"YES": False, "NO": False}
        if self.market_client:
            self.market_client.current_ask_yes = None
            self.market_client.current_ask_no = None
        
        # Calculate market expiry time for redemption tracking
        time_remaining = self.scanner.get_time_remaining_minutes(market)
        if time_remaining is not None:
            self.market_expiry_time = time.time() + (time_remaining * 60)
            # Phase-Based Risk Management: Initialize phase tracking for new market
            self.market_start_time = time.time()
            self.market_total_duration = time_remaining * 60.0  # Total duration in seconds
            # Reset Phase 1 tracking for new market
            self.phase1_initial_entry_spent = 0.0
            self.phase1_initial_side = None
            self.phase1_completed = False
            self.current_phase = "INITIAL"
            self.avg_down_counter = 0  # Reset forced rebalance counter for new market
            self._patience_mode_start = 0  # Reset patience mode for new market
            logger.info(f"[PHASE] Market session initialized: Duration={self.market_total_duration:.1f}s, Phase=INITIAL")
        else:
            self.market_expiry_time = None
            self.market_start_time = None
            self.market_total_duration = None
        
        if not self.yes_token_id or not self.no_token_id:
            logger.error("Market missing token IDs")
            return False
        
        logger.info(f"Market setup complete:")
        logger.info(f"  Market ID: {self.market_id}")
        logger.info(f"  Condition ID: {self.condition_id}")
        logger.info(f"  YES Token: {self.yes_token_id}")
        logger.info(f"  NO Token: {self.no_token_id}")
        if self.market_expiry_time:
            logger.info(f"  Expires at: {time.ctime(self.market_expiry_time)}")
        
        return True
    

    def get_market_prices(self) -> Optional[Tuple[float, float, float, float]]:
        """
        Get best bid and ask prices for both YES and NO tokens
        
        Returns:
            Tuple of (best_bid_YES, best_ask_YES, best_bid_NO, best_ask_NO) or None if error
        """
        if not self.yes_token_id or not self.no_token_id:
            return None
        
        try:
            yes_bid_ask = self.market_client.get_best_bid_ask(self.yes_token_id)
            no_bid_ask = self.market_client.get_best_bid_ask(self.no_token_id)
            
            if not yes_bid_ask or not no_bid_ask:
                return None
            
            # get_best_bid_ask returns: (best_bid_price, best_bid_size, best_ask_price, best_ask_size)
            best_bid_YES = yes_bid_ask[0]  # best_bid_price
            best_ask_YES = yes_bid_ask[2]  # best_ask_price
            best_bid_NO = no_bid_ask[0]     # best_bid_price
            best_ask_NO = no_bid_ask[2]    # best_ask_price
            
            return (best_bid_YES, best_ask_YES, best_bid_NO, best_ask_NO)
        except Exception as e:
            logger.error(f"Error fetching market prices: {e}")
            # Wait 2 seconds before retrying (resilience)
            time.sleep(2)
            return None
    
    def get_time_remaining_seconds(self) -> Optional[float]:
        """
        Get time remaining until market ends in seconds
        
        Returns:
            Time remaining in seconds, or None if cannot determine
        """
        if not self.current_market:
            return None
        
        time_remaining_minutes = self.scanner.get_time_remaining_minutes(self.current_market)
        if time_remaining_minutes is None:
            return None
        
        return time_remaining_minutes * 60.0
    
    def should_stop_trading(self, allow_rebalancing: bool = False, best_ask_yes: float = None, best_ask_no: float = None) -> bool:
        """
        Check if we should stop trading (e.g., market closing soon)
        
        Last 30s Rebalancing Logic (Precision Rebalancing Alignment):
        - Stop opening new speculative positions 30 seconds before expiry
        - Exception: Allow rebalancing trades in last 30s ONLY if:
          1. Skew > HFT_GOAL_IMBALANCE_PCT (0.5%) - ensures bot reaches target parity
          2. Trade satisfies Golden Rule (Set Cost < 0.99)
          3. Trade moves skew closer to HFT_GOAL_IMBALANCE_PCT (Final Parity Push)
        
        Args:
            allow_rebalancing: If True, allow rebalancing trades in last 30s if conditions met
            best_ask_yes: Current YES ask price (for Golden Rule check)
            best_ask_no: Current NO ask price (for Golden Rule check)
            
        Returns:
            True if should stop, False otherwise
        """
        time_remaining = self.get_time_remaining_seconds()
        if time_remaining is None:
            return False
        
        # Last 30s rule: Stop new speculative positions, but allow rebalancing if conditions met
        if time_remaining <= LAST_30S_STOP_TRADING_SECONDS:
            if allow_rebalancing:
                # Thread-Safe: Lock inventory reads
                with self.inventory_lock:
                    yes_shares = self.inventory.get("YES", 0.0)
                    no_shares = self.inventory.get("NO", 0.0)
                    yes_avg = self.entry_costs.get("YES", 0.0)
                    no_avg = self.entry_costs.get("NO", 0.0)
                
                # Calculate current skew percentage
                total_shares = yes_shares + no_shares
                if total_shares > 0:
                    skew_pct = abs(yes_shares - no_shares) / total_shares * 100.0
                else:
                    skew_pct = 0.0
                
                # Precision Rebalancing Alignment: Use HFT_GOAL_IMBALANCE_PCT instead of threshold
                # Allow rebalancing if current skew exceeds the goal (0.5%)
                if skew_pct > HFT_GOAL_IMBALANCE_PCT:
                    # Check Golden Rule: Set Cost < 0.99
                    if best_ask_yes is not None and best_ask_no is not None:
                        # Determine which side to buy (the lighter side to reduce skew)
                        if yes_shares < no_shares:
                            # Buy YES to rebalance (move skew closer to goal)
                            set_total = Decimal(str(no_avg)) + Decimal(str(best_ask_yes)) if no_avg > 0 else Decimal(str(best_ask_yes))
                            lighter_side = "YES"
                            # Estimate new skew after trade (approximate - assumes small chunk)
                            # This is a heuristic to prioritize trades that move toward goal
                            estimated_new_total = total_shares + (HFT_MIN_CHUNK_USD / best_ask_yes)
                            estimated_new_yes = yes_shares + (HFT_MIN_CHUNK_USD / best_ask_yes)
                            estimated_new_skew = abs(estimated_new_yes - no_shares) / estimated_new_total * 100.0 if estimated_new_total > 0 else 0.0
                        else:
                            # Buy NO to rebalance (move skew closer to goal)
                            set_total = Decimal(str(yes_avg)) + Decimal(str(best_ask_no)) if yes_avg > 0 else Decimal(str(best_ask_no))
                            lighter_side = "NO"
                            # Estimate new skew after trade
                            estimated_new_total = total_shares + (HFT_MIN_CHUNK_USD / best_ask_no)
                            estimated_new_no = no_shares + (HFT_MIN_CHUNK_USD / best_ask_no)
                            estimated_new_skew = abs(yes_shares - estimated_new_no) / estimated_new_total * 100.0 if estimated_new_total > 0 else 0.0
                        
                        # Final Parity Push: Only allow if trade moves skew closer to HFT_GOAL_IMBALANCE_PCT
                        if set_total <= Decimal(str(HFT_PROJECTED_SET_COST_LIMIT)):
                            # Check if trade moves skew toward goal (new skew should be closer to goal than current)
                            current_distance_from_goal = abs(skew_pct - HFT_GOAL_IMBALANCE_PCT)
                            new_distance_from_goal = abs(estimated_new_skew - HFT_GOAL_IMBALANCE_PCT)
                            
                            if new_distance_from_goal < current_distance_from_goal:
                                logger.info(
                                    f"[HFT-REBALANCE] Last 30s rebalancing allowed: "
                                    f"skew {skew_pct:.2f}% > {HFT_GOAL_IMBALANCE_PCT}% goal, "
                                    f"trade moves to {estimated_new_skew:.2f}% (closer to goal), "
                                    f"set_cost {float(set_total):.4f} <= {HFT_PROJECTED_SET_COST_LIMIT}, "
                                    f"buying {lighter_side}"
                                )
                                return False  # Allow rebalancing trade
                            else:
                                logger.debug(
                                    f"[HFT-REBALANCE] Last 30s rebalancing skipped: "
                                    f"trade would move skew from {skew_pct:.2f}% to {estimated_new_skew:.2f}% "
                                    f"(away from goal {HFT_GOAL_IMBALANCE_PCT}%)"
                                )
                        else:
                            logger.debug(f"[HFT-REBALANCE] Last 30s rebalancing blocked: set_cost {float(set_total):.4f} > {HFT_PROJECTED_SET_COST_LIMIT}")
            
            return True  # Stop new speculative positions
        
        return False
    

    def run(self):
        """
        HFT Mode: WebSocket-driven liquidity sweeper (100ms latency)
        
        PRIMARY ENTRY POINT - WebSocket-driven real-time execution
        Event-driven architecture with instant price reaction
        """
        self.running = True
        logger.info("=" * 80)
        logger.info("Starting HFT Liquidity Sweeper - WebSocket Mode")
        logger.info("=" * 80)
        
        # Market Scanner: Find target market and Token IDs at startup (BEFORE WebSocket)
        # Strict Transition Discovery: Only scan at startup (when current_market is None)
        logger.info("[HFT] Running Market Scanner to find active BTC 5m market...")
        ws_thread = None  # Initialize WebSocket thread variable
        
        if not self.find_and_setup_market():
            # Resilience Fix: Enter Discovery Mode instead of exiting
            logger.warning("[HFT] Could not find initial market. Entering Discovery Mode...")
            self.current_market = None
            self.last_scan_time = time.time()  # Initialize scan timer
        else:
            # Market found - verify token IDs
            if not self.yes_token_id or not self.no_token_id:
                logger.error("[HFT] Token IDs not available. Entering Discovery Mode...")
                self.current_market = None
                self.last_scan_time = time.time()
            else:
                logger.info(f"[HFT] Market found: {self.market_id} | YES: {self.yes_token_id} | NO: {self.no_token_id}")
                
                # Start WebSocket subscription (Production URL)
                token_ids = [self.yes_token_id, self.no_token_id]
                ws_thread = self.market_client.start_websocket_subscription(
                    token_ids,
                    self._hft_on_websocket_price_update,
                    on_disconnect=self._hft_on_websocket_disconnect
                )
                
                logger.info(f"[HFT] WebSocket subscription started for {len(token_ids)} tokens")
                
                # Wait for WebSocket connection (up to 5 seconds)
                connection_wait = 0
                while not self.market_client.websocket_connected and connection_wait < 5:
                    time.sleep(0.5)
                    connection_wait += 0.5
                
                if not self.market_client.websocket_connected:
                    logger.error("[HFT] WebSocket connection timeout - entering Discovery Mode")
                    self.current_market = None
                    self.last_scan_time = time.time()
                    ws_thread = None  # No WebSocket thread in Discovery Mode
        
        try:
            while self.running:
              try:
                # Discovery Mode: Check if we need to find a market
                if self.current_market is None:
                    # Discovery Mode Loop: Scan every 30 seconds to avoid spamming Gamma API
                    current_time = time.time()
                    time_since_last_scan = current_time - self.last_scan_time
                    
                    if time_since_last_scan >= 30.0:
                        logger.info("[DISCOVERY] Scanning for new BTC 5m market...")
                        self.last_scan_time = current_time
                        
                        if self.find_and_setup_market():
                            # Market found - setup WebSocket if not already connected
                            if not self.market_client.websocket_connected:
                                if self.yes_token_id and self.no_token_id:
                                    logger.info("[DISCOVERY] Market found - starting WebSocket...")
                                    token_ids = [self.yes_token_id, self.no_token_id]
                                    ws_thread = self.market_client.start_websocket_subscription(
                                        token_ids,
                                        self._hft_on_websocket_price_update,
                                        on_disconnect=self._hft_on_websocket_disconnect
                                    )
                                    
                                    # Wait for connection
                                    connection_wait = 0
                                    while not self.market_client.websocket_connected and connection_wait < 5:
                                        time.sleep(0.5)
                                        connection_wait += 0.5
                                    
                                    if self.market_client.websocket_connected:
                                        logger.info("[DISCOVERY] WebSocket connected - resuming HFT mode")
                                    else:
                                        logger.warning("[DISCOVERY] WebSocket connection timeout - will retry in 30s")
                                        self.current_market = None  # Stay in Discovery Mode
                                else:
                                    logger.warning("[DISCOVERY] Market found but token IDs missing - will retry in 30s")
                                    self.current_market = None  # Stay in Discovery Mode
                            else:
                                logger.info("[DISCOVERY] Market found - WebSocket already connected")
                        else:
                            logger.debug(f"[DISCOVERY] No market found yet. Next scan in {30.0 - (current_time - self.last_scan_time):.1f}s")
                    # else: Continue waiting (maintain 0.1s sleep to prevent CPU spinning)
                
                # Active Market Mode: Handle market expiry and redemptions (non-blocking)
                if self.current_market is not None:
                    # Transition 10s timeout: no WS message within 10s -> revert to Discovery
                    # FIXED: Disable during transition (WebSocket intentionally closed), enable only when WS active
                    # Only applies when we've actually transitioned to new market (_transition_start_time > 0)
                    ts = getattr(self, "_transition_start_time", 0)
                    if not self._transition_phase and ts > 0 and (time.time() - ts) > 10.0:
                        logger.warning("[TRANSITION] No WebSocket message within 10s. Reverting to Discovery Mode.")
                        self.current_market = None
                        self._transition_phase = False
                        self.is_warming_up = False
                        self.last_scan_time = time.time()
                    else:
                        # handle_market_expiry() will check for negative time and force transition if needed
                        self.handle_market_expiry()
                        self.process_pending_redemptions()
                    
                    # Virtual Ledger: 15-minute reporting (DISABLED - too verbose)
                    # current_time = time.time()
                    # if current_time - self.last_virtual_report_time >= self.virtual_report_interval:
                    #     self._generate_simulator_report()
                    #     self.last_virtual_report_time = current_time
                    
                    # Data API reconciliation removed - bot relies exclusively on local self.inventory
                    # State is updated via WebSocket price updates and CLOB matching responses
                    
                    # Check WebSocket connection status (ignore during T-15s settlement prep - we intentionally closed WS)
                    # Wait up to 10s for auto-reconnect before falling back to Discovery Mode
                    if not self.market_client.websocket_connected and not self._transition_phase:
                        if not hasattr(self, '_ws_lost_time') or self._ws_lost_time == 0:
                            self._ws_lost_time = time.time()
                            logger.warning("[HFT] WebSocket connection lost - waiting for auto-reconnect...")
                        elif time.time() - self._ws_lost_time > 10.0:
                            logger.warning("[HFT] WebSocket not recovered after 10s - entering Discovery Mode")
                            self.current_market = None
                            self.last_scan_time = time.time()
                            self._ws_lost_time = 0
                            continue
                    else:
                        self._ws_lost_time = 0  # Reset when connected
                
                # Small sleep to prevent CPU spinning (WebSocket handles most work in Active Mode)
                time.sleep(0.1)

              except KeyboardInterrupt:
                raise  # Re-raise to outer handler
              except Exception as e:
                logger.error(f"[LOOP-RECOVERY] Unexpected error in main loop: {e}", exc_info=True)
                # Don't crash - continue the loop after a brief pause
                time.sleep(2.0)

        except KeyboardInterrupt:
            logger.info("[HFT] Shutting down...")
        finally:
            self.running = False
            
            # CRITICAL: Execute settlement if shares still exist (safety net)
            if self.simulation_mode and not getattr(self, "settlement_executed", False):
                with self.inventory_lock:
                    unsettled_yes = self.virtual_inventory.get("YES", 0.0)
                    unsettled_no = self.virtual_inventory.get("NO", 0.0)
                
                if unsettled_yes > 0 or unsettled_no > 0:
                    logger.warning(
                        f"[FINAL-SETTLEMENT] Unsettled shares at shutdown! "
                        f"YES={unsettled_yes:.2f}, NO={unsettled_no:.2f}. Executing settlement..."
                    )
                    try:
                        self._execute_virtual_settlement(use_last_known=True)
                        self.settlement_executed = True
                        logger.info(f"[FINAL-SETTLEMENT] Completed. New Capital: ${self.virtual_capital:.2f}")
                    except Exception as e:
                        logger.error(f"[FINAL-SETTLEMENT] Error: {e}", exc_info=True)
            
            # Save virtual ledger state one final time
            self.save_virtual_ledger()
            if ws_thread:
                ws_thread.join(timeout=2.0)
            logger.info("[HFT] HFT mode stopped")
    
    def stop(self):
        """Stop the bot gracefully"""
        self.running = False
        logger.info("Stopping bot...")


def main():
    """Main entry point with auto-restart on crash"""
    logger.info("Starting Inventory-Aware Market Maker Bot")
    logger.info("Strategy: Legging-In Golden Rule (Target Sum: 0.99)")

    max_restarts = 10
    restart_count = 0
    restart_cooldown = 5  # seconds between restarts

    while restart_count <= max_restarts:
        try:
            bot = TradingBot()
            bot.run()
            break  # Clean exit
        except KeyboardInterrupt:
            logger.info("Bot interrupted by user")
            break
        except Exception as e:
            restart_count += 1
            logger.error(f"[CRASH-RECOVERY] Fatal error (attempt {restart_count}/{max_restarts}): {e}", exc_info=True)
            if restart_count > max_restarts:
                logger.critical(f"[CRASH-RECOVERY] Max restarts ({max_restarts}) exceeded. Exiting.")
                sys.exit(1)
            logger.info(f"[CRASH-RECOVERY] Auto-restarting in {restart_cooldown}s...")
            time.sleep(restart_cooldown)
            # Exponential backoff: 5s, 10s, 20s, 40s... capped at 60s
            restart_cooldown = min(restart_cooldown * 2, 60)


if __name__ == "__main__":
    main()
