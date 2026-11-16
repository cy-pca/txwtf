# TX.WTF Market Simulation

## Table of Contents

- [Overview](#overview)
- [Quick Start](#quick-start)
  - [Using test-backend Command](#using-test-backend-command)
  - [Persistent Database Workflow](#persistent-database-workflow)
  - [Command-Line Options](#command-line-options)
- [Docker Integration Testing](#docker-integration-testing)
  - [Quick Start with Docker](#quick-start-with-docker)
  - [Integration Script Options](#integration-script-options)
  - [Running Tests in Docker](#running-tests-in-docker)
- [Generating Data Separately](#generating-data-separately)
  - [generate-data Command](#generate-data-command)
  - [Common Data Generation Workflows](#common-data-generation-workflows)
- [Trading Agents](#trading-agents)
  - [Spawning with test-backend](#spawning-with-test-backend)
  - [Running Agents Separately](#running-agents-separately)
  - [Agent Strategies](#agent-strategies)
  - [test-agent Options](#test-agent-options)
- [CCXT Integration](#ccxt-integration)
  - [Supported Exchanges](#supported-exchanges)
  - [How It Works](#how-it-works)
  - [Single Exchange Mode](#single-exchange-mode)
  - [Multi-Exchange Mode](#multi-exchange-mode)
  - [API Keys (Optional)](#api-keys-optional)
- [Simulation Module API](#simulation-module-api)
  - [SimulationConfig](#simulationconfig)
  - [CurrencyConfig](#currencyconfig)
  - [TradingPairConfig](#tradingpairconfig)
  - [Running the Simulator](#running-the-simulator)
- [Backfill Mode](#backfill-mode)
  - [Purpose](#purpose)
  - [How It Works](#how-it-works-1)
  - [Natural Time Distribution](#natural-time-distribution)
  - [Production Safety](#production-safety)
- [Default Configuration](#default-configuration)
  - [Currencies](#currencies)
  - [Trading Pairs](#trading-pairs)
- [Simulation Steps](#simulation-steps)
- [Programmatic Usage](#programmatic-usage)
- [Testing](#testing)
- [Troubleshooting](#troubleshooting)

---

## Overview

The simulation module provides tools for generating realistic test data, including users, currencies, order books, and trade history. It's designed for:

- **Development testing** - Quickly populate a local environment with realistic data
- **Demo environments** - Create lifelike exchange activity for demonstrations
- **Candlestick chart testing** - Generate historical trade data for chart visualization
- **Load testing** - Create large datasets to test system performance
- **Real price simulation** - Fetch actual market prices from exchanges via CCXT

## Quick Start

### Using test-backend Command

The simplest way to run a simulation is with the `test-backend` command:

```bash
# Basic simulation with real-time timestamps (in-memory database)
txwtf test-backend

# With 24 hours of historical data for candlestick charts
txwtf test-backend --backfill

# With 7 days of historical data
txwtf test-backend --backfill --backfill-hours=168

# With trading agents for live activity
txwtf test-backend --backfill --spawn-agents --agent-count=16

# Spread 64 agents across 4 processes (16 agents each)
txwtf test-backend --backfill --spawn-agents --agent-count=64 --agent-processes=4

# Use real market prices from Binance
txwtf test-backend --ccxt --backfill

# Use a persistent database (data survives restart)
txwtf test-backend --persistent

# Reuse existing data (skip regeneration)
txwtf test-backend --persistent --skip-generate
```

### Persistent Database Workflow

For faster development, pre-generate your data once and reuse it:

```bash
# Step 1: Generate data to a file (includes backfill by default)
txwtf generate-data

# Step 2: Start server with existing data (instant startup)
txwtf test-backend --persistent --skip-generate

# Generate with real prices and 7 days of history
txwtf generate-data --ccxt --backfill-hours=168

# Generate more data for load testing
txwtf generate-data --num-users=500 --num-trades=1000 --db-file=load-test.db
```

### Command-Line Options

#### test-backend Options

| Option | Default | Description |
|--------|---------|-------------|
| `--persistent / --no-persistent` | disabled | Use persistent SQLite file instead of in-memory |
| `--db-file` | txwtf-data.db | Database filename when using `--persistent` |
| `--skip-generate / --no-skip-generate` | disabled | Skip data generation, use existing data |
| `--num-users` | 128 | Number of random test users to create |
| `--num-orderbook-orders` | 1000 | Approximate number of resting orders |
| `--num-trades` | 200 | Trades per trading pair |
| `--backfill / --no-backfill` | disabled | Enable historical timestamp generation |
| `--backfill-hours` | 24.0 | Hours of historical data to generate |
| `--spawn-agents / --no-spawn-agents` | disabled | Start trading agents after setup |
| `--agent-count` | 4 | Number of trading agents to spawn |
| `--agent-processes` | 1 | Number of processes to spread agents across |
| `--ccxt / --no-ccxt` | disabled | Fetch real prices from exchanges |
| `--ccxt-exchange` | binance | Exchange(s) to fetch prices from (can specify multiple) |
| `--ccxt-api-key` | - | API key for single exchange (env: CCXT_API_KEY) |
| `--ccxt-api-secret` | - | API secret for single exchange (env: CCXT_API_SECRET) |
| `--redis-url` | - | Redis URL for registry and events (env: TXWTF_REDIS_URL) |

## Docker Integration Testing

For production-like testing, use the integration test script which launches
a complete environment with PostgreSQL, Redis, and the backend in Docker containers.

### Quick Start with Docker

```bash
# Basic backend with PostgreSQL and Redis
./scripts/integration-test.sh

# With historical data for charts
./scripts/integration-test.sh --backfill

# With trading agents for live activity
./scripts/integration-test.sh --backfill --spawn-agents --agent-count=16

# Full simulation with real prices
./scripts/integration-test.sh --ccxt --ccxt-exchange=coinbase --backfill --spawn-agents

# Stop all services
./scripts/integration-test.sh --down

# Full cleanup (remove volumes)
./scripts/integration-test.sh --cleanup
```

### Docker Group Permissions

If you've just been added to the `docker` group but haven't logged out/in yet,
use `sg` to run commands with docker group permissions:

```bash
# Run with docker group permissions
sg docker -c "./scripts/integration-test.sh --backfill"

# With more options
sg docker -c "./scripts/integration-test.sh --backfill --spawn-agents --agent-count=16"

# Or start a shell with docker group access
sg docker
./scripts/integration-test.sh --backfill
```

### Integration Script Options

| Option | Description |
|--------|-------------|
| `--help, -h` | Show help message |
| `--down` | Stop all services |
| `--cleanup` | Stop services and remove volumes |
| `--build` | Force rebuild of backend image |
| `--logs [SERVICE]` | Show logs (optionally for specific service) |
| `--status` | Show service status |
| `--shell` | Start a shell in the backend container |
| `--test [ARGS]` | Run pytest with optional arguments |

All `test-backend` options are passed through to the container.

### Running Tests in Docker

```bash
# Run all tests
./scripts/integration-test.sh --test

# Run specific test file
./scripts/integration-test.sh --test tests/test_registry.py -v

# Run with coverage
./scripts/integration-test.sh --test tests/ --cov=txwtf --cov-report=html

# Interactive debugging
./scripts/integration-test.sh --shell
# Then inside container:
pytest tests/test_registry.py -v --pdb
```

### Docker Services

The integration environment includes:

| Service | Port | Description |
|---------|------|-------------|
| `postgres` | 5433 | PostgreSQL 16 database |
| `redis` | 6380 | Valkey 9 (Redis protocol) for registry/events |
| `backend` | 8087 | TX.WTF backend API (mapped from container port 8086) |

#### generate-data Options

| Option | Default | Description |
|--------|---------|-------------|
| `--db-file` | txwtf-data.db | Output database filename |
| `--force / --no-force` | disabled | Overwrite existing database file |
| `--num-users` | 128 | Number of random test users to create |
| `--num-orderbook-orders` | 1000 | Approximate number of resting orders |
| `--num-trades` | 200 | Trades per trading pair |
| `--backfill / --no-backfill` | enabled | Enable historical timestamp generation |
| `--backfill-hours` | 24.0 | Hours of historical data to generate |
| `--ccxt / --no-ccxt` | disabled | Fetch real prices from exchanges |
| `--ccxt-exchange` | binance | Exchange(s) to fetch prices from (can specify multiple) |
| `--ccxt-api-key` | - | API key for single exchange (env: CCXT_API_KEY) |
| `--ccxt-api-secret` | - | API secret for single exchange (env: CCXT_API_SECRET) |

## Generating Data Separately

The `generate-data` command creates a pre-populated SQLite database file without
starting a server. This is useful for:

- **Faster iteration** - Generate once, run many times
- **CI/CD pipelines** - Create reproducible test datasets
- **Demo preparation** - Build realistic data before a presentation
- **Large datasets** - Generate data that takes a while without blocking server startup

### generate-data Command

```bash
# Basic usage - creates txwtf-data.db with default settings
txwtf generate-data

# Generate with real market prices from multiple exchanges
txwtf generate-data --ccxt --ccxt-exchange=coinbase --ccxt-exchange=kraken

# Generate a week of historical data with custom sizing
txwtf generate-data --backfill-hours=168 --num-users=100 --num-trades=500

# Overwrite an existing database
txwtf generate-data --force

# Generate to a custom filename for load testing
txwtf generate-data --db-file=load-test.db --num-users=1000 --num-trades=5000
```

### Common Data Generation Workflows

**Development Workflow:**
```bash
# Step 1: Generate data once (this can take a while)
txwtf generate-data --ccxt --ccxt-exchange=coinbase --backfill-hours=168

# Step 2: Start server instantly with pre-generated data
txwtf test-backend --persistent --skip-generate

# Step 3: When you want fresh data, just regenerate
txwtf generate-data --force --ccxt --ccxt-exchange=coinbase
```

**Demo Preparation:**
```bash
# Create a database with realistic data and real prices
txwtf generate-data \
    --ccxt \
    --ccxt-exchange=coinbase \
    --ccxt-exchange=binance \
    --num-users=50 \
    --num-trades=2000 \
    --num-orderbook-orders=5000 \
    --backfill-hours=720 \
    --db-file=demo-data.db

# Later, run the demo with this data
txwtf test-backend --persistent --db-file=demo-data.db --skip-generate
```

**CI Test Data:**
```bash
# Generate deterministic test data (no CCXT for reproducibility)
txwtf generate-data --num-users=20 --num-trades=100 --db-file=ci-test.db
```

## Trading Agents

Trading agents are autonomous bots that simulate market activity by placing
orders and executing trades. They're useful for:

- **Realistic demos** - Show live trading activity
- **Load testing** - Simulate many concurrent users
- **Algorithm testing** - Observe how strategies interact

### Spawning with test-backend

The simplest way to run agents is with the `--spawn-agents` flag:

```bash
# Start 8 trading agents with the server
txwtf test-backend --backfill --spawn-agents --agent-count=8

# Spread 64 agents across 4 processes
txwtf test-backend --spawn-agents --agent-count=64 --agent-processes=4

# Customize agent timing
txwtf test-backend --spawn-agents --agent-interval=5.0 --agent-startup-delay=10
```

### Running Agents Separately

You can also run agents independently using `test-agent`. This is useful when:

- You want to add agents to an already-running server
- You want more control over agent lifecycle
- You're running the server and agents on different machines
- You want to test agent behavior without regenerating data

```bash
# Start the backend first (in one terminal)
txwtf test-backend --persistent --skip-generate

# Then start agents separately (in another terminal)
txwtf test-agent --num-agents=8

# Connect to a remote backend
txwtf test-agent --host=192.168.1.100 --port=8086 --num-agents=4

# Run agents for a specific duration (in seconds)
txwtf test-agent --num-agents=4 --duration=300

# Slower trading for easier observation
txwtf test-agent --num-agents=2 --trade-interval=10.0

# Use a different password (must match what was used in simulation)
txwtf test-agent --password="MyTestPassword123$"
```

### Agent Strategies

Each agent is assigned one of several trading strategies:

| Strategy | Description |
|----------|-------------|
| `MOMENTUM` | Trend-following; buys rising assets, sells falling ones |
| `MEAN_REVERSION` | Buys dips below moving average, sells rallies above |
| `MARKET_MAKER` | Provides liquidity by placing orders on both sides |
| `VALUE` | Waits for significant discounts, sells at profit targets |
| `ACCUMULATOR` | Dollar-cost averages into positions over time |

### test-agent Options

| Option | Default | Description |
|--------|---------|-------------|
| `--host / -h` | localhost | Backend host to connect to (env: TXWTF_BACKEND_HOSTNAME) |
| `--port / -p` | 8086 | Backend port (env: TXWTF_BACKEND_PORT) |
| `--num-agents / -n` | 4 | Number of trading agents to run |
| `--password` | ***REMOVED*** | Password for test users |
| `--trade-interval` | 2.0 | Base interval between trades in seconds |
| `--duration` | 0 | Duration to run in seconds (0 = run forever) |
| `--max-retries` | 5 | Max retries on API error before giving up (0 = infinite) |
| `--retry-delay` | 2.0 | Delay between retries in seconds |
| `--exit-on-error / --no-exit-on-error` | disabled | Exit on API error instead of retrying |

## CCXT Integration

The simulation can fetch real market data from cryptocurrency exchanges using [CCXT](https://github.com/ccxt/ccxt):

```bash
# Use Binance prices (default)
txwtf test-backend --ccxt --backfill

# Use Coinbase
txwtf test-backend --ccxt --ccxt-exchange=coinbase --backfill

# Use Kraken
txwtf test-backend --ccxt --ccxt-exchange=kraken --backfill
```

### Supported Exchanges

CCXT supports 100+ exchanges. Common ones include:
- `binance` - Binance (default, uses USDT pairs)
- `coinbase` - Coinbase Pro (uses USD pairs)
- `kraken` - Kraken (uses USD pairs)
- `bitfinex` - Bitfinex
- `kucoin` - KuCoin (uses USDT pairs)
- `okx` - OKX (uses USDT pairs)

### How It Works

When CCXT is enabled:
1. The simulator fetches current prices for all trading pairs
2. Prices are updated to match real market rates
3. Small perturbation (±2% by default) is applied to avoid exact replication
4. Order book spreads and trade sizes use the real price as a baseline

### Single Exchange Mode

For basic usage with a single exchange:

```bash
# Using environment variables (recommended)
export CCXT_API_KEY="your-api-key"
export CCXT_API_SECRET="your-api-secret"
txwtf test-backend --ccxt --ccxt-exchange coinbase --backfill

# Or via command line
txwtf test-backend --ccxt --ccxt-exchange binance \
    --ccxt-api-key "your-key" --ccxt-api-secret "your-secret"
```

### Multi-Exchange Mode

You can specify multiple exchanges to fetch data from. The simulator will try
exchanges in order for each trading pair, using the first one that has the pair:

```bash
# Try coinbase first, fall back to kraken, then binance
txwtf test-backend --ccxt \
    --ccxt-exchange coinbase \
    --ccxt-exchange kraken \
    --ccxt-exchange binance
```

For multi-exchange mode, use exchange-specific environment variables:

```bash
export CCXT_API_KEY_COINBASE="your-coinbase-key"
export CCXT_API_SECRET_COINBASE="your-coinbase-secret"
export CCXT_API_KEY_KRAKEN="your-kraken-key"  
export CCXT_API_SECRET_KRAKEN="your-kraken-secret"

txwtf generate-data --ccxt \
    --ccxt-exchange coinbase \
    --ccxt-exchange kraken
```

### API Keys (Optional)

Most public data doesn't require API keys, but some exchanges have rate limits
or require authentication for certain endpoints.

**Single exchange credentials:**
- `CCXT_API_KEY` - API key (or `--ccxt-api-key`)
- `CCXT_API_SECRET` - API secret (or `--ccxt-api-secret`)

**Per-exchange credentials (for multi-exchange):**
- `CCXT_API_KEY_{EXCHANGE}` - e.g., `CCXT_API_KEY_COINBASE`
- `CCXT_API_SECRET_{EXCHANGE}` - e.g., `CCXT_API_SECRET_COINBASE`

## Simulation Module API

### SimulationConfig

Configure the simulation parameters:

```python
from decimal import Decimal
from txwtf.simulation import Simulator, SimulationConfig

config = SimulationConfig(
    test_password="***REMOVED***",    # Password for all test users
    market_fee=Decimal("0.001"),         # 0.1% trading fee
    num_users=50,                        # Create 50 random users
    num_orderbook_orders=500,            # 500 resting orders
    num_trades=100,                      # 100 trades per pair
    backfill_enabled=True,               # Enable historical timestamps
    backfill_duration=86400.0,           # 24 hours in seconds
    ccxt_enabled=True,                   # Use real market prices
    ccxt_exchange="binance",             # Single exchange (legacy)
    ccxt_exchanges=["coinbase", "kraken"],  # Multiple exchanges (preferred)
)
```

### CurrencyConfig

Define custom currencies:

```python
from txwtf.simulation import CurrencyConfig

currencies = [
    CurrencyConfig(
        symbol="GOLD",
        description="Gold Token",
        max_issuance=Decimal("1000000"),
        distribution_pct=Decimal("0.5"),   # Distribute 50% to users
        dist_decimals=4,                    # Rounding precision
        display_precision=4,                # UI display precision
    ),
    CurrencyConfig(
        symbol="SILVER",
        description="Silver Token",
        max_issuance=Decimal("100000000"),
        distribution_pct=Decimal("0.6"),
        dist_decimals=2,
        display_precision=2,
    ),
]

config = SimulationConfig(currencies=currencies)
```

### TradingPairConfig

Define trading pairs:

```python
from txwtf.simulation import TradingPairConfig

pairs = [
    TradingPairConfig(
        base_currency="GOLD",
        quote_currency="USD",
        base_price=Decimal("2000"),        # 1 GOLD = 2000 USD
        price_variance_pct=Decimal("0.05"), # 5% price variance
    ),
    TradingPairConfig(
        base_currency="SILVER",
        quote_currency="USD",
        base_price=Decimal("25"),
        price_variance_pct=Decimal("0.08"),
    ),
]

config = SimulationConfig(trading_pairs=pairs)
```

### Running the Simulator

```python
from txwtf.simulation import Simulator, SimulationConfig

async def run_simulation(engine):
    config = SimulationConfig(
        num_users=20,
        num_trades=50,
        backfill_enabled=True,
        backfill_duration=3600 * 12,  # 12 hours
    )
    
    simulator = Simulator(config)
    await simulator.run(engine)
    
    # Access results
    print(f"Created {len(simulator.created_users)} users")
    print(f"Created {simulator.orders_created} orders")
    print(f"Executed {simulator.trades_executed} trades")
    print(f"Created {simulator.offers_created} loan offers")
    print(f"Created {simulator.loans_created} active loans")
```

## Backfill Mode

### Purpose

Backfill mode generates trades with historical timestamps instead of the current time. This is essential for:

1. **Candlestick charts** - Charts need historical data to display meaningful patterns
2. **Technical indicators** - Moving averages, RSI, etc. require price history
3. **Demo realism** - Shows a functioning market with trading history

### How It Works

When backfill is enabled:

1. The simulator calculates how many trades will be executed
2. It generates timestamps distributed naturally over the backfill duration
3. Each trade is logged with its assigned historical timestamp
4. The result is a realistic-looking trade history

### Natural Time Distribution

Timestamps are **not** evenly spaced. Real markets have:

- **Activity clusters** - Bursts of trading around news events or market opens
- **Quiet periods** - Low activity during off-hours
- **Random variation** - No perfectly predictable patterns

The `generate_natural_timestamps()` function creates this distribution:

```python
from txwtf.simulation import generate_natural_timestamps
from datetime import datetime, timezone

# Generate 100 timestamps over 24 hours
timestamps = generate_natural_timestamps(
    count=100,
    end_time=datetime.now(timezone.utc),
    duration_seconds=86400.0,
)

# Timestamps are sorted oldest to newest
print(f"First trade: {timestamps[0]}")
print(f"Last trade: {timestamps[-1]}")
```

The algorithm:
- **30% of timestamps** are clustered in random bursts
- **70% of timestamps** follow a beta distribution (more activity in the middle)
- **All timestamps** receive small random jitter

### Production Safety

**IMPORTANT**: Backfill mode only affects simulation data generation. It has no impact on production trading:

1. The `Market._backfill_timestamp` attribute defaults to `None`
2. When `None`, exchanges use the database's `NOW()` function
3. The attribute is only set during simulation via `Simulator`
4. Normal API trade execution never touches this attribute

```python
# Normal production code path - always uses real-time
market = Market(bank, fee)
await market.add_limit_order(...)  # Timestamp = NOW()

# Simulation code path - uses backfill timestamp
market = Market(bank, fee)
market.set_backfill_timestamp(historical_datetime)
await market.add_limit_order(...)  # Timestamp = historical_datetime
```

## Default Configuration

### Currencies

| Symbol | Description | Max Issuance | Distribution % | Precision |
|--------|-------------|--------------|----------------|-----------|
| USD | US Dollar | 100,000,000 | 50% | 2 |
| USDT | Tether | 100,000,000 | 50% | 2 |
| BTC | Bitcoin | 21,000,000 | 30% | 8 |
| LTC | Litecoin | 84,000,000 | 40% | 8 |
| DOGE | Dogecoin | 100,000,000,000 | 30% | 4 |
| XMR | Monero | 18,400,000 | 35% | 12 |

### Trading Pairs

| Pair | Base Price | Variance |
|------|------------|----------|
| BTC/USD | $42,000 | 5% |
| BTC/USDT | $42,000 | 5% |
| LTC/USD | $75 | 8% |
| LTC/USDT | $75 | 8% |
| LTC/BTC | 0.00178 | 6% |
| DOGE/USD | $0.08 | 10% |
| DOGE/USDT | $0.08 | 10% |
| XMR/USD | $165 | 7% |
| XMR/USDT | $165 | 7% |
| XMR/BTC | 0.00393 | 6% |
| USDT/USD | $1.00 | 0.5% |

## Simulation Steps

The `Simulator.run()` method executes these steps in order:

1. **Setup Permissions** - Add market and loan permissions to default group
2. **Create Users** - Create root admin + random test users
3. **Create Currencies** - Register all configured currencies
4. **Distribute Currencies** - Randomly distribute to all users
5. **Populate Order Book** - Create resting bid/ask orders
6. **Execute Trades** - Create crossing orders to generate trade history
7. **Create Loans** - Generate loan offers and acceptances

### Order Book Population

Orders are created with:
- **Price clustering** - Multiple orders at similar price levels
- **Bid/Ask balance** - Approximately equal bids and asks
- **Realistic spreads** - 0.5% to 2.5% away from mid-price
- **Small variations** - ±0.2% random price jitter

### Trade Execution

Trades are executed by:
1. Selecting two random users
2. Checking the order book for best bid/ask
3. Creating a crossing order (bid above best ask, or ask below best bid)
4. The matching engine fills the order, creating exchange log entries

## Integration with Trading Agents

After simulation completes, you can spawn trading agents for live activity.

**With test-backend:**
```bash
txwtf test-backend --backfill --spawn-agents --agent-count=8
```

**Separately (on a running server):**
```bash
txwtf test-agent --num-agents=8
```

Both methods:
1. Login as random test users from the simulation
2. Apply different trading strategies
3. Trade continuously until stopped

See the [Trading Agents](#trading-agents) section above for more details on
agent strategies, options, and workflows.

## Programmatic Usage

### Custom Simulation

```python
import asyncio
from decimal import Decimal
from txwtf.simulation import (
    Simulator, SimulationConfig,
    CurrencyConfig, TradingPairConfig
)
from txwtf.api import create_app

async def main():
    # Create custom configuration
    config = SimulationConfig(
        test_password="MyTestPass123$",
        num_users=10,
        num_orderbook_orders=100,
        num_trades=50,
        currencies=[
            CurrencyConfig("GOLD", "Gold", Decimal("1000000"), Decimal("0.5"), 4, 4),
            CurrencyConfig("USD", "US Dollar", Decimal("100000000"), Decimal("0.5"), 2, 2),
        ],
        trading_pairs=[
            TradingPairConfig("GOLD", "USD", Decimal("2000"), Decimal("0.05")),
        ],
        backfill_enabled=True,
        backfill_duration=7200.0,  # 2 hours
    )
    
    # Create app and run simulation
    app = create_app(
        db_url="sqlite+aiosqlite:///./test.db",
        on_startup=lambda engine: Simulator(config).run(engine)
    )
    
    # Start server...

asyncio.run(main())
```

### Partial Simulation

You can run individual simulation steps:

```python
simulator = Simulator(config)

# Run only specific steps
await simulator.setup_permissions(engine)
await simulator.create_users(engine)
await simulator.create_currencies(engine)
await simulator.distribute_currencies(engine)

# Skip order book and trades if not needed
# await simulator.populate_order_book(engine)
# await simulator.execute_trades(engine)
```

## Testing

Run simulation module tests:

```bash
pytest tests/test_simulation.py -v
```

Key test cases:
- Timestamp generation count and ordering
- Natural (non-uniform) timestamp distribution
- Configuration defaults and customization
- Simulator initialization

## Troubleshooting

### No Trades Executing

- **Cause**: Users don't have sufficient balance in the currencies being traded
- **Solution**: Increase `distribution_pct` for currencies, or reduce `num_trades`

### Order Book Empty

- **Cause**: Orders are immediately matching and filling
- **Solution**: Increase spread in trading pair configuration

### Backfill Not Working

- **Cause**: `backfill_enabled=False` or `backfill_duration=0`
- **Solution**: Ensure both are set correctly:
  ```python
  config = SimulationConfig(
      backfill_enabled=True,
      backfill_duration=86400.0,  # Must be > 0
  )
  ```

### Charts Show No Data

- **Cause**: Trades haven't been executed, or time range doesn't match
- **Solution**: 
  1. Verify trades executed: check `simulator.trades_executed`
  2. Adjust chart time range to match backfill duration
  3. Ensure `--backfill` flag was used
