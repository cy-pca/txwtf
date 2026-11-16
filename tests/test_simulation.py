"""
Tests for the simulation module.
"""

import asyncio
import random
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from txwtf.core.db import get_engine
from txwtf.simulation import (
    Simulator,
    SimulationConfig,
    CurrencyConfig,
    TradingPairConfig,
    generate_natural_timestamps,
)


class TestTimestampGeneration(unittest.TestCase):
    """Tests for the natural timestamp generation."""

    def test_generates_correct_count(self):
        """Should generate exactly the requested number of timestamps."""
        for count in [1, 10, 100, 500]:
            timestamps = generate_natural_timestamps(count)
            self.assertEqual(len(timestamps), count)

    def test_empty_count_returns_empty_list(self):
        """Should return empty list for zero or negative count."""
        self.assertEqual(generate_natural_timestamps(0), [])
        self.assertEqual(generate_natural_timestamps(-1), [])

    def test_timestamps_are_sorted(self):
        """Timestamps should be sorted from oldest to newest."""
        timestamps = generate_natural_timestamps(100)
        for i in range(1, len(timestamps)):
            self.assertLessEqual(timestamps[i - 1], timestamps[i])

    def test_timestamps_within_duration(self):
        """All timestamps should be within the specified duration."""
        end_time = datetime.now(timezone.utc)
        duration = 3600.0  # 1 hour

        timestamps = generate_natural_timestamps(
            100, end_time=end_time, duration_seconds=duration
        )

        start_time = end_time - timedelta(seconds=duration)

        for ts in timestamps:
            self.assertGreaterEqual(ts, start_time)
            self.assertLessEqual(ts, end_time)

    def test_timestamps_are_not_uniformly_distributed(self):
        """Timestamps should not be perfectly evenly spaced."""
        timestamps = generate_natural_timestamps(100)

        if len(timestamps) < 3:
            return

        # Calculate intervals between consecutive timestamps
        intervals = []
        for i in range(1, len(timestamps)):
            delta = (timestamps[i] - timestamps[i - 1]).total_seconds()
            intervals.append(delta)

        # Check that intervals have variety (not all the same)
        if len(intervals) >= 2:
            min_interval = min(intervals)
            max_interval = max(intervals)
            # The ratio between max and min should be significant
            # (for uniform distribution it would be close to 1)
            if min_interval > 0:
                ratio = max_interval / min_interval
                self.assertGreater(ratio, 2.0, "Timestamps should have varied spacing")

    def test_single_timestamp_equals_end_time(self):
        """Single timestamp should be the end time."""
        end_time = datetime.now(timezone.utc)
        timestamps = generate_natural_timestamps(1, end_time=end_time)
        self.assertEqual(len(timestamps), 1)
        self.assertEqual(timestamps[0], end_time)


class TestSimulationConfig(unittest.TestCase):
    """Tests for SimulationConfig."""

    def test_default_config_has_currencies(self):
        """Default config should have currency configurations."""
        config = SimulationConfig()
        self.assertGreater(len(config.currencies), 0)

        # Check for expected currencies
        symbols = [c.symbol for c in config.currencies]
        self.assertIn("USD", symbols)
        self.assertIn("BTC", symbols)

    def test_default_config_has_trading_pairs(self):
        """Default config should have trading pair configurations."""
        config = SimulationConfig()
        self.assertGreater(len(config.trading_pairs), 0)

    def test_custom_config(self):
        """Should be able to create custom configuration."""
        config = SimulationConfig(
            test_password="CustomPass123$",
            num_users=5,
            num_trades=50,
            backfill_enabled=True,
            backfill_duration=7200.0,
        )

        self.assertEqual(config.test_password, "CustomPass123$")
        self.assertEqual(config.num_users, 5)
        self.assertEqual(config.num_trades, 50)
        self.assertTrue(config.backfill_enabled)
        self.assertEqual(config.backfill_duration, 7200.0)

    def test_custom_currencies(self):
        """Should be able to provide custom currency list."""
        custom_currencies = [
            CurrencyConfig(
                "GOLD", "Gold Token", Decimal("1000000"), Decimal("0.5"), 4, 4
            ),
        ]

        config = SimulationConfig(currencies=custom_currencies)
        self.assertEqual(len(config.currencies), 1)
        self.assertEqual(config.currencies[0].symbol, "GOLD")

    def test_custom_trading_pairs(self):
        """Should be able to provide custom trading pairs."""
        custom_pairs = [
            TradingPairConfig("GOLD", "USD", Decimal("2000"), Decimal("0.03")),
        ]

        config = SimulationConfig(trading_pairs=custom_pairs)
        self.assertEqual(len(config.trading_pairs), 1)
        self.assertEqual(config.trading_pairs[0].base_currency, "GOLD")

    def test_ccxt_defaults(self):
        """Default CCXT settings should be disabled."""
        config = SimulationConfig()

        self.assertFalse(config.ccxt_enabled)
        self.assertEqual(config.ccxt_exchange, "binance")
        self.assertIsNone(config.ccxt_api_key)
        self.assertIsNone(config.ccxt_api_secret)
        self.assertFalse(config.ccxt_sandbox)
        self.assertEqual(config.ccxt_price_perturbation, 0.02)

    def test_ccxt_custom_config(self):
        """Should be able to configure CCXT settings."""
        config = SimulationConfig(
            ccxt_enabled=True,
            ccxt_exchange="kraken",
            ccxt_api_key="test-api-key",
            ccxt_api_secret="test-api-secret",
            ccxt_sandbox=True,
            ccxt_price_perturbation=0.05,
        )

        self.assertTrue(config.ccxt_enabled)
        self.assertEqual(config.ccxt_exchange, "kraken")
        self.assertEqual(config.ccxt_api_key, "test-api-key")
        self.assertEqual(config.ccxt_api_secret, "test-api-secret")
        self.assertTrue(config.ccxt_sandbox)
        self.assertEqual(config.ccxt_price_perturbation, 0.05)


class TestCurrencyConfig(unittest.TestCase):
    """Tests for CurrencyConfig."""

    def test_create_currency_config(self):
        """Should create a currency configuration."""
        config = CurrencyConfig(
            symbol="TEST",
            description="Test Token",
            max_issuance=Decimal("1000000"),
            distribution_pct=Decimal("0.4"),
            dist_decimals=6,
            display_precision=8,
        )

        self.assertEqual(config.symbol, "TEST")
        self.assertEqual(config.description, "Test Token")
        self.assertEqual(config.max_issuance, Decimal("1000000"))
        self.assertEqual(config.distribution_pct, Decimal("0.4"))
        self.assertEqual(config.dist_decimals, 6)
        self.assertEqual(config.display_precision, 8)


class TestTradingPairConfig(unittest.TestCase):
    """Tests for TradingPairConfig."""

    def test_create_trading_pair_config(self):
        """Should create a trading pair configuration."""
        config = TradingPairConfig(
            base_currency="BTC",
            quote_currency="USD",
            base_price=Decimal("50000"),
            price_variance_pct=Decimal("0.05"),
        )

        self.assertEqual(config.base_currency, "BTC")
        self.assertEqual(config.quote_currency, "USD")
        self.assertEqual(config.base_price, Decimal("50000"))
        self.assertEqual(config.price_variance_pct, Decimal("0.05"))


class TestSimulator(unittest.TestCase):
    """Tests for Simulator class initialization."""

    def test_create_with_default_config(self):
        """Should create simulator with default configuration."""
        simulator = Simulator()
        self.assertIsNotNone(simulator.config)
        self.assertEqual(len(simulator.created_users), 0)
        self.assertEqual(simulator.orders_created, 0)
        self.assertEqual(simulator.trades_executed, 0)

    def test_create_with_custom_config(self):
        """Should create simulator with custom configuration."""
        config = SimulationConfig(num_users=3, num_trades=10)
        simulator = Simulator(config)

        self.assertEqual(simulator.config.num_users, 3)
        self.assertEqual(simulator.config.num_trades, 10)

    def test_simulator_ccxt_attributes(self):
        """Simulator should have CCXT-related attributes."""
        simulator = Simulator()

        # Should have ccxt_provider and ccxt_market_data attributes
        self.assertIsNone(simulator.ccxt_provider)
        self.assertEqual(simulator.ccxt_market_data, {})

    def test_simulator_with_ccxt_config(self):
        """Should be able to create simulator with CCXT configuration."""
        config = SimulationConfig(
            ccxt_enabled=True,
            ccxt_exchange="binance",
            ccxt_price_perturbation=0.03,
        )
        simulator = Simulator(config)

        self.assertTrue(simulator.config.ccxt_enabled)
        self.assertEqual(simulator.config.ccxt_exchange, "binance")
        self.assertEqual(simulator.config.ccxt_price_perturbation, 0.03)


class TestCCXTDataClasses(unittest.TestCase):
    """Tests for CCXT-related data classes."""

    def test_exchange_config_defaults(self):
        """ExchangeConfig should have sensible defaults."""
        from txwtf.simulation.ccxt_provider import ExchangeConfig

        config = ExchangeConfig()

        self.assertEqual(config.exchange_id, "binance")
        self.assertIsNone(config.api_key)
        self.assertIsNone(config.api_secret)
        self.assertIsNone(config.password)
        self.assertFalse(config.sandbox)
        self.assertTrue(config.rate_limit)

    def test_exchange_config_custom(self):
        """Should be able to create custom ExchangeConfig."""
        from txwtf.simulation.ccxt_provider import ExchangeConfig

        config = ExchangeConfig(
            exchange_id="kraken",
            api_key="my-key",
            api_secret="my-secret",
            sandbox=True,
            rate_limit=False,
        )

        self.assertEqual(config.exchange_id, "kraken")
        self.assertEqual(config.api_key, "my-key")
        self.assertEqual(config.api_secret, "my-secret")
        self.assertTrue(config.sandbox)
        self.assertFalse(config.rate_limit)

    def test_ccxt_config_defaults(self):
        """CCXTConfig should have sensible defaults."""
        from txwtf.simulation.ccxt_provider import CCXTConfig

        config = CCXTConfig()

        self.assertFalse(config.enabled)
        self.assertIsNotNone(config.exchange)
        self.assertIn("USD", config.symbol_map)
        self.assertIn("BTC", config.symbol_map)
        self.assertTrue(config.fetch_ohlcv)
        self.assertTrue(config.fetch_orderbook)
        self.assertEqual(config.ohlcv_timeframe, "1h")
        self.assertEqual(config.ohlcv_limit, 500)
        self.assertEqual(config.price_perturbation, 0.02)
        self.assertEqual(config.volume_perturbation, 0.3)

    def test_ccxt_config_symbol_mapping(self):
        """CCXTConfig should map USD to USDT by default."""
        from txwtf.simulation.ccxt_provider import CCXTConfig

        config = CCXTConfig()

        # USD should map to USDT for exchanges
        self.assertEqual(config.symbol_map.get("USD"), "USDT")
        # BTC should stay as BTC
        self.assertEqual(config.symbol_map.get("BTC"), "BTC")

    def test_ohlcv_candle(self):
        """Should be able to create OHLCVCandle."""
        from txwtf.simulation.ccxt_provider import OHLCVCandle

        candle = OHLCVCandle(
            timestamp=datetime.now(timezone.utc),
            open=Decimal("100.00"),
            high=Decimal("105.00"),
            low=Decimal("95.00"),
            close=Decimal("102.00"),
            volume=Decimal("1000"),
        )

        self.assertEqual(candle.open, Decimal("100.00"))
        self.assertEqual(candle.high, Decimal("105.00"))
        self.assertEqual(candle.low, Decimal("95.00"))
        self.assertEqual(candle.close, Decimal("102.00"))
        self.assertEqual(candle.volume, Decimal("1000"))

    def test_orderbook_level(self):
        """Should be able to create OrderBookLevel."""
        from txwtf.simulation.ccxt_provider import OrderBookLevel

        level = OrderBookLevel(
            price=Decimal("100.00"),
            amount=Decimal("5.5"),
        )

        self.assertEqual(level.price, Decimal("100.00"))
        self.assertEqual(level.amount, Decimal("5.5"))

    def test_market_data(self):
        """Should be able to create MarketData."""
        from txwtf.simulation.ccxt_provider import MarketData

        data = MarketData(
            symbol="BTC/USDT",
            base="BTC",
            quote="USDT",
            last_price=Decimal("50000"),
        )

        self.assertEqual(data.symbol, "BTC/USDT")
        self.assertEqual(data.base, "BTC")
        self.assertEqual(data.quote, "USDT")
        self.assertEqual(data.last_price, Decimal("50000"))
        self.assertEqual(data.ohlcv, [])
        self.assertEqual(data.bids, [])
        self.assertEqual(data.asks, [])


class TestCCXTProviderInit(unittest.TestCase):
    """Tests for CCXTProvider initialization (without actual exchange connection)."""

    def test_provider_init_disabled(self):
        """Provider should work when disabled."""
        from txwtf.simulation.ccxt_provider import CCXTConfig, CCXTProvider

        config = CCXTConfig(enabled=False)
        provider = CCXTProvider(config)

        self.assertFalse(provider._initialized)
        self.assertIsNone(provider.exchange)

    def test_provider_init_enabled_no_connection(self):
        """Provider should be creatable when enabled but not connected."""
        from txwtf.simulation.ccxt_provider import (
            CCXTConfig,
            ExchangeConfig,
            CCXTProvider,
        )

        config = CCXTConfig(
            enabled=True,
            exchange=ExchangeConfig(exchange_id="binance"),
        )
        provider = CCXTProvider(config)

        # Not initialized until initialize() is called
        self.assertFalse(provider._initialized)
        self.assertIsNone(provider.exchange)

    def test_provider_perturb_price(self):
        """Test price perturbation method."""
        from txwtf.simulation.ccxt_provider import CCXTConfig, CCXTProvider

        config = CCXTConfig(enabled=False, price_perturbation=0.02)  # ±2%
        provider = CCXTProvider(config)

        base_price = Decimal("100.00")

        # Run multiple times to check perturbation bounds
        for _ in range(50):
            perturbed = provider.perturb_price(base_price)

            min_expected = base_price * Decimal("0.98")
            max_expected = base_price * Decimal("1.02")

            self.assertGreaterEqual(perturbed, min_expected)
            self.assertLessEqual(perturbed, max_expected)

    def test_provider_perturb_price_zero_perturbation(self):
        """Zero perturbation should return the same price."""
        from txwtf.simulation.ccxt_provider import CCXTConfig, CCXTProvider

        config = CCXTConfig(enabled=False, price_perturbation=0.0)
        provider = CCXTProvider(config)

        base_price = Decimal("100.00")
        perturbed = provider.perturb_price(base_price)

        self.assertEqual(perturbed, base_price)

    def test_provider_perturb_price_large_perturbation(self):
        """Test price perturbation with larger range."""
        from txwtf.simulation.ccxt_provider import CCXTConfig, CCXTProvider

        config = CCXTConfig(enabled=False, price_perturbation=0.10)  # ±10%
        provider = CCXTProvider(config)

        base_price = Decimal("50000.00")  # Like BTC price

        for _ in range(50):
            perturbed = provider.perturb_price(base_price)

            min_expected = base_price * Decimal("0.90")
            max_expected = base_price * Decimal("1.10")

            self.assertGreaterEqual(perturbed, min_expected)
            self.assertLessEqual(perturbed, max_expected)


class TestMultiExchangeProvider(unittest.TestCase):
    """Tests for MultiExchangeProvider."""

    def test_create_multi_exchange_provider(self):
        """Should be able to create multi-exchange provider."""
        from txwtf.simulation.ccxt_provider import MultiExchangeProvider

        provider = MultiExchangeProvider(
            exchanges=["binance", "coinbase", "kraken"],
            price_perturbation=0.02,
        )

        self.assertEqual(provider.exchange_ids, ["binance", "coinbase", "kraken"])
        self.assertEqual(provider.price_perturbation, 0.02)
        self.assertFalse(provider._initialized)
        self.assertEqual(provider.providers, {})

    def test_create_with_credentials(self):
        """Should be able to create provider with per-exchange credentials."""
        from txwtf.simulation.ccxt_provider import MultiExchangeProvider

        credentials = {
            "binance": {"api_key": "binance-key", "api_secret": "binance-secret"},
            "coinbase": {"api_key": "coinbase-key", "api_secret": "coinbase-secret"},
        }

        provider = MultiExchangeProvider(
            exchanges=["binance", "coinbase"],
            credentials=credentials,
        )

        self.assertEqual(provider.credentials["binance"]["api_key"], "binance-key")
        self.assertEqual(provider.credentials["coinbase"]["api_key"], "coinbase-key")

    def test_get_credentials_from_env(self):
        """Should get credentials from environment variables."""
        import os
        from txwtf.simulation.ccxt_provider import MultiExchangeProvider

        # Set test environment variables
        os.environ["CCXT_API_KEY_TESTEXCHANGE"] = "test-key"
        os.environ["CCXT_API_SECRET_TESTEXCHANGE"] = "test-secret"

        try:
            creds = MultiExchangeProvider.get_credentials_from_env("testexchange")

            self.assertEqual(creds.get("api_key"), "test-key")
            self.assertEqual(creds.get("api_secret"), "test-secret")
        finally:
            # Clean up
            del os.environ["CCXT_API_KEY_TESTEXCHANGE"]
            del os.environ["CCXT_API_SECRET_TESTEXCHANGE"]

    def test_get_credentials_from_env_alt_format(self):
        """Should support alternative environment variable format."""
        import os
        from txwtf.simulation.ccxt_provider import MultiExchangeProvider

        # Set test environment variables with alternative format
        os.environ["CCXT_ALTEXCHANGE_API_KEY"] = "alt-key"
        os.environ["CCXT_ALTEXCHANGE_API_SECRET"] = "alt-secret"

        try:
            creds = MultiExchangeProvider.get_credentials_from_env("altexchange")

            self.assertEqual(creds.get("api_key"), "alt-key")
            self.assertEqual(creds.get("api_secret"), "alt-secret")
        finally:
            # Clean up
            del os.environ["CCXT_ALTEXCHANGE_API_KEY"]
            del os.environ["CCXT_ALTEXCHANGE_API_SECRET"]

    def test_collect_credentials_from_env(self):
        """Should collect credentials for multiple exchanges."""
        import os
        from txwtf.simulation.ccxt_provider import MultiExchangeProvider

        os.environ["CCXT_API_KEY_EX1"] = "key1"
        os.environ["CCXT_API_SECRET_EX1"] = "secret1"
        os.environ["CCXT_API_KEY_EX2"] = "key2"

        try:
            creds = MultiExchangeProvider.collect_credentials_from_env(
                ["ex1", "ex2", "ex3"]
            )

            self.assertIn("ex1", creds)
            self.assertEqual(creds["ex1"]["api_key"], "key1")
            self.assertEqual(creds["ex1"]["api_secret"], "secret1")

            self.assertIn("ex2", creds)
            self.assertEqual(creds["ex2"]["api_key"], "key2")

            # ex3 should not be present (no env vars)
            self.assertNotIn("ex3", creds)
        finally:
            del os.environ["CCXT_API_KEY_EX1"]
            del os.environ["CCXT_API_SECRET_EX1"]
            del os.environ["CCXT_API_KEY_EX2"]


class TestSimulationConfigMultiExchange(unittest.TestCase):
    """Tests for SimulationConfig multi-exchange support."""

    def test_default_config_has_exchange_list(self):
        """Default config should have empty exchanges list."""
        config = SimulationConfig()

        self.assertEqual(config.ccxt_exchanges, [])
        self.assertEqual(config.ccxt_credentials, {})

    def test_custom_exchanges_list(self):
        """Should be able to set multiple exchanges."""
        config = SimulationConfig(
            ccxt_enabled=True,
            ccxt_exchanges=["coinbase", "binance", "kraken"],
        )

        self.assertTrue(config.ccxt_enabled)
        self.assertEqual(config.ccxt_exchanges, ["coinbase", "binance", "kraken"])

    def test_custom_credentials(self):
        """Should be able to set per-exchange credentials."""
        config = SimulationConfig(
            ccxt_enabled=True,
            ccxt_exchanges=["binance", "coinbase"],
            ccxt_credentials={
                "binance": {"api_key": "b-key", "api_secret": "b-secret"},
                "coinbase": {"api_key": "c-key", "api_secret": "c-secret"},
            },
        )

        self.assertEqual(config.ccxt_credentials["binance"]["api_key"], "b-key")
        self.assertEqual(config.ccxt_credentials["coinbase"]["api_key"], "c-key")

    def test_single_exchange_legacy_credentials(self):
        """Single exchange should work with legacy ccxt_api_key/ccxt_api_secret."""
        config = SimulationConfig(
            ccxt_enabled=True,
            ccxt_exchange="binance",
            ccxt_api_key="legacy-key",
            ccxt_api_secret="legacy-secret",
        )

        self.assertTrue(config.ccxt_enabled)
        self.assertEqual(config.ccxt_exchange, "binance")
        self.assertEqual(config.ccxt_api_key, "legacy-key")
        self.assertEqual(config.ccxt_api_secret, "legacy-secret")
        # Exchanges list should be empty for legacy mode
        self.assertEqual(config.ccxt_exchanges, [])


class TestCCXTCredentialsFallback(unittest.TestCase):
    """Tests for CCXT credential fallback behavior."""

    def test_single_exchange_uses_legacy_env_vars(self):
        """Single exchange should use CCXT_API_KEY without suffix."""
        import os

        os.environ["CCXT_API_KEY"] = "legacy-env-key"
        os.environ["CCXT_API_SECRET"] = "legacy-env-secret"

        try:
            # Simulate what SimulationConfig receives from CLI
            config = SimulationConfig(
                ccxt_enabled=True,
                ccxt_exchange="coinbase",
                ccxt_api_key=os.environ.get("CCXT_API_KEY"),
                ccxt_api_secret=os.environ.get("CCXT_API_SECRET"),
            )

            self.assertEqual(config.ccxt_api_key, "legacy-env-key")
            self.assertEqual(config.ccxt_api_secret, "legacy-env-secret")
        finally:
            del os.environ["CCXT_API_KEY"]
            del os.environ["CCXT_API_SECRET"]

    def test_exchange_specific_env_vars_take_priority(self):
        """Exchange-specific env vars should override legacy env vars."""
        import os
        from txwtf.simulation.ccxt_provider import MultiExchangeProvider

        os.environ["CCXT_API_KEY"] = "legacy-key"
        os.environ["CCXT_API_SECRET"] = "legacy-secret"
        os.environ["CCXT_API_KEY_COINBASE"] = "coinbase-key"
        os.environ["CCXT_API_SECRET_COINBASE"] = "coinbase-secret"

        try:
            # Exchange-specific credentials should be found
            creds = MultiExchangeProvider.get_credentials_from_env("coinbase")

            self.assertEqual(creds.get("api_key"), "coinbase-key")
            self.assertEqual(creds.get("api_secret"), "coinbase-secret")
        finally:
            del os.environ["CCXT_API_KEY"]
            del os.environ["CCXT_API_SECRET"]
            del os.environ["CCXT_API_KEY_COINBASE"]
            del os.environ["CCXT_API_SECRET_COINBASE"]

    def test_no_credentials_returns_empty_dict(self):
        """No credentials should return empty dict."""
        from txwtf.simulation.ccxt_provider import MultiExchangeProvider

        # Make sure no env vars exist for this test exchange
        creds = MultiExchangeProvider.get_credentials_from_env(
            "nonexistent_exchange_xyz"
        )

        self.assertEqual(creds, {})


class TestSimulatorSocialPosts(unittest.TestCase):
    """Tests for Simulator social post generation."""

    def test_social_config_defaults(self):
        """SimulationConfig should have social post defaults."""
        config = SimulationConfig()

        self.assertTrue(config.social_enabled)
        self.assertEqual(config.num_posts, 50)
        self.assertEqual(config.posts_with_attachments_pct, 0.2)
        self.assertEqual(config.posts_with_replies_pct, 0.3)
        self.assertEqual(config.num_replies_per_post, 3)

    def test_social_config_custom(self):
        """Should be able to customize social configuration."""
        config = SimulationConfig(
            social_enabled=False,
            num_posts=100,
            posts_with_attachments_pct=0.5,
            posts_with_replies_pct=0.4,
            num_replies_per_post=5,
        )

        self.assertFalse(config.social_enabled)
        self.assertEqual(config.num_posts, 100)
        self.assertEqual(config.posts_with_attachments_pct, 0.5)
        self.assertEqual(config.posts_with_replies_pct, 0.4)
        self.assertEqual(config.num_replies_per_post, 5)

    def test_simulator_has_post_counters(self):
        """Simulator should have post and attachment counters."""
        simulator = Simulator()

        self.assertEqual(simulator.posts_created, 0)
        self.assertEqual(simulator.attachments_created, 0)

    def test_generate_simple_png(self):
        """_generate_simple_png should create valid PNG data."""
        simulator = Simulator()

        png_data = simulator._generate_simple_png()

        # PNG signature check
        self.assertTrue(png_data.startswith(b"\x89PNG\r\n\x1a\n"))
        # Should be a reasonable size (100x100 RGB image)
        self.assertGreater(len(png_data), 100)
        self.assertLess(len(png_data), 50000)


class TestSimulatorSocialPostCreation(unittest.IsolatedAsyncioTestCase):
    """Async tests for Simulator social post creation."""

    async def _init_db(self):
        """Initialize in-memory database for testing."""
        from sqlmodel import SQLModel

        db_url = "sqlite+aiosqlite:///:memory:"
        engine = get_engine(db_url)
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        return engine

    async def test_create_sample_attachment(self):
        """_create_sample_attachment should create UserFile records."""
        from txwtf.core.db import get_session
        from txwtf.core.model import UserFile
        from txwtf.core import gen_user, register_user

        engine = await self._init_db()

        # Create a test user first
        async with get_session(engine) as session:
            fake_user = gen_user()
            user = await register_user(
                session,
                username=fake_user.username,
                password="TestPass123$",
                verify_password="TestPass123$",
                name=fake_user.name,
                email=fake_user.email,
            )

        simulator = Simulator()

        async with get_session(engine, user_id=user.id) as session:
            attachment = await simulator._create_sample_attachment(session, user.id)

            self.assertIsNotNone(attachment)
            self.assertIsInstance(attachment, UserFile)
            self.assertEqual(attachment.user_id, user.id)
            self.assertIn(
                attachment.mime_type, ["text/plain", "text/markdown", "image/png"]
            )
            self.assertGreater(attachment.file_size, 0)
            self.assertIsNotNone(attachment.checksum_sha256)
            self.assertEqual(len(attachment.checksum_sha256), 64)  # SHA256 hex length

    async def test_create_posts_basic(self):
        """create_posts should create posts with the configured settings."""
        from txwtf.core.db import get_session
        from txwtf.core.model import Post
        from txwtf.core import gen_user, register_user
        from sqlmodel import select

        engine = await self._init_db()

        # Setup permissions (simpler method for tests)
        simulator_for_perms = Simulator()
        await simulator_for_perms.setup_permissions(engine)

        # Create test users
        users = []
        for i in range(3):
            async with get_session(engine) as session:
                fake_user = gen_user()
                user = await register_user(
                    session,
                    username=fake_user.username,
                    password="TestPass123$",
                    verify_password="TestPass123$",
                    name=fake_user.name,
                    email=fake_user.email,
                    add_user_to_default_group=True,
                )
                users.append(user)

        # Configure simulator with minimal settings
        config = SimulationConfig(
            social_enabled=True,
            num_posts=10,
            posts_with_attachments_pct=0.5,  # 50% should have attachments
            posts_with_replies_pct=0.3,
            num_replies_per_post=2,
        )
        simulator = Simulator(config)
        simulator.created_users = users

        # Create posts
        await simulator.create_posts(engine)

        # Verify posts were created
        self.assertGreater(simulator.posts_created, 0)

        # Check posts in database
        async with get_session(engine, user_id=1) as session:
            result = await session.exec(select(Post))
            posts = result.all()

            self.assertGreater(len(posts), 0)

            # Check that some posts have content
            for post in posts:
                self.assertIsNotNone(post.content)
                self.assertGreater(len(post.content), 0)

    async def test_create_posts_with_attachments(self):
        """create_posts should create some posts with attachments."""
        from txwtf.core.db import get_session
        from txwtf.core.model import UserFile
        from txwtf.core import gen_user, register_user
        from sqlmodel import select

        engine = await self._init_db()

        # Setup permissions
        simulator_for_perms = Simulator()
        await simulator_for_perms.setup_permissions(engine)

        # Create test users
        users = []
        for i in range(3):
            async with get_session(engine) as session:
                fake_user = gen_user()
                user = await register_user(
                    session,
                    username=fake_user.username,
                    password="TestPass123$",
                    verify_password="TestPass123$",
                    name=fake_user.name,
                    email=fake_user.email,
                    add_user_to_default_group=True,
                )
                users.append(user)

        # Configure simulator with high attachment percentage
        config = SimulationConfig(
            social_enabled=True,
            num_posts=20,
            posts_with_attachments_pct=1.0,  # 100% should have attachments
            posts_with_replies_pct=0.0,  # No replies to simplify
            num_replies_per_post=0,
        )
        simulator = Simulator(config)
        simulator.created_users = users

        # Create posts
        await simulator.create_posts(engine)

        # Verify attachments were created
        self.assertGreater(simulator.attachments_created, 0)

        # Check UserFile records in database
        async with get_session(engine, user_id=1) as session:
            result = await session.exec(select(UserFile))
            user_files = result.all()

            self.assertGreater(len(user_files), 0)

            # Verify file properties
            for uf in user_files:
                self.assertIn(
                    uf.mime_type, ["text/plain", "text/markdown", "image/png"]
                )
                self.assertGreater(uf.file_size, 0)
                self.assertIsNotNone(uf.checksum_sha256)

    async def test_create_posts_disabled(self):
        """create_posts should do nothing when social_enabled is False."""
        from txwtf.core.db import get_session
        from txwtf.core import gen_user, register_user

        engine = await self._init_db()

        # Create a test user
        async with get_session(engine) as session:
            fake_user = gen_user()
            user = await register_user(
                session,
                username=fake_user.username,
                password="TestPass123$",
                verify_password="TestPass123$",
                name=fake_user.name,
                email=fake_user.email,
            )

        # Configure simulator with social disabled
        config = SimulationConfig(
            social_enabled=False,
            num_posts=100,
        )
        simulator = Simulator(config)
        simulator.created_users = [user]

        # Create posts (should do nothing)
        await simulator.create_posts(engine)

        # Verify nothing was created
        self.assertEqual(simulator.posts_created, 0)
        self.assertEqual(simulator.attachments_created, 0)


if __name__ == "__main__":
    unittest.main()
