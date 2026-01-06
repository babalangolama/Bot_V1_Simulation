"""
Definitive Redemption Script for Polymarket
Uses the CORRECT Condition ID and Parent ID extracted from transaction logs
This is the empirically proven solution
"""
import os
import sys
import time
from dotenv import load_dotenv
from web3 import Web3
from web3.middleware import ExtraDataToPOAMiddleware

# Load environment variables
load_dotenv()

print("=" * 70)
print("POLYMARKET DEFINITIVE REDEMPTION")
print("Using CORRECT Parameters from Transaction Logs")
print("=" * 70)
print()

# ==========================================
# Constants (CORRECT - From Transaction Logs)
# ==========================================
CTF_CONTRACT = "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045"  # Conditional Tokens Framework
USDC_CONTRACT = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"  # USDC (Collateral)
CONDITION_ID = "0xA917DAEFC924096FE66758E010657D2B6B761F73DDE001127E2316E32A3D0458"  # CORRECT from logs
PARENT_COLLECTION_ID = "0x0000000000000000000000000000000000000000000000000000000000000000"  # Bytes32 Zero
INDEX_SETS = [1, 2]  # Both indices (from logs)

print("Constants (CORRECT - From Transaction Logs):")
print(f"   CTF Contract: {CTF_CONTRACT}")
print(f"   USDC Contract: {USDC_CONTRACT}")
print(f"   Condition ID: {CONDITION_ID}")
print(f"   Parent Collection ID: {PARENT_COLLECTION_ID} (Bytes32 Zero)")
print(f"   Index Sets: {INDEX_SETS} (Both outcomes)")
print()

# ==========================================
# Step 1: Load Private Key
# ==========================================
print("Step 1: Loading private key from .env...")

PRIVATE_KEY = os.getenv("PRIVATE_KEY", "")

if not PRIVATE_KEY:
    print("❌ ERROR: PRIVATE_KEY not found in environment variables")
    sys.exit(1)

# Ensure private key starts with "0x"
if not PRIVATE_KEY.startswith("0x"):
    PRIVATE_KEY = "0x" + PRIVATE_KEY

print(f"✅ Private key loaded: {PRIVATE_KEY[:10]}...{PRIVATE_KEY[-6:]}")
print()

# ==========================================
# Step 2: Connect to Polygon Mainnet
# ==========================================
print("Step 2: Connecting to Polygon Mainnet...")

RPC_URL = "https://polygon-rpc.com"
w3 = Web3(Web3.HTTPProvider(RPC_URL))

# CRITICAL: Use Web3 v7 compatible middleware for Polygon
w3.middleware_onion.inject(ExtraDataToPOAMiddleware, layer=0)

if not w3.is_connected():
    print("❌ ERROR: Could not connect to Polygon Mainnet")
    sys.exit(1)

print(f"✅ Connected to Polygon Mainnet")
print(f"   Chain ID: {w3.eth.chain_id}")
print(f"   Latest Block: {w3.eth.block_number}")
print()

# Derive wallet address
account = w3.eth.account.from_key(PRIVATE_KEY)
wallet_address = account.address
print(f"   Wallet Address: {wallet_address}")
print()

# ==========================================
# Step 3: CTF Contract ABI (redeemPositions)
# ==========================================
print("Step 3: Setting up CTF contract...")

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

# Create contract instance
ctf_contract = w3.eth.contract(
    address=Web3.to_checksum_address(CTF_CONTRACT),
    abi=CTF_ABI
)

print(f"✅ CTF Contract instance created")
print()

# ==========================================
# Step 4: USDC Contract ABI (for balance check)
# ==========================================
print("Step 4: Setting up USDC contract for balance check...")

USDC_ABI = [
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

# Create USDC contract instance
usdc_contract = w3.eth.contract(
    address=Web3.to_checksum_address(USDC_CONTRACT),
    abi=USDC_ABI
)

print(f"✅ USDC Contract instance created")
print()

# ==========================================
# Step 5: Check Initial USDC Balance
# ==========================================
print("Step 5: Checking initial USDC balance...")
print("-" * 70)

try:
    usdc_balance_raw = usdc_contract.functions.balanceOf(wallet_address).call()
    usdc_decimals = usdc_contract.functions.decimals().call()
    initial_balance_usdc = usdc_balance_raw / (10 ** usdc_decimals)
    
    print(f"   Initial USDC Balance: ${initial_balance_usdc:.2f}")
    print(f"   Raw Balance: {usdc_balance_raw}")
    print()
    
except Exception as e:
    print(f"   ⚠️  Could not check initial balance: {e}")
    initial_balance_usdc = 0.0
    usdc_decimals = 6  # Default to 6 decimals for USDC
    print()

# ==========================================
# Step 6: Execute Redemption with CORRECT Parameters
# ==========================================
print("Step 6: Redeeming with CORRECT Condition ID found in logs...")
print("-" * 70)
print(f"   Condition ID: {CONDITION_ID}")
print(f"   Parent Collection ID: {PARENT_COLLECTION_ID}")
print(f"   Index Sets: {INDEX_SETS} (Both outcomes)")
print("   Attempting to redeem winning tokens...")
print()

try:
    # Build the transaction
    nonce = w3.eth.get_transaction_count(wallet_address)
    print(f"   Nonce: {nonce}")
    
    # ==========================================
    # AGGRESSIVE GAS PRICING (Fix "underpriced" error)
    # ==========================================
    current_gas = w3.eth.gas_price
    # Apply a 50% BOOST to ensure we overwrite any stuck low-gas transactions
    aggressive_gas_price = int(current_gas * 1.10)
    
    print(f"   ⛽ Current Gas: {current_gas/1e9:.2f} Gwei")
    print(f"   🚀 Boosting to: {aggressive_gas_price/1e9:.2f} Gwei (+10%) to fix 'underpriced' error")
    print()
    
    # Estimate gas
    try:
        gas_estimate = ctf_contract.functions.redeemPositions(
            Web3.to_checksum_address(USDC_CONTRACT),
            PARENT_COLLECTION_ID,  # Bytes32 Zero
            CONDITION_ID,  # CORRECT Condition ID from logs
            INDEX_SETS  # Both [1, 2]
        ).estimate_gas({'from': wallet_address})
        print(f"   Estimated Gas: {gas_estimate}")
    except Exception as e:
        print(f"   ⚠️  Gas estimation failed: {e}")
        print(f"   Using default gas limit: 500000")
        gas_estimate = 500000
    
    # Build transaction
    redeem_txn = ctf_contract.functions.redeemPositions(
        Web3.to_checksum_address(USDC_CONTRACT),
        PARENT_COLLECTION_ID,  # Bytes32 Zero
        CONDITION_ID,  # CORRECT Condition ID from logs
        INDEX_SETS  # Both [1, 2]
    ).build_transaction({
        'from': wallet_address,
        'nonce': nonce,
        'gas': int(gas_estimate * 1.2),  # Add 20% buffer
        'gasPrice': aggressive_gas_price  # Use aggressive gas price
    })
    
    # Sign transaction
    signed_txn = w3.eth.account.sign_transaction(redeem_txn, PRIVATE_KEY)
    
    # Send transaction with error handling for "underpriced" error
    print("   📤 Sending redemption transaction to blockchain...")
    try:
        tx_hash = w3.eth.send_raw_transaction(signed_txn.raw_transaction)
        print(f"   Transaction Hash: {tx_hash.hex()}")
        print(f"   Polygonscan: https://polygonscan.com/tx/{tx_hash.hex()}")
        print()
    except Exception as send_error:
        error_msg = str(send_error).lower()
        if "underpriced" in error_msg or "replacement transaction underpriced" in error_msg:
            print()
            print("   ❌ Still underpriced! The stuck transaction has a higher gas price than expected.")
            print("   💡 Solutions:")
            print("      1. Wait 1-2 minutes for the stuck transaction to clear from mempool")
            print("      2. Manually clear the nonce in MetaMask (Settings > Advanced > Reset Account)")
            print("      3. Try again with an even higher gas boost (edit script to use 2.0x instead of 1.5x)")
            print()
            print(f"   Error details: {send_error}")
            sys.exit(1)
        else:
            # Re-raise other errors
            raise
    
    # Wait for receipt
    print("   ⏳ Waiting for transaction confirmation...")
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=300)
    
    print(f"   ✅ Transaction Confirmed!")
    print(f"   Block Number: {receipt.blockNumber}")
    print(f"   Gas Used: {receipt.gasUsed}")
    print()
    
    if receipt.status != 1:
        print(f"   ❌ Transaction failed (status: {receipt.status})")
        print(f"   Transaction: https://polygonscan.com/tx/{tx_hash.hex()}")
        sys.exit(1)
    
except Exception as e:
    print(f"   ❌ ERROR during redemption: {e}")
    print(f"   Error type: {type(e).__name__}")
    import traceback
    traceback.print_exc()
    sys.exit(1)

# ==========================================
# Step 7: Verify Payout (Check USDC Balance)
# ==========================================
print("Step 7: Verifying payout...")
print("-" * 70)
print("   Waiting a few seconds for state to update...")
print()

time.sleep(5)  # Wait for state to be indexed

try:
    # Check new USDC balance
    usdc_balance_raw = usdc_contract.functions.balanceOf(wallet_address).call()
    final_balance_usdc = usdc_balance_raw / (10 ** usdc_decimals)
    
    profit = final_balance_usdc - initial_balance_usdc
    
    print()
    print("=" * 70)
    if profit > 0:
        print("✅ PAYOUT CONFIRMED!")
        print("=" * 70)
        print()
        print(f"   Initial USDC Balance: ${initial_balance_usdc:.2f}")
        print(f"   Final USDC Balance:   ${final_balance_usdc:.2f}")
        print(f"   Profit from Redemption: +${profit:.2f}")
        print()
        print("   🎉 SUCCESS! Redemption completed with CORRECT parameters!")
        print("   🎉 USDC received in wallet!")
        print()
    elif profit < 0:
        print("⚠️  BALANCE DECREASED")
        print("=" * 70)
        print()
        print(f"   Initial USDC Balance: ${initial_balance_usdc:.2f}")
        print(f"   Final USDC Balance:   ${final_balance_usdc:.2f}")
        print(f"   Balance Change: ${profit:.2f}")
        print()
        print("   ⚠️  Unexpected balance decrease")
        print()
    else:
        print("⚠️  NO BALANCE CHANGE")
        print("=" * 70)
        print()
        print(f"   Initial USDC Balance: ${initial_balance_usdc:.2f}")
        print(f"   Final USDC Balance:   ${final_balance_usdc:.2f}")
        print(f"   Balance Change: $0.00")
        print()
        print("   ⚠️  No balance change detected")
        print("   Check transaction on Polygonscan for details")
        print()
    
    print("   ✅ Redemption transaction completed on blockchain")
    print("   ✅ Check Polygonscan for full transaction details")
    print()
    
except Exception as e:
    print(f"   ⚠️  Could not verify final balance: {e}")
    print()
    print("   The redemption transaction was confirmed on blockchain.")
    print("   Please check your wallet balance manually.")
    print(f"   Transaction: https://polygonscan.com/tx/{tx_hash.hex()}")
    print()

print()
print("=" * 70)
print("Definitive Redemption Complete")
print("=" * 70)
print()


