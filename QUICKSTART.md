# Quick Start Guide

## Prerequisites

1. Python 3.9 or higher
2. A Polygon wallet with MATIC for gas fees
3. Polymarket API credentials (API Key, Secret, Passphrase)

## Setup Steps

1. **Install Dependencies**:
   ```bash
   pip install -r requirements.txt
   ```

2. **Configure Environment**:
   Create a `.env` file in the project root:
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
   - Find the best active markets based on filtering criteria
   - Select markets with:
     - Volume > $10,000 (24h)
     - Spread < $0.05
     - Expiry > 24 hours away
     - Preferred categories: Crypto, Politics
   - Re-scan every 30 minutes
   - **Important**: Bot will NOT switch markets if you have an active position (holding shares)

## Important Notes

- **Automatic Market Selection**: The bot automatically finds and trades the best markets. No manual market ID needed!
- **Market Switching**: The bot re-scans for better markets every 30 minutes, but will NOT switch if you have an active position (to avoid disrupting trades).
- **Token IDs**: The bot automatically handles both YES and NO token IDs internally.

- **Testing**: Always test with small amounts first! Start with minimum order sizes to verify the bot works correctly.

- **Monitoring**: Monitor the bot's inventory and performance regularly. Check logs for any errors or warnings.

- **Risk Management**: The bot includes safety mechanisms, but always monitor positions, especially:
  - Leg risk (unpaired positions >15 minutes)
  - Market close timing (stops trading 30 min before close)
  - Inventory imbalance (rebalances when >10% imbalanced)

## Configuration

Edit `config.py` to adjust:
- Order size ranges (MIN_ORDER_SIZE_USD, MAX_ORDER_SIZE_USD)
- Safety margins (TARGET_MARGIN)
- Risk timeouts (LEGGING_RISK_TIMEOUT_SECONDS)
- Loop intervals (STRATEGY_LOOP_INTERVAL_SECONDS)

## Troubleshooting

- **API Authentication Errors**: Verify your API credentials in `.env`
- **Order Placement Failures**: Check wallet balance and token allowances
- **Import Errors**: Ensure all dependencies are installed: `pip install -r requirements.txt`

