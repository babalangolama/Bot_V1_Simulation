# BTC 15-Minute Market Maker Bot for Polymarket

A specialized algorithmic trading bot that implements a delta-neutral market making strategy exclusively for **Bitcoin (BTC) 15-Minute Price Prediction** markets on Polymarket (Polygon Network).

## Features

- **Delta Neutral Strategy**: Maintains balanced YES/NO share inventory
- **Weighted Average Cost Pricing**: Uses existing inventory to subsidize new positions
- **Inventory Management**: Automatically rebalances to maintain neutrality
- **Iceberg Orders**: Executes large positions in small, randomized chunks
- **BTC 15-Minute Market Hunter**: Automatically finds and trades live Bitcoin 15-minute prediction markets
- **Portfolio Management**: Enforces 85% wallet usage limit (keeps 15% safety buffer)
- **Risk Management**: Time guards, leg risk protection, and stop-loss mechanisms

## Setup

1. **Install Dependencies**:
   ```bash
   pip install -r requirements.txt
   ```

2. **Configure Environment**:
   Create a `.env` file with the following:
   ```
   PRIVATE_KEY=your_polygon_wallet_private_key
   POLYMARKET_API_KEY=your_api_key
   POLYMARKET_SECRET=your_secret
   POLYMARKET_PASSPHRASE=your_passphrase
   ```

3. **Run the Bot**:
   ```bash
   python main.py
   ```
   
   The bot will automatically:
   - Hunt for live Bitcoin 15-minute price prediction markets
   - Filter markets expiring within 20 minutes from now
   - Select markets with tight spreads (<$0.05) and active status
   - Re-scan every 1 minute for new markets
   - Automatically switch to next market when current one expires (<2 mins) if inventory is clear

## Strategy Overview

The bot operates on the principle of "legging in" to positions by:
1. **BTC 15-Minute Market Hunter**: Continuously scans for live Bitcoin 15-minute prediction markets
   - Markets must expire between NOW and NOW + 20 minutes
   - Only trades markets with "Bitcoin" or "BTC" in the name
   - Selects highest volume market if multiple matches found
2. **Fast Market Switching**: Re-scans every 1 minute and switches immediately when market expires (<2 mins) if inventory is clear
3. Joining the best bid (or crossing spread if urgent rebalance needed)
4. Calculating weighted average cost before each trade
5. Executing only if projected package cost < 0.99
6. **Portfolio Limit Check**: Blocks new opening orders if they would exceed 85% of wallet balance
7. Maintaining delta neutrality based on share count
8. Using small, randomized order sizes to minimize slippage

### Portfolio Management (85% Rule)

The bot enforces a strict 85% portfolio usage limit:
- **Maximum Exposure**: Uses at most 85% of total USDC wallet balance
- **Safety Buffer**: Keeps 15% reserved for gas fees and emergencies
- **Smart Blocking**: Only blocks NEW opening orders, NOT rebalancing or closing orders
- **Exposure Calculation**: `Current_Exposure = (YES_Shares × Current_Price) + (NO_Shares × Current_Price)`

## Risk Warnings

- This bot involves real financial risk
- Always test with small amounts first
- Monitor positions regularly
- Ensure sufficient wallet balance for gas fees

