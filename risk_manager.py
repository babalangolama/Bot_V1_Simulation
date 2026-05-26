"""
Risk Manager Module - Risk assessment and Golden Rule enforcement
Mixin class providing risk management methods to TradingBot
"""
import logging
import math
import random
from typing import Optional, Tuple
from decimal import Decimal, ROUND_DOWN
import time
from config import (
    MIN_SHARES, MIN_PRICE, MAX_PRICE,
    HFT_MIN_CHUNK_USD, HFT_MAX_CHUNK_USD, HFT_MAX_SHARES,
    HFT_PROJECTED_SET_COST_LIMIT,
    SKEW_ABSOLUTE_SHARES_MIN, SKEW_PERCENTAGE_MAX,
    SKEW_DISABLE_AVG_DOWN_THRESHOLD,
    SPIKE_RECOVERY_THRESHOLD, SPIKE_RECOVERY_EXIT, SPIKE_RECOVERY_TPS,
    MAX_TRADES_PER_SECOND,
    TPS_PHASE1_INITIAL, TPS_PHASE2_DYNAMIC, TPS_PHASE3_FINAL_PUSH, TPS_DEFAULT,
    GOAL_MET_VOLUME_USD, GOAL_MET_SKEW_MAX, GOAL_MET_SET_COST_MAX,
    PHASE1_INITIAL_ENTRY_CAP_USD,
    PHASE2_MAX_SKEW_START_PCT, PHASE2_MAX_SKEW_END_PCT,
    PHASE3_CAPITAL_SATURATION_PCT, PHASE3_SATURATION_SKEW_THRESHOLD,
    MAX_PORTFOLIO_USAGE_PCT,
    SKEW_CRITICAL_THRESHOLD, SKEW_WARNING_THRESHOLD, SKEW_MAX_THRESHOLD,
    SKEW_TARGET_MIN, SKEW_TARGET_MAX,
    LAST_30S_STOP_TRADING_SECONDS,
    FORCED_REBAL_LOW_SKEW_PCT, FORCED_REBAL_LOW_THRESHOLD,
    FORCED_REBAL_MID_SKEW_PCT, FORCED_REBAL_MID_THRESHOLD,
)

logger = logging.getLogger(__name__)


class RiskManagerMixin:
    """Risk management methods for TradingBot (mixin)"""

    def calculate_projected_set_cost(
        self,
        side: str,
        buy_price: float,
        buy_shares: float,
        yes_shares: float = None,
        no_shares: float = None,
        yes_avg: float = None,
        no_avg: float = None,
    ) -> tuple:
        """
        Unified projected set cost calculation (DRY).
        Calculates what the set cost would be AFTER buying `buy_shares` of `side` at `buy_price`.

        Returns:
            (projected_set_total, projected_side_avg) tuple
        """
        if yes_shares is None or no_shares is None or yes_avg is None or no_avg is None:
            inv = self.get_working_inventory()
            costs = self.get_working_costs()
            if yes_shares is None:
                yes_shares = inv.get("YES", 0.0)
            if no_shares is None:
                no_shares = inv.get("NO", 0.0)
            if yes_avg is None:
                yes_avg = costs.get("YES", 0.0)
            if no_avg is None:
                no_avg = costs.get("NO", 0.0)

        if side == "YES":
            if yes_shares > 0:
                projected_side_avg = ((yes_shares * yes_avg) + (buy_price * buy_shares)) / (yes_shares + buy_shares)
            else:
                projected_side_avg = buy_price
            other_avg = no_avg if no_shares > 0 else 0.0
            projected_set_total = projected_side_avg + other_avg
        else:
            if no_shares > 0:
                projected_side_avg = ((no_shares * no_avg) + (buy_price * buy_shares)) / (no_shares + buy_shares)
            else:
                projected_side_avg = buy_price
            other_avg = yes_avg if yes_shares > 0 else 0.0
            projected_set_total = other_avg + projected_side_avg

        return (projected_set_total, projected_side_avg)

    def check_price_extreme_filter(self, price_YES: float, price_NO: float) -> bool:
        """Check if prices are within acceptable range (0.02 - 0.98)"""
        if price_YES > MAX_PRICE or price_NO > MAX_PRICE:
            logger.warning(f"Extreme price filter: YES={price_YES:.4f} or NO={price_NO:.4f} > {MAX_PRICE}")
            return False
        if price_YES < MIN_PRICE or price_NO < MIN_PRICE:
            logger.warning(f"Extreme price filter: YES={price_YES:.4f} or NO={price_NO:.4f} < {MIN_PRICE}")
            return False
        return True

    def check_golden_rule(self, price_YES: float, price_NO: float) -> bool:
        """Hard stop: Verify Price_YES + Price_NO <= 0.99 (1% minimum profit)"""
        price_sum = round(price_YES + price_NO, 2)
        if price_sum > 0.99:
            logger.warning(f"Golden Rule violation: Sum {price_sum:.2f} > 0.99 (Target: 0.99 for 1% profit)")
            return False
        return True

    def calculate_order_size(self, price: float, requested_shares: float = None) -> float:
        """Calculate order size with HFT-optimized dual-cap logic: USD cap ($1.00-$6.00) + Share cap (max 50)"""
        MAX_VAL = HFT_MAX_CHUNK_USD
        MIN_VAL = HFT_MIN_CHUNK_USD

        if requested_shares is None:
            order_size_usd = random.uniform(HFT_MIN_CHUNK_USD, HFT_MAX_CHUNK_USD)
            requested_shares = order_size_usd / price

        max_shares_usd = MAX_VAL / price
        max_shares_allowed = min(max_shares_usd, float(HFT_MAX_SHARES))
        min_shares_required = max(float(MIN_SHARES), float(math.ceil(MIN_VAL / price)))

        target_shares = float(requested_shares)
        final_shares = min(target_shares, max_shares_allowed)
        final_shares = max(final_shares, min_shares_required)

        final_usd_value = final_shares * price
        if final_usd_value > MAX_VAL:
            final_shares = max_shares_usd
            final_usd_value = final_shares * price
            logger.warning(f"[SIZE-CAP] Order size capped at ${HFT_MAX_CHUNK_USD:.2f}: {final_shares:.2f} shares @ {price:.2f} = ${final_usd_value:.2f}")

        logger.debug(
            f"Order size: {final_shares:.2f} shares @ {price:.2f} = ${final_usd_value:.2f} "
            f"(min: {MIN_SHARES} shares, ${MIN_VAL:.2f} USD, max: ${MAX_VAL:.2f} USD, share cap: {HFT_MAX_SHARES} shares)"
        )
        return final_shares

    def _calculate_projected_skew(self, side_to_buy: str, shares_to_add: float, yes_shares: float, no_shares: float) -> float:
        """Calculate projected skew after adding shares to a side."""
        if side_to_buy == "YES":
            projected_yes = yes_shares + shares_to_add
            projected_no = no_shares
        else:
            projected_yes = yes_shares
            projected_no = no_shares + shares_to_add

        if projected_yes == 0.0 and projected_no == 0.0:
            return 0.0

        min_side = min(projected_yes, projected_no)
        if min_side == 0:
            return 100.0

        difference = abs(projected_yes - projected_no)
        return (difference / min_side) * 100.0

    def check_spike_recovery_mode(self, yes_shares: float, no_shares: float) -> bool:
        """Check if spike recovery mode should be activated (skew > 300%)."""
        if yes_shares == 0 and no_shares == 0:
            return False
        min_side = min(yes_shares, no_shares)
        if min_side == 0:
            return False

        share_diff = abs(yes_shares - no_shares)
        skew_pct = (share_diff / min_side) * 100

        if skew_pct > SPIKE_RECOVERY_THRESHOLD:
            if not self._spike_recovery_mode:
                logger.warning(f"[SPIKE-RECOVERY] ENTERING! Skew: {skew_pct:.1f}% > {SPIKE_RECOVERY_THRESHOLD}%")
            self._spike_recovery_mode = True
            return True

        if skew_pct < SPIKE_RECOVERY_EXIT:
            if self._spike_recovery_mode:
                logger.info(f"[SPIKE-RECOVERY] EXITING! Skew: {skew_pct:.1f}% < {SPIKE_RECOVERY_EXIT}%")
            self._spike_recovery_mode = False
            return False

        return self._spike_recovery_mode

    def check_goal_met(self, yes_shares: float, no_shares: float) -> bool:
        """
        Check if goal met: volume > $100, set_cost < 0.993, skew < 0.5%.
        All three conditions must be satisfied simultaneously.
        """
        if self.simulation_mode:
            volume = self.current_market_volume
            with self.inventory_lock:
                yes_avg = self.virtual_entry_costs.get("YES", 0.0)
                no_avg = self.virtual_entry_costs.get("NO", 0.0)
        else:
            yes_avg = self.entry_costs.get("YES", 0.0)
            no_avg = self.entry_costs.get("NO", 0.0)
            volume = (yes_shares * yes_avg) + (no_shares * no_avg)

        # Condition 1: Minimum volume
        if volume < GOAL_MET_VOLUME_USD:
            return False

        if yes_shares == 0 and no_shares == 0:
            return False

        # Condition 2: Set cost < 0.993
        set_cost = yes_avg + no_avg
        if set_cost <= 0 or set_cost >= GOAL_MET_SET_COST_MAX:
            return False

        # Condition 3: Skew < 0.5%
        min_side = min(yes_shares, no_shares)
        if min_side == 0:
            return False

        share_diff = abs(yes_shares - no_shares)
        skew_pct = (share_diff / min_side) * 100

        if skew_pct < GOAL_MET_SKEW_MAX:
            if not self._goal_met:
                logger.info(
                    f"[GOAL-MET] GOAL ACHIEVED! Volume: ${volume:.2f}, "
                    f"Set Cost: ${set_cost:.4f} < {GOAL_MET_SET_COST_MAX}, "
                    f"Skew: {skew_pct:.2f}% < {GOAL_MET_SKEW_MAX}%"
                )
            self._goal_met = True
            return True

        return False

    def should_disable_average_down(self, side: str, yes_shares: float, no_shares: float) -> bool:
        """HYBRID SKEW LIMIT: Block avg-down if absolute share diff or percentage exceeds limit."""
        if yes_shares == 0 and no_shares == 0:
            return False

        total_shares = yes_shares + no_shares
        if total_shares == 0:
            return False

        share_diff = abs(yes_shares - no_shares)
        min_side = min(yes_shares, no_shares)

        if min_side > 0:
            max_allowed_diff = max(SKEW_ABSOLUTE_SHARES_MIN, min_side * (SKEW_PERCENTAGE_MAX / 100.0))
        else:
            max_allowed_diff = SKEW_ABSOLUTE_SHARES_MIN

        if share_diff > max_allowed_diff:
            if side == "YES" and yes_shares > no_shares:
                return True
            elif side == "NO" and no_shares > yes_shares:
                return True

        skew_pct = (share_diff / (total_shares / 2)) * 100 if total_shares > 0 else 0
        if skew_pct > SKEW_DISABLE_AVG_DOWN_THRESHOLD:
            if side == "YES" and yes_shares > no_shares:
                return True
            elif side == "NO" and no_shares > yes_shares:
                return True

        return False

    def needs_set_cost_pullback(self, best_ask_yes: float, best_ask_no: float) -> tuple:
        """CAPITAL-ADAPTIVE PULLBACK: Check if we need aggressive set cost pullback."""
        if self.simulation_mode:
            with self.inventory_lock:
                current_capital = float(self.virtual_capital)
                yes_avg = self.virtual_entry_costs["YES"]
                no_avg = self.virtual_entry_costs["NO"]
        else:
            current_capital = self.get_cached_balance()
            yes_avg = self.entry_costs["YES"]
            no_avg = self.entry_costs["NO"]

        set_cost = yes_avg + no_avg

        if current_capital > 2500:
            trigger_threshold, base_multiplier, normal_multiplier = 1.00, 4, 6
        elif current_capital > 500:
            trigger_threshold, base_multiplier, normal_multiplier = 0.995, 6, 9
        else:
            trigger_threshold, base_multiplier, normal_multiplier = 0.99, 8, 12

        if set_cost >= trigger_threshold:
            if yes_avg > 0 and best_ask_yes < yes_avg * 0.95:
                chunk = float(HFT_MAX_CHUNK_USD) * (normal_multiplier * 1.5)
                return (True, "YES", best_ask_yes, chunk, normal_multiplier * 1.5)
            if no_avg > 0 and best_ask_no < no_avg * 0.95:
                chunk = float(HFT_MAX_CHUNK_USD) * (normal_multiplier * 1.5)
                return (True, "NO", best_ask_no, chunk, normal_multiplier * 1.5)
            if yes_avg > 0 and best_ask_yes < yes_avg * 0.97:
                chunk = float(HFT_MAX_CHUNK_USD) * normal_multiplier
                return (True, "YES", best_ask_yes, chunk, normal_multiplier)
            if no_avg > 0 and best_ask_no < no_avg * 0.97:
                chunk = float(HFT_MAX_CHUNK_USD) * normal_multiplier
                return (True, "NO", best_ask_no, chunk, normal_multiplier)
            if yes_avg > 0 and best_ask_yes < yes_avg * 0.98:
                chunk = float(HFT_MAX_CHUNK_USD) * base_multiplier
                return (True, "YES", best_ask_yes, chunk, base_multiplier)
            if no_avg > 0 and best_ask_no < no_avg * 0.98:
                chunk = float(HFT_MAX_CHUNK_USD) * base_multiplier
                return (True, "NO", best_ask_no, chunk, base_multiplier)

        return (False, "", 0.0, 0.0, 0.0)

    def _hft_check_skew_tolerance(self) -> float:
        """Calculate current skew percentage using small-side difference formula."""
        if self.simulation_mode:
            with self.inventory_lock:
                yes_shares = self.virtual_inventory.get("YES", 0.0)
                no_shares = self.virtual_inventory.get("NO", 0.0)
        else:
            yes_shares = self.inventory.get("YES", 0.0)
            no_shares = self.inventory.get("NO", 0.0)

        if yes_shares == 0 and no_shares == 0:
            return 0.0

        min_side = min(yes_shares, no_shares)
        if min_side == 0:
            return 100.0

        share_diff = abs(yes_shares - no_shares)
        return (share_diff / min_side) * 100.0

    def _calculate_dynamic_max_skew_pct(self) -> float:
        """
        Calculate dynamic max skew based on time remaining in market.

        Stepped decay curve (5-minute = 300s market):
          0-60s   elapsed (300s-240s remaining): max 80%  - position building
          60-180s elapsed (240s-120s remaining): 80% → 30% linear decay
          180-240s elapsed (120s-60s remaining): 30% → 10% linear decay
          240-270s elapsed (60s-30s remaining):  10% → 2%  linear decay
          Last 30s (30s-0s remaining):           2%  - only rebalancing
        """
        time_remaining = self.get_time_remaining_seconds()
        if time_remaining is None or time_remaining <= 0:
            return 0.5

        if time_remaining > 240:
            # First minute: allow up to 80%
            return 80.0
        elif time_remaining > 120:
            # 240s → 120s: decay from 80% to 30%
            frac = (time_remaining - 120.0) / 120.0  # 1.0 at 240s, 0.0 at 120s
            return 30.0 + (80.0 - 30.0) * frac
        elif time_remaining > 60:
            # 120s → 60s: decay from 30% to 10%
            frac = (time_remaining - 60.0) / 60.0  # 1.0 at 120s, 0.0 at 60s
            return 10.0 + (30.0 - 10.0) * frac
        elif time_remaining > 30:
            # 60s → 30s: decay from 10% to 2%
            frac = (time_remaining - 30.0) / 30.0  # 1.0 at 60s, 0.0 at 30s
            return 2.0 + (10.0 - 2.0) * frac
        else:
            # Last 30s: tight 2% limit
            return 2.0

    def _determine_current_phase(self) -> str:
        """Determine current trading phase based on capital usage and skew."""
        if not self.phase1_completed:
            return "INITIAL"

        capital_used_pct, _, _ = self._calculate_capital_used()

        if capital_used_pct >= PHASE3_CAPITAL_SATURATION_PCT:
            current_skew = self._hft_check_skew_tolerance()
            if current_skew <= PHASE3_SATURATION_SKEW_THRESHOLD:
                return "SATURATED"
            return "REBALANCE_ONLY"

        return "DYNAMIC_SKEW"

    def _calculate_capital_used(self) -> Tuple[float, float, float]:
        """Calculate capital deployment metrics."""
        if self.simulation_mode:
            with self.inventory_lock:
                yes_shares = self.virtual_inventory["YES"]
                no_shares = self.virtual_inventory["NO"]
                yes_avg = self.virtual_entry_costs["YES"]
                no_avg = self.virtual_entry_costs["NO"]
                capital = float(self.virtual_capital)
        else:
            yes_shares = self.inventory["YES"]
            no_shares = self.inventory["NO"]
            yes_avg = self.entry_costs["YES"]
            no_avg = self.entry_costs["NO"]
            capital = self.get_cached_balance()

        total_invested = (yes_shares * yes_avg) + (no_shares * no_avg)
        total_capital = capital + total_invested
        if total_capital <= 0:
            return (0.0, total_invested, total_capital)
        return (total_invested / total_capital * 100.0, total_invested, total_capital)

    def get_current_tps_limit(self) -> float:
        """
        Phase-Based TPS: Returns the current trades-per-second limit based on market phase.

        Phase 1 (INITIAL): 2.0 TPS - Fast twin-buy closure
        Phase 2 (DYNAMIC_SKEW): 1.5 TPS - Active but controlled
        Last 60s (before 30s stop): 2.0 TPS - Aggressive parity push
        Spike Recovery: 3.0 TPS - Emergency skew correction
        SATURATED/REBALANCE_ONLY: 1.5 TPS - Maintenance mode
        """
        # Spike recovery overrides everything
        if getattr(self, '_spike_recovery_mode', False):
            return SPIKE_RECOVERY_TPS

        phase = self._determine_current_phase()

        if phase == "INITIAL":
            return TPS_PHASE1_INITIAL

        # Check if we're in the last 60s (but before the 30s hard stop)
        time_remaining = self.get_time_remaining_seconds()
        if time_remaining is not None and LAST_30S_STOP_TRADING_SECONDS < time_remaining <= 90:
            return TPS_PHASE3_FINAL_PUSH

        if phase == "DYNAMIC_SKEW":
            return TPS_PHASE2_DYNAMIC

        return TPS_DEFAULT

    def get_min_trade_interval_ms(self) -> float:
        """Returns minimum trade interval in milliseconds based on current TPS."""
        tps = self.get_current_tps_limit()
        return 1000.0 / tps if tps > 0 else 1000.0

    def get_dynamic_forced_rebalance_threshold(self) -> int:
        """
        Dynamic Forced Rebalance Ratio based on current skew.

        Skew < 15%: 4:1 ratio (4 avg-downs before forced rebalance) - relaxed, like competitor
        Skew 15-30%: 2:1 ratio (2 avg-downs before forced rebalance) - moderate
        Skew > 30%: 0 - force rebalance mode always on (only light-side allowed)
                     Heavy-side avg-down blocked entirely to protect set cost.
        """
        current_skew = self._hft_check_skew_tolerance()

        if current_skew < FORCED_REBAL_LOW_SKEW_PCT:
            return FORCED_REBAL_LOW_THRESHOLD  # 4
        elif current_skew < FORCED_REBAL_MID_SKEW_PCT:
            return FORCED_REBAL_MID_THRESHOLD  # 2
        else:
            return 0  # Always force rebalance (only light-side)
