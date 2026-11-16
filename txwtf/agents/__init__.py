"""
Trading agents module for simulating market activity.

This module provides trading agents with different strategies that connect
to the txwtf backend API and execute trades to maximize portfolio value.

Agents can operate in two modes:
- Polling mode: Periodically check market conditions and trade (legacy)
- WebSocket mode: React to real-time market events from WebSocket
"""

import asyncio
import logging
import random
import time
from collections import deque
from decimal import Decimal
from enum import Enum
from typing import Optional, Dict, Any

import httpx

from txwtf.client import TxwtfClient

logger = logging.getLogger(__name__)


class TradingStrategy(Enum):
    """Trading strategies with different profit-seeking approaches."""

    MOMENTUM = 1  # Trend following - ride the momentum
    MEAN_REVERSION = 2  # Buy low, sell high relative to moving average
    MARKET_MAKER = 3  # Provide liquidity, profit from spread
    VALUE = 4  # Wait for discounts, hold for profit target
    ACCUMULATOR = 5  # DCA into positions, rarely sell


class PriceHistory:
    """Track price history for technical analysis."""

    def __init__(self, max_size: int = 50):
        self.prices: deque = deque(maxlen=max_size)
        self.timestamps: deque = deque(maxlen=max_size)

    def add(self, price: Decimal, timestamp: Optional[float] = None):
        self.prices.append(price)
        self.timestamps.append(timestamp or time.time())

    def get_sma(self, periods: int = 10) -> Decimal:
        """Simple moving average."""
        if len(self.prices) < periods:
            return Decimal("0")
        recent = list(self.prices)[-periods:]
        return sum(recent) / Decimal(len(recent))

    def get_ema(self, periods: int = 10) -> Decimal:
        """Exponential moving average."""
        if len(self.prices) < 2:
            return Decimal("0")
        multiplier = Decimal("2") / Decimal(periods + 1)
        ema = self.prices[0]
        for price in list(self.prices)[1:]:
            ema = (price * multiplier) + (ema * (Decimal("1") - multiplier))
        return ema

    def get_momentum(self, periods: int = 5) -> Decimal:
        """Price momentum (current vs N periods ago)."""
        if len(self.prices) < periods + 1:
            return Decimal("0")
        old_price = list(self.prices)[-(periods + 1)]
        current = self.prices[-1]
        if old_price == 0:
            return Decimal("0")
        return (current - old_price) / old_price

    def get_volatility(self, periods: int = 10) -> Decimal:
        """Price volatility (std dev / mean)."""
        if len(self.prices) < periods:
            return Decimal("0")
        recent = list(self.prices)[-periods:]
        mean = sum(recent) / Decimal(len(recent))
        if mean == 0:
            return Decimal("0")
        variance = sum((p - mean) ** 2 for p in recent) / Decimal(len(recent))
        return (variance ** Decimal("0.5")) / mean

    @property
    def current(self) -> Decimal:
        return self.prices[-1] if self.prices else Decimal("0")

    @property
    def previous(self) -> Decimal:
        return self.prices[-2] if len(self.prices) >= 2 else Decimal("0")


class TradingAgent:
    """
    A trading agent that uses specific strategies to maximize portfolio value.

    Strategies:
    - MOMENTUM: Follows trends, buys when price rising, sells when falling
    - MEAN_REVERSION: Buys below SMA, sells above SMA
    - MARKET_MAKER: Places orders on both sides to capture spread
    - VALUE: Waits for big dips to buy, sells at profit targets
    - ACCUMULATOR: Steady accumulation via small regular buys

    Modes:
    - Polling: Periodically check market and trade (legacy, higher latency)
    - WebSocket: React to real-time market events (lower latency, more efficient)
    """

    def __init__(
        self,
        client: TxwtfClient,
        username: str,
        password: str,
        strategy: TradingStrategy,
        base_interval: float,
        max_retries: int,
        retry_delay: float,
        exit_on_error: bool,
        use_websocket: bool = True,
    ):
        self.client = client
        self.username = username
        self.password = password
        self.strategy = strategy
        self.base_interval = base_interval
        self.max_retries = max_retries
        self.retry_delay = retry_delay
        self.exit_on_error = exit_on_error
        self.use_websocket = use_websocket
        self.account_id = None
        self.running = True
        self.consecutive_errors = 0
        self._ws_connected = False
        self._event_queue: asyncio.Queue = asyncio.Queue()

        # Price history per trading pair
        self.price_history: dict[str, PriceHistory] = {}

        # Balance cache - updated via WebSocket BANK_BALANCE_CHANGED events
        self._balance_cache: dict[str, Decimal] = {}  # currency -> balance
        self._balance_cache_valid = False  # Set to True after initial load

        # Track our positions and orders for strategy decisions
        self.entry_prices: dict[str, Decimal] = {}  # symbol -> avg entry price
        self.open_orders: dict[int, dict] = {}  # order_id -> order info

        # Strategy-specific parameters
        self._configure_strategy()

    def _configure_strategy(self):
        """Set parameters based on strategy."""
        # Base probability of actually executing a trade when conditions are met
        self.trade_probability = 0.6  # 60% trade rate for more action

        if self.strategy == TradingStrategy.MOMENTUM:
            # Trend following - ride momentum
            self.order_size_pct = (0.03, 0.08)  # Moderate positions
            self.momentum_threshold = Decimal("0.005")  # 0.5% move triggers trade
            self.stop_loss_pct = Decimal("0.02")  # 2% stop loss
            self.trade_frequency = 1.0  # Fast
            self.trade_probability = 0.5  # 50% trade rate

        elif self.strategy == TradingStrategy.MEAN_REVERSION:
            # Buy below average, sell above
            self.order_size_pct = (0.02, 0.05)
            self.reversion_threshold = Decimal("0.01")  # 1% deviation from SMA
            self.take_profit_pct = Decimal("0.02")  # 2% take profit
            self.trade_frequency = 1.5  # Moderately fast
            self.trade_probability = 0.55  # 55% trade rate

        elif self.strategy == TradingStrategy.MARKET_MAKER:
            # Provide liquidity on both sides
            self.order_size_pct = (0.01, 0.03)
            self.spread_target = Decimal("0.004")  # Target 0.4% spread per side
            self.max_inventory_pct = Decimal("0.3")  # Max 30% in any one asset
            self.trade_frequency = 0.8  # Very fast - market makers are active
            self.trade_probability = 0.65  # 65% trade rate

        elif self.strategy == TradingStrategy.VALUE:
            # Wait for discounts, hold for profits
            self.order_size_pct = (0.02, 0.05)
            self.discount_threshold = Decimal("0.02")  # 2% below SMA to buy
            self.profit_target = Decimal("0.04")  # 4% profit target
            self.trade_frequency = 2.5  # Patient but not too slow
            self.trade_probability = 0.6  # 60% when conditions met

        else:  # ACCUMULATOR
            # Steady DCA buying
            self.order_size_pct = (0.005, 0.015)  # Small regular buys
            self.accumulation_bias = Decimal("0.8")  # 80% buy, 20% sell
            self.trade_frequency = 2.0  # Regular cadence
            self.trade_probability = 0.55  # 55% trade rate

    def _get_pair_key(self, base: str, quote: str) -> str:
        return f"{base}/{quote}"

    def _get_price_history(self, base: str, quote: str) -> PriceHistory:
        key = self._get_pair_key(base, quote)
        if key not in self.price_history:
            self.price_history[key] = PriceHistory()
        return self.price_history[key]

    async def _reauthenticate(self):
        """Re-authenticate with the server when session expires."""
        try:
            login_response = await self.client.user.login(self.username, self.password)
            self.client.set_token(login_response["token"])
            logger.info(f"[{self.username}] Re-authenticated successfully")
            return True
        except Exception as e:
            logger.error(f"[{self.username}] Re-authentication failed: {e}")
            return False

    async def _api_call_with_retry(self, func, *args, **kwargs):
        """Execute API call with retry logic.

        Handles 401 Unauthorized by re-authenticating.
        Only retries on server errors (5xx) and connection errors.
        Other client errors (4xx) are not retried as they indicate bad request data.
        """
        retries = 0
        reauthenticated = False
        while True:
            try:
                result = await func(*args, **kwargs)
                self.consecutive_errors = 0  # Reset on success
                return result
            except httpx.HTTPStatusError as e:
                # Handle 401 Unauthorized - session expired, need to re-authenticate
                if e.response.status_code == 401 and not reauthenticated:
                    logger.warning(
                        f"[{self.username}] Session expired, re-authenticating..."
                    )
                    if await self._reauthenticate():
                        reauthenticated = True  # Only try once per call
                        continue  # Retry the call with new token
                    else:
                        self.running = False
                        raise

                # Don't retry other 4xx client errors - these indicate bad request data
                # (e.g., insufficient balance, invalid amount, etc.)
                if 400 <= e.response.status_code < 500:
                    logger.debug(f"[{self.username}] Client error (not retrying): {e}")
                    raise

                # Retry 5xx server errors
                retries += 1
                self.consecutive_errors += 1

                if self.exit_on_error:
                    logger.error(f"[{self.username}] API error (exit-on-error): {e}")
                    self.running = False
                    raise

                if self.max_retries > 0 and retries >= self.max_retries:
                    logger.error(
                        f"[{self.username}] Max retries ({self.max_retries}) exceeded: {e}"
                    )
                    self.running = False
                    raise

                logger.warning(f"[{self.username}] Server error (retry {retries}): {e}")
                await asyncio.sleep(self.retry_delay * retries)  # Exponential backoff
            except Exception as e:
                retries += 1
                self.consecutive_errors += 1

                if self.exit_on_error:
                    logger.error(f"[{self.username}] API error (exit-on-error): {e}")
                    self.running = False
                    raise

                if self.max_retries > 0 and retries >= self.max_retries:
                    logger.error(
                        f"[{self.username}] Max retries ({self.max_retries}) exceeded: {e}"
                    )
                    self.running = False
                    raise

                logger.warning(f"[{self.username}] API error (retry {retries}): {e}")
                await asyncio.sleep(self.retry_delay * retries)  # Exponential backoff

    async def initialize(self):
        """Get account ID for trading and optionally connect to WebSocket."""
        self.account_id = await self._api_call_with_retry(
            self.client.bank.account, self.username
        )
        logger.info(
            f"[{self.username}] Initialized with account_id={self.account_id}, strategy={self.strategy.name}"
        )

        # Connect to WebSocket for real-time events if enabled
        if self.use_websocket:
            await self._connect_websocket()

    async def _connect_websocket(self):
        """Connect to WebSocket for real-time market events."""
        try:
            channels = [
                "events.market",  # Market events (trades, orders, prices)
                f"events.user.{self.account_id}",  # User's own events
                f"events.bank.{self.account_id}",  # Bank events (balance changes)
            ]

            await self.client.ws.connect(channels)
            self._ws_connected = True

            # Register event handlers
            self.client.ws.on_event("market.trade", self._handle_trade_event)
            self.client.ws.on_event("market.price_update", self._handle_price_event)
            self.client.ws.on_event("market.order_filled", self._handle_order_event)
            self.client.ws.on_event("market.order_cancelled", self._handle_order_event)
            self.client.ws.on_event("bank.balance_changed", self._handle_balance_event)

            # Start listening in background
            await self.client.ws.start_listening()

            logger.info(
                f"[{self.username}] WebSocket connected to channels: {channels}"
            )
        except Exception as e:
            logger.warning(
                f"[{self.username}] WebSocket connection failed, using polling mode: {e}"
            )
            self._ws_connected = False

    def _handle_trade_event(self, event: Dict[str, Any]):
        """Handle incoming trade event from WebSocket."""
        try:
            data = event.get("data", {})
            base = data.get("base_currency")
            quote = data.get("quote_currency")
            price = data.get("price")

            if base and quote and price:
                # Update price history with the trade price
                history = self._get_price_history(base, quote)
                history.add(Decimal(str(price)))

                # Queue event for processing in trade cycle
                try:
                    self._event_queue.put_nowait(
                        {
                            "type": "trade",
                            "base": base,
                            "quote": quote,
                            "price": Decimal(str(price)),
                            "amount": Decimal(str(data.get("amount", 0))),
                        }
                    )
                except asyncio.QueueFull:
                    pass  # Drop event if queue is full
        except Exception as e:
            logger.debug(f"[{self.username}] Error handling trade event: {e}")

    def _handle_price_event(self, event: Dict[str, Any]):
        """Handle incoming price update event from WebSocket."""
        try:
            data = event.get("data", {})
            pair = data.get("pair", "")
            price = data.get("price")

            if "/" in pair and price:
                base, quote = pair.split("/")
                history = self._get_price_history(base, quote)
                history.add(Decimal(str(price)))

                try:
                    self._event_queue.put_nowait(
                        {
                            "type": "price",
                            "base": base,
                            "quote": quote,
                            "price": Decimal(str(price)),
                        }
                    )
                except asyncio.QueueFull:
                    pass
        except Exception as e:
            logger.debug(f"[{self.username}] Error handling price event: {e}")

    def _handle_order_event(self, event: Dict[str, Any]):
        """Handle incoming order event from WebSocket."""
        try:
            data = event.get("data", {})
            order_id = data.get("order_id")

            if order_id:
                try:
                    self._event_queue.put_nowait(
                        {
                            "type": "order",
                            "order_id": order_id,
                            "event_type": event.get("event_type"),
                            "data": data,
                        }
                    )
                except asyncio.QueueFull:
                    pass
        except Exception as e:
            logger.debug(f"[{self.username}] Error handling order event: {e}")

    def _handle_balance_event(self, event: Dict[str, Any]):
        """Handle incoming balance change event from WebSocket."""
        try:
            data = event.get("data", {})
            currency = data.get("currency")
            balance = data.get("balance")
            account_id = data.get("account_id")

            # Only update cache if this is for our account
            if currency and balance is not None and account_id == self.account_id:
                self._balance_cache[currency] = Decimal(str(balance))
                logger.debug(
                    f"[{self.username}] Balance updated via WebSocket: {currency}={balance}"
                )
        except Exception as e:
            logger.debug(f"[{self.username}] Error handling balance event: {e}")

    async def _get_balance(self, currency: str) -> Decimal:
        """Get balance from cache if available, otherwise fetch from API."""
        # If WebSocket is connected and we have a cached value, use it
        if self._ws_connected and currency in self._balance_cache:
            return self._balance_cache[currency]

        # Fetch from API and cache the result
        balance = await self._api_call_with_retry(
            self.client.bank.balance, self.account_id, currency
        )
        self._balance_cache[currency] = balance
        return balance

    async def _process_event_queue(self):
        """Process queued WebSocket events to trigger trades."""
        processed = 0
        while (
            not self._event_queue.empty() and processed < 10
        ):  # Process up to 10 events per cycle
            try:
                event = self._event_queue.get_nowait()

                if event["type"] == "trade":
                    # A trade happened - good opportunity to react
                    await self._react_to_market_event(
                        event["base"], event["quote"], event["price"]
                    )
                    processed += 1

            except asyncio.QueueEmpty:
                break
            except Exception as e:
                logger.debug(f"[{self.username}] Error processing event: {e}")

    async def _react_to_market_event(self, base: str, quote: str, price: Decimal):
        """React to a market event with strategy-appropriate action."""
        if not self.running:
            return

        # Probability check - don't react to every event
        if (
            random.random() > self.trade_probability * 0.5
        ):  # Lower probability for reactions
            return

        try:
            # Get balances for this pair (uses cache when available)
            base_balance = await self._get_balance(base)
            quote_balance = await self._get_balance(quote)

            if base_balance <= 0 and quote_balance <= 0:
                return

            # Get order book for context
            order_book = await self._api_call_with_retry(
                self.client.market.order_book, base, quote, limit=5
            )

            bids = order_book.get("bids", [])
            asks = order_book.get("asks", [])

            if not bids or not asks:
                return

            best_bid = Decimal(bids[0]["price"])
            best_ask = Decimal(asks[0]["price"])
            mid_price = (best_bid + best_ask) / 2
            spread = (
                (best_ask - best_bid) / mid_price if mid_price > 0 else Decimal("0")
            )

            # Execute strategy with fresh data from the event
            if self.strategy == TradingStrategy.MOMENTUM:
                await self._execute_momentum_strategy(
                    base,
                    quote,
                    base_balance,
                    quote_balance,
                    best_bid,
                    best_ask,
                    mid_price,
                )
            elif self.strategy == TradingStrategy.MEAN_REVERSION:
                await self._execute_mean_reversion_strategy(
                    base,
                    quote,
                    base_balance,
                    quote_balance,
                    best_bid,
                    best_ask,
                    mid_price,
                )
            elif self.strategy == TradingStrategy.MARKET_MAKER:
                await self._execute_market_maker_strategy(
                    base,
                    quote,
                    base_balance,
                    quote_balance,
                    best_bid,
                    best_ask,
                    mid_price,
                    spread,
                )

        except Exception as e:
            if not self.running:
                return
            logger.debug(f"[{self.username}] Error reacting to event: {e}")

    async def get_tradeable_pairs(self) -> list:
        """Get trading pairs where we have balance in at least one currency."""
        pairs = await self._api_call_with_retry(self.client.market.pairs)
        tradeable = []

        for pair in pairs:
            base = pair.get("base_symbol") or pair.get("base")
            quote = pair.get("quote_symbol") or pair.get("quote")
            if not base or not quote:
                continue

            try:
                base_balance = await self._get_balance(base)
                quote_balance = await self._get_balance(quote)

                if base_balance > 0 or quote_balance > 0:
                    tradeable.append(
                        {
                            "base": base,
                            "quote": quote,
                            "base_balance": base_balance,
                            "quote_balance": quote_balance,
                        }
                    )
            except Exception:
                if not self.running:
                    raise

        return tradeable

    async def update_price_history(self, base: str, quote: str, order_book: dict):
        """Update price history from order book."""
        bids = order_book.get("bids", [])
        asks = order_book.get("asks", [])

        if bids and asks:
            best_bid = Decimal(bids[0]["price"])
            best_ask = Decimal(asks[0]["price"])
            mid_price = (best_bid + best_ask) / 2

            history = self._get_price_history(base, quote)
            history.add(mid_price)

    async def execute_trade_cycle(self):
        """Execute one trading cycle based on strategy."""
        if not self.running:
            return

        # Probabilistic skip - agents don't need to trade every cycle
        # This significantly reduces database contention
        if random.random() > self.trade_probability:
            logger.debug(f"[{self.username}] Skipping cycle (probability check)")
            return

        try:
            pairs = await self.get_tradeable_pairs()
            if not pairs:
                logger.debug(f"[{self.username}] No tradeable pairs found")
                return

            # Pick a random pair to trade
            pair = random.choice(pairs)
            base, quote = pair["base"], pair["quote"]
            base_balance, quote_balance = pair["base_balance"], pair["quote_balance"]

            # Get order book
            try:
                order_book = await self._api_call_with_retry(
                    self.client.market.order_book, base, quote, limit=20
                )
            except Exception:
                if not self.running:
                    return
                return

            # Update price history
            await self.update_price_history(base, quote, order_book)

            bids = order_book.get("bids", [])
            asks = order_book.get("asks", [])

            if not bids or not asks:
                return

            best_bid = Decimal(bids[0]["price"])
            best_ask = Decimal(asks[0]["price"])
            mid_price = (best_bid + best_ask) / 2
            spread = (best_ask - best_bid) / mid_price

            # Execute strategy-specific logic
            if self.strategy == TradingStrategy.MOMENTUM:
                await self._execute_momentum_strategy(
                    base,
                    quote,
                    base_balance,
                    quote_balance,
                    best_bid,
                    best_ask,
                    mid_price,
                )
            elif self.strategy == TradingStrategy.MEAN_REVERSION:
                await self._execute_mean_reversion_strategy(
                    base,
                    quote,
                    base_balance,
                    quote_balance,
                    best_bid,
                    best_ask,
                    mid_price,
                )
            elif self.strategy == TradingStrategy.MARKET_MAKER:
                await self._execute_market_maker_strategy(
                    base,
                    quote,
                    base_balance,
                    quote_balance,
                    best_bid,
                    best_ask,
                    mid_price,
                    spread,
                )
            elif self.strategy == TradingStrategy.VALUE:
                await self._execute_value_strategy(
                    base,
                    quote,
                    base_balance,
                    quote_balance,
                    best_bid,
                    best_ask,
                    mid_price,
                )
            else:  # ACCUMULATOR
                await self._execute_accumulator_strategy(
                    base, quote, base_balance, quote_balance, best_bid, best_ask
                )

        except Exception as e:
            if not self.running:
                return
            logger.warning(f"[{self.username}] Trade cycle error: {e}")

    async def _execute_momentum_strategy(
        self, base, quote, base_balance, quote_balance, best_bid, best_ask, mid_price
    ):
        """
        Momentum strategy: Follow the trend.
        Buy when price is rising, sell when falling.
        """
        history = self._get_price_history(base, quote)
        if len(history.prices) < 6:
            return  # Need history

        momentum = history.get_momentum(5)
        size_pct = Decimal(str(random.uniform(*self.order_size_pct)))

        if momentum > self.momentum_threshold:
            # Price rising - BUY
            if quote_balance > 0:
                amount = (quote_balance * size_pct).quantize(Decimal("0.00000001"))
                if amount > 0:
                    try:
                        await self._api_call_with_retry(
                            self.client.market.market_order,
                            self.account_id,
                            "buy",
                            base,
                            quote,
                            amount,
                            slippage_percent=Decimal("2.0"),
                        )
                        logger.info(
                            f"[{self.username}] MOMENTUM BUY {base}/{quote} momentum={momentum:.4f}"
                        )
                    except Exception as e:
                        logger.debug(f"[{self.username}] Momentum buy failed: {e}")

        elif momentum < -self.momentum_threshold:
            # Price falling - SELL
            if base_balance > 0:
                amount = (base_balance * size_pct).quantize(Decimal("0.00000001"))
                if amount > 0:
                    try:
                        await self._api_call_with_retry(
                            self.client.market.market_order,
                            self.account_id,
                            "sell",
                            base,
                            quote,
                            amount,
                            slippage_percent=Decimal("2.0"),
                        )
                        logger.info(
                            f"[{self.username}] MOMENTUM SELL {base}/{quote} momentum={momentum:.4f}"
                        )
                    except Exception as e:
                        logger.debug(f"[{self.username}] Momentum sell failed: {e}")

    async def _execute_mean_reversion_strategy(
        self, base, quote, base_balance, quote_balance, best_bid, best_ask, mid_price
    ):
        """
        Mean reversion: Buy below SMA, sell above SMA.
        Assumes prices revert to the mean.
        """
        history = self._get_price_history(base, quote)
        sma = history.get_sma(20)
        if sma == 0:
            return

        deviation = (mid_price - sma) / sma
        size_pct = Decimal(str(random.uniform(*self.order_size_pct)))

        if deviation < -self.reversion_threshold:
            # Price below SMA - BUY (expecting reversion up)
            if quote_balance > 0:
                amount = (quote_balance * size_pct).quantize(Decimal("0.00000001"))
                base_amount = (amount / best_ask).quantize(Decimal("0.00000001"))
                if amount > 0 and base_amount > 0:
                    try:
                        await self._api_call_with_retry(
                            self.client.market.limit_order,
                            self.account_id,
                            quote,
                            base,
                            amount,
                            base_amount,
                        )
                        logger.info(
                            f"[{self.username}] REVERSION BUY {base}/{quote} dev={deviation:.4f}"
                        )
                    except Exception as e:
                        logger.debug(f"[{self.username}] Reversion buy failed: {e}")

        elif deviation > self.reversion_threshold:
            # Price above SMA - SELL (expecting reversion down)
            if base_balance > 0:
                amount = (base_balance * size_pct).quantize(Decimal("0.00000001"))
                quote_amount = (amount * best_bid).quantize(Decimal("0.00000001"))
                if amount > 0 and quote_amount > 0:
                    try:
                        await self._api_call_with_retry(
                            self.client.market.limit_order,
                            self.account_id,
                            base,
                            quote,
                            amount,
                            quote_amount,
                        )
                        logger.info(
                            f"[{self.username}] REVERSION SELL {base}/{quote} dev={deviation:.4f}"
                        )
                    except Exception as e:
                        logger.debug(f"[{self.username}] Reversion sell failed: {e}")

    async def _execute_market_maker_strategy(
        self,
        base,
        quote,
        base_balance,
        quote_balance,
        best_bid,
        best_ask,
        mid_price,
        spread,
    ):
        """
        Market maker: Provide liquidity on both sides.
        Profit from the bid-ask spread.
        """
        size_pct = Decimal(str(random.uniform(*self.order_size_pct)))

        # Calculate our bid and ask prices
        our_bid = mid_price * (Decimal("1") - self.spread_target)
        our_ask = mid_price * (Decimal("1") + self.spread_target)

        # Randomly manage orders - place new or cancel old
        action = random.random()

        if action < 0.3:
            # Cancel random order to manage inventory
            try:
                orders = await self._api_call_with_retry(
                    self.client.market.list_orders, self.account_id
                )
                if orders:
                    order = random.choice(orders)
                    order_id = order.get("id") or order.get("order_id")
                    if order_id:
                        await self._api_call_with_retry(
                            self.client.market.cancel_limit_order, order_id
                        )
                        logger.info(f"[{self.username}] MM CANCEL order {order_id}")
            except Exception as e:
                logger.debug(f"[{self.username}] MM cancel failed: {e}")
            return

        # Place bid order
        if quote_balance > 0 and action < 0.65:
            amount = (quote_balance * size_pct).quantize(Decimal("0.00000001"))
            base_amount = (amount / our_bid).quantize(Decimal("0.00000001"))
            if amount > 0 and base_amount > 0:
                try:
                    await self._api_call_with_retry(
                        self.client.market.limit_order,
                        self.account_id,
                        quote,
                        base,
                        amount,
                        base_amount,
                    )
                    logger.info(
                        f"[{self.username}] MM BID {base_amount} {base} @ {our_bid}"
                    )
                except Exception as e:
                    logger.debug(f"[{self.username}] MM bid failed: {e}")

        # Place ask order
        if base_balance > 0 and action >= 0.65:
            amount = (base_balance * size_pct).quantize(Decimal("0.00000001"))
            quote_amount = (amount * our_ask).quantize(Decimal("0.00000001"))
            if amount > 0 and quote_amount > 0:
                try:
                    await self._api_call_with_retry(
                        self.client.market.limit_order,
                        self.account_id,
                        base,
                        quote,
                        amount,
                        quote_amount,
                    )
                    logger.info(f"[{self.username}] MM ASK {amount} {base} @ {our_ask}")
                except Exception as e:
                    logger.debug(f"[{self.username}] MM ask failed: {e}")

    async def _execute_value_strategy(
        self, base, quote, base_balance, quote_balance, best_bid, best_ask, mid_price
    ):
        """
        Value strategy: Buy at discounts, sell at profit targets.
        Patient approach waiting for good opportunities.
        """
        history = self._get_price_history(base, quote)
        sma = history.get_sma(30)
        if sma == 0:
            return

        pair_key = self._get_pair_key(base, quote)
        entry_price = self.entry_prices.get(pair_key, Decimal("0"))
        deviation = (mid_price - sma) / sma
        size_pct = Decimal(str(random.uniform(*self.order_size_pct)))

        # Buy when significantly below SMA
        if deviation < -self.discount_threshold and quote_balance > 0:
            amount = (quote_balance * size_pct).quantize(Decimal("0.00000001"))
            base_amount = (amount / best_ask).quantize(Decimal("0.00000001"))
            if amount > 0 and base_amount > 0:
                try:
                    await self._api_call_with_retry(
                        self.client.market.limit_order,
                        self.account_id,
                        quote,
                        base,
                        amount,
                        base_amount,
                    )
                    # Track entry price
                    if entry_price == 0:
                        self.entry_prices[pair_key] = mid_price
                    else:
                        # Average in
                        self.entry_prices[pair_key] = (entry_price + mid_price) / 2
                    logger.info(
                        f"[{self.username}] VALUE BUY {base}/{quote} discount={deviation:.4f}"
                    )
                except Exception as e:
                    logger.debug(f"[{self.username}] Value buy failed: {e}")

        # Sell when we have profit target
        elif entry_price > 0 and base_balance > 0:
            profit = (mid_price - entry_price) / entry_price
            if profit > self.profit_target:
                amount = (base_balance * size_pct * 2).quantize(
                    Decimal("0.00000001")
                )  # Larger sells
                quote_amount = (amount * best_bid).quantize(Decimal("0.00000001"))
                if amount > 0 and quote_amount > 0:
                    try:
                        await self._api_call_with_retry(
                            self.client.market.limit_order,
                            self.account_id,
                            base,
                            quote,
                            amount,
                            quote_amount,
                        )
                        logger.info(
                            f"[{self.username}] VALUE SELL {base}/{quote} profit={profit:.4f}"
                        )
                    except Exception as e:
                        logger.debug(f"[{self.username}] Value sell failed: {e}")

    async def _execute_accumulator_strategy(
        self, base, quote, base_balance, quote_balance, best_bid, best_ask
    ):
        """
        Accumulator strategy: Steady DCA buying.
        Make regular small purchases, rarely sell.
        """
        size_pct = Decimal(str(random.uniform(*self.order_size_pct)))

        # Strong bias toward buying
        if random.random() < float(self.accumulation_bias):
            # BUY - accumulate
            if quote_balance > 0:
                amount = (quote_balance * size_pct).quantize(Decimal("0.00000001"))
                # Place limit order slightly below market
                buy_price = best_bid * Decimal("1.001")  # Just above best bid
                base_amount = (amount / buy_price).quantize(Decimal("0.00000001"))
                if amount > 0 and base_amount > 0:
                    try:
                        await self._api_call_with_retry(
                            self.client.market.limit_order,
                            self.account_id,
                            quote,
                            base,
                            amount,
                            base_amount,
                        )
                        logger.info(f"[{self.username}] ACCUM BUY {base_amount} {base}")
                    except Exception as e:
                        logger.debug(f"[{self.username}] Accum buy failed: {e}")
        else:
            # Occasionally take some profit
            if base_balance > 0:
                amount = (base_balance * size_pct * Decimal("0.5")).quantize(
                    Decimal("0.00000001")
                )
                quote_amount = (amount * best_ask).quantize(Decimal("0.00000001"))
                if amount > 0 and quote_amount > 0:
                    try:
                        await self._api_call_with_retry(
                            self.client.market.limit_order,
                            self.account_id,
                            base,
                            quote,
                            amount,
                            quote_amount,
                        )
                        logger.info(f"[{self.username}] ACCUM SELL {amount} {base}")
                    except Exception as e:
                        logger.debug(f"[{self.username}] Accum sell failed: {e}")

    def get_sleep_interval(self) -> float:
        """Get randomized sleep interval based on strategy."""
        base = self.base_interval * self.trade_frequency
        # Add significant randomness (75% to 200% of base) to prevent thundering herd
        return base * random.uniform(0.75, 2.0)

    async def run(self, duration: int = 0):
        """Run the trading agent indefinitely or for specified duration.

        In WebSocket mode, the agent processes real-time events and runs
        trade cycles less frequently. In polling mode, trade cycles run
        at the configured interval.
        """
        await self.initialize()

        start_time = time.time()
        cycles = 0

        # In WebSocket mode, we still run periodic cycles but less frequently
        # The main trading happens in response to WebSocket events
        ws_mode = self._ws_connected and self.use_websocket
        if ws_mode:
            logger.info(
                f"[{self.username}] Running in WebSocket mode (real-time events)"
            )
        else:
            logger.info(f"[{self.username}] Running in polling mode")

        while self.running:
            if duration > 0 and (time.time() - start_time) >= duration:
                logger.info(f"[{self.username}] Duration reached, stopping")
                break

            # Process any queued WebSocket events first
            if ws_mode:
                await self._process_event_queue()

            # Run a regular trade cycle (less frequently in WS mode)
            should_run_cycle = True
            if ws_mode:
                # In WS mode, only run periodic cycles 20% as often
                should_run_cycle = random.random() < 0.2

            if should_run_cycle:
                await self.execute_trade_cycle()
                cycles += 1

                if cycles % 100 == 0:
                    logger.info(f"[{self.username}] Completed {cycles} cycles")

            # Sleep between cycles
            sleep_time = self.get_sleep_interval()
            if ws_mode:
                # In WS mode, shorter sleep to check event queue more often
                sleep_time = min(sleep_time, 2.0)
            await asyncio.sleep(sleep_time)

        logger.info(f"[{self.username}] Completed {cycles} trade cycles")

        # Disconnect WebSocket
        if self._ws_connected:
            try:
                await self.client.ws.disconnect()
            except Exception:
                pass

    def stop(self):
        """Signal the agent to stop."""
        self.running = False


async def run_agents(
    host: str,
    port: int,
    num_agents: int,
    password: str,
    trade_interval: float,
    duration: int,
    max_retries: int,
    retry_delay: float,
    exit_on_error: bool,
    use_websocket: bool = True,
):
    """
    Main async function to run trading agents.

    Args:
        host: Backend host to connect to
        port: Backend port
        num_agents: Number of agents to run
        password: Password for test users
        trade_interval: Base interval between trades
        duration: Duration to run (0 = forever)
        max_retries: Max retries on API error (0 = infinite)
        retry_delay: Delay between retries
        exit_on_error: Exit on API error instead of retrying
        use_websocket: Use WebSocket for real-time events (default True)
    """
    base_url = f"http://{host}:{port}"
    logger.info(f"Connecting to backend at {base_url}")

    admin_client = TxwtfClient(base_url)

    try:
        # Verify backend is running
        try:
            version = await admin_client.version()
            logger.info(f"Connected to backend version {version}")
        except Exception as e:
            logger.error(f"Failed to connect to backend: {e}")
            logger.error(f"Make sure the backend is running (use: txwtf test-backend)")
            return

        # Login as root to get user list
        try:
            login_response = await admin_client.user.login("root", password)
            admin_client.set_token(login_response["token"])
            logger.info("Logged in as root to fetch user list")
        except Exception as e:
            logger.error(f"Failed to login as root: {e}")
            return

        # Get list of users
        try:
            users_response = await admin_client.user.list_paginated(limit=500)
            all_users = users_response.get("users", [])
            # Filter out root and special users (those starting with underscore like __escrow__)
            test_users = [
                u
                for u in all_users
                if u.get("username") != "root"
                and not u.get("username", "").startswith("_")
            ]
            logger.info(f"Found {len(test_users)} test users")
        except Exception as e:
            logger.error(f"Failed to get user list: {e}")
            return

        if len(test_users) < num_agents:
            logger.warning(
                f"Only {len(test_users)} users available, reducing agent count"
            )
            actual_agents = len(test_users)
        else:
            actual_agents = num_agents

        selected_users = random.sample(test_users, actual_agents)
        strategies = list(TradingStrategy)

        agents = []

        for i, user_data in enumerate(selected_users):
            username = user_data.get("username")
            agent_client = TxwtfClient(base_url)

            try:
                login_response = await agent_client.user.login(username, password)
                agent_client.set_token(login_response["token"])
            except Exception as e:
                logger.warning(f"Failed to login as {username}: {e}")
                await agent_client.close()
                continue

            # Stagger agent startup to avoid thundering herd on database
            await asyncio.sleep(random.uniform(0.5, 2.0))

            strategy = strategies[i % len(strategies)]

            agent = TradingAgent(
                client=agent_client,
                username=username,
                password=password,
                strategy=strategy,
                base_interval=trade_interval,
                max_retries=max_retries,
                retry_delay=retry_delay,
                exit_on_error=exit_on_error,
                use_websocket=use_websocket,
            )
            agents.append(agent)

            logger.info(
                f"Starting agent {i+1}/{actual_agents}: {username} ({strategy.name})"
            )

        if not agents:
            logger.error("No agents could be started")
            return

        logger.info(f"Starting {len(agents)} trading agents...")
        logger.info(
            f"Strategies: MOMENTUM, MEAN_REVERSION, MARKET_MAKER, VALUE, ACCUMULATOR"
        )
        logger.info(f"Mode: {'WebSocket (real-time)' if use_websocket else 'Polling'}")
        logger.info(f"Press Ctrl+C to stop")

        try:
            await asyncio.gather(*[agent.run(duration) for agent in agents])
        except asyncio.CancelledError:
            logger.info("Agents cancelled")
        finally:
            for agent in agents:
                agent.stop()
                await agent.client.close()

    finally:
        await admin_client.close()
