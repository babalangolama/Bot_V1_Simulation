# Inventory-Aware Market Maker Bot for Polymarket

A sophisticated algorithmic trading bot that implements a delta-neutral market making strategy on Polymarket (Polygon Network).

## Features

- **Delta Neutral Strategy**: Maintains balanced YES/NO share inventory
- **Weighted Average Cost Pricing**: Uses existing inventory to subsidize new positions
- **Inventory Management**: Automatically rebalances to maintain neutrality
- **Iceberg Orders**: Executes large positions in small, randomized chunks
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

## Strategy Overview

The bot operates on the principle of "legging in" to positions by:
1. Joining the best bid (or crossing spread if urgent rebalance needed)
2. Calculating weighted average cost before each trade
3. Executing only if projected package cost < 0.99
4. Maintaining delta neutrality based on share count
5. Using small, randomized order sizes to minimize slippage

## Risk Warnings

- This bot involves real financial risk
- Always test with small amounts first
- Monitor positions regularly
- Ensure sufficient wallet balance for gas fees

