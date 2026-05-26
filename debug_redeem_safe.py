"""
Direct Gnosis Safe Execution Script for Polymarket Redemption
Bypasses ProxyFactory and directly calls Safe.execTransaction to execute CTF.redeemPositions
This matches successful on-chain patterns for 1-of-1 Gnosis Safe wallets
"""
import os
import sys
import time
from dotenv import load_dotenv
from web3 import Web3
from web3.middleware import ExtraDataToPOAMiddleware
from eth_account import Account

# Load environment variables
load_dotenv()

print("=" * 80)
print("GNOSIS SAFE DIRECT EXECUTION REDEMPTION")
print("Direct Safe.execTransaction Call (Bypassing ProxyFactory)")
print("=" * 80)
print()

# Setup Environment
PRIVATE_KEY = os.getenv("PRIVATE_KEY")
POLYGON_RPC_URL = os.getenv("POLYGON_RPC_URL", "https://polygon-rpc.com")
FUNDER_ADDRESS = os.getenv("FUNDER_ADDRESS")  # Gnosis Safe address
WALLET_ADDRESS = os.getenv("WALLET_ADDRESS")  # Owner/Signer address

if not PRIVATE_KEY:
    print("❌ ERROR: PRIVATE_KEY not found in .env file")
    sys.exit(1)

if not FUNDER_ADDRESS:
    print("❌ ERROR: FUNDER_ADDRESS not found in .env file")
    sys.exit(1)

if not WALLET_ADDRESS:
    print("❌ ERROR: WALLET_ADDRESS not found in .env file")
    sys.exit(1)

# Ensure private key starts with "0x"
if not PRIVATE_KEY.startswith("0x"):
    PRIVATE_KEY = "0x" + PRIVATE_KEY

# Constants (Checksummed)
NEG_RISK_ADAPTER = Web3.to_checksum_address("0xd91E80cF2E7be2e162c6513ceD06f1dD0dA35296")  # For collateral discovery
CTF_CONTRACT = Web3.to_checksum_address("0x4D97DCd97eC945f40cF65F87097ACe5EA0476045")  # TASK 2: Internal target
USDC_ADDRESS = Web3.to_checksum_address("0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174")  # For verification
FUNDER_ADDRESS = Web3.to_checksum_address(FUNDER_ADDRESS)
WALLET_ADDRESS = Web3.to_checksum_address(WALLET_ADDRESS)

print("Configuration:")
print(f"  FUNDER_ADDRESS (Gnosis Safe): {FUNDER_ADDRESS}")
print(f"  WALLET_ADDRESS (Owner/Signer): {WALLET_ADDRESS}")
print(f"  NEG_RISK_ADAPTER: {NEG_RISK_ADAPTER} (for collateral discovery)")
print(f"  CTF_CONTRACT: {CTF_CONTRACT} (internal target)")
print(f"  USDC_ADDRESS: {USDC_ADDRESS} (for verification)")
print()

# Connect to Polygon
print("Connecting to Polygon Mainnet...")
w3 = Web3(Web3.HTTPProvider(POLYGON_RPC_URL))
w3.middleware_onion.inject(ExtraDataToPOAMiddleware, layer=0)

if not w3.is_connected():
    print("❌ ERROR: Could not connect to Polygon Mainnet")
    sys.exit(1)

print(f"✅ Connected to Polygon Mainnet")
print(f"   Chain ID: {w3.eth.chain_id}")
print(f"   Latest Block: {w3.eth.block_number}")
print()

# Derive account from private key
account = Account.from_key(PRIVATE_KEY)
signer_address = account.address

if signer_address.lower() != WALLET_ADDRESS.lower():
    print(f"⚠️  WARNING: WALLET_ADDRESS from .env ({WALLET_ADDRESS}) doesn't match signer address ({signer_address})")
    print(f"   Using signer address: {signer_address}")
    WALLET_ADDRESS = signer_address

print(f"   Signer Address: {WALLET_ADDRESS}")
print()

# Get condition_id from command line argument
if len(sys.argv) < 2:
    print("❌ ERROR: Please provide condition_id as argument")
    print("   Usage: python debug_redeem_safe.py <condition_id>")
    print("   Example: python debug_redeem_safe.py 0x139c06aca0b6c3aed744abcb3a7339067e77ccc2a233cfb678498576c55213e7")
    sys.exit(1)

condition_id = sys.argv[1]
if not condition_id.startswith("0x"):
    condition_id = "0x" + condition_id

# Ensure condition_id is bytes32
if len(condition_id) != 66:  # 0x + 64 hex chars
    print(f"❌ ERROR: Invalid condition_id format. Expected 66 characters (0x + 64 hex), got {len(condition_id)}")
    sys.exit(1)

print(f"Condition ID: {condition_id}")
print()

# TASK 4: Check Safe's USDC balance BEFORE (Adapter unwraps to USDC)
print("Checking Safe's USDC balance BEFORE redemption...")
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

usdc_contract = w3.eth.contract(address=USDC_ADDRESS, abi=USDC_ABI)
decimals = usdc_contract.functions.decimals().call()

try:
    balance_before_raw = usdc_contract.functions.balanceOf(FUNDER_ADDRESS).call()
    balance_before = balance_before_raw / (10 ** decimals)
    print(f"Safe USDC Balance Before: ${balance_before:.2f}")
    print()
except Exception as e:
    print(f"⚠️  Could not fetch USDC balance before: {e}")
    balance_before = 0.0
    print()

# TASK 3: Step 1 - Check Resolution (Safety Switch)
print("=" * 80)
print("Step 1: Check Market Resolution (Safety Switch)")
print("=" * 80)
print()

# TASK 3: CTF Contract ABI for payoutDenominator check
CTF_CHECK_ABI = [
    {
        "constant": True,
        "inputs": [
            {"name": "conditionId", "type": "bytes32"}
        ],
        "name": "payoutDenominator",
        "outputs": [{"name": "", "type": "uint256"}],
        "type": "function"
    }
]

ctf_check_contract = w3.eth.contract(address=CTF_CONTRACT, abi=CTF_CHECK_ABI)

try:
    payout_denominator = ctf_check_contract.functions.payoutDenominator(condition_id).call()
    if payout_denominator == 0:
        print("[ERROR] Oracle has not reported yet. Market is not resolved. Wait 1-2 minutes.")
        sys.exit(1)
    print(f"✅ Market is resolved (payoutDenominator: {payout_denominator})")
    print()
except Exception as e:
    print(f"❌ ERROR: Failed to check market resolution: {e}")
    sys.exit(1)

# TASK 1 & 2: Step 2 - Encode the 'Inner' Call (CTF.redeemPositions with standard USDC)
print("=" * 80)
print("Step 2: Encoding Inner Call (CTF.redeemPositions)")
print("=" * 80)
print()

# TASK 2: CTF.redeemPositions ABI
CTF_REDEEM_ABI = [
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

ctf_redeem_contract = w3.eth.contract(address=CTF_CONTRACT, abi=CTF_REDEEM_ABI)

PARENT_COLLECTION_ID = "0x0000000000000000000000000000000000000000000000000000000000000000"
INDEX_SETS = [1, 2]

print(f"  CTF Contract: {CTF_CONTRACT}")
print(f"  Collateral Token: {USDC_ADDRESS} ⭐ (Standard USDC - Binary market)")
print(f"  Parent Collection ID: {PARENT_COLLECTION_ID}")
print(f"  Condition ID: {condition_id}")
print(f"  Index Sets: {INDEX_SETS} (1 = YES, 2 = NO)")
print()

try:
    inner_call_data = ctf_redeem_contract.functions.redeemPositions(
        USDC_ADDRESS,  # TASK 1: Standard USDC for Binary market
        PARENT_COLLECTION_ID,
        condition_id,
        INDEX_SETS
    ).encode_abi()
    print(f"✅ Inner call data encoded: {inner_call_data[:66]}...")
    print()
    # TASK 4: Safety Check - Debug logging
    print(f"DEBUG: Internal Data: {inner_call_data}")
    print()
except AttributeError:
    # Fallback for older web3.py versions
    inner_call_data = ctf_redeem_contract.encode_abi(
        'redeemPositions',
        [USDC_ADDRESS, PARENT_COLLECTION_ID, condition_id, INDEX_SETS]
    )
    print(f"✅ Inner call data encoded (fallback): {inner_call_data[:66]}...")
    print()
    # TASK 4: Safety Check - Debug logging
    print(f"DEBUG: Internal Data: {inner_call_data}")
    print()

# TASK: Step 2 - Encode the 'Outer' Call (Gnosis Safe execTransaction)
print("=" * 80)
print("Step 2: Encoding Outer Call (Safe.execTransaction)")
print("=" * 80)
print()

# Gnosis Safe execTransaction ABI
SAFE_EXEC_TXN_ABI = [
    {
        "constant": False,
        "inputs": [
            {"name": "to", "type": "address"},
            {"name": "value", "type": "uint256"},
            {"name": "data", "type": "bytes"},
            {"name": "operation", "type": "uint8"},
            {"name": "safeTxGas", "type": "uint256"},
            {"name": "baseGas", "type": "uint256"},
            {"name": "gasPrice", "type": "uint256"},
            {"name": "gasToken", "type": "address"},
            {"name": "refundReceiver", "type": "address"},
            {"name": "signatures", "type": "bytes"}
        ],
        "name": "execTransaction",
        "outputs": [{"name": "success", "type": "bool"}],
        "payable": False,
        "stateMutability": "nonpayable",
        "type": "function"
    }
]

safe_contract = w3.eth.contract(address=FUNDER_ADDRESS, abi=SAFE_EXEC_TXN_ABI)

# TASK 2: Build execTransaction parameters
ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"
OPERATION = 0  # Call (not delegatecall)
SAFE_TX_GAS = 300000  # TASK 5: Provide explicit gas for internal execution (300k for standard redemption)
BASE_GAS = 0
GAS_PRICE = 0

# TASK 3: Pre-validated signature format for 1-of-1 safes
# Format: 0x + owner_address (20 bytes, lowercased, no 0x) + padding + 01 (v value)
owner_address_clean = WALLET_ADDRESS[2:].lower()  # Remove 0x and lowercase
signatures = f"0x000000000000000000000000{owner_address_clean}000000000000000000000000000000000000000000000000000000000000000001"

print(f"  To (CTF Contract): {CTF_CONTRACT} ⭐ TASK 2: Internal target")
print(f"  Value: 0")
print(f"  Data (Inner Call - redeemPositions): {inner_call_data[:66]}...")
print(f"  Operation: {OPERATION} (Call)")
print(f"  Safe Tx Gas: {SAFE_TX_GAS} ⭐ TASK 2: Explicit gas for internal execution")
print(f"  Base Gas: {BASE_GAS}")
print(f"  Gas Price: {GAS_PRICE}")
print(f"  Gas Token: {ZERO_ADDRESS}")
print(f"  Refund Receiver: {ZERO_ADDRESS}")
print(f"  Signatures: {signatures[:66]}...")
print()

# TASK: Step 3 - Execution
print("=" * 80)
print("Step 3: Building and Sending Transaction")
print("=" * 80)
print()

# Get current gas price and boost by 50%
try:
    current_gas_price = w3.eth.gas_price
    boosted_gas_price = int(current_gas_price * 1.5)
    print(f"  Current Gas Price: {current_gas_price / 1e9:.2f} Gwei")
    print(f"  Boosted Gas Price: {boosted_gas_price / 1e9:.2f} Gwei (50% boost)")
    print()
except Exception as e:
    print(f"⚠️  Could not fetch gas price: {e}")
    boosted_gas_price = w3.to_wei(50, 'gwei')  # Fallback
    print(f"  Using fallback gas price: {boosted_gas_price / 1e9:.2f} Gwei")
    print()

# Build transaction directly on Safe contract
nonce = w3.eth.get_transaction_count(WALLET_ADDRESS)
print(f"  Nonce: {nonce}")

try:
    exec_txn = safe_contract.functions.execTransaction(
        CTF_CONTRACT,  # TASK 2: to (CTF Contract - internal target)
        0,  # value
        inner_call_data,  # data (the encoded redeemPositions call)
        OPERATION,  # operation (0 = Call)
        SAFE_TX_GAS,  # safeTxGas (400000 - explicit gas for internal execution)
        BASE_GAS,  # baseGas
        GAS_PRICE,  # gasPrice
        ZERO_ADDRESS,  # gasToken
        ZERO_ADDRESS,  # refundReceiver
        signatures  # signatures (pre-validated format)
    ).build_transaction({
        'from': WALLET_ADDRESS,
        'nonce': nonce,
        'gas': 500000,  # TASK 4: 500,000 gas
        'gasPrice': boosted_gas_price,
        'chainId': w3.eth.chain_id
    })
    print("✅ Transaction built successfully")
    print()
except Exception as e:
    print(f"❌ ERROR: Failed to build transaction: {e}")
    import traceback
    traceback.print_exc()
    sys.exit(1)

# Sign and send transaction
print("Signing and sending transaction...")
try:
    signed_txn = account.sign_transaction(exec_txn)
    tx_hash = w3.eth.send_raw_transaction(signed_txn.raw_transaction)
    tx_hash_hex = tx_hash.hex()
    print(f"✅ Transaction sent: {tx_hash_hex}")
    print(f"   View on PolygonScan: https://polygonscan.com/tx/{tx_hash_hex}")
    print()
except Exception as e:
    print(f"❌ ERROR: Failed to send transaction: {e}")
    import traceback
    traceback.print_exc()
    sys.exit(1)

# Wait for transaction receipt
print("Waiting for transaction confirmation...")
try:
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=120)
    print(f"✅ Transaction confirmed in block {receipt.blockNumber}")
    print()
except Exception as e:
    print(f"❌ ERROR: Transaction failed or timeout: {e}")
    sys.exit(1)

# Check transaction status
if receipt.status != 1:
    print(f"❌ Transaction failed (status: {receipt.status})")
    print(f"   Transaction: https://polygonscan.com/tx/{tx_hash_hex}")
    sys.exit(1)

# Log gas used
gas_used = receipt.gasUsed
print(f"⛽ Gas Used: {gas_used:,}")
if gas_used > 100000:
    print("✅ SUCCESS! Gas usage > 100,000 indicates actual redemption execution")
else:
    print("⚠️  WARNING: Gas usage <= 100,000 may indicate silent failure")
print()

# TASK 4: Check Safe's USDC balance AFTER (Adapter unwraps to USDC)
print("Checking Safe's USDC balance AFTER redemption...")
try:
    time.sleep(5)  # Wait a bit for balance to update
    balance_after_raw = usdc_contract.functions.balanceOf(FUNDER_ADDRESS).call()
    balance_after = balance_after_raw / (10 ** decimals)
    profit = balance_after - balance_before
    
    print(f"Safe USDC Balance After: ${balance_after:.2f}")
    print(f"Balance Change: ${profit:.2f}")
    print()
    
    if profit > 0:
        print("✅ SUCCESS! Redemption completed successfully!")
        print(f"   Profit: ${profit:.2f} USDC")
        print("   ⭐ NegRiskAdapter handled collateral unwrapping automatically!")
        print("   ⭐ Direct Safe.execTransaction worked!")
    elif profit == 0:
        print("⚠️  WARNING: Balance unchanged. Redemption may have failed or tokens were already redeemed.")
    else:
        print("⚠️  WARNING: Balance decreased. This is unexpected.")
        
except Exception as e:
    print(f"⚠️  Could not fetch USDC balance after: {e}")

print()
print("=" * 80)
print("Direct Safe Execution Complete")
print("=" * 80)

