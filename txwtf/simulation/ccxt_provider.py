"""
CCXT data provider for fetching real market data from cryptocurrency exchanges.

This module provides utilities for:
- Fetching historical OHLCV (candlestick) data from exchanges
- Fetching current orderbook data
- Perturbing real prices to generate realistic simulation data
- Mapping exchange symbols to internal currency symbols

Supported exchanges include Binance, Coinbase, Kraken, Bitfinex, and many others.
See https://github.com/ccxt/ccxt for the full list of supported exchanges.
"""

import asyncio
import logging
import random
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


@dataclass
class ExchangeConfig:
    """Configuration for connecting to a cryptocurrency exchange via CCXT."""

    exchange_id: str = "binance"
    api_key: Optional[str] = None
    api_secret: Optional[str] = None
    password: Optional[str] = None  # Some exchanges require a password/passphrase
    sandbox: bool = False  # Use sandbox/testnet mode if available
    rate_limit: bool = True  # Enable built-in rate limiting


@dataclass
class CCXTConfig:
    """
    Configuration for CCXT data provider.

    Attributes:
        enabled: Whether to use CCXT for fetching real market data
        exchange: Exchange configuration
        symbol_map: Mapping of internal symbols to exchange symbols (e.g., {"BTC": "BTC", "USD": "USDT"})
        fetch_ohlcv: Fetch historical OHLCV data for price generation
        fetch_orderbook: Fetch current orderbook for spread information
        ohlcv_timeframe: Timeframe for OHLCV data (1m, 5m, 15m, 1h, 4h, 1d)
        ohlcv_limit: Number of candles to fetch
        price_perturbation: Amount to perturb prices (0.0 = exact, 0.05 = ±5%)
        volume_perturbation: Amount to perturb volumes (0.0 = exact, 0.5 = ±50%)
    """

    enabled: bool = False
    exchange: ExchangeConfig = field(default_factory=ExchangeConfig)

    # Symbol mapping (internal -> exchange)
    # Default maps USD -> USDT for exchanges that don't have real USD pairs
    # Coinbase and Kraken have real USD pairs so don't need mapping
    symbol_map: Dict[str, str] = field(
        default_factory=lambda: {
            "USD": "USDT",  # Most exchanges use USDT instead of USD
            "BTC": "BTC",
            "LTC": "LTC",
            "DOGE": "DOGE",
            "XMR": "XMR",
            "USDT": "USDT",
        }
    )

    # Data fetching options
    fetch_ohlcv: bool = True
    fetch_orderbook: bool = True
    ohlcv_timeframe: str = "1h"
    ohlcv_limit: int = 500  # Last 500 candles

    # Perturbation settings (to avoid exact replication of real data)
    price_perturbation: float = 0.02  # ±2% price variation
    volume_perturbation: float = 0.3  # ±30% volume variation


# Exchange-specific symbol mappings
EXCHANGE_SYMBOL_MAPS: Dict[str, Dict[str, str]] = {
    # Exchanges with real USD pairs - no mapping needed
    "coinbase": {},
    "kraken": {},
    "gemini": {},
    # Exchanges that use USDT instead of USD
    "binance": {"USD": "USDT"},
    "kucoin": {"USD": "USDT"},
    "okx": {"USD": "USDT"},
    "bybit": {"USD": "USDT"},
    "bitfinex": {"USD": "UST"},  # Bitfinex uses UST for Tether
}


@dataclass
class OHLCVCandle:
    """Represents a single OHLCV candle."""

    timestamp: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal


@dataclass
class OrderBookLevel:
    """Represents a single level in the order book."""

    price: Decimal
    amount: Decimal


@dataclass
class MarketData:
    """Container for fetched market data."""

    symbol: str  # Exchange symbol (e.g., "BTC/USDT")
    base: str
    quote: str
    ohlcv: List[OHLCVCandle] = field(default_factory=list)
    bids: List[OrderBookLevel] = field(default_factory=list)
    asks: List[OrderBookLevel] = field(default_factory=list)
    last_price: Optional[Decimal] = None
    fetch_time: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


class CCXTProvider:
    """
    Provider for fetching market data from cryptocurrency exchanges using CCXT.

    Usage:
        config = CCXTConfig(enabled=True, exchange=ExchangeConfig(exchange_id="binance"))
        provider = CCXTProvider(config)
        await provider.initialize()

        data = await provider.fetch_market_data("BTC", "USD")
        print(f"Last BTC price: {data.last_price}")

        await provider.close()
    """

    def __init__(self, config: CCXTConfig):
        self.config = config
        self.exchange = None
        self._initialized = False

    async def initialize(self) -> bool:
        """
        Initialize the CCXT exchange connection.

        Returns:
            True if initialization succeeded, False otherwise.
        """
        if not self.config.enabled:
            logger.debug("CCXT provider is disabled")
            return False

        try:
            import ccxt.async_support as ccxt
        except ImportError:
            logger.error(
                "ccxt package not installed. Install with: pip install 'txwtf[sim]'"
            )
            return False

        exchange_id = self.config.exchange.exchange_id.lower()

        if not hasattr(ccxt, exchange_id):
            logger.error(f"Unknown exchange: {exchange_id}")
            return False

        exchange_class = getattr(ccxt, exchange_id)

        exchange_config: Dict[str, Any] = {
            "enableRateLimit": self.config.exchange.rate_limit,
        }

        if self.config.exchange.api_key:
            exchange_config["apiKey"] = self.config.exchange.api_key
        if self.config.exchange.api_secret:
            exchange_config["secret"] = self.config.exchange.api_secret
        if self.config.exchange.password:
            exchange_config["password"] = self.config.exchange.password
        if self.config.exchange.sandbox:
            exchange_config["sandbox"] = True

        try:
            self.exchange = exchange_class(exchange_config)
            await self.exchange.load_markets()
            self._initialized = True
            logger.info(
                f"Connected to {exchange_id} exchange ({len(self.exchange.symbols)} symbols)"
            )
            return True
        except Exception as e:
            logger.error(f"Failed to initialize exchange {exchange_id}: {e}")
            # Clean up the exchange if it was created
            if self.exchange:
                try:
                    await self.exchange.close()
                except Exception:
                    pass  # Ignore cleanup errors
                self.exchange = None
            return False

    async def close(self) -> None:
        """Close the exchange connection."""
        if self.exchange:
            try:
                await self.exchange.close()
            except Exception as e:
                logger.warning(f"Error closing exchange: {e}")
            self.exchange = None
            self._initialized = False

    def _get_symbol_map(self) -> Dict[str, str]:
        """
        Get the symbol map for the current exchange.

        Uses exchange-specific mappings when available, falls back to config.
        """
        exchange_id = self.config.exchange.exchange_id.lower()
        if exchange_id in EXCHANGE_SYMBOL_MAPS:
            # Merge with defaults for other currencies
            mapping = dict(self.config.symbol_map)
            # Override with exchange-specific mapping
            mapping.update(EXCHANGE_SYMBOL_MAPS[exchange_id])
            return mapping
        return self.config.symbol_map

    def _get_exchange_symbol(self, base: str, quote: str) -> Optional[str]:
        """
        Get the exchange symbol for an internal trading pair.

        Args:
            base: Internal base currency symbol
            quote: Internal quote currency symbol

        Returns:
            Exchange symbol (e.g., "BTC/USDT") or None if not available
        """
        if not self.exchange:
            return None

        symbol_map = self._get_symbol_map()
        exchange_base = symbol_map.get(base, base)
        exchange_quote = symbol_map.get(quote, quote)

        symbol = f"{exchange_base}/{exchange_quote}"

        if symbol in self.exchange.symbols:
            return symbol

        # Try reversed pair
        reversed_symbol = f"{exchange_quote}/{exchange_base}"
        if reversed_symbol in self.exchange.symbols:
            return reversed_symbol

        # Fallback: try common quote currency alternatives
        # This helps when exchange-specific mapping isn't defined
        quote_alternatives = {
            "USD": ["USDT", "USDC", "BUSD"],
            "USDT": ["USD", "USDC"],
            "USDC": ["USD", "USDT"],
        }

        if exchange_quote in quote_alternatives:
            for alt_quote in quote_alternatives[exchange_quote]:
                alt_symbol = f"{exchange_base}/{alt_quote}"
                if alt_symbol in self.exchange.symbols:
                    logger.debug(f"Using {alt_symbol} instead of {symbol}")
                    return alt_symbol

        return None

    async def fetch_market_data(self, base: str, quote: str) -> Optional[MarketData]:
        """
        Fetch market data for a trading pair.

        Args:
            base: Internal base currency symbol
            quote: Internal quote currency symbol

        Returns:
            MarketData object or None if data couldn't be fetched
        """
        if not self._initialized or not self.exchange:
            logger.warning("Exchange not initialized")
            return None

        symbol = self._get_exchange_symbol(base, quote)
        if not symbol:
            logger.warning(
                f"Symbol {base}/{quote} not available on {self.config.exchange.exchange_id}"
            )
            return None

        data = MarketData(symbol=symbol, base=base, quote=quote)

        # Fetch OHLCV data
        if self.config.fetch_ohlcv:
            try:
                ohlcv = await self.exchange.fetch_ohlcv(
                    symbol,
                    timeframe=self.config.ohlcv_timeframe,
                    limit=self.config.ohlcv_limit,
                )

                for candle in ohlcv:
                    timestamp, open_, high, low, close, volume = candle
                    data.ohlcv.append(
                        OHLCVCandle(
                            timestamp=datetime.fromtimestamp(
                                timestamp / 1000, tz=timezone.utc
                            ),
                            open=Decimal(str(open_)),
                            high=Decimal(str(high)),
                            low=Decimal(str(low)),
                            close=Decimal(str(close)),
                            volume=Decimal(str(volume)) if volume else Decimal("0"),
                        )
                    )

                if data.ohlcv:
                    data.last_price = data.ohlcv[-1].close

                logger.debug(f"Fetched {len(data.ohlcv)} OHLCV candles for {symbol}")
            except Exception as e:
                logger.warning(f"Failed to fetch OHLCV for {symbol}: {e}")

        # Fetch orderbook
        if self.config.fetch_orderbook:
            try:
                orderbook = await self.exchange.fetch_order_book(symbol, limit=20)

                for bid in orderbook.get("bids", [])[:10]:
                    price, amount = bid[0], bid[1]
                    data.bids.append(
                        OrderBookLevel(
                            price=Decimal(str(price)),
                            amount=Decimal(str(amount)),
                        )
                    )

                for ask in orderbook.get("asks", [])[:10]:
                    price, amount = ask[0], ask[1]
                    data.asks.append(
                        OrderBookLevel(
                            price=Decimal(str(price)),
                            amount=Decimal(str(amount)),
                        )
                    )

                logger.debug(
                    f"Fetched orderbook for {symbol}: {len(data.bids)} bids, {len(data.asks)} asks"
                )
            except Exception as e:
                logger.warning(f"Failed to fetch orderbook for {symbol}: {e}")

        # Get ticker for last price if not from OHLCV
        if data.last_price is None:
            try:
                ticker = await self.exchange.fetch_ticker(symbol)
                if ticker.get("last"):
                    data.last_price = Decimal(str(ticker["last"]))
            except Exception as e:
                logger.warning(f"Failed to fetch ticker for {symbol}: {e}")

        return data

    def perturb_price(self, price: Decimal) -> Decimal:
        """
        Apply random perturbation to a price.

        Args:
            price: Original price

        Returns:
            Perturbed price
        """
        if self.config.price_perturbation <= 0:
            return price

        factor = 1.0 + random.uniform(
            -self.config.price_perturbation, self.config.price_perturbation
        )
        return price * Decimal(str(factor))

    def perturb_volume(self, volume: Decimal) -> Decimal:
        """
        Apply random perturbation to a volume.

        Args:
            volume: Original volume

        Returns:
            Perturbed volume
        """
        if self.config.volume_perturbation <= 0:
            return volume

        factor = 1.0 + random.uniform(
            -self.config.volume_perturbation, self.config.volume_perturbation
        )
        return max(Decimal("0"), volume * Decimal(str(factor)))

    def generate_price_series(
        self,
        market_data: MarketData,
        num_points: int,
        duration_seconds: float,
    ) -> List[Tuple[datetime, Decimal]]:
        """
        Generate a price series from OHLCV data with perturbation.

        This creates a series of timestamps and prices interpolated from
        the OHLCV data, with random perturbation applied.

        Args:
            market_data: Market data containing OHLCV candles
            num_points: Number of price points to generate
            duration_seconds: Duration over which to spread the prices

        Returns:
            List of (timestamp, price) tuples sorted by timestamp
        """
        if not market_data.ohlcv or num_points <= 0:
            return []

        end_time = datetime.now(timezone.utc)
        start_time = end_time - timedelta(seconds=duration_seconds)

        # Build price series from OHLCV using close prices
        ohlcv_prices = [(c.timestamp, c.close) for c in market_data.ohlcv]

        if not ohlcv_prices:
            return []

        # Generate timestamps
        result: List[Tuple[datetime, Decimal]] = []

        for i in range(num_points):
            # Random position in duration
            t = random.uniform(0, 1)
            timestamp = start_time + timedelta(seconds=t * duration_seconds)

            # Find nearest OHLCV candle
            best_idx = 0
            best_diff = float("inf")
            for idx, (candle_time, _) in enumerate(ohlcv_prices):
                diff = abs((candle_time - timestamp).total_seconds())
                if diff < best_diff:
                    best_diff = diff
                    best_idx = idx

            base_price = ohlcv_prices[best_idx][1]

            # Apply perturbation
            perturbed_price = self.perturb_price(base_price)
            result.append((timestamp, perturbed_price))

        # Sort by timestamp
        result.sort(key=lambda x: x[0])
        return result

    async def fetch_all_pairs(
        self,
        pairs: List[Tuple[str, str]],
    ) -> Dict[Tuple[str, str], MarketData]:
        """
        Fetch market data for multiple trading pairs.

        Args:
            pairs: List of (base, quote) tuples

        Returns:
            Dictionary mapping (base, quote) to MarketData
        """
        results: Dict[Tuple[str, str], MarketData] = {}

        for base, quote in pairs:
            data = await self.fetch_market_data(base, quote)
            if data:
                results[(base, quote)] = data
            # Small delay to respect rate limits
            await asyncio.sleep(0.1)

        return results


async def create_ccxt_provider(config: CCXTConfig) -> Optional[CCXTProvider]:
    """
    Create and initialize a CCXT provider.

    Args:
        config: CCXT configuration

    Returns:
        Initialized CCXTProvider or None if initialization failed
    """
    if not config.enabled:
        return None

    provider = CCXTProvider(config)
    if await provider.initialize():
        return provider
    return None


class MultiExchangeProvider:
    """
    Provider that aggregates data from multiple cryptocurrency exchanges.

    This provider manages multiple CCXTProvider instances and tries them in
    order when fetching market data, allowing fallback to alternative exchanges
    if a trading pair isn't available on the primary exchange.

    Usage:
        provider = MultiExchangeProvider(
            exchanges=["coinbase", "binance", "kraken"],
            credentials={
                "binance": {"api_key": "...", "api_secret": "..."},
            },
            price_perturbation=0.02,
        )
        await provider.initialize()

        data = await provider.fetch_market_data("BTC", "USD")
        print(f"BTC price from {data.symbol}: {data.last_price}")

        await provider.close()
    """

    def __init__(
        self,
        exchanges: List[str],
        credentials: Optional[Dict[str, Dict[str, str]]] = None,
        sandbox: bool = False,
        price_perturbation: float = 0.02,
        volume_perturbation: float = 0.3,
    ):
        """
        Initialize the multi-exchange provider.

        Args:
            exchanges: List of exchange IDs in priority order
            credentials: Per-exchange credentials dict, e.g.:
                {"binance": {"api_key": "...", "api_secret": "..."}}
            sandbox: Whether to use sandbox/testnet mode
            price_perturbation: Amount to perturb prices (0.0 = exact, 0.05 = ±5%)
            volume_perturbation: Amount to perturb volumes
        """
        self.exchange_ids = exchanges
        self.credentials = credentials or {}
        self.sandbox = sandbox
        self.price_perturbation = price_perturbation
        self.volume_perturbation = volume_perturbation

        self.providers: Dict[str, CCXTProvider] = {}
        self._initialized = False

    async def initialize(self) -> bool:
        """
        Initialize all exchange connections.

        Returns:
            True if at least one exchange initialized successfully
        """
        success_count = 0

        for exchange_id in self.exchange_ids:
            creds = self.credentials.get(exchange_id, {})

            config = CCXTConfig(
                enabled=True,
                exchange=ExchangeConfig(
                    exchange_id=exchange_id,
                    api_key=creds.get("api_key"),
                    api_secret=creds.get("api_secret"),
                    password=creds.get("password"),
                    sandbox=self.sandbox,
                ),
                price_perturbation=self.price_perturbation,
                volume_perturbation=self.volume_perturbation,
            )

            provider = CCXTProvider(config)
            if await provider.initialize():
                self.providers[exchange_id] = provider
                success_count += 1
                logger.info(f"Initialized exchange: {exchange_id}")
            else:
                logger.warning(f"Failed to initialize exchange: {exchange_id}")

        self._initialized = success_count > 0

        if self._initialized:
            logger.info(f"Multi-exchange provider ready: {list(self.providers.keys())}")
        else:
            logger.error("No exchanges initialized successfully")

        return self._initialized

    async def close(self) -> None:
        """Close all exchange connections."""
        for exchange_id, provider in self.providers.items():
            try:
                await provider.close()
                logger.debug(f"Closed exchange: {exchange_id}")
            except Exception as e:
                logger.warning(f"Error closing {exchange_id}: {e}")
        self.providers.clear()
        self._initialized = False

    async def fetch_market_data(self, base: str, quote: str) -> Optional[MarketData]:
        """
        Fetch market data, trying each exchange in order.

        Args:
            base: Internal base currency symbol
            quote: Internal quote currency symbol

        Returns:
            MarketData from the first exchange that has the pair, or None
        """
        if not self._initialized:
            logger.warning("Multi-exchange provider not initialized")
            return None

        for exchange_id in self.exchange_ids:
            if exchange_id not in self.providers:
                continue

            provider = self.providers[exchange_id]
            data = await provider.fetch_market_data(base, quote)

            if data and data.last_price:
                logger.debug(
                    f"Got {base}/{quote} from {exchange_id}: {data.last_price}"
                )
                return data

        logger.warning(f"No exchange has data for {base}/{quote}")
        return None

    async def fetch_all_pairs(
        self,
        pairs: List[Tuple[str, str]],
    ) -> Dict[Tuple[str, str], MarketData]:
        """
        Fetch market data for multiple trading pairs from any available exchange.

        Args:
            pairs: List of (base, quote) tuples

        Returns:
            Dictionary mapping (base, quote) to MarketData
        """
        results: Dict[Tuple[str, str], MarketData] = {}

        for base, quote in pairs:
            data = await self.fetch_market_data(base, quote)
            if data:
                results[(base, quote)] = data
            # Small delay to respect rate limits
            await asyncio.sleep(0.1)

        return results

    def get_available_exchanges(self) -> List[str]:
        """Return list of successfully initialized exchanges."""
        return list(self.providers.keys())

    @staticmethod
    def get_credentials_from_env(exchange_id: str) -> Dict[str, str]:
        """
        Get credentials for an exchange from environment variables.

        Looks for:
        - CCXT_API_KEY_{EXCHANGE} or CCXT_{EXCHANGE}_API_KEY
        - CCXT_API_SECRET_{EXCHANGE} or CCXT_{EXCHANGE}_API_SECRET
        - CCXT_PASSWORD_{EXCHANGE} or CCXT_{EXCHANGE}_PASSWORD

        Args:
            exchange_id: Exchange ID (e.g., "binance", "coinbase")

        Returns:
            Dict with credentials found, empty dict if none
        """
        import os

        exchange_upper = exchange_id.upper()
        creds: Dict[str, str] = {}

        # Try both naming conventions for API key
        api_key = os.environ.get(f"CCXT_API_KEY_{exchange_upper}") or os.environ.get(
            f"CCXT_{exchange_upper}_API_KEY"
        )
        if api_key:
            creds["api_key"] = api_key

        # Try both naming conventions for API secret
        api_secret = os.environ.get(
            f"CCXT_API_SECRET_{exchange_upper}"
        ) or os.environ.get(f"CCXT_{exchange_upper}_API_SECRET")
        if api_secret:
            creds["api_secret"] = api_secret

        # Try both naming conventions for password
        password = os.environ.get(f"CCXT_PASSWORD_{exchange_upper}") or os.environ.get(
            f"CCXT_{exchange_upper}_PASSWORD"
        )
        if password:
            creds["password"] = password

        return creds

    @staticmethod
    def collect_credentials_from_env(
        exchange_ids: List[str],
    ) -> Dict[str, Dict[str, str]]:
        """
        Collect credentials for multiple exchanges from environment variables.

        Args:
            exchange_ids: List of exchange IDs to check

        Returns:
            Dict mapping exchange ID to credentials dict
        """
        credentials: Dict[str, Dict[str, str]] = {}

        for exchange_id in exchange_ids:
            creds = MultiExchangeProvider.get_credentials_from_env(exchange_id)
            if creds:
                credentials[exchange_id] = creds

        return credentials
