"""
Settlement and Redemption Mixin for TradingBot.

Provides virtual settlement execution, simulator reporting,
and pending redemption queue management (load/save/remove/process).
These methods are mixed into the TradingBot class via Python MRO.
"""

import json
import logging
import os
import time
from typing import Dict, List

logger = logging.getLogger(__name__)


class SettlementMixin:
    """Mixin that supplies settlement, redemption-queue and simulator-report methods to TradingBot."""

    def _execute_virtual_settlement(self, use_last_known: bool = False):
        """
        Convert winning shares to cash before expiry.
        Winner = side with higher price.
        When use_last_known=True (Stage 2 T-10s): use last_known_yes_price/last_known_no_price
        (captured at T-15s before WS closed).
        Otherwise: use live market_client prices.
        New_Capital = virtual_capital + (winning_side_shares * 1.0).
        Clears virtual inventory after settlement to prevent double counting.
        Thread-safe: virtual_inventory and virtual_entry_costs under inventory_lock.
        """
        try:
            # Get prices with multiple fallbacks
            if use_last_known:
                live_yes = getattr(self, "last_known_yes_price", None)
                live_no = getattr(self, "last_known_no_price", None)
                # Fallback 1: Live prices if last_known not available
                if live_yes is None and live_no is None and self.market_client:
                    live_yes = self.market_client.current_ask_yes
                    live_no = self.market_client.current_ask_no
                # Fallback 2: Use entry costs if no prices available (emergency)
                if live_yes is None or live_no is None:
                    with self.inventory_lock:
                        if live_yes is None:
                            live_yes = self.virtual_entry_costs.get("YES", 0.5)
                        if live_no is None:
                            live_no = self.virtual_entry_costs.get("NO", 0.5)
                    logger.warning(
                        f"[VIRTUAL-SETTLEMENT] Using entry costs as fallback: YES={live_yes:.4f}, NO={live_no:.4f}"
                    )
            else:
                live_yes = self.market_client.current_ask_yes if self.market_client else None
                live_no = self.market_client.current_ask_no if self.market_client else None
                # Fallback: Use entry costs if no prices available
                if live_yes is None or live_no is None:
                    with self.inventory_lock:
                        if live_yes is None:
                            live_yes = self.virtual_entry_costs.get("YES", 0.5)
                        if live_no is None:
                            live_no = self.virtual_entry_costs.get("NO", 0.5)
                    logger.warning(
                        f"[VIRTUAL-SETTLEMENT] Using entry costs as fallback: YES={live_yes:.4f}, NO={live_no:.4f}"
                    )

            with self.inventory_lock:
                yes_shares = self.virtual_inventory.get("YES", 0.0)
                no_shares = self.virtual_inventory.get("NO", 0.0)
                yes_avg = self.virtual_entry_costs.get("YES", 0.0)
                no_avg = self.virtual_entry_costs.get("NO", 0.0)
                pre_settlement_capital = float(self.virtual_capital)

                # Determine winner: side with higher price wins
                winning_side = "YES" if (live_yes or 0) >= (live_no or 0) else "NO"
                losing_side = "NO" if winning_side == "YES" else "YES"
                winning_shares = yes_shares if winning_side == "YES" else no_shares
                losing_shares = no_shares if winning_side == "YES" else yes_shares

                # Calculate total cost basis for this market
                total_cost = (yes_shares * yes_avg) + (no_shares * no_avg)
                # Calculate payout: winning shares * $1.00
                payout = winning_shares * 1.0
                new_capital = self.virtual_capital + payout

                self.virtual_capital = new_capital
                self.virtual_inventory = {"YES": 0.0, "NO": 0.0}
                self.virtual_entry_costs = {"YES": 0.0, "NO": 0.0}

            # Net P&L = payout - total_cost (losing shares are worth $0)
            net_pnl = payout - total_cost
            pnl_pct = (net_pnl / total_cost * 100) if total_cost > 0 else 0.0

            self.save_virtual_ledger(last_settlement_capital=new_capital)
            logger.info(
                f"[VIRTUAL-SETTLEMENT] Market ending. Winner: {winning_side} (price: ${live_yes if winning_side == 'YES' else live_no:.4f}). "
                f"Payout: {winning_shares:.2f} shares x $1.00 = ${payout:.2f}. New Capital: ${new_capital:.2f}"
            )
            logger.info(
                f"[P&L REPORT] "
                f"Cost Basis: ${total_cost:.2f} (YES: {yes_shares:.1f}@{yes_avg:.4f}, NO: {no_shares:.1f}@{no_avg:.4f}) | "
                f"Payout: ${payout:.2f} | Losing: {losing_shares:.1f} {losing_side} shares ($0) | "
                f"Net P&L: ${net_pnl:+.2f} ({pnl_pct:+.1f}%) | "
                f"Capital: ${pre_settlement_capital:.2f} -> ${new_capital:.2f} | "
                f"Market Volume: ${self.current_market_volume:.2f}"
            )
            # Cumulative session P&L tracking
            if not hasattr(self, '_session_start_capital'):
                self._session_start_capital = 5000.0  # Default starting capital
            session_total_pnl = new_capital - self._session_start_capital
            session_pnl_pct = (session_total_pnl / self._session_start_capital * 100) if self._session_start_capital > 0 else 0.0
            if not hasattr(self, '_markets_settled'):
                self._markets_settled = 0
            self._markets_settled += 1
            logger.info(
                f"[SESSION P&L] Market #{self._markets_settled} | "
                f"This Market: ${net_pnl:+.2f} | "
                f"Session Total: ${session_total_pnl:+.2f} ({session_pnl_pct:+.2f}%) | "
                f"Capital: ${self._session_start_capital:.2f} -> ${new_capital:.2f} | "
                f"Total Volume: ${self.virtual_total_volume:.2f}"
            )
            # Atomic: ROI sync LAST - after winning shares added to balance
            self.initial_capital = float(self.virtual_capital)
        except Exception as e:
            logger.error(f"[VIRTUAL-SETTLEMENT] Error: {e}", exc_info=True)

    def _generate_simulator_report(self):
        """
        Generate and log a detailed virtual ledger simulator report.

        Calculates:
        - Current Portfolio Value: Virtual_Cash + (YES_shares * YES_avg) + (NO_shares * NO_avg)
        - Projected Profit: Current_Portfolio_Value - 1000.0
        - Net Profit/Loss (%)
        - Estimated Monthly Profit based on current run
        """
        try:
            # Get current market prices for portfolio valuation
            # Use live prices if available, otherwise use entry costs as fallback
            yes_price = self.market_client.current_ask_yes if self.market_client else self.virtual_entry_costs.get("YES", 0.0)
            no_price = self.market_client.current_ask_no if self.market_client else self.virtual_entry_costs.get("NO", 0.0)

            # Fallback to entry costs if prices are not available
            if not yes_price or yes_price <= 0:
                yes_price = self.virtual_entry_costs.get("YES", 0.0)
            if not no_price or no_price <= 0:
                no_price = self.virtual_entry_costs.get("NO", 0.0)

            # Calculate portfolio value
            yes_value = self.virtual_inventory["YES"] * yes_price
            no_value = self.virtual_inventory["NO"] * no_price
            current_portfolio_value = self.virtual_capital + yes_value + no_value

            # Calculate profit metrics
            # FIXED: Use self.initial_capital (5000) instead of hardcoded 1000
            starting_capital = self.initial_capital if hasattr(self, 'initial_capital') and self.initial_capital > 0 else 5000.0
            projected_profit = current_portfolio_value - starting_capital
            profit_pct = (projected_profit / starting_capital) * 100.0 if starting_capital > 0 else 0.0

            # Calculate estimated monthly profit
            # Only calculate if bot has been running for at least 15 minutes to avoid astronomical numbers
            elapsed_time = time.time() - self.virtual_start_time
            min_elapsed_time = 15 * 60  # 15 minutes in seconds

            if elapsed_time >= min_elapsed_time and elapsed_time > 0:
                # Calculate profit per second, then extrapolate to monthly
                profit_per_second = projected_profit / elapsed_time
                seconds_per_month = 30 * 24 * 60 * 60  # 30 days
                est_monthly_profit = profit_per_second * seconds_per_month
            else:
                # Too early to extrapolate - show N/A or 0
                est_monthly_profit = 0.0
                if elapsed_time < min_elapsed_time:
                    logger.debug(f"[VIRTUAL-LEDGER] Monthly profit extrapolation skipped (running for {elapsed_time/60:.1f} min, need {min_elapsed_time/60:.0f} min)")

            # Generate report
            logger.info("=" * 80)
            logger.info("[VIRTUAL-LEDGER] SIMULATOR REPORT")
            logger.info("=" * 80)
            logger.info(f"Total Volume: ${self.virtual_total_volume:.2f}")
            logger.info(f"Trade Count: {self.virtual_trades_count}")
            logger.info(f"Current Balance: ${self.virtual_capital:.2f}")
            logger.info(
                f"YES Shares: {self.virtual_inventory['YES']:.6f} @ ${self.virtual_entry_costs['YES']:.4f} "
                f"(Current: ${yes_price:.4f}) = ${yes_value:.2f}"
            )
            logger.info(
                f"NO Shares: {self.virtual_inventory['NO']:.6f} @ ${self.virtual_entry_costs['NO']:.4f} "
                f"(Current: ${no_price:.4f}) = ${no_value:.2f}"
            )
            logger.info(f"Current Portfolio Value: ${current_portfolio_value:.2f}")
            logger.info(f"Net Profit/Loss: ${projected_profit:.2f} ({profit_pct:+.2f}%)")
            if est_monthly_profit > 0:
                logger.info(f"Est. Monthly Profit: ${est_monthly_profit:.2f}")
            else:
                elapsed_time = time.time() - self.virtual_start_time
                if elapsed_time < 15 * 60:
                    logger.info(f"Est. Monthly Profit: N/A (need {15 - int(elapsed_time/60)} more minutes)")
                else:
                    logger.info(f"Est. Monthly Profit: ${est_monthly_profit:.2f}")
            logger.info("=" * 80)

        except Exception as e:
            logger.error(f"[VIRTUAL-LEDGER] Error generating simulator report: {e}", exc_info=True)

    def load_pending_redemptions(self) -> List[Dict]:
        """
        Load pending redemptions from persistent file

        Returns:
            List of redemption entries: { "market_id": str, "condition_id": str, "expired_at": float }
        """
        try:
            if os.path.exists(self.pending_redemptions_file):
                with open(self.pending_redemptions_file, 'r') as f:
                    data = json.load(f)
                    items = data.get("pending_redemptions", [])
                    # Backward compatibility: previous format was a list of condition_id strings
                    normalized: List[Dict] = []
                    now_ts = time.time()
                    for entry in items:
                        if isinstance(entry, dict):
                            market_id = str(entry.get("market_id") or entry.get("id") or "").strip()
                            condition_id = str(entry.get("condition_id") or "").strip()
                            expired_at = float(entry.get("expired_at") or now_ts - 60.0)
                            if condition_id:
                                normalized.append({
                                    "market_id": market_id,
                                    "condition_id": condition_id,
                                    "expired_at": expired_at
                                })
                        elif isinstance(entry, str):
                            # Old format: only condition_id string
                            normalized.append({
                                "market_id": "",
                                "condition_id": entry,
                                "expired_at": now_ts - 60.0
                            })
                    if normalized:
                        logger.debug(f"[AUTO-REDEEM] Loaded {len(normalized)} pending redemption(s) from file")
                    return normalized
        except Exception as e:
            logger.error(f"Error loading pending redemptions: {e}")
        return []

    def save_pending_redemption(self, market_id: str, condition_id: str):
        """
        Save redemption entry to pending redemptions file

        Args:
            market_id: Numeric/string market ID for API checks
            condition_id: Hex condition ID for blockchain redemption
        """
        try:
            # Load existing redemptions
            pending = self.load_pending_redemptions()

            # Check duplication
            exists = any(
                (str(item.get("condition_id")) == str(condition_id)) or
                (market_id and str(item.get("market_id")) == str(market_id))
                for item in pending
            )
            if not exists:
                pending.append({
                    "market_id": str(market_id) if market_id else "",
                    "condition_id": str(condition_id),
                    "slug": str(self.current_slug) if self.current_slug else "",  # TASK 1: Include slug for Gamma API
                    "expired_at": time.time()
                })
                data = {"pending_redemptions": pending}
                with open(self.pending_redemptions_file, 'w') as f:
                    json.dump(data, f, indent=2)
                logger.info(f"[AUTO-REDEEM] Saved redemption entry (market_id={market_id}, condition_id={condition_id}, slug={self.current_slug})")
        except Exception as e:
            logger.error(f"Error saving pending redemption: {e}")

    def remove_pending_redemption(self, market_id: str, condition_id: str):
        """
        Remove redemption entry from pending redemptions file

        Args:
            market_id: Market ID
            condition_id: Condition ID
        """
        try:
            # Load existing redemptions
            pending = self.load_pending_redemptions()

            before = len(pending)
            pending = [
                item for item in pending
                if not (
                    (str(item.get("condition_id")) == str(condition_id)) or
                    (market_id and str(item.get("market_id")) == str(market_id))
                )
            ]
            if len(pending) != before:
                data = {"pending_redemptions": pending}
                with open(self.pending_redemptions_file, 'w') as f:
                    json.dump(data, f, indent=2)
                logger.info(f"[AUTO-REDEEM] Removed redemption entry (market_id={market_id}, condition_id={condition_id})")
        except Exception as e:
            logger.error(f"Error removing pending redemption: {e}")

    def handle_market_expiry(self):
        """
        TASK: Force Market Transition Based on Official endDate
        Handle market expiry using official endDate from Gamma API as hard trigger
        """
        if not self.condition_id or not self.market_id:
            return

        # === GET OFFICIAL ENDDATE AS SOURCE OF TRUTH ===
        end_date_timestamp = None

        # Try to get endDate from current_market object first
        if self.current_market:
            # Check various possible field names for endDate
            end_date_fields = ["endDate", "end_date", "endDateISO", "endDateIso", "end_date_iso",
                             "endTime", "end_time", "expiresAt", "expires_at"]
            for field in end_date_fields:
                if field in self.current_market:
                    end_date_value = self.current_market[field]
                    if end_date_value:
                        # Convert to Unix timestamp if needed
                        from dateutil import parser as date_parser
                        from datetime import timezone
                        try:
                            if isinstance(end_date_value, (int, float)):
                                end_date_timestamp = float(end_date_value)
                            elif isinstance(end_date_value, str):
                                end_date_dt = date_parser.parse(end_date_value)
                                if end_date_dt.tzinfo is None:
                                    end_date_dt = end_date_dt.replace(tzinfo=timezone.utc)
                                else:
                                    end_date_dt = end_date_dt.astimezone(timezone.utc)
                                end_date_timestamp = end_date_dt.timestamp()
                            break
                        except Exception as e:
                            logger.debug(f"[MARKET-EXIT] Could not parse endDate from field {field}: {e}")
                            continue

        # Fallback: Fetch official endDate from Gamma API
        if end_date_timestamp is None:
            if self.market_client:
                end_date_timestamp = self.market_client.get_market_end_date(self.market_id)

        # Final fallback: Use stored market_expiry_time
        if end_date_timestamp is None and self.market_expiry_time:
            end_date_timestamp = self.market_expiry_time

        # === MULTI-STAGE GRACEFUL SHUTDOWN & SETTLEMENT ===
        current_time = time.time()
        time_remaining = self.get_time_remaining_seconds()

        # Stage 1 (T-15s): Capture prices, block trades, stop WS (set _transition_phase BEFORE stop so disconnect callback doesn't shut down)
        if time_remaining is not None and 10.0 < time_remaining <= 15.0 and not getattr(self, "_settlement_prep_done", False):
            self.last_known_yes_price = self.market_client.current_ask_yes if self.market_client else None
            self.last_known_no_price = self.market_client.current_ask_no if self.market_client else None
            self._transition_phase = True  # Before stop_ws so disconnect callback sees it and won't set running=False
            self._settlement_prep_done = True
            if self.market_client:
                self.market_client.stop_websocket_subscription()
            logger.info("[SETTLEMENT-PREP] 15s to expiry. Capturing final prices and closing WS for safety.")

        # Stage 2 (T-10s): Execute virtual settlement using prices captured at T-15s
        if time_remaining is not None and time_remaining <= 10.0 and not self.settlement_executed and self.simulation_mode:
            self._execute_virtual_settlement(use_last_known=True)
            self.settlement_executed = True
            logger.info(f"[VIRTUAL-SETTLEMENT] Secured at T-10s. New Capital: ${self.virtual_capital:.2f}")

        # === HARD TRIGGER: IF ENDDATE REACHED/PASSED, FORCE MARKET TRANSITION ===
        should_transition = False
        if end_date_timestamp is not None:
            if current_time > end_date_timestamp:
                should_transition = True
                logger.info(f"[MARKET-EXIT] Official end-time reached/passed. Current: {current_time:.1f}, EndDate: {end_date_timestamp:.1f}")
        elif time_remaining is not None and time_remaining < 0:
            should_transition = True
            logger.info(f"[MARKET-EXIT] Time remaining is negative: {time_remaining:.1f}s")

        if should_transition:
            # Stage 3 (Post-Expiry Breather): Wait for indexer to refresh before scanning
            if end_date_timestamp is not None and current_time <= end_date_timestamp + 3.0:
                logger.info(f"[MARKET-EXIT] Post-expiry breather: waiting for indexer ({end_date_timestamp + 3.0 - current_time:.1f}s remaining)...")
                return

            logger.info("[MARKET-EXIT] Official end-time reached/passed. Switching markets now.")

            # Emergency: If settlement was missed (e.g. never hit T-10s), run it now using last_known prices
            if self.simulation_mode and not self.settlement_executed:
                self._execute_virtual_settlement(use_last_known=True)
                self.settlement_executed = True
                logger.info(f"[VIRTUAL-SETTLEMENT] Emergency execution at T<0. New Capital: ${self.virtual_capital:.2f}")

            self.current_market = None
            self.expiry_process_started = False
            self.redemption_target_time = None

            # Stage 4: find_and_setup_market resets settlement_executed on new slug
            logger.info("[MARKET-EXIT] Searching for new market...")
            if self.find_and_setup_market():
                # Transition warm-up: 5 seconds of error tolerance
                self.is_warming_up = True
                self._transition_start_time = time.time()
                # Force WebSocket restart so we only receive updates for the NEW market's tokens
                if self.market_client:
                    self.market_client.stop_websocket_subscription()
                    time.sleep(2.0)  # Breather: let Polymarket clear old subscriptions before new ones
                    token_ids = [self.yes_token_id, self.no_token_id]
                    self.market_client.start_websocket_subscription(
                        token_ids,
                        self._hft_on_websocket_price_update,
                        on_disconnect=self._hft_on_websocket_disconnect
                    )
                    logger.info(f"[WS-REFRESH] Old WebSocket closed. Subscribed to NEW tokens for market: {self.current_slug}")
                # No trades until first WS update for new market (safety: WS synced with new token IDs)
                self._transition_phase = True
                new_slug = self.current_slug or "unknown"
                logger.info(f"[TRANSITION] Successfully jumped to: {new_slug}")
            else:
                logger.info("[MARKET-EXIT] No new market found - entering Discovery Mode")
                self.last_scan_time = time.time()

            # 4. RETURN immediately to ensure main loop doesn't process old price data
            return

        # === PRE-EXPIRY: Setup redemption timing (if not already started) ===
        # Only if we're within 10 seconds of expiry and haven't started the process yet
        if time_remaining is not None and time_remaining < 10.0 and not self.expiry_process_started:
            logger.info(f"[ZAMANLAMA] Market bitimine 10 saniyeden az kaldı. Expiry süreci başlatılıyor... (Kalan: {time_remaining:.1f}s)")
            self.expiry_process_started = True

            # Fetch official endDate from Gamma API for redemption timing
            if end_date_timestamp is None and self.market_client:
                end_date_timestamp = self.market_client.get_market_end_date(self.market_id)

            if end_date_timestamp:
                from datetime import datetime, timezone
                end_date_dt = datetime.fromtimestamp(end_date_timestamp, tz=timezone.utc)
                logger.info(f"[GAMMA-SYNC] Resmi endDate alındı: {end_date_dt.isoformat()}")

                # Calculate target redemption time (endDate + 20 seconds)
                self.redemption_target_time = end_date_timestamp + 20.0
                target_dt = datetime.fromtimestamp(self.redemption_target_time, tz=timezone.utc)
                logger.info(f"[REDEEM-WAIT] Oracle raporu için 20 saniyelik ek tampon bekleniyor... Hedef zaman: {target_dt.isoformat()}")

                # Save to pending redemptions with target time
                self.save_pending_redemption(self.market_id, self.condition_id)
            else:
                # Error handling - use fallback endDate from bot's memory
                logger.warning("[GAMMA-SYNC] Gamma API'den endDate alınamadı. Bot'un hafızasındaki endDate kullanılıyor...")
                if self.market_expiry_time:
                    # Use stored expiry time as fallback, but still apply +20s rule
                    self.redemption_target_time = self.market_expiry_time + 20.0
                    from datetime import datetime, timezone
                    target_dt = datetime.fromtimestamp(self.redemption_target_time, tz=timezone.utc)
                    logger.info(f"[REDEEM-WAIT] Fallback endDate kullanıldı. Oracle raporu için 20 saniyelik ek tampon bekleniyor... Hedef zaman: {target_dt.isoformat()}")
                    self.save_pending_redemption(self.market_id, self.condition_id)
                else:
                    logger.error("[GAMMA-SYNC] Fallback endDate de bulunamadı. Redemption süreci başlatılamıyor.")
                    self.expiry_process_started = False  # Reset to retry
                    return

    def process_pending_redemptions(self):
        """
        TASK: Precision Redemption Timing with endDate-based logic

        Implements robust timing using official endDate from Gamma API:
        1. Wait until target_time (endDate + 20s) is reached
        2. Execute redemption once target time is reached
        3. Retry with 20-second delays if redemption fails
        """
        pending = self.load_pending_redemptions()
        if not pending:
            return

        current_time = time.time()
        # Check every N seconds (faster response for time-based trigger)
        if current_time - self.last_redemption_check < self.redemption_check_interval:
            return

        self.last_redemption_check = current_time

        for item in pending[:]:  # Copy list to avoid modification during iteration
            try:
                market_id = str(item.get("market_id") or "").strip()
                condition_id = str(item.get("condition_id") or "").strip()
                if not condition_id:
                    continue

                # TASK: Check if we have a target redemption time set
                if self.redemption_target_time is not None:
                    # TASK: Wait until target time is reached
                    if current_time < self.redemption_target_time:
                        remaining_wait = self.redemption_target_time - current_time
                        logger.info(f"[REDEEM-WAIT] Oracle raporu için bekleniyor... (Kalan: {remaining_wait:.1f}s)")
                        continue

                    # Target time reached - execute redemption
                    logger.info(
                        f"[REDEEM] Hedef zaman ulaşıldı (endDate + 20s). Blockchain redemption başlatılıyor... "
                        f"(Market: {market_id}, Condition: {condition_id})"
                    )
                else:
                    # Fallback: If no target time set, check if we can use stored redemption_target_time
                    # This handles the case where handle_market_expiry set it but we're checking before
                    if self.expiry_process_started and self.redemption_target_time is None:
                        logger.debug(f"[REDEEM] Expiry process started but target time not set yet - waiting...")
                        continue

                    # Legacy fallback: Use old closedTime logic if target_time not available
                    slug = str(item.get("slug") or self.current_slug or "").strip()
                    if slug:
                        closed_time = self.market_client.get_market_closed_time(slug)
                        if closed_time:
                            time_since_closed = current_time - closed_time
                            if time_since_closed < 20.0:
                                remaining_wait = 20.0 - time_since_closed
                                logger.info(f"[REDEEM] Market closed. Waiting 20s for Oracle... (remaining: {remaining_wait:.1f}s)")
                                continue
                    else:
                        logger.debug(f"[REDEEM] No target time or slug available - waiting for expiry process...")
                        continue

                # Deactivate Real Redemption in Simulation Mode: Skip blockchain redemption if in simulation
                if self.simulation_mode:
                    logger.debug(f"[REDEEM] Simulation mode - skipping real blockchain redemption for {condition_id}")
                    # Remove from queue since virtual redemption already handled it
                    self.remove_pending_redemption(market_id, condition_id)
                    self.redemption_target_time = None
                    self.expiry_process_started = False
                    continue

                # Update last_redeem_attempt timestamp BEFORE calling redeem
                self.last_redeem_attempt[condition_id] = current_time

                # TASK: Execute blockchain redemption (only in real mode, deactivated in simulation)
                tx_hash = self.market_client.redeem_safe_direct(condition_id)

                if tx_hash:
                    # Redemption successful - remove from queue and reset flags
                    self.remove_pending_redemption(market_id, condition_id)
                    self.redemption_target_time = None
                    self.expiry_process_started = False

                    # Post-redemption financial sync
                    try:
                        # Use get_usdc_balance() for accurate balance refresh
                        new_balance = self.market_client.get_usdc_balance()
                        if new_balance is not None and new_balance > 0:
                            old_capital = self.initial_capital
                            self.initial_capital = new_balance
                            profit = new_balance - old_capital if old_capital > 0 else 0.0
                            logger.info(
                                f"[FINANCE] Payout received! New Balance: ${new_balance:.2f}. "
                                f"Starting next market search."
                            )
                            if profit > 0:
                                logger.info(f"[FINANCE] Profit from this market: ${profit:.2f}")
                    except Exception as e:
                        logger.warning(f"Could not refresh USDC balance after redemption: {e}")

                    # Move to next market
                    # Strict Transition Discovery: Only scan after successful redemption
                    logger.info("[AUTO-REDEEM] Redemption complete - moving to next market...")
                    if self.find_and_setup_market():
                        logger.info("[AUTO-REDEEM] Successfully switched to new market")
                        # WebSocket will be re-established in main loop if needed
                    else:
                        # Resilience Fix: Enter Discovery Mode instead of exiting
                        logger.warning("[AUTO-REDEEM] Could not find new market - entering Discovery Mode")
                        self.current_market = None
                        self.last_scan_time = time.time()  # Reset scan timer
                        # Close WebSocket if connected (will be re-established when market found)
                        if self.market_client.websocket_connected:
                            logger.info("[AUTO-REDEEM] Closing WebSocket connection (no active market)")
                            # WebSocket will be closed automatically when current_market is None
                else:
                    # TASK: Retry logic - wait 20 seconds and try again
                    logger.warning(f"[RETRY] Redemption failed. Retrying in 20s... (Condition: {condition_id})")
                    # Update target time to current_time + 20s for retry
                    self.redemption_target_time = current_time + 20.0
                    # Keep in queue for retry

            except Exception as e:
                logger.error(f"Error processing redemption for {condition_id}: {e}", exc_info=True)
                # Don't remove from queue on error - will retry next cycle
