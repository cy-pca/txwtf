"""
Simulation module for generating test data and backfilling market history.

This module provides tools for:
- Creating test users with known passwords
- Setting up currencies and trading pairs
- Generating realistic order book data
- Executing simulated trades with optional time backfilling
- Creating loan offers and acceptances
- Optionally using real market data from CCXT exchanges

The simulation can be run in two modes:
1. Real-time mode: Trades are timestamped with current time (default)
2. Backfill mode: Trades are distributed over a historical time period
   with natural (non-uniform) spacing to create realistic candlestick charts

CCXT integration allows:
- Fetching real historical price data from exchanges
- Using perturbed real prices for more realistic simulations
- Fetching real orderbook spreads for realistic order placement

IMPORTANT: Backfill mode is ONLY for simulation/testing. Production trade
execution always uses real-time timestamps through the normal code path.
"""

import asyncio
import logging
import random
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Dict, List, Optional, Tuple, TYPE_CHECKING

from txwtf.core import (
    gen_user,
    register_user,
    add_group_permission,
    _get_group_permissions,
)
from txwtf.core.bank import Bank
from txwtf.core.codes import PermissionCode
from txwtf.core.db import get_session, SYSTEM_USER_ID
from txwtf.core.mkt import Market

if TYPE_CHECKING:
    from txwtf.simulation.ccxt_provider import CCXTConfig, CCXTProvider

logger = logging.getLogger(__name__)


@dataclass
class CurrencyConfig:
    """Configuration for a currency in the simulation."""

    symbol: str
    description: str
    max_issuance: Decimal
    distribution_pct: Decimal
    dist_decimals: int
    display_precision: int


@dataclass
class TradingPairConfig:
    """Configuration for a trading pair in the simulation."""

    base_currency: str
    quote_currency: str
    base_price: Decimal
    price_variance_pct: Decimal


@dataclass
class SimulationConfig:
    """
    Configuration for the entire simulation.

    Attributes:
        test_password: Password for all generated test users
        market_fee: Fee percentage for market trades (e.g., 0.001 = 0.1%)
        num_users: Number of random users to create (plus root user)
        num_orderbook_orders: Total number of resting orders to create
        num_trades: Approximate number of trades per trading pair
        currencies: List of currency configurations
        trading_pairs: List of trading pair configurations
        backfill_enabled: Whether to distribute trades over historical time
        backfill_duration: How far back in time to spread trades (in seconds)
    """

    test_password: str = "***REMOVED***"
    market_fee: Decimal = field(default_factory=lambda: Decimal("0.001"))
    num_users: int = 8
    num_orderbook_orders: int = 100
    num_trades: int = 200

    currencies: List[CurrencyConfig] = field(
        default_factory=lambda: [
            CurrencyConfig(
                "USD", "US Dollar", Decimal("100000000"), Decimal("0.5"), 2, 2
            ),
            CurrencyConfig(
                "USDT", "Tether", Decimal("100000000"), Decimal("0.5"), 2, 2
            ),
            CurrencyConfig("BTC", "Bitcoin", Decimal("21000000"), Decimal("0.3"), 8, 8),
            CurrencyConfig(
                "LTC", "Litecoin", Decimal("84000000"), Decimal("0.4"), 8, 8
            ),
            CurrencyConfig(
                "DOGE", "Dogecoin", Decimal("100000000000"), Decimal("0.3"), 2, 4
            ),
            CurrencyConfig(
                "XMR", "Monero", Decimal("18400000"), Decimal("0.35"), 8, 12
            ),
        ]
    )

    trading_pairs: List[TradingPairConfig] = field(
        default_factory=lambda: [
            TradingPairConfig("BTC", "USD", Decimal("42000"), Decimal("0.05")),
            TradingPairConfig("BTC", "USDT", Decimal("42000"), Decimal("0.05")),
            TradingPairConfig("LTC", "USD", Decimal("75"), Decimal("0.08")),
            TradingPairConfig("LTC", "USDT", Decimal("75"), Decimal("0.08")),
            TradingPairConfig("LTC", "BTC", Decimal("0.00178"), Decimal("0.06")),
            TradingPairConfig("DOGE", "USD", Decimal("0.08"), Decimal("0.10")),
            TradingPairConfig("DOGE", "USDT", Decimal("0.08"), Decimal("0.10")),
            TradingPairConfig("XMR", "USD", Decimal("165"), Decimal("0.07")),
            TradingPairConfig("XMR", "USDT", Decimal("165"), Decimal("0.07")),
            TradingPairConfig("XMR", "BTC", Decimal("0.00393"), Decimal("0.06")),
            TradingPairConfig("USDT", "USD", Decimal("1.0"), Decimal("0.005")),
        ]
    )

    # Backfill configuration
    backfill_enabled: bool = False
    backfill_duration: float = 86400.0  # 24 hours in seconds

    # CCXT configuration for real market data
    ccxt_enabled: bool = False
    # Support both single exchange (legacy) and multiple exchanges
    ccxt_exchange: str = "binance"  # Legacy single exchange
    ccxt_exchanges: List[str] = field(
        default_factory=list
    )  # Multiple exchanges (preferred)
    ccxt_api_key: Optional[str] = None  # Legacy single API key
    ccxt_api_secret: Optional[str] = None  # Legacy single API secret
    # Per-exchange credentials: {"binance": {"api_key": "...", "api_secret": "..."}}
    ccxt_credentials: Dict[str, Dict[str, str]] = field(default_factory=dict)
    ccxt_sandbox: bool = False
    ccxt_price_perturbation: float = 0.02  # ±2% price variation

    # Social posts configuration
    social_enabled: bool = True  # Whether to generate social posts
    num_posts: int = 50  # Number of posts to generate initially
    posts_with_attachments_pct: float = 0.2  # Percentage of posts with attachments
    posts_with_replies_pct: float = 0.3  # Percentage of posts that get replies
    num_replies_per_post: int = 3  # Average number of replies per replied-to post


def generate_natural_timestamps(
    count: int,
    end_time: Optional[datetime] = None,
    duration_seconds: float = 86400.0,
) -> List[datetime]:
    """
    Generate timestamps with natural (non-uniform) distribution.

    This creates timestamps that look like real market activity:
    - Clustered bursts of activity (like market opens, news events)
    - Quiet periods with sparse trades
    - No perfectly even spacing

    Args:
        count: Number of timestamps to generate
        end_time: The end time (most recent). Defaults to now.
        duration_seconds: How far back in time to spread (in seconds)

    Returns:
        List of datetime objects sorted oldest to newest
    """
    if count <= 0:
        return []

    if end_time is None:
        end_time = datetime.now(timezone.utc)

    start_time = end_time - timedelta(seconds=duration_seconds)

    if count == 1:
        return [end_time]

    # Generate non-uniform distribution using multiple techniques
    timestamps: List[float] = []

    # 1. Generate activity clusters (30% of timestamps)
    num_clusters = max(1, count // 10)  # About 10 trades per cluster
    cluster_count = int(count * 0.3)

    for _ in range(num_clusters):
        # Random cluster center
        cluster_center = random.uniform(0.1, 0.9)  # Avoid edges
        cluster_spread = random.uniform(0.01, 0.03)  # 1-3% of duration
        cluster_size = cluster_count // num_clusters

        for _ in range(cluster_size):
            t = cluster_center + random.gauss(0, cluster_spread)
            t = max(0.0, min(1.0, t))  # Clamp to [0, 1]
            timestamps.append(t)

    # 2. Generate scattered activity (70% of timestamps)
    remaining = count - len(timestamps)
    for _ in range(remaining):
        # Use beta distribution to create more activity in middle of day
        # and less at edges (mimics typical market hours)
        t = random.betavariate(2, 2)  # Peaks in middle
        # Add some noise to make it less predictable
        t += random.gauss(0, 0.1)
        t = max(0.0, min(1.0, t))
        timestamps.append(t)

    # 3. Add small random jitter to everything
    timestamps = [
        max(0.0, min(1.0, t + random.uniform(-0.002, 0.002))) for t in timestamps
    ]

    # Sort and convert to actual datetimes
    timestamps.sort()

    result = []
    for t in timestamps:
        offset = timedelta(seconds=t * duration_seconds)
        result.append(start_time + offset)

    return result


class Simulator:
    """
    Main simulation class for generating test data.

    Usage:
        config = SimulationConfig(num_users=10, backfill_enabled=True)
        simulator = Simulator(config)
        await simulator.run(engine)
    """

    def __init__(self, config: Optional[SimulationConfig] = None):
        self.config = config or SimulationConfig()
        self.created_users: List = []
        self.orders_created: int = 0
        self.trades_executed: int = 0
        self.offers_created: int = 0
        self.loans_created: int = 0
        self.posts_created: int = 0
        self.attachments_created: int = 0
        self.ccxt_provider: Optional["CCXTProvider"] = None
        self.ccxt_market_data: dict = {}  # Cache for fetched market data

    async def setup_permissions(self, engine) -> None:
        """Set up default group permissions for trading."""
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            from txwtf.core import set_setting, get_default_group

            # Disable email deliverability verification for test users
            await set_setting(session, "email_validate_deliv_enabled", 0)

            # Get default group
            default_group = await get_default_group(session)

            # Market permissions
            market_permissions = [
                PermissionCode.MarketOrderBookGet,
                PermissionCode.MarketOrderCreateAsUser,
                PermissionCode.MarketOrderGetAsUser,
                PermissionCode.MarketOrderCancelAsUser,
                PermissionCode.MarketLastPriceGet,
                PermissionCode.MarketExchangeLogGetAsUser,
                PermissionCode.MarketTradingPairsGet,
            ]

            # Loan permissions
            loan_permissions = [
                PermissionCode.LoanOfferCreateAsUser,
                PermissionCode.LoanOfferCancelAsUser,
                PermissionCode.LoanOfferListAsUser,
                PermissionCode.LoanAcceptOfferAsUser,
                PermissionCode.LoanGetAsUser,
                PermissionCode.LoanListAsUser,
                PermissionCode.LoanMakePaymentAsUser,
                PermissionCode.LoanForgiveAsUser,
                PermissionCode.LoanSummaryGetAsUser,
            ]

            # Social permissions
            social_permissions = [
                PermissionCode.SocialPostCreateAsUser,
                PermissionCode.SocialPostReadAsUser,
                PermissionCode.SocialPostDeleteAsUser,
                PermissionCode.SocialTimelineReadAsUser,
                PermissionCode.SocialFollowCreateAsUser,
                PermissionCode.SocialFollowDeleteAsUser,
                PermissionCode.SocialHashtagRead,
                PermissionCode.SocialReactionCreateAsUser,
                PermissionCode.SocialReactionDeleteAsUser,
                PermissionCode.SocialFileUploadAsUser,
            ]

            all_permissions = market_permissions + loan_permissions + social_permissions
            existing_perms = await _get_group_permissions(session, default_group.id)

            for perm in all_permissions:
                if perm in existing_perms:
                    logger.debug(f"Permission {perm} already set for default group")
                    continue
                try:
                    await add_group_permission(session, default_group.id, [perm])
                    logger.info(f"Added permission {perm} to default group")
                except Exception as e:
                    logger.warning(f"Failed to add permission {perm}: {e}")

    async def create_users(self, engine) -> None:
        """Create root user and random test users in batches."""
        # Create root superuser (needs its own session for id=1 logic)
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            try:
                root_user = await register_user(
                    session,
                    username="root",
                    password=self.config.test_password,
                    verify_password=self.config.test_password,
                    name="Root Administrator",
                    email="root@example.com",
                    add_user_to_default_group=True,
                )
                self.created_users.append(root_user)
                logger.info(f"Created superuser 'root' (id={root_user.id})")
            except Exception as e:
                logger.warning(f"Could not create root user: {e}")

        # Create random users in batches for better performance
        batch_size = 50
        logger.info(
            f"Creating {self.config.num_users} users in batches of {batch_size}..."
        )

        for batch_start in range(0, self.config.num_users, batch_size):
            batch_end = min(batch_start + batch_size, self.config.num_users)
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                for i in range(batch_start, batch_end):
                    try:
                        fake_user = gen_user()
                        new_user = await register_user(
                            session,
                            username=fake_user.username,
                            password=self.config.test_password,
                            verify_password=self.config.test_password,
                            name=fake_user.name,
                            email=fake_user.email,
                            add_user_to_default_group=True,
                        )
                        self.created_users.append(new_user)
                        if (i + 1) % 50 == 0:
                            logger.info(f"  Created {i + 1} users...")
                    except Exception as e:
                        logger.warning(f"Could not create user {i+1}: {e}")

        logger.info(f"Created {len(self.created_users)} users total")

    async def create_currencies(self, engine) -> None:
        """Create all configured currencies."""
        if not self.created_users:
            logger.error("No users created, cannot create currencies")
            return

        async with get_session(engine, user_id=self.created_users[0].id) as session:
            bank = Bank(session)
            for cur in self.config.currencies:
                try:
                    await bank.create_currency(
                        cur.symbol,
                        cur.description,
                        cur.max_issuance,
                        cur.display_precision,
                    )
                    logger.info(f"Created {cur.symbol} currency")
                except Exception as e:
                    logger.warning(f"Could not create {cur.symbol}: {e}")

    async def distribute_currencies(self, engine) -> None:
        """Distribute currencies randomly to all users using batch mode."""
        if not self.created_users:
            return

        async with get_session(engine, user_id=self.created_users[0].id) as session:
            bank = Bank(session)
            bank_account_id = await bank.get_bank_account_id()

            total_transfers = 0
            for cur in self.config.currencies:
                total_to_distribute = cur.max_issuance * cur.distribution_pct
                weights = [random.random() for _ in self.created_users]
                total_weight = sum(weights)
                quantize_format = Decimal(10) ** -cur.dist_decimals

                logger.info(f"Distributing {total_to_distribute} {cur.symbol}...")

                for user, weight in zip(self.created_users, weights):
                    try:
                        share = (
                            Decimal(str(weight)) / Decimal(str(total_weight))
                        ) * total_to_distribute
                        share = share.quantize(quantize_format)

                        if share > 0:
                            user_account_id = await bank.account(user.username)
                            await bank.transfer(
                                bank_account_id, user_account_id, share, cur.symbol
                            )
                            total_transfers += 1
                            if total_transfers % 500 == 0:
                                logger.info(
                                    f"  Completed {total_transfers} transfers..."
                                )
                    except Exception as e:
                        logger.warning(
                            f"Could not issue {cur.symbol} to {user.username}: {e}"
                        )

            logger.info(f"Completed {total_transfers} currency distributions")

    async def populate_order_book(self, engine) -> None:
        """Create resting limit orders in the order book using batched operations."""
        orders_per_pair = max(
            1, self.config.num_orderbook_orders // len(self.config.trading_pairs)
        )

        logger.info(
            f"Populating order books with ~{self.config.num_orderbook_orders} orders..."
        )

        # Group orders by user for more efficient batching
        user_orders = {user.id: [] for user in self.created_users}

        for pair in self.config.trading_pairs:
            # Generate price levels
            num_levels = 5
            bid_prices = []
            ask_prices = []

            for level in range(num_levels):
                spread = Decimal(str(0.005 + level * 0.005))
                bid_prices.append(pair.base_price * (Decimal("1") - spread))
                ask_prices.append(pair.base_price * (Decimal("1") + spread))

            for i in range(orders_per_pair):
                user = random.choice(self.created_users)
                is_bid = i % 2 == 0

                user_orders[user.id].append(
                    {
                        "pair": pair,
                        "is_bid": is_bid,
                        "bid_prices": bid_prices,
                        "ask_prices": ask_prices,
                    }
                )

        # Process orders grouped by user for better session reuse
        for user in self.created_users:
            orders = user_orders.get(user.id, [])
            if not orders:
                continue

            async with get_session(engine, user_id=user.id) as session:
                bank = Bank(session)
                market = Market(bank, self.config.market_fee)
                user_account_id = await bank.account(user.username)

                for order_spec in orders:
                    try:
                        pair = order_spec["pair"]
                        is_bid = order_spec["is_bid"]
                        bid_prices = order_spec["bid_prices"]
                        ask_prices = order_spec["ask_prices"]

                        if is_bid:
                            price = random.choice(bid_prices) * Decimal(
                                str(random.uniform(0.998, 1.002))
                            )
                            quote_balance = await bank.balance(
                                user_account_id, pair.quote_currency
                            )
                            if quote_balance <= 0:
                                continue

                            order_pct = Decimal(str(random.uniform(0.005, 0.03)))
                            quote_amount = (quote_balance * order_pct).quantize(
                                Decimal("0.00000001")
                            )
                            if quote_amount <= 0:
                                continue

                            base_amount = (quote_amount / price).quantize(
                                Decimal("0.00000001")
                            )
                            if base_amount <= 0:
                                continue

                            await market.add_limit_order(
                                user_account_id,
                                pair.quote_currency,
                                pair.base_currency,
                                quote_amount,
                                base_amount,
                            )
                            self.orders_created += 1
                        else:
                            price = random.choice(ask_prices) * Decimal(
                                str(random.uniform(0.998, 1.002))
                            )
                            base_balance = await bank.balance(
                                user_account_id, pair.base_currency
                            )
                            if base_balance <= 0:
                                continue

                            order_pct = Decimal(str(random.uniform(0.005, 0.03)))
                            base_amount = (base_balance * order_pct).quantize(
                                Decimal("0.00000001")
                            )
                            if base_amount <= 0:
                                continue

                            quote_amount = (base_amount * price).quantize(
                                Decimal("0.00000001")
                            )
                            if quote_amount <= 0:
                                continue

                            await market.add_limit_order(
                                user_account_id,
                                pair.base_currency,
                                pair.quote_currency,
                                base_amount,
                                quote_amount,
                            )
                            self.orders_created += 1

                        if self.orders_created % 100 == 0:
                            logger.info(f"  Created {self.orders_created} orders...")
                    except Exception:
                        # Best-effort: keep going on individual failures, but
                        # log a full traceback so problems are not invisible.
                        logger.exception("Could not create order")

        logger.info(f"Created {self.orders_created} resting orders")

    async def execute_trades(self, engine) -> None:
        """
        Execute simulated trades through the matching engine.

        If backfill is enabled, trades are timestamped with historical dates
        distributed naturally over the backfill duration.

        Uses batched sessions grouped by user for better performance.
        """
        total_trades = self.config.num_trades * len(self.config.trading_pairs)
        logger.info(f"Executing ~{total_trades} trades...")

        # Generate timestamps for backfill mode
        backfill_timestamps: Optional[List[datetime]] = None
        if self.config.backfill_enabled:
            logger.info(
                f"Backfill enabled: spreading trades over {self.config.backfill_duration}s"
            )
            backfill_timestamps = generate_natural_timestamps(
                total_trades, duration_seconds=self.config.backfill_duration
            )

        # Build list of all trades to execute
        trade_specs = []
        trade_index = 0

        for pair in self.config.trading_pairs:
            for trade_num in range(self.config.num_trades):
                if len(self.created_users) < 2:
                    continue

                users_for_trade = random.sample(self.created_users, 2)
                cross_against_bids = random.choice([True, False])

                trade_timestamp = None
                if backfill_timestamps and trade_index < len(backfill_timestamps):
                    trade_timestamp = backfill_timestamps[trade_index]
                trade_index += 1

                trade_specs.append(
                    {
                        "pair": pair,
                        "user": users_for_trade[0],
                        "is_sell": cross_against_bids,
                        "timestamp": trade_timestamp,
                    }
                )

        # Group trades by user for session reuse
        user_trades = {}
        for spec in trade_specs:
            user_id = spec["user"].id
            if user_id not in user_trades:
                user_trades[user_id] = []
            user_trades[user_id].append(spec)

        # Execute trades grouped by user
        for user_id, trades in user_trades.items():
            user = next(u for u in self.created_users if u.id == user_id)

            async with get_session(engine, user_id=user.id) as session:
                bank = Bank(session)
                market = Market(bank, self.config.market_fee)
                user_account_id = await bank.account(user.username)

                for spec in trades:
                    pair = spec["pair"]
                    timestamp = spec["timestamp"]

                    try:
                        if timestamp is not None:
                            market.set_backfill_timestamp(timestamp)

                        if spec["is_sell"]:
                            await self._execute_sell_trade_internal(
                                bank, market, pair, user, user_account_id
                            )
                        else:
                            await self._execute_buy_trade_internal(
                                bank, market, pair, user, user_account_id
                            )
                    except Exception as e:
                        if "NegativeBalance" not in str(
                            e
                        ) and "IllegalValue" not in str(e):
                            logger.debug(f"Trade failed: {e}")

        logger.info(f"Executed {self.trades_executed} trades")

    async def _execute_sell_trade_internal(
        self,
        bank: Bank,
        market: "Market",
        pair: TradingPairConfig,
        seller,
        seller_account_id: int,
    ) -> None:
        """Execute an aggressive sell (internal helper, no session management)."""
        order_book = await market.get_order_book(
            pair.base_currency, pair.quote_currency, limit=10
        )
        if not order_book["bids"]:
            return

        best_bid_price = Decimal(order_book["bids"][0]["price"])
        base_balance = await bank.balance(seller_account_id, pair.base_currency)
        if base_balance <= 0:
            return

        order_pct = Decimal(str(random.uniform(0.001, 0.005)))
        base_amount = (base_balance * order_pct).quantize(Decimal("0.00000001"))
        if base_amount <= 0:
            return

        ask_price = best_bid_price * Decimal(str(random.uniform(0.95, 1.0)))
        quote_amount = (base_amount * ask_price).quantize(Decimal("0.00000001"))
        if quote_amount <= 0:
            return

        order = await market.add_limit_order(
            seller_account_id,
            pair.base_currency,
            pair.quote_currency,
            base_amount,
            quote_amount,
        )

        if order.fill_amount > 0:
            self.trades_executed += 1
            if self.trades_executed % 50 == 0:
                logger.info(f"  Executed {self.trades_executed} trades...")

    async def _execute_buy_trade_internal(
        self,
        bank: Bank,
        market: "Market",
        pair: TradingPairConfig,
        buyer,
        buyer_account_id: int,
    ) -> None:
        """Execute an aggressive buy (internal helper, no session management)."""
        order_book = await market.get_order_book(
            pair.base_currency, pair.quote_currency, limit=10
        )
        if not order_book["asks"]:
            return

        best_ask_price = Decimal(order_book["asks"][0]["price"])
        quote_balance = await bank.balance(buyer_account_id, pair.quote_currency)
        if quote_balance <= 0:
            return

        order_pct = Decimal(str(random.uniform(0.001, 0.005)))
        quote_amount = (quote_balance * order_pct).quantize(Decimal("0.00000001"))
        if quote_amount <= 0:
            return

        bid_price = best_ask_price * Decimal(str(random.uniform(1.0, 1.05)))
        base_amount = (quote_amount / bid_price).quantize(Decimal("0.00000001"))
        if base_amount <= 0:
            return

        order = await market.add_limit_order(
            buyer_account_id,
            pair.quote_currency,
            pair.base_currency,
            quote_amount,
            base_amount,
        )

        if order.fill_amount > 0:
            self.trades_executed += 1
            if self.trades_executed % 50 == 0:
                logger.info(f"  Executed {self.trades_executed} trades...")

    async def create_loans(self, engine) -> None:
        """Create loan offers and have users accept some of them."""
        from txwtf.core.loan import LoanService, InterestType

        # Loan templates: (currency, principal, rate, term_days, collateral_currency, collateral_pct)
        loan_templates = [
            ("USD", Decimal("1000"), Decimal("0.05"), 30, None, Decimal("0")),
            ("USD", Decimal("5000"), Decimal("0.08"), 90, "BTC", Decimal("1.2")),
            ("USD", Decimal("10000"), Decimal("0.06"), 180, "BTC", Decimal("1.5")),
            ("BTC", Decimal("0.1"), Decimal("0.04"), 30, None, Decimal("0")),
            ("BTC", Decimal("0.5"), Decimal("0.07"), 60, "USD", Decimal("1.3")),
            ("BTC", Decimal("1.0"), Decimal("0.05"), 90, "USD", Decimal("1.5")),
            ("USDT", Decimal("2000"), Decimal("0.04"), 30, None, Decimal("0")),
            ("USDT", Decimal("10000"), Decimal("0.06"), 90, "LTC", Decimal("1.25")),
            ("LTC", Decimal("10"), Decimal("0.08"), 45, None, Decimal("0")),
            ("XMR", Decimal("5"), Decimal("0.06"), 60, "USD", Decimal("1.3")),
            ("DOGE", Decimal("10000"), Decimal("0.10"), 30, None, Decimal("0")),
        ]

        # Price map for collateral calculations
        price_map = {
            ("USD", "BTC"): Decimal("42000"),
            ("BTC", "USD"): Decimal("1") / Decimal("42000"),
            ("USD", "LTC"): Decimal("75"),
            ("LTC", "USD"): Decimal("1") / Decimal("75"),
            ("USD", "XMR"): Decimal("165"),
            ("XMR", "USD"): Decimal("1") / Decimal("165"),
            ("USDT", "LTC"): Decimal("75"),
            ("LTC", "USDT"): Decimal("1") / Decimal("75"),
        }

        logger.info("Creating loan offers...")
        offer_records = []

        for template in loan_templates:
            (
                currency,
                principal,
                rate,
                term_days,
                collateral_currency,
                collateral_pct,
            ) = template
            num_offers = random.randint(1, 3)

            for _ in range(num_offers):
                lender = random.choice(self.created_users)

                async with get_session(engine, user_id=lender.id) as session:
                    try:
                        bank = Bank(session)
                        loan_svc = LoanService(bank)
                        lender_account_id = await bank.account(lender.username)

                        balance = await bank.balance(lender_account_id, currency)
                        if balance < principal:
                            continue

                        min_collateral = Decimal("0")
                        if collateral_currency and collateral_pct > 0:
                            rate_key = (collateral_currency, currency)
                            collateral_price = price_map.get(rate_key, Decimal("1"))
                            min_collateral = (
                                principal / collateral_price * collateral_pct
                            ).quantize(Decimal("0.00000001"))

                        offer = await loan_svc.create_offer(
                            currency_symbol=currency,
                            principal_amount=principal,
                            interest_rate=rate,
                            term_days=term_days,
                            interest_type=InterestType.SIMPLE,
                            min_collateral_amount=min_collateral,
                            collateral_currency_symbol=collateral_currency,
                            description=f"Loan offer: {principal} {currency} at {rate*100:.1f}% APR",
                        )
                        self.offers_created += 1
                        offer_records.append(
                            (
                                offer.id,
                                lender.id,
                                currency,
                                principal,
                                collateral_currency,
                                min_collateral,
                            )
                        )

                        if self.offers_created % 10 == 0:
                            logger.info(
                                f"  Created {self.offers_created} loan offers..."
                            )
                    except Exception:
                        logger.exception("Could not create loan offer")

        logger.info(f"Created {self.offers_created} loan offers")

        # Accept some offers
        logger.info("Processing loan acceptances...")
        random.shuffle(offer_records)
        num_to_accept = int(len(offer_records) * random.uniform(0.3, 0.5))

        for (
            offer_id,
            lender_id,
            currency,
            principal,
            collateral_currency,
            min_collateral,
        ) in offer_records[:num_to_accept]:
            potential_borrowers = [u for u in self.created_users if u.id != lender_id]
            if not potential_borrowers:
                continue

            borrower = random.choice(potential_borrowers)

            async with get_session(engine, user_id=borrower.id) as session:
                try:
                    bank = Bank(session)
                    loan_svc = LoanService(bank)
                    borrower_account_id = await bank.account(borrower.username)

                    collateral_amount = None
                    if collateral_currency and min_collateral > 0:
                        collateral_balance = await bank.balance(
                            borrower_account_id, collateral_currency
                        )
                        if collateral_balance < min_collateral:
                            continue
                        collateral_amount = (
                            min_collateral * Decimal(str(random.uniform(1.0, 1.2)))
                        ).quantize(Decimal("0.00000001"))
                        if collateral_amount > collateral_balance:
                            collateral_amount = min_collateral

                    await loan_svc.accept_offer(
                        offer_id, collateral_amount=collateral_amount
                    )
                    self.loans_created += 1

                    if self.loans_created % 5 == 0:
                        logger.info(f"  Created {self.loans_created} loans...")
                except Exception:
                    logger.exception("Could not accept loan offer")

        logger.info(f"Created {self.loans_created} active loans")

    async def create_posts(self, engine) -> None:
        """Create social media posts with optional attachments and replies."""
        if not self.config.social_enabled or self.config.num_posts <= 0:
            logger.info("Social post generation disabled, skipping...")
            return

        from txwtf.core import social
        from txwtf.core.model import PostVisibility, UserFile
        import os
        import tempfile
        from io import BytesIO

        # Sample post content templates
        post_templates = [
            "Just checking out this new trading platform! #crypto #trading",
            "What do you think about the market today? #markets",
            "Great discussion in the community! #community",
            "Learning about decentralized finance. #defi #blockchain",
            "Anyone else bullish on $BTC? #bitcoin #hodl",
            "The volatility is insane today! #trading #crypto",
            "Just made my first trade! 🚀 #newbie #trading",
            "Reading up on market analysis. #education",
            "Love the UI on this platform! #feedback",
            "Happy trading everyone! #goodvibes",
            "Market update: looking interesting today. #analysis",
            "Remember to do your own research! #dyor #crypto",
            "Building something cool here. #development",
            "Thanks for the warm welcome! #newmember",
            "This community is awesome! #community #thanks",
            "Watching the charts closely. 📊 #technicalanalysis",
            "Long term holder here! #hodl #patience",
            "Any recommendations for learning crypto trading? #education",
            "Weekend vibes. Still watching the markets though! #weekend",
            "Testing out some new features. #beta #testing",
        ]

        created_post_ids = []
        logger.info(f"Creating {self.config.num_posts} social posts...")

        for i in range(self.config.num_posts):
            user = random.choice(self.created_users)
            content = random.choice(post_templates)

            # Optionally add user mention
            if random.random() < 0.2 and len(self.created_users) > 1:
                mention_user = random.choice(
                    [u for u in self.created_users if u.id != user.id]
                )
                content = f"Hey @{mention_user.username}! " + content

            async with get_session(engine, user_id=user.id) as session:
                try:
                    attachment_ids = []

                    # Optionally create an attachment
                    if random.random() < self.config.posts_with_attachments_pct:
                        attachment = await self._create_sample_attachment(
                            session, user.id
                        )
                        if attachment:
                            attachment_ids.append(attachment.id)
                            self.attachments_created += 1

                    post = await social.create_post(
                        session=session,
                        user_id=user.id,
                        content=content,
                        visibility=PostVisibility.PUBLIC,
                        attachment_ids=attachment_ids if attachment_ids else None,
                    )

                    created_post_ids.append(post.id)
                    self.posts_created += 1

                    if self.posts_created % 20 == 0:
                        logger.info(f"  Created {self.posts_created} posts...")
                except Exception:
                    logger.exception("Could not create post")

        # Create replies to some posts
        num_replies = 0
        posts_to_reply = random.sample(
            created_post_ids,
            min(
                len(created_post_ids),
                int(len(created_post_ids) * self.config.posts_with_replies_pct),
            ),
        )

        reply_templates = [
            "Great post! 👍",
            "I agree!",
            "Interesting perspective.",
            "Thanks for sharing!",
            "This is helpful.",
            "Nice one! 🙌",
            "Totally agree with this.",
            "Good point!",
            "Love this!",
            "Keep up the good work!",
            "What about other coins?",
            "Interesting take on this.",
            "I had the same thought!",
            "This is exactly right.",
            "Couldn't agree more!",
        ]

        for post_id in posts_to_reply:
            num_post_replies = random.randint(1, self.config.num_replies_per_post)

            for _ in range(num_post_replies):
                user = random.choice(self.created_users)
                content = random.choice(reply_templates)

                async with get_session(engine, user_id=user.id) as session:
                    try:
                        reply = await social.create_post(
                            session=session,
                            user_id=user.id,
                            content=content,
                            visibility=PostVisibility.PUBLIC,
                            reply_to_id=post_id,
                        )

                        num_replies += 1
                        self.posts_created += 1
                    except Exception:
                        logger.exception("Could not create reply")

        logger.info(f"Created {self.posts_created} posts ({num_replies} replies)")

    async def _create_sample_attachment(self, session, user_id: int):
        """Create a sample text file or simple image attachment."""
        from txwtf.core.model import UserFile, StorageBackendType
        import hashlib

        # Decide on file type
        file_types = [
            ("text", ".txt", "text/plain"),
            ("text", ".md", "text/markdown"),
            ("image", ".png", "image/png"),
        ]

        file_type, extension, mime_type = random.choice(file_types)

        try:
            if file_type == "text":
                # Generate a simple text file
                text_samples = [
                    "Sample trading notes:\n- Watch BTC/USD levels\n- Consider DCA strategy\n- DYOR!",
                    "Market analysis for today:\n\nThe market looks bullish.\nKey levels to watch...",
                    "Trading journal entry:\nDate: Today\nThought: Markets are interesting.",
                    "Quick note: Remember to check the order book before trading!",
                    "# Trading Tips\n\n1. Always set stop losses\n2. Don't overtrade\n3. Be patient",
                ]
                content = random.choice(text_samples).encode("utf-8")
                filename = f"note_{random.randint(1000, 9999)}{extension}"
            else:
                # Generate a simple colored PNG
                content = self._generate_simple_png()
                filename = f"chart_{random.randint(1000, 9999)}{extension}"

            # Calculate checksum
            checksum = hashlib.sha256(content).hexdigest()

            # Create UserFile record (simulating file upload)
            # In real usage, the file would be saved to disk
            user_file = UserFile(
                user_id=user_id,
                original_name=filename,
                storage_key=f"uploads/{user_id}/{filename}",
                storage_backend=StorageBackendType.FILESYSTEM,
                mime_type=mime_type,
                file_size=len(content),
                checksum_sha256=checksum,
            )
            session.add(user_file)
            await session.flush()

            return user_file
        except Exception:
            logger.exception("Could not create attachment")
            return None

    def _generate_simple_png(self) -> bytes:
        """Generate a simple solid-color PNG image."""
        import struct
        import zlib

        # Create a simple 100x100 pixel PNG with a random color
        width, height = 100, 100
        color = (
            random.randint(50, 200),
            random.randint(50, 200),
            random.randint(50, 200),
        )

        # PNG signature
        signature = b"\x89PNG\r\n\x1a\n"

        # IHDR chunk
        ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
        ihdr_crc = zlib.crc32(b"IHDR" + ihdr_data) & 0xFFFFFFFF
        ihdr = struct.pack(">I", 13) + b"IHDR" + ihdr_data + struct.pack(">I", ihdr_crc)

        # IDAT chunk (image data)
        raw_data = b""
        for y in range(height):
            raw_data += b"\x00"  # filter byte
            for x in range(width):
                raw_data += bytes(color)

        compressed = zlib.compress(raw_data)
        idat_crc = zlib.crc32(b"IDAT" + compressed) & 0xFFFFFFFF
        idat = (
            struct.pack(">I", len(compressed))
            + b"IDAT"
            + compressed
            + struct.pack(">I", idat_crc)
        )

        # IEND chunk
        iend_crc = zlib.crc32(b"IEND") & 0xFFFFFFFF
        iend = struct.pack(">I", 0) + b"IEND" + struct.pack(">I", iend_crc)

        return signature + ihdr + idat + iend

    async def _init_ccxt(self) -> None:
        """Initialize CCXT provider if enabled."""
        if not self.config.ccxt_enabled:
            return

        try:
            from txwtf.simulation.ccxt_provider import (
                CCXTConfig,
                ExchangeConfig,
                CCXTProvider,
                MultiExchangeProvider,
            )

            # Determine which exchanges to use
            exchanges = (
                self.config.ccxt_exchanges
                if self.config.ccxt_exchanges
                else [self.config.ccxt_exchange]
            )

            if len(exchanges) > 1:
                # Use multi-exchange provider
                # Merge credentials from config and environment
                credentials = dict(self.config.ccxt_credentials)
                env_credentials = MultiExchangeProvider.collect_credentials_from_env(
                    exchanges
                )
                for exchange_id, creds in env_credentials.items():
                    if exchange_id not in credentials:
                        credentials[exchange_id] = creds

                self.ccxt_provider = MultiExchangeProvider(
                    exchanges=exchanges,
                    credentials=credentials,
                    sandbox=self.config.ccxt_sandbox,
                    price_perturbation=self.config.ccxt_price_perturbation,
                )

                if await self.ccxt_provider.initialize():
                    logger.info(
                        f"Multi-exchange CCXT initialized: {self.ccxt_provider.get_available_exchanges()}"
                    )
                else:
                    logger.warning(
                        "Failed to initialize any CCXT exchanges, using default prices"
                    )
                    self.ccxt_provider = None
            else:
                # Single exchange - use original CCXTProvider for backward compatibility
                exchange_id = exchanges[0]

                # Check for per-exchange credentials first, then fall back to legacy config
                creds = self.config.ccxt_credentials.get(exchange_id, {})
                if not creds:
                    creds = MultiExchangeProvider.get_credentials_from_env(exchange_id)

                api_key = creds.get("api_key") or self.config.ccxt_api_key
                api_secret = creds.get("api_secret") or self.config.ccxt_api_secret

                ccxt_config = CCXTConfig(
                    enabled=True,
                    exchange=ExchangeConfig(
                        exchange_id=exchange_id,
                        api_key=api_key,
                        api_secret=api_secret,
                        sandbox=self.config.ccxt_sandbox,
                    ),
                    price_perturbation=self.config.ccxt_price_perturbation,
                )

                self.ccxt_provider = CCXTProvider(ccxt_config)
                if await self.ccxt_provider.initialize():
                    logger.info(f"CCXT provider initialized: {exchange_id}")
                else:
                    logger.warning(
                        "Failed to initialize CCXT provider, using default prices"
                    )
                    self.ccxt_provider = None

            # Fetch market data for all trading pairs if provider initialized
            if self.ccxt_provider:
                pairs = [
                    (p.base_currency, p.quote_currency)
                    for p in self.config.trading_pairs
                ]
                self.ccxt_market_data = await self.ccxt_provider.fetch_all_pairs(pairs)

                # Update trading pair base prices from real data
                for pair in self.config.trading_pairs:
                    key = (pair.base_currency, pair.quote_currency)
                    if key in self.ccxt_market_data:
                        data = self.ccxt_market_data[key]
                        if data.last_price:
                            old_price = pair.base_price
                            pair.base_price = data.last_price
                            logger.info(
                                f"Updated {pair.base_currency}/{pair.quote_currency} price: {old_price} -> {pair.base_price}"
                            )

        except ImportError:
            logger.warning("CCXT not available, using default prices")
        except Exception as e:
            logger.error(f"Error initializing CCXT: {e}")
            import traceback

            traceback.print_exc()
            self.ccxt_provider = None

    async def _close_ccxt(self) -> None:
        """Close CCXT provider connection."""
        if self.ccxt_provider:
            await self.ccxt_provider.close()
            self.ccxt_provider = None

    async def run(self, engine) -> None:
        """Run the complete simulation."""
        logger.info("Starting simulation...")

        # Initialize CCXT if enabled
        await self._init_ccxt()

        try:
            await self.setup_permissions(engine)
            await self.create_users(engine)

            if not self.created_users:
                logger.error("No users created, aborting simulation")
                return

            await self.create_currencies(engine)
            await self.distribute_currencies(engine)
            await self.populate_order_book(engine)
            await self.execute_trades(engine)
            await self.create_loans(engine)
            await self.create_posts(engine)

            self._log_summary()
        finally:
            await self._close_ccxt()

    def _log_summary(self) -> None:
        """Log simulation summary."""
        logger.info("=" * 60)
        logger.info("Simulation complete!")
        logger.info(f"  Users created: {len(self.created_users)}")
        logger.info(f"  Currencies: {len(self.config.currencies)}")
        logger.info(f"  Trading pairs: {len(self.config.trading_pairs)}")
        logger.info(f"  Resting orders: {self.orders_created}")
        logger.info(f"  Trades executed: {self.trades_executed}")
        logger.info(f"  Loan offers: {self.offers_created}")
        logger.info(f"  Active loans: {self.loans_created}")
        logger.info(f"  Social posts: {self.posts_created}")
        logger.info(f"  Attachments: {self.attachments_created}")
        if self.config.backfill_enabled:
            hours = self.config.backfill_duration / 3600
            logger.info(f"  Backfill: {hours:.1f} hours of historical data")
        if self.config.ccxt_enabled:
            logger.info(
                f"  CCXT: {self.config.ccxt_exchange} ({len(self.ccxt_market_data)} pairs fetched)"
            )
        logger.info(f"  Password for all users: {self.config.test_password}")
        logger.info("=" * 60)
