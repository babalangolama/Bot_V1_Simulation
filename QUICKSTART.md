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

3. **Get Market Token ID**:
   - Each Polymarket market has separate token IDs for YES and NO shares
   - You'll need to provide the token ID for the side you want to trade
   - Example: `0x1234...` for YES shares or `0x5678...` for NO shares

4. **Run the Bot**:
   ```bash
   python main.py <token_id>
   ```
   
   Example:
   ```bash
   python main.py 0x1234567890abcdef1234567890abcdef12345678
   ```

## Important Notes

- **Token IDs**: Polymarket uses separate token IDs for YES and NO shares. The bot currently expects a single token ID. You may need to modify the code to handle both YES and NO token IDs for a complete market-making strategy.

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

