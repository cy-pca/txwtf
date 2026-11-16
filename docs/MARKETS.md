# TX.WTF Market System

## Overview

The TX.WTF market system provides a limit order book exchange for trading between any two currencies in the banking system. It supports:

- **Limit orders** - Orders with a specific price that rest in the order book until matched
- **Automatic order matching** - Orders are matched when prices cross
- **Escrow management** - Funds are held in escrow until orders are filled or cancelled
- **Trading fees** - Configurable fee percentage on each trade
- **Full audit trail** - All trades are logged in exchange logs

## Core Concepts

### Trading Pairs

A trading pair consists of two currencies:
- **Base currency** - The currency being bought/sold (e.g., BTC in BTC/USD)
- **Quote currency** - The currency used to price the base (e.g., USD in BTC/USD)

Prices are expressed as: `1 base = X quote`

For example, if BTC/USD price is 42,000, it means 1 BTC = 42,000 USD.

### Bids and Asks

The order book consists of two sides:

| Order Type | Description | Example |
|------------|-------------|---------|
| **Bid** | Offer to BUY base currency WITH quote currency | "I want to buy BTC, paying USD" |
| **Ask** | Offer to SELL base currency FOR quote currency | "I want to sell BTC, receiving USD" |

In the order book:
- **Bids** are sorted by price **descending** (highest bid first)
- **Asks** are sorted by price **ascending** (lowest ask first)

### The Spread

The **spread** is the difference between the best ask (lowest) and best bid (highest):

```
Best Ask:  $42,100  ← Lowest price someone will sell at
           ────────
           Spread: $100
           ────────  
Best Bid:  $42,000  ← Highest price someone will buy at
```

When a new order's price crosses the spread (bid >= ask), a trade executes.

## Order Types

### Limit Orders

A limit order specifies exactly what you're giving and what you want to receive:

```python
add_limit_order(
    account_id,              # Your bank account
    currency_symbol,         # Currency you're GIVING
    exchange_currency_symbol, # Currency you WANT
    amount,                  # Amount you're GIVING
    exchange_amount          # Amount you WANT to receive
)
```

**The price is implied by the ratio**: `price = amount / exchange_amount`

#### Creating a Bid (Buy Order)

To **buy 1 BTC at $42,000**:
- You're GIVING: 42,000 USD
- You WANT: 1 BTC

```python
await market.add_limit_order(
    account_id=my_account,
    currency_symbol="USD",      # Giving USD
    exchange_currency_symbol="BTC",  # Want BTC
    amount=Decimal("42000"),    # Giving 42,000 USD
    exchange_amount=Decimal("1")     # Want 1 BTC
)
```

#### Creating an Ask (Sell Order)

To **sell 1 BTC at $42,500**:
- You're GIVING: 1 BTC  
- You WANT: 42,500 USD

```python
await market.add_limit_order(
    account_id=my_account,
    currency_symbol="BTC",      # Giving BTC
    exchange_currency_symbol="USD",  # Want USD
    amount=Decimal("1"),        # Giving 1 BTC
    exchange_amount=Decimal("42500")  # Want 42,500 USD
)
```

### Market Orders (Simulated)

The system does not have a native "market order" type. However, you can simulate market orders by:

**To execute immediately as a buyer (take asks):**
```python
# Get the order book
order_book = await market.get_order_book("BTC", "USD")

# Get best ask price and add a small premium
best_ask = Decimal(order_book["asks"][0]["price"])
my_price = best_ask * Decimal("1.01")  # 1% above ask

# Create bid that will cross immediately
await market.add_limit_order(
    account_id=my_account,
    currency_symbol="USD",
    exchange_currency_symbol="BTC",
    amount=my_usd_amount,
    exchange_amount=my_usd_amount / my_price
)
```

**To execute immediately as a seller (take bids):**
```python
# Get best bid price and discount slightly
best_bid = Decimal(order_book["bids"][0]["price"])
my_price = best_bid * Decimal("0.99")  # 1% below bid

# Create ask that will cross immediately
await market.add_limit_order(
    account_id=my_account,
    currency_symbol="BTC",
    exchange_currency_symbol="USD",
    amount=my_btc_amount,
    exchange_amount=my_btc_amount * my_price
)
```

### Market Orders (Native API)

The system also provides a convenience API for market orders that handles the above logic automatically:

```python
# Buy $1000 worth of BTC at market price (up to 1% slippage)
result = await client.market.market_order(
    account_id=my_account,
    side="buy",
    base_symbol="BTC",
    quote_symbol="USD",
    amount=Decimal("1000"),
    slippage_percent=Decimal("1.0")
)

# Sell 0.5 BTC at market price (up to 2% slippage)
result = await client.market.market_order(
    account_id=my_account,
    side="sell",
    base_symbol="BTC",
    quote_symbol="USD",
    amount=Decimal("0.5"),
    slippage_percent=Decimal("2.0")
)
```

**Parameters:**
- `side`: `'buy'` to buy base currency, `'sell'` to sell base currency
- `base_symbol`: The currency being traded (e.g., `'BTC'`)
- `quote_symbol`: The pricing currency (e.g., `'USD'`)
- `amount`: 
  - For `'buy'`: Amount in **quote currency** to spend
  - For `'sell'`: Amount in **base currency** to sell
- `slippage_percent`: Maximum acceptable price deviation (default 1%)

**Response:**
```json
{
  "order_id": 123,
  "side": "buy",
  "base_symbol": "BTC",
  "quote_symbol": "USD",
  "requested_amount": "1000",
  "fill_amount": "0.02380952",
  "fill_percent": "100.0",
  "fully_filled": true,
  "price_limit": "42420",
  "order": {
    "id": 123,
    "amount": "1000",
    "exchange_amount": "0.02380952",
    "fill_amount": "0.02380952",
    "cancelled": false
  }
}
```

**Note:** If the market lacks sufficient liquidity, the order will return a `MarketNoLiquidity` error.

## Order Matching Engine

### How Matching Works

When a new order is placed, the matching engine:

1. **Checks for crossing orders** - Does any resting order have a compatible price?
2. **Matches at the resting order's price** - The order that was already in the book determines the fill price
3. **Fills as much as possible** - Partial fills are supported
4. **Removes filled orders** - Fully filled orders are removed from the book
5. **Resting remainder** - Unfilled portions rest in the order book

### Matching Criteria

An order crosses when:
- A bid (buy) has price >= the best ask (lowest sell)
- An ask (sell) has price <= the best bid (highest buy)

### Price-Time Priority

Orders are matched using price-time priority:
1. **Best price first** - Higher bids and lower asks get priority
2. **Earlier time first** - Among same-priced orders, older orders fill first

### Example Trade

```
ORDER BOOK (BTC/USD)
─────────────────────────────
Asks (Selling BTC):
  $42,100 - 0.5 BTC (Alice)
  $42,200 - 1.0 BTC (Bob)
  
Bids (Buying BTC):  
  $42,000 - 0.3 BTC (Carol)
  $41,900 - 0.5 BTC (Dave)
─────────────────────────────

New Order: Eve wants to BUY 0.7 BTC at $42,150

Result:
1. Eve's bid ($42,150) crosses Alice's ask ($42,100)
2. Trade executes at $42,100 (resting order's price)
3. Eve buys 0.5 BTC from Alice (Alice's order fully filled)
4. Eve's remaining 0.2 BTC bid rests at $42,150

NEW ORDER BOOK:
─────────────────────────────
Asks:
  $42,200 - 1.0 BTC (Bob)
  
Bids:  
  $42,150 - 0.2 BTC (Eve)  ← New resting bid
  $42,000 - 0.3 BTC (Carol)
  $41,900 - 0.5 BTC (Dave)
─────────────────────────────
```

## Escrow System

### How Escrow Works

When you place an order:

1. **Funds moved to escrow** - The amount you're giving is transferred to an escrow account
2. **Order created** - The order is recorded with a reference to the escrow account
3. **On fill** - Funds transfer from your escrow to the counterparty (minus fees)
4. **On cancel** - Remaining funds return from escrow to your account

Each user has a personal escrow account named `escrow_{username}`.

### Internal Escrow Operations

The matching engine uses a dedicated `__escrow__` system user for internal transfers between escrow accounts. This user has specific permissions:
- `BankAccountTransfer` - Transfer between any accounts
- `BankAccountsCreate` - Create system accounts
- `BankAccountBalance` - Check balances

This ensures proper authorization for all escrow operations while maintaining security.

## Trading Fees

A configurable fee is charged on each side of a trade:

```python
fee = Decimal("0.001")  # 0.1% fee

# On each trade:
from_fee = from_amount * fee
to_fee = to_amount * fee

# Buyer receives: to_amount - to_fee
# Seller receives: from_amount - from_fee
# Market account receives: from_fee + to_fee
```

Fees are collected in the `__market__` account.

## API Reference

### Create Limit Order

```http
POST /market/limit_order
```

**Request Body:**
```json
{
  "account_id": 123,
  "currency_symbol": "USD",
  "exchange_currency_symbol": "BTC",
  "amount": "42000",
  "exchange_amount": "1"
}
```

**Response:** `LimitOrder` object with fill status

### Create Market Order

```http
POST /market/market_order
```

**Request Body:**
```json
{
  "account_id": 123,
  "side": "buy",
  "base_symbol": "BTC",
  "quote_symbol": "USD",
  "amount": "1000",
  "slippage_percent": "1.0"
}
```

**Response:**
```json
{
  "order_id": 123,
  "side": "buy",
  "base_symbol": "BTC",
  "quote_symbol": "USD",
  "requested_amount": "1000",
  "fill_amount": "0.02380952",
  "fill_percent": "100.0",
  "fully_filled": true,
  "price_limit": "42420",
  "order": {...}
}
```

### Cancel Limit Order

```http
POST /market/limit_order/cancel
```

**Request Body:**
```json
{
  "order_id": 456
}
```

### Get Order Book

```http
GET /market/order_book?base_symbol=BTC&quote_symbol=USD&limit=50
```

**Response:**
```json
{
  "base": "BTC",
  "quote": "USD",
  "bids": [
    {"price": "42000", "amount": "0.5", "total": "21000", ...},
    ...
  ],
  "asks": [
    {"price": "42100", "amount": "1.0", "total": "42100", ...},
    ...
  ]
}
```

### Get Recent Trades

```http
GET /market/trades?base_symbol=BTC&quote_symbol=USD&limit=100
```

**Response:**
```json
[
  {
    "id": 789,
    "price": "42050",
    "amount": "0.5",
    "total": "21025",
    "side": "buy",
    "timestamp": "2026-01-25T12:34:56"
  },
  ...
]
```

### Get Last Price

```http
GET /market/last_price?symbol1=BTC&symbol2=USD
```

**Response:** `"42050"` or `null`

### Get Price Change

Get price change over a configurable time period with OHLC data.

```http
GET /market/price_change?base_symbol=BTC&quote_symbol=USD&hours=24
```

**Parameters:**
- `base_symbol` (required): Base currency symbol
- `quote_symbol` (required): Quote currency symbol
- `hours` (optional): Time period in hours (default: 24)

**Response:**
```json
{
  "current_price": "42500.00",
  "open_price": "42000.00",
  "high": "43200.00",
  "low": "41800.00",
  "change_percent": "1.19",
  "hours": 24,
  "base_symbol": "BTC",
  "quote_symbol": "USD"
}
```

### Get All Trades (Admin)

Paginated list of all exchange trades across the platform.

```http
GET /market/all_trades?limit=50&offset=0
```

**Parameters:**
- `limit` (optional): Number of trades per page (default: 50)
- `offset` (optional): Number of trades to skip (default: 0)

**Response:**
```json
{
  "entries": [
    {
      "id": 789,
      "from_currency": "BTC",
      "to_currency": "USD",
      "from_amount": "1.0",
      "to_amount": "42000.00",
      "from_fee": "0.001",
      "to_fee": "42.00",
      "exchange_rate": "42000.00",
      "timestamp": "2026-01-25T12:34:56"
    }
  ],
  "total_count": 1250,
  "limit": 50,
  "offset": 0
}
```

**Permission:** Requires `MarketExchangeLogGet` (admin).

### Get Candlesticks

Get OHLCV candlestick data for charting. Candlestick data is cached in the database for performance.

```http
GET /market/candlesticks?base_symbol=BTC&quote_symbol=USD&interval=1h&limit=100
```

**Parameters:**
- `base_symbol` (required): Base currency symbol
- `quote_symbol` (required): Quote currency symbol
- `interval` (optional): Candlestick interval - one of: `1m`, `5m`, `15m`, `30m`, `1h`, `4h`, `1d`, `1w` (default: `1h`)
- `limit` (optional): Maximum number of candles to return (default: 100)

**Response:**
```json
{
  "candles": [
    {
      "timestamp": "2026-01-25T12:00:00",
      "open": "42000.00",
      "high": "42500.00",
      "low": "41800.00",
      "close": "42300.00",
      "volume": "15.5",
      "quote_volume": "652650.00",
      "trade_count": 45
    }
  ],
  "interval": "1h",
  "interval_minutes": 60,
  "base_symbol": "BTC",
  "quote_symbol": "USD",
  "count": 100
}
```

**Candlestick Caching:**
The system maintains precomputed candlestick data in the database to avoid rebuilding candles from raw trade data on every request. When new trades occur, the cache is incrementally updated.

### Get 24-Hour Volume

Get trading volume for a pair over the last 24 hours.

```http
GET /market/volume_24h?base_symbol=BTC&quote_symbol=USD
```

**Response:**
```json
{
  "base_volume": "125.5",
  "quote_volume": "5273250.00",
  "base_symbol": "BTC",
  "quote_symbol": "USD"
}
```

### Get Trading Fee

Get the current trading fee percentage.

```http
GET /market/fee
```

**Response:**
```json
{
  "fee": "0.001",
  "fee_percent": "0.1"
}
```

### List User Orders

```http
GET /market/orders?account_id=123&currency_symbol=BTC
```

**Response:** Array of `LimitOrder` objects

### Get Trading Pairs

```http
GET /market/pairs
```

**Response:**
```json
[
  {"base": "BTC", "quote": "USD", "pair": "BTC/USD"},
  {"base": "BTC", "quote": "USDT", "pair": "BTC/USDT"},
  ...
]
```

## Python Client Examples

### Basic Trading Flow

```python
from txwtf.client import TxwtfClient
from decimal import Decimal

async def trading_example():
    client = TxwtfClient("http://localhost:8000")
    
    # Login
    login = await client.user.login("alice", "password123")
    client.set_token(login["access_token"])
    
    # Get your account
    account_id = await client.bank.account("alice")
    
    # Check balance
    usd_balance = await client.bank.balance(account_id, "USD")
    print(f"USD Balance: {usd_balance}")
    
    # View order book
    order_book = await client.market.order_book("BTC", "USD")
    print(f"Best Bid: {order_book['bids'][0]['price']}")
    print(f"Best Ask: {order_book['asks'][0]['price']}")
    
    # Place a limit buy order: Buy 0.1 BTC at $40,000
    order = await client.market.limit_order(
        account_id=account_id,
        currency_symbol="USD",           # Giving USD
        exchange_currency_symbol="BTC",  # Want BTC
        amount=Decimal("4000"),          # Spend 4,000 USD
        exchange_amount=Decimal("0.1")   # Get 0.1 BTC
    )
    print(f"Order placed: {order['id']}, filled: {order['fill_amount']}")
    
    # View your open orders
    orders = await client.market.list_orders(account_id)
    for o in orders:
        print(f"Order {o['id']}: {o['amount']} @ {o['price']}")
    
    # Cancel an order
    await client.market.cancel_limit_order(order['id'])
    
    await client.close()
```

### Viewing Trade History

```python
async def view_trades():
    client = TxwtfClient("http://localhost:8000")
    await client.user.login("alice", "password123")
    
    # Get recent trades for BTC/USD
    trades = await client.market.trades("BTC", "USD", limit=20)
    
    for trade in trades:
        print(f"{trade['timestamp']}: {trade['side'].upper()} "
              f"{trade['amount']} BTC @ ${trade['price']} = ${trade['total']}")
    
    await client.close()
```

### Market Analytics

```python
async def market_analytics():
    client = TxwtfClient("http://localhost:8000")
    login = await client.user.login("alice", "password123")
    client.set_token(login["access_token"])
    
    # Get 24-hour price change
    change = await client.market.price_change("BTC", "USD", hours=24)
    print(f"BTC/USD 24H Change: {change['change_percent']}%")
    print(f"Current: ${change['current_price']}, Open: ${change['open_price']}")
    print(f"High: ${change['high']}, Low: ${change['low']}")
    
    # Get 24-hour volume
    volume = await client.market.volume_24h("BTC", "USD")
    print(f"24H Volume: {volume['base_volume']} BTC (${volume['quote_volume']})")
    
    # Get trading fee
    fee = await client.market.fee()
    print(f"Trading Fee: {fee['fee_percent']}%")
    
    await client.close()
```

### Candlestick Data

```python
async def get_candles():
    client = TxwtfClient("http://localhost:8000")
    login = await client.user.login("alice", "password123")
    client.set_token(login["access_token"])
    
    # Get 1-hour candles
    result = await client.market.candlesticks("BTC", "USD", interval="1h", limit=100)
    
    print(f"Fetched {result['count']} candles at {result['interval']} interval")
    
    for candle in result['candles'][-5:]:  # Last 5 candles
        print(f"{candle['timestamp']}: O={candle['open']} H={candle['high']} "
              f"L={candle['low']} C={candle['close']} Vol={candle['volume']}")
    
    # Get daily candles
    daily = await client.market.candlesticks("BTC", "USD", interval="1d", limit=30)
    print(f"Fetched {daily['count']} daily candles")
    
    await client.close()
```

### All Trades (Admin)

```python
async def view_all_trades():
    """Admin-only: view all trades across the platform."""
    client = TxwtfClient("http://localhost:8000")
    login = await client.user.login("admin", "admin_password")
    client.set_token(login["access_token"])
    
    # Get paginated trade history
    result = await client.market.all_trades(limit=50, offset=0)
    
    print(f"Total trades: {result['total_count']}")
    print(f"Showing: {len(result['entries'])} trades")
    
    for trade in result['entries'][:5]:
        print(f"#{trade['id']}: {trade['from_amount']} {trade['from_currency']} -> "
              f"{trade['to_amount']} {trade['to_currency']} @ {trade['exchange_rate']}")
    
    await client.close()
```

## Permissions

Market operations require specific permissions:

| Permission | Description |
|------------|-------------|
| `MarketOrderCreateAsUser` | Create orders for your own accounts |
| `MarketOrderCreateAsGroup` | Create orders for users in your administered groups |
| `MarketOrderCreate` | Create orders for any account (admin) |
| `MarketOrderCancelAsUser` | Cancel your own orders |
| `MarketOrderCancelAsGroup` | Cancel orders for users in your groups |
| `MarketOrderCancel` | Cancel any order (admin) |
| `MarketOrderGetAsUser` | View your own orders |
| `MarketOrderGet` | View any orders (admin) |
| `MarketOrderBookGet` | View order book |
| `MarketLastPriceGet` | View last traded price |
| `MarketTradingPairsGet` | View available trading pairs |
| `MarketExchangeLogGetAsUser` | View trades involving your accounts |
| `MarketExchangeLogGet` | View all trades (admin) |

Default users (in the `user` permission group) have all the `*AsUser` permissions.

## Testing with `test-backend`

The `txwtf test-backend` command sets up a complete test environment with:
- Multiple users with currency balances
- Pre-populated order books
- Executed trades for chart data

```bash
txwtf test-backend \
    -n 128 \                    # 128 test users
    --num-orderbook-orders 1000 \  # ~1000 resting orders
    --num-trades 200 \          # ~200 trades per pair
    -p 8000                     # Port 8000
```

This creates realistic test data including:
- 6 currencies: USD, USDT, BTC, LTC, DOGE, XMR
- 11 trading pairs
- Clustered order book levels (realistic spread)
- Time-spaced trades (for candlestick charting)

## Mailbox Marketplace (MIAB)

Beyond the generic spot order book, txwtf hosts a specialised
peer-to-peer marketplace for premium MIAB email addresses. This
secondary market lets users **list** an address they own (e.g.
`vip@example.tx.wtf`) for sale and lets other users **bid** SCRIP
to purchase it. Trades transfer the underlying `EmailAddress` row
and its outstanding `QuotaContract` atomically, charging a
configurable platform fee.

### Listings vs Bids

| Side | Resource | Endpoint |
|------|----------|----------|
| Listing (ask) | `POST /mail/marketplace/listings` | Owner publishes a fixed-price ask in SCRIP |
| Bid | `POST /mail/marketplace/listings/{id}/bids` | Buyer offers SCRIP; first bid ≥ ask price auto-executes |
| Browse | `GET /mail/marketplace/listings` | Public list of open listings (paginated) |
| Cancel | `DELETE /mail/marketplace/listings/{id}` | Owner cancels their own listing |

### Settlement Flow

1. Owner creates a listing → `MailboxListing(status=OPEN)`.
2. Buyer places a bid → SCRIP is **reserved** from the buyer's
   account into the bank's escrow ledger.
3. If the bid price ≥ ask, the engine immediately:
   - Debits SCRIP from escrow to the seller (minus platform fee
     transferred to `__bank__`).
   - Reassigns `EmailAddress.user_id` and the linked
     `QuotaContract.user_id` to the buyer.
   - Marks the listing `SOLD` and emits
     `MAILBOX_SOLD` / `MAILBOX_PURCHASED` notifications to both
     parties.
4. The buyer inherits the existing daily-charge contract — the
   first day's billing is **not** prorated.

See [docs/EMAIL.md](EMAIL.md#mailbox-marketplace) for the
marketplace overview, including the platform-fee configuration knob
(`mailbox_marketplace / fee_percent`) and the PII handling for
transferred mailboxes.
